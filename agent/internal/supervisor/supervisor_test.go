package supervisor

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nightwatch/agent/internal/republish"
)

type fakeClient struct {
	onFrame func([]byte, bool)
	runs    *int32
	active  *int32
}

func (f *fakeClient) Run(ctx context.Context) error {
	n := atomic.AddInt32(f.runs, 1)
	atomic.AddInt32(f.active, 1)
	defer atomic.AddInt32(f.active, -1)
	f.onFrame([]byte{0, 0, 0, 1, 0x41}, false) // before any keyframe: dropped
	f.onFrame([]byte{0, 0, 0, 1, byte(n)}, true)
	if n == 1 {
		return errors.New("stream dropped")
	}
	<-ctx.Done()
	return ctx.Err()
}

func newTestSup(static []CameraSpec) (*Supervisor, *int32, *int32) {
	var runs, active int32
	s := New(static, republish.NewRegistry())
	s.Linger = 50 * time.Millisecond
	s.newClient = func(url string, onFrame func([]byte, bool)) runner {
		return &fakeClient{onFrame: onFrame, runs: &runs, active: &active}
	}
	return s, &runs, &active
}

func waitFor(t *testing.T, cond func() bool, msg string) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatal(msg)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func TestPullsOnlyWhileWatchedAndReconnects(t *testing.T) {
	s, runs, active := newTestSup([]CameraSpec{{ID: "cam1", URL: "rtsp://x"}})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go s.Run(ctx)

	time.Sleep(50 * time.Millisecond)
	if atomic.LoadInt32(runs) != 0 {
		t.Fatal("pulled with no viewer")
	}

	pub, release, err := s.Acquire("cam1", QualityMain)
	if err != nil {
		t.Fatal(err)
	}
	waitFor(t, func() bool { return atomic.LoadInt32(runs) >= 2 }, "client not restarted after drop")
	f, ok := pub.Frames.Pop()
	if !ok || f[4] == 0x41 {
		t.Fatalf("first frame should be a keyframe, got %v", f)
	}

	pub2, release2, _ := s.Acquire("cam1", QualityMain)
	if pub2 == pub {
		t.Fatal("viewers must not share a buffer")
	}
	release()
	release() // extra release ignored
	time.Sleep(120 * time.Millisecond)
	if !s.Pulling("cam1", QualityMain) {
		t.Fatal("stopped while a viewer remained")
	}
	release2()
	waitFor(t, func() bool { return !s.Pulling("cam1", QualityMain) && atomic.LoadInt32(active) == 0 }, "pull not stopped after linger")
	if _, ok := s.Registry.Get("cam1"); ok {
		t.Fatal("publisher left registered")
	}
}

func TestUnknownAndUnassignedCameras(t *testing.T) {
	s, _, active := newTestSup(nil)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go s.Run(ctx)

	if _, _, err := s.Acquire("wizard-cam", QualityMain); !errors.Is(err, ErrUnknownCamera) {
		t.Fatalf("want ErrUnknownCamera, got %v", err)
	}
	s.SetAssigned([]CameraSpec{{ID: "wizard-cam", URL: "rtsp://nvr/ch1"}})
	_, release, err := s.Acquire("wizard-cam", QualityMain)
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	waitFor(t, func() bool { return atomic.LoadInt32(active) == 1 }, "pull not started")

	s.SetAssigned(nil)
	waitFor(t, func() bool { return !s.Pulling("wizard-cam", QualityMain) && atomic.LoadInt32(active) == 0 }, "unassigned camera still pulling")
}

func TestFetchAssignmentsUsesTokenAndETag(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer tok" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		if r.Header.Get("If-None-Match") == `"a:1"` {
			w.WriteHeader(http.StatusNotModified)
			return
		}
		w.Header().Set("ETag", `"a:1"`)
		_, _ = w.Write([]byte(`{"assignments":[
			{"camera_id":"c1","ingest_mode":"rtsp_pull","rtsp_url":"rtsp://nvr/1"},
			{"camera_id":"c2","ingest_mode":"rtmp_push","rtsp_url":null}]}`))
	}))
	defer srv.Close()

	specs, etag, changed, err := FetchAssignments(context.Background(), srv.Client(), srv.URL, "tok", "")
	if err != nil || !changed || etag != `"a:1"` || len(specs) != 1 || specs[0].ID != "c1" {
		t.Fatalf("got %v %q %v %v", specs, etag, changed, err)
	}
	_, _, changed, err = FetchAssignments(context.Background(), srv.Client(), srv.URL, "tok", etag)
	if err != nil || changed {
		t.Fatalf("304 should report unchanged, got changed=%v err=%v", changed, err)
	}
}

func TestBackoffCaps(t *testing.T) {
	if nextBackoff(maxBackoff) != maxBackoff {
		t.Fatal("backoff should cap")
	}
}

func TestEveryViewerGetsEveryFrame(t *testing.T) {
	s := New([]CameraSpec{{ID: "cam1", URL: "rtsp://x"}}, republish.NewRegistry())
	frames := make(chan func([]byte, bool), 1)
	s.newClient = func(url string, onFrame func([]byte, bool)) runner {
		frames <- onFrame
		return runnerFunc(func(ctx context.Context) error { <-ctx.Done(); return ctx.Err() })
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go s.Run(ctx)

	a, relA, _ := s.Acquire("cam1", QualityMain)
	b, relB, _ := s.Acquire("cam1", QualityMain)
	defer relA()
	defer relB()
	push := <-frames
	for i := 0; i < 3; i++ {
		push([]byte{0, 0, 0, 1, byte(i)}, true)
	}
	if a.Frames.Len() != 3 || b.Frames.Len() != 3 {
		t.Fatalf("viewer buffers got %d and %d frames, want 3 each", a.Frames.Len(), b.Frames.Len())
	}
}

type runnerFunc func(ctx context.Context) error

func (f runnerFunc) Run(ctx context.Context) error { return f(ctx) }
