package control

import (
	"context"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"
)

func TestOutputsOnThenOff(t *testing.T) {
	var mu sync.Mutex
	var hits []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		hits = append(hits, r.URL.Path)
		mu.Unlock()
	}))
	defer srv.Close()

	o := newOutputs(map[string]Output{"siren": {On: srv.URL + "/on", Off: srv.URL + "/off"}})
	o.handle(context.Background(), map[string]any{"output": "siren", "duration_s": 1.0})

	// Second command while on extends rather than re-triggering "on".
	o.handle(context.Background(), map[string]any{"output": "siren", "duration_s": 1.0})

	time.Sleep(1500 * time.Millisecond)
	mu.Lock()
	defer mu.Unlock()
	if len(hits) != 2 || hits[0] != "/on" || hits[1] != "/off" {
		t.Fatalf("expected [/on /off], got %v", hits)
	}
}

func TestOutputsUnknownNameIgnored(t *testing.T) {
	called := false
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { called = true }))
	defer srv.Close()

	o := newOutputs(map[string]Output{"siren": {On: srv.URL}})
	o.handle(context.Background(), map[string]any{"output": "other", "duration_s": 5.0})
	if called {
		t.Fatal("unconfigured output must not call any device")
	}
}
