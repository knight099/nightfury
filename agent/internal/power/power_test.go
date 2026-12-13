package power

import (
	"context"
	"sync"
	"testing"
	"time"
)

type rec struct {
	mu sync.Mutex
	n  []Notice
}

func (r *rec) SendNotice(n Notice) {
	r.mu.Lock()
	r.n = append(r.n, n)
	r.mu.Unlock()
}

func TestSleepGap(t *testing.T) {
	a := time.Now()
	b := a.Add(10 * time.Second) // both clocks move together: no sleep
	if g := SleepGap(a, b); g != 0 {
		t.Fatalf("gap %v, want 0", g)
	}
	// Readings without a monotonic part (from a decoded timestamp) say nothing.
	if g := SleepGap(a.Round(0), b.Round(0).Add(time.Hour)); g != 0 {
		t.Fatalf("gap %v without monotonic readings", g)
	}
}

func TestWokeAndOffNotices(t *testing.T) {
	r := &rec{}
	m := New(r)
	m.prevent = false
	fixed := time.Date(2026, 12, 13, 7, 45, 0, 0, time.UTC)
	m.now = func() time.Time { return fixed }
	m.goingToSleep()
	m.woke(5*time.Hour + 35*time.Minute)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	m.Run(ctx)
	if len(r.n) != 3 {
		t.Fatalf("notices %v", r.n)
	}
	if r.n[0]["state"] != "asleep" || r.n[2]["state"] != "off" {
		t.Fatalf("states %v", r.n)
	}
	w := r.n[1]
	if w["state"] != "awake" || w["slept_seconds"] != 20100 || w["slept_from"] != "2026-12-13T02:10:00Z" {
		t.Fatalf("wake notice %v", w)
	}
}

func TestPreventSleepSwitch(t *testing.T) {
	t.Setenv("AGENT_PREVENT_SLEEP", "off")
	if New(&rec{}).prevent {
		t.Fatal("AGENT_PREVENT_SLEEP=off must not inhibit")
	}
	t.Setenv("AGENT_PREVENT_SLEEP", "")
	if !New(&rec{}).prevent {
		t.Fatal("inhibit by default")
	}
}
