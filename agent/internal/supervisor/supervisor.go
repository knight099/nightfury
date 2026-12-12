// Package supervisor pulls a camera's RTSP stream on the LAN only while
// someone is watching it, and keeps a short in-memory buffer of recent frames
// for the embedded WebRTC stack (webrtcsignal). Nothing is sent to the cloud
// from here.
//
// The camera list comes from two places: cameras placed on this box by the
// backend (GET /internal/assignments, see assignments.go), which covers every
// camera added in the onboarding wizard, plus optional static cameras from
// AGENT_CAMERAS for local testing.
//
// Pulling on demand matters because the detection pipeline already holds one
// RTSP session per camera, and many NVRs cap concurrent sessions per channel.
// A second always-on pull would use up that allowance even when nobody is
// watching.
package supervisor

import (
	"context"
	"errors"
	"log"
	"sync"
	"time"

	"github.com/nightwatch/agent/internal/republish"
	"github.com/nightwatch/agent/internal/rtsp"
)

// publisherBufCap is the number of recent Annex-B frames each camera's local
// buffer holds, ready to serve to a live-view WebRTC viewer.
const publisherBufCap = 256

// DefaultLinger keeps a pull open briefly after the last viewer leaves, so a
// page refresh or a grid re-render does not reconnect to the NVR.
const DefaultLinger = 30 * time.Second

// ErrUnknownCamera means the camera is neither assigned to this box nor in
// AGENT_CAMERAS.
var ErrUnknownCamera = errors.New("camera not assigned to this box")

// ErrStopped means the supervisor is not running.
var ErrStopped = errors.New("supervisor stopped")

// CameraSpec identifies a camera to stream from a local RTSP URL.
type CameraSpec struct {
	ID  string
	URL string
}

type runner interface {
	Run(ctx context.Context) error
}

type stream struct {
	cameraID string
	quality  string
	url      string // what the pull opens: the sub-stream URL for "sub"
	mainURL  string // the camera's configured URL, for change detection
	refs     int
	cancel   context.CancelFunc
	linger   *time.Timer

	// Each viewer drains its own buffer. A single shared buffer would split
	// frames between viewers, since every viewer pops what it sends.
	subMu sync.Mutex
	subs  map[*republish.Publisher]struct{}
	// main receives every frame too; it is what Registry exposes.
	main *republish.Publisher
}

func (st *stream) push(frame []byte) {
	st.main.Frames.Push(frame)
	st.subMu.Lock()
	for p := range st.subs {
		p.Frames.Push(frame)
	}
	st.subMu.Unlock()
}

// Supervisor starts and stops per-camera RTSP pulls as viewers come and go.
type Supervisor struct {
	Registry *republish.Registry
	// Linger is how long a pull stays open with no viewers. Zero uses
	// DefaultLinger.
	Linger time.Duration

	// newClient is a test seam; nil uses the real RTSP client.
	newClient func(url string, onFrame func([]byte, bool)) runner

	mu       sync.Mutex
	static   map[string]string
	assigned map[string]string
	live     map[string]*stream
	base     context.Context
	stop     context.CancelFunc
}

// New returns a supervisor serving the given static cameras. Cameras placed
// on this box by the backend are added later with SetAssigned.
func New(static []CameraSpec, reg *republish.Registry) *Supervisor {
	if reg == nil {
		reg = republish.NewRegistry()
	}
	base, stop := context.WithCancel(context.Background())
	s := &Supervisor{
		Registry: reg,
		static:   map[string]string{},
		assigned: map[string]string{},
		live:     map[string]*stream{},
		base:     base,
		stop:     stop,
	}
	for _, c := range static {
		if c.ID != "" && c.URL != "" {
			s.static[c.ID] = c.URL
		}
	}
	return s
}

// Run blocks until ctx is cancelled, then stops every pull.
func (s *Supervisor) Run(ctx context.Context) error {
	<-ctx.Done()
	s.stop()
	s.mu.Lock()
	for id, st := range s.live {
		s.stopLocked(id, st)
	}
	s.mu.Unlock()
	return ctx.Err()
}

// SetAssigned replaces the backend-assigned camera set. A camera that is no
// longer assigned, or whose URL changed, has its pulls stopped; open viewers
// of it see the stream end.
func (s *Supervisor) SetAssigned(specs []CameraSpec) {
	next := make(map[string]string, len(specs))
	for _, c := range specs {
		if c.ID != "" && c.URL != "" {
			next[c.ID] = c.URL
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.assigned = next
	for key, st := range s.live {
		if url, ok := s.urlLocked(st.cameraID); !ok || url != st.mainURL {
			s.stopLocked(key, st)
		}
	}
}

// Known reports whether cameraID can be served by this box.
func (s *Supervisor) Known(cameraID string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	_, ok := s.urlLocked(cameraID)
	return ok
}

// Acquire returns the camera's frame buffer at the given quality (QualitySub
// for grids and phones, QualityMain for full screen), starting its RTSP pull
// if no one else is watching that quality. The caller must call release
// exactly once when the viewer goes away; extra calls are ignored.
func (s *Supervisor) Acquire(cameraID, quality string) (*republish.Publisher, func(), error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.base.Err() != nil {
		return nil, nil, ErrStopped
	}
	mainURL, ok := s.urlLocked(cameraID)
	if !ok {
		return nil, nil, ErrUnknownCamera
	}
	url, fallback := mainURL, ""
	if quality == QualitySub {
		if sub := SubstreamURL(mainURL); sub != "" {
			url, fallback = sub, mainURL
		} else {
			quality = QualityMain // nothing to derive: share the main pull
		}
	} else {
		quality = QualityMain
	}
	key := streamKey(cameraID, quality)
	st := s.live[key]
	if st == nil {
		ctx, cancel := context.WithCancel(s.base)
		main := republish.NewPublisher(cameraID, publisherBufCap)
		st = &stream{
			cameraID: cameraID, quality: quality, url: url, mainURL: mainURL,
			cancel: cancel, main: main, subs: map[*republish.Publisher]struct{}{},
		}
		s.live[key] = st
		s.Registry.Register(key, main)
		go s.runCamera(ctx, st, key, url, fallback)
	}
	if st.linger != nil {
		st.linger.Stop()
		st.linger = nil
	}
	st.refs++
	pub := republish.NewPublisher(cameraID, publisherBufCap)
	st.subMu.Lock()
	st.subs[pub] = struct{}{}
	st.subMu.Unlock()

	var once sync.Once
	release := func() {
		once.Do(func() {
			st.subMu.Lock()
			delete(st.subs, pub)
			st.subMu.Unlock()
			s.release(key, st)
		})
	}
	return pub, release, nil
}

func (s *Supervisor) release(key string, st *stream) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.live[key] != st {
		return // already stopped (unassigned, URL changed or shutdown)
	}
	st.refs--
	if st.refs > 0 {
		return
	}
	linger := s.Linger
	if linger <= 0 {
		linger = DefaultLinger
	}
	st.linger = time.AfterFunc(linger, func() {
		s.mu.Lock()
		defer s.mu.Unlock()
		if s.live[key] == st && st.refs == 0 {
			s.stopLocked(key, st)
		}
	})
}

func (s *Supervisor) urlLocked(id string) (string, bool) {
	if u, ok := s.assigned[id]; ok {
		return u, true
	}
	u, ok := s.static[id]
	return u, ok
}

func (s *Supervisor) stopLocked(id string, st *stream) {
	if st.linger != nil {
		st.linger.Stop()
	}
	st.cancel()
	delete(s.live, id)
	s.Registry.Unregister(id)
}

// Pulling reports whether a camera's RTSP pull at the given quality is open.
func (s *Supervisor) Pulling(cameraID, quality string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	_, ok := s.live[streamKey(cameraID, quality)]
	return ok
}

// runCamera keeps one pull open until ctx ends. fallback, when set, is the
// main-stream URL to switch to for good if the sub-stream's first session
// produces no frame (an NVR that doesn't publish the guessed sub-stream).
func (s *Supervisor) runCamera(ctx context.Context, st *stream, id, url, fallback string) {
	backoff := initialBackoff
	for ctx.Err() == nil {
		// A fresh session starts at the next keyframe: frames before it
		// can't be decoded and would show as grey smear in the browser.
		seenKey := false
		gotFrame := false
		onFrame := func(payload []byte, keyframe bool) {
			gotFrame = true
			if keyframe {
				seenKey = true
			}
			if seenKey {
				st.push(payload)
			}
		}
		var c runner
		if s.newClient != nil {
			c = s.newClient(url, onFrame)
		} else {
			c = &rtsp.Client{URL: url, OnFrame: onFrame}
		}
		started := time.Now()
		err := c.Run(ctx)
		if ctx.Err() != nil {
			return
		}
		if time.Since(started) > maxBackoff {
			backoff = initialBackoff
		}
		if !gotFrame && fallback != "" {
			log.Printf("supervisor: sub-stream for %s gave no video (%v); using the main stream", id, err)
			url, fallback = fallback, ""
			backoff = initialBackoff
			continue
		}
		log.Printf("supervisor: rtsp client %s exited: %v (retry in %s)", id, err, backoff)
		if !sleepCtx(ctx, backoff) {
			return
		}
		backoff = nextBackoff(backoff)
	}
}

const (
	initialBackoff = 1 * time.Second
	maxBackoff     = 30 * time.Second
)

// nextBackoff doubles the current backoff duration, capping at maxBackoff.
func nextBackoff(cur time.Duration) time.Duration {
	next := cur * 2
	if next > maxBackoff {
		return maxBackoff
	}
	if next <= 0 {
		return initialBackoff
	}
	return next
}

// sleepCtx sleeps for d or until ctx is cancelled. Returns true if it slept the
// full duration, false if ctx was cancelled.
func sleepCtx(ctx context.Context, d time.Duration) bool {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-t.C:
		return true
	}
}
