package webrtcsignal

import (
	"crypto/hmac"
	"crypto/sha256"
	"errors"
	"fmt"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nightwatch/agent/internal/republish"
	"github.com/pion/webrtc/v4"
)

type fakeSource struct {
	known    map[string]bool
	acquired int32
	released int32
}

func (f *fakeSource) Known(id string) bool { return f.known[id] }

func (f *fakeSource) Acquire(id, quality string) (*republish.Publisher, func(), error) {
	if !f.known[id] {
		return nil, nil, errors.New("unknown")
	}
	atomic.AddInt32(&f.acquired, 1)
	return republish.NewPublisher(id, 8), func() { atomic.AddInt32(&f.released, 1) }, nil
}

func token(secret, cam string) string {
	exp := time.Now().Add(time.Minute).Unix()
	mac := hmac.New(sha256.New, []byte(secret))
	_, _ = mac.Write([]byte(fmt.Sprintf("%s:%d", cam, exp)))
	return fmt.Sprintf("%d.%x", exp, mac.Sum(nil))
}

func browserOffer(t *testing.T) (webrtc.SessionDescription, *webrtc.PeerConnection) {
	t.Helper()
	pc, err := webrtc.NewPeerConnection(webrtc.Configuration{})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := pc.AddTransceiverFromKind(webrtc.RTPCodecTypeVideo,
		webrtc.RTPTransceiverInit{Direction: webrtc.RTPTransceiverDirectionRecvonly}); err != nil {
		t.Fatal(err)
	}
	offer, err := pc.CreateOffer(nil)
	if err != nil {
		t.Fatal(err)
	}
	done := webrtc.GatheringCompletePromise(pc)
	if err := pc.SetLocalDescription(offer); err != nil {
		t.Fatal(err)
	}
	<-done
	return *pc.LocalDescription(), pc
}

func TestUnassignedCameraIsRefusedWithoutOpeningAPull(t *testing.T) {
	src := &fakeSource{known: map[string]bool{}}
	s := NewViewerServerWithSource("secret", src)
	offer, pc := browserOffer(t)
	defer pc.Close()
	if _, err := s.HandleOffer("cam1", token("secret", "cam1"), "main", offer); !errors.Is(err, ErrCameraNotFound) {
		t.Fatalf("want ErrCameraNotFound, got %v", err)
	}
	if src.acquired != 0 || s.active != 0 {
		t.Fatalf("acquired=%d active=%d", src.acquired, s.active)
	}
}

func TestOfferPullsOnDemandAndReleasesWhenViewerLeaves(t *testing.T) {
	src := &fakeSource{known: map[string]bool{"cam1": true}}
	s := NewViewerServerWithSource("secret", src)
	offer, pc := browserOffer(t)
	if _, err := s.HandleOffer("cam1", token("secret", "cam1"), "main", offer); err != nil {
		t.Fatal(err)
	}
	if atomic.LoadInt32(&src.acquired) != 1 {
		t.Fatal("stream not acquired")
	}
	_ = pc.Close() // the browser never connects; the pump must still give everything back
	deadline := time.Now().Add(45 * time.Second)
	for atomic.LoadInt32(&src.released) == 0 && time.Now().Before(deadline) {
		time.Sleep(100 * time.Millisecond)
	}
	if atomic.LoadInt32(&src.released) != 1 {
		t.Fatal("stream not released after viewer left")
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.active != 0 {
		t.Fatalf("session slot leaked: active=%d", s.active)
	}
}
