package control

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/gorilla/websocket"

	"github.com/nightwatch/agent/internal/power"
)

// Notices queued while the backend is unreachable arrive, in order, once the
// control socket connects; the queue is bounded.
func TestNoticesQueuedUntilConnected(t *testing.T) {
	got := make(chan map[string]any, 64)
	up := websocket.Upgrader{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer tok" {
			http.Error(w, "no", http.StatusUnauthorized)
			return
		}
		conn, err := up.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		for {
			var m map[string]any
			if err := conn.ReadJSON(&m); err != nil {
				return
			}
			got <- m
		}
	}))
	defer srv.Close()

	c := NewClient(srv.URL, "tok", nil)
	for i := 0; i < maxNotices+5; i++ {
		c.SendNotice(power.Notice{"type": "power", "state": "awake", "n": i})
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go c.Run(ctx)

	first := <-got
	if first["n"].(float64) != 5 { // the 5 oldest were dropped
		t.Fatalf("first notice n=%v, want 5", first["n"])
	}
	for i := 6; i < maxNotices+5; i++ {
		m := <-got
		if int(m["n"].(float64)) != i {
			t.Fatalf("out of order: got %v want %d", m["n"], i)
		}
	}
	c.SendNotice(power.Notice{"type": "power", "state": "asleep"})
	c.FlushNotices(2 * time.Second)
	select {
	case m := <-got:
		if m["state"] != "asleep" {
			t.Fatalf("got %v", m)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("notice sent while connected never arrived")
	}
}
