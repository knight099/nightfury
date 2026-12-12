package webrtcsignal

import (
	"crypto/hmac"
	"crypto/sha256"
	"fmt"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/pion/webrtc/v4"
	"github.com/pion/webrtc/v4/pkg/media"

	"github.com/nightwatch/agent/internal/republish"
)

// DefaultMaxSessions bounds how many browsers this box will serve video to
// at once.
//
// A video wall is a genuinely different load profile from one operator
// opening one camera: each session runs its own PeerConnection, encoder
// pacing loop and outbound stream. Left uncapped, a control room opening a
// 16-tile wall can starve the detection pipeline this box exists to run —
// live view is a convenience, detection is the product.
//
// The cap MUST live here rather than only in the UI: the browser is not a
// trustworthy place to enforce a resource limit on someone else's hardware.
const DefaultMaxSessions = 6

// ViewerServer handles browser-facing WebRTC signaling.
type ViewerServer struct {
	secret string // STREAM_TOKEN_SECRET shared with backend
	// source starts a camera's RTSP pull on demand and stops it when the
	// last viewer leaves.
	source StreamSource

	maxSessions int
	mu          sync.Mutex
	active      int
}

// StreamSource hands out a camera's frame buffer for one viewer, starting
// the pull if needed. release must be called once when the viewer leaves.
type StreamSource interface {
	// quality is "sub" (grids, phones) or "main" (full screen).
	Acquire(cameraID, quality string) (pub *republish.Publisher, release func(), err error)
	Known(cameraID string) bool
}

// NewViewerServerWithSource serves cameras from src, pulling each one only
// while it is being watched.
func NewViewerServerWithSource(secret string, src StreamSource) *ViewerServer {
	return &ViewerServer{secret: secret, source: src, maxSessions: DefaultMaxSessions}
}

// acquireSession reserves a slot, or reports that the box is full.
func (s *ViewerServer) acquireSession() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.active >= s.maxSessions {
		return false
	}
	s.active++
	return true
}

// releaseSession frees a slot. Safe to call once per successful acquire.
func (s *ViewerServer) releaseSession() {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.active > 0 {
		s.active--
	}
}

// verifyToken validates the HMAC token produced by the backend's
// sign_stream_token() helper: "<expires_at_unix>.<hex_hmac_sha256>".
func (s *ViewerServer) verifyToken(cameraID, token string) bool {
	parts := strings.SplitN(token, ".", 2)
	if len(parts) != 2 {
		return false
	}
	expiresAt, err := strconv.ParseInt(parts[0], 10, 64)
	if err != nil {
		return false
	}
	if time.Now().Unix() > expiresAt {
		return false
	}
	msg := fmt.Sprintf("%s:%d", cameraID, expiresAt)
	mac := hmac.New(sha256.New, []byte(s.secret))
	_, _ = mac.Write([]byte(msg))
	expected := fmt.Sprintf("%x", mac.Sum(nil))
	return hmac.Equal([]byte(expected), []byte(parts[1]))
}

// viewerPump drains Annex-B H.264 frames from the publisher ring and writes
// them to the browser video track until the PeerConnection closes.
//
// Paced at 25fps via ticker. On each tick we drain the entire ring and send
// only the most recent frame, discarding accumulated backlog. This prevents
// the burst-then-stall pattern that occurs when the ring fills faster than
// the viewer consumes it.
func viewerPump(pc *webrtc.PeerConnection, track *webrtc.TrackLocalStaticSample, pub *republish.Publisher, release func()) {
	defer pc.Close()
	// The slot is held for the life of the stream, not just the negotiation,
	// and is released however the pump exits — normal close, failure, or
	// disconnect. Releasing at the end of HandleOffer would make the cap
	// meaningless, since every session would free its slot immediately.
	if release != nil {
		defer release()
	}

	const fps = 25
	frameDur := time.Second / fps
	ticker := time.NewTicker(frameDur)
	defer ticker.Stop()

	for {
		switch pc.ConnectionState() {
		case webrtc.PeerConnectionStateFailed,
			webrtc.PeerConnectionStateClosed,
			webrtc.PeerConnectionStateDisconnected:
			return
		}

		<-ticker.C

		// Drain the ring to get the latest frame, skipping stale backlog.
		var frame []byte
		var ok bool
		for {
			f, has := pub.Frames.Pop()
			if !has {
				break
			}
			frame = f
			ok = true
		}
		if !ok {
			continue
		}

		if err := track.WriteSample(media.Sample{
			Data:     frame,
			Duration: frameDur,
		}); err != nil {
			return
		}
	}
}
