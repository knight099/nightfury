// Package power keeps the computer the agent runs on awake, and tells the
// backend when it sleeps anyway.
//
// A dedicated edge box never sleeps; a customer's own PC or laptop does, and
// while it sleeps nothing watches the cameras. Three parts:
//
//   - Keep awake: an OS sleep inhibitor held for as long as the agent runs
//     (systemd-inhibit on Linux, caffeinate on macOS, SetThreadExecutionState
//     on Windows). AGENT_PREVENT_SLEEP=off turns it off. A closed laptop lid
//     still sleeps on most systems: inhibitors do not cover the lid switch.
//   - Going to sleep (Linux): logind's PrepareForSleep signal, answered with
//     a "power: asleep" notice before the delay lock is released, so the
//     dashboard shows the box asleep instead of failed.
//   - Woke up (every OS): the monotonic clock stops during sleep and the wall
//     clock does not, so a gap between the two means the machine slept. The
//     agent then reports how long, once the network is back.
package power

import (
	"context"
	"log/slog"
	"os"
	"strings"
	"sync"
	"time"
)

// Notice is one message for the backend's control socket.
type Notice map[string]any

// Sender delivers notices; the control client queues them until it is
// connected (a wake report usually arrives before the network does).
type Sender interface {
	SendNotice(n Notice)
}

// Monitor runs the three parts until ctx ends.
type Monitor struct {
	sender  Sender
	prevent bool
	tick    time.Duration
	// Minimum wall-vs-monotonic gap counted as sleep (a busy box can stall
	// a tick by a second or two; NTP steps are usually smaller still).
	minGap time.Duration
	now    func() time.Time

	mu    sync.Mutex
	state string
}

// New reads AGENT_PREVENT_SLEEP (on by default).
func New(sender Sender) *Monitor {
	v := strings.ToLower(strings.TrimSpace(os.Getenv("AGENT_PREVENT_SLEEP")))
	return &Monitor{
		sender:  sender,
		prevent: v != "off" && v != "0" && v != "false",
		tick:    5 * time.Second,
		minGap:  30 * time.Second,
		now:     time.Now,
		state:   "awake",
	}
}

// Run blocks until ctx is done. On the way out it sends "off" (the agent is
// stopping: shutdown, reboot or the service being stopped).
func (m *Monitor) Run(ctx context.Context) {
	if m.prevent {
		release, err := inhibit(ctx)
		if err != nil {
			slog.Warn("could not keep this computer awake; cameras go unwatched while it sleeps", "err", err)
		} else {
			slog.Info("keeping this computer awake while the agent runs (AGENT_PREVENT_SLEEP=off to allow sleep)")
			defer release()
		}
	}
	go watchSleep(ctx, m)
	m.watchClock(ctx)
	m.sender.SendNotice(Notice{"type": "power", "state": "off", "at": m.now().UTC().Format(time.RFC3339)})
}

// goingToSleep is called by the OS hook just before the machine suspends.
func (m *Monitor) goingToSleep() {
	m.mu.Lock()
	m.state = "asleep"
	m.mu.Unlock()
	m.sender.SendNotice(Notice{"type": "power", "state": "asleep", "at": m.now().UTC().Format(time.RFC3339)})
}

// woke reports a sleep of `slept` ending now.
func (m *Monitor) woke(slept time.Duration) {
	m.mu.Lock()
	m.state = "awake"
	m.mu.Unlock()
	end := m.now().UTC()
	slog.Info("computer was asleep; cameras were not watched", "for", slept.Round(time.Second))
	m.sender.SendNotice(Notice{
		"type":          "power",
		"state":         "awake",
		"at":            end.Format(time.RFC3339),
		"slept_seconds": int(slept.Seconds()),
		"slept_from":    end.Add(-slept).Format(time.RFC3339),
	})
}

// watchClock compares wall and monotonic time each tick.
func (m *Monitor) watchClock(ctx context.Context) {
	t := time.NewTicker(m.tick)
	defer t.Stop()
	last := m.now()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
		cur := m.now()
		if gap := SleepGap(last, cur); gap >= m.minGap {
			m.woke(gap)
		}
		last = cur
	}
}

// SleepGap is how much longer the wall clock ran than the monotonic clock
// between two readings taken with time.Now: the time the machine spent
// suspended (the monotonic clock stops in suspend on Linux, macOS and
// Windows). Zero when either reading lacks a monotonic part.
func SleepGap(prev, cur time.Time) time.Duration {
	mono := cur.Sub(prev)                   // uses the monotonic readings
	wall := cur.Round(0).Sub(prev.Round(0)) // Round(0) strips them
	if gap := wall - mono; gap > 0 {
		return gap
	}
	return 0
}

// Flusher is an optional Sender method: wait (up to d) until queued notices
// are written, so "asleep" leaves before the network goes down.
type Flusher interface {
	FlushNotices(d time.Duration)
}

func flushNotices(m *Monitor) {
	if f, ok := m.sender.(Flusher); ok {
		f.FlushNotices(3 * time.Second)
	}
}

// afterShort: how long an inhibitor child must survive to count as held.
func afterShort() <-chan time.Time { return time.After(300 * time.Millisecond) }
