package supervisor

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nightwatch/agent/internal/republish"
)

type fakeClient struct {
	onFrame func([]byte, bool)
	runs    *int32
}

func (f *fakeClient) Run(ctx context.Context) error {
	n := atomic.AddInt32(f.runs, 1)
	f.onFrame([]byte{0, 0, 0, 1, byte(n)}, true)
	if n == 1 {
		return errors.New("stream dropped")
	}
	<-ctx.Done()
	return ctx.Err()
}

func TestFramesReachRegistryAndClientReconnects(t *testing.T) {
	var runs int32
	reg := republish.NewRegistry()
	s := &Supervisor{
		Cameras:  []CameraSpec{{ID: "cam1", URL: "rtsp://x"}},
		Registry: reg,
		newClient: func(url string, onFrame func([]byte, bool)) runner {
			return &fakeClient{onFrame: onFrame, runs: &runs}
		},
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- s.Run(ctx) }()

	deadline := time.Now().Add(2500 * time.Millisecond)
	for atomic.LoadInt32(&runs) < 2 && time.Now().Before(deadline) {
		time.Sleep(20 * time.Millisecond)
	}
	if got := atomic.LoadInt32(&runs); got < 2 {
		t.Fatalf("client not restarted after drop, runs=%d", got)
	}
	if _, ok := reg.Get("cam1"); !ok {
		t.Fatal("camera not registered")
	}
	cancel()
	<-done
}

func TestBackoffCaps(t *testing.T) {
	if nextBackoff(maxBackoff) != maxBackoff {
		t.Fatal("backoff should cap")
	}
	if nextBackoff(0) != initialBackoff {
		t.Fatal("zero backoff should reset")
	}
}
