package supervisor

import (
	"context"
	"errors"
	"sync"
	"testing"
	"time"

	"github.com/nightwatch/agent/internal/republish"
)

func TestSubstreamURL(t *testing.T) {
	cases := map[string]string{
		"rtsp://u:p@10.0.0.5:554/cam/realmonitor?channel=1&subtype=0":     "rtsp://u:p@10.0.0.5:554/cam/realmonitor?channel=1&subtype=1",
		"rtsp://u:p@10.0.0.5:554/cam/realmonitor?channel=1&subtype=0&x=1": "rtsp://u:p@10.0.0.5:554/cam/realmonitor?channel=1&subtype=1&x=1",
		"rtsp://u:p@10.0.0.5:554/Streaming/Channels/101":                  "rtsp://u:p@10.0.0.5:554/Streaming/Channels/102",
		"rtsp://u:p@10.0.0.5:554/Streaming/channels/301?transport=tcp":    "rtsp://u:p@10.0.0.5:554/Streaming/channels/302?transport=tcp",
		"rtsp://10.0.0.5/media/video1":                                    "rtsp://10.0.0.5/media/video2",
		"rtsp://10.0.0.5/live/stream":                                     "",
		"rtsp://10.0.0.5/cam/realmonitor?channel=1&subtype=1":             "",
	}
	for in, want := range cases {
		if got := SubstreamURL(in); got != want {
			t.Errorf("SubstreamURL(%q) = %q, want %q", in, got, want)
		}
	}
}

type urlRecorder struct {
	mu   sync.Mutex
	urls []string
}

func (r *urlRecorder) add(u string) {
	r.mu.Lock()
	r.urls = append(r.urls, u)
	r.mu.Unlock()
}

func (r *urlRecorder) list() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]string(nil), r.urls...)
}

type scriptedClient struct {
	url     string
	onFrame func([]byte, bool)
	fail    bool // return an error before any frame
}

func (c *scriptedClient) Run(ctx context.Context) error {
	if c.fail {
		return errors.New("404 not found")
	}
	c.onFrame([]byte{0, 0, 0, 1, 0x65}, true)
	<-ctx.Done()
	return ctx.Err()
}

func newScriptedSup(mainURL string, failURL string, rec *urlRecorder) *Supervisor {
	s := New([]CameraSpec{{ID: "cam1", URL: mainURL}}, republish.NewRegistry())
	s.Linger = 50 * time.Millisecond
	s.newClient = func(url string, onFrame func([]byte, bool)) runner {
		rec.add(url)
		return &scriptedClient{url: url, onFrame: onFrame, fail: url == failURL}
	}
	return s
}

func TestSubAndMainArePulledSeparately(t *testing.T) {
	const mainURL = "rtsp://nvr/cam/realmonitor?channel=1&subtype=0"
	rec := &urlRecorder{}
	s := newScriptedSup(mainURL, "", rec)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go s.Run(ctx)

	_, relSub, err := s.Acquire("cam1", QualitySub)
	if err != nil {
		t.Fatal(err)
	}
	_, relMain, _ := s.Acquire("cam1", QualityMain)
	waitFor(t, func() bool { return len(rec.list()) == 2 }, "expected two pulls")
	got := map[string]bool{}
	for _, u := range rec.list() {
		got[u] = true
	}
	if !got[mainURL] || !got["rtsp://nvr/cam/realmonitor?channel=1&subtype=1"] {
		t.Fatalf("pulls = %v", rec.list())
	}
	if !s.Pulling("cam1", QualitySub) || !s.Pulling("cam1", QualityMain) {
		t.Fatal("both qualities should be pulling")
	}
	relSub()
	waitFor(t, func() bool { return !s.Pulling("cam1", QualitySub) }, "sub pull not stopped")
	if !s.Pulling("cam1", QualityMain) {
		t.Fatal("main pull stopped with its viewer still there")
	}
	relMain()
}

func TestSubFallsBackToMainWhenNVRHasNoSubstream(t *testing.T) {
	const mainURL = "rtsp://nvr/Streaming/Channels/101"
	rec := &urlRecorder{}
	s := newScriptedSup(mainURL, "rtsp://nvr/Streaming/Channels/102", rec)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go s.Run(ctx)

	pub, release, err := s.Acquire("cam1", QualitySub)
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	waitFor(t, func() bool { return pub.Frames.Len() > 0 }, "no video after fallback")
	urls := rec.list()
	if len(urls) != 2 || urls[1] != mainURL {
		t.Fatalf("pulls = %v, want sub then main", urls)
	}
}

func TestSubWithoutDerivableURLSharesMainPull(t *testing.T) {
	rec := &urlRecorder{}
	s := newScriptedSup("rtsp://nvr/live", "", rec)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go s.Run(ctx)

	_, r1, _ := s.Acquire("cam1", QualitySub)
	_, r2, _ := s.Acquire("cam1", QualityMain)
	defer r1()
	defer r2()
	waitFor(t, func() bool { return len(rec.list()) == 1 }, "expected one pull")
	time.Sleep(30 * time.Millisecond)
	if n := len(rec.list()); n != 1 {
		t.Fatalf("pulls = %d, want 1 shared pull", n)
	}
}
