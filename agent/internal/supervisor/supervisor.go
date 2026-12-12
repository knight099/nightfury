// Package supervisor pulls each configured camera's RTSP stream on the LAN
// and keeps a short in-memory buffer of recent frames per camera, so the
// embedded WebRTC stack (webrtcsignal) can answer live-view requests
// directly from this box. Nothing is sent to the cloud from here.
package supervisor

import (
	"context"
	"log"
	"sync"
	"time"

	"github.com/nightwatch/agent/internal/republish"
	"github.com/nightwatch/agent/internal/rtsp"
)

// publisherBufCap is the number of recent Annex-B frames each camera's local
// buffer holds, ready to serve to a live-view WebRTC viewer.
const publisherBufCap = 256

// CameraSpec identifies a camera to stream from a local RTSP URL.
type CameraSpec struct {
	ID  string
	URL string
}

// Supervisor runs one RTSP client per camera, reconnecting with exponential
// backoff, and pushes every frame into Registry.
type Supervisor struct {
	Cameras  []CameraSpec
	Registry *republish.Registry

	// newClient is a test seam; nil uses the real RTSP client.
	newClient func(url string, onFrame func([]byte, bool)) runner
}

type runner interface {
	Run(ctx context.Context) error
}

const (
	initialBackoff = 1 * time.Second
	maxBackoff     = 30 * time.Second
)

// Run blocks until ctx is cancelled, returning ctx.Err().
func (s *Supervisor) Run(ctx context.Context) error {
	if s.Registry == nil {
		s.Registry = republish.NewRegistry()
	}
	var wg sync.WaitGroup
	for _, cam := range s.Cameras {
		if _, ok := s.Registry.Get(cam.ID); !ok {
			s.Registry.Register(cam.ID, republish.NewPublisher(cam.ID, publisherBufCap))
		}
		cam := cam
		wg.Add(1)
		go func() {
			defer wg.Done()
			s.runCamera(ctx, cam)
		}()
	}
	<-ctx.Done()
	wg.Wait()
	return ctx.Err()
}

func (s *Supervisor) runCamera(ctx context.Context, cam CameraSpec) {
	onFrame := func(payload []byte, _ bool) {
		if pub, ok := s.Registry.Get(cam.ID); ok {
			pub.Frames.Push(payload)
		}
	}
	backoff := initialBackoff
	for ctx.Err() == nil {
		var c runner
		if s.newClient != nil {
			c = s.newClient(cam.URL, onFrame)
		} else {
			c = &rtsp.Client{URL: cam.URL, OnFrame: onFrame}
		}
		started := time.Now()
		err := c.Run(ctx)
		if ctx.Err() != nil {
			return
		}
		if time.Since(started) > maxBackoff {
			backoff = initialBackoff
		}
		log.Printf("supervisor: rtsp client %s exited: %v (retry in %s)", cam.ID, err, backoff)
		if !sleepCtx(ctx, backoff) {
			return
		}
		backoff = nextBackoff(backoff)
	}
}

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
