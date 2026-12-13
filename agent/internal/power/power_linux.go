//go:build linux

package power

import (
	"context"
	"fmt"
	"log/slog"
	"os"
	"os/exec"
	"syscall"

	"github.com/godbus/dbus/v5"
)

// inhibit holds a logind "sleep:idle" block lock for as long as a child
// `systemd-inhibit ... sleep infinity` lives.
func inhibit(ctx context.Context) (func(), error) {
	path, err := exec.LookPath("systemd-inhibit")
	if err != nil {
		return nil, fmt.Errorf("systemd-inhibit not found: %w", err)
	}
	cmd := exec.Command(path, "--what=sleep:idle", "--who=Nightwatch agent",
		"--why=Watching cameras", "--mode=block", "sleep", "infinity")
	cmd.SysProcAttr = &syscall.SysProcAttr{Pdeathsig: syscall.SIGTERM}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	exited := make(chan error, 1)
	go func() { exited <- cmd.Wait() }()
	select {
	case err := <-exited: // refused (no logind, no permission)
		return nil, fmt.Errorf("systemd-inhibit exited: %v", err)
	case <-afterShort():
	}
	return func() {
		_ = cmd.Process.Signal(syscall.SIGTERM)
		<-exited
	}, nil
}

// watchSleep answers logind's PrepareForSleep: take a delay lock, and when
// the machine is about to suspend, send "asleep" and release the lock so
// the suspend goes ahead (logind waits at most InhibitDelayMaxSec, 5 s by
// default). Without a system bus (containers, non-systemd) only the wake
// detection in watchClock runs.
func watchSleep(ctx context.Context, m *Monitor) {
	conn, err := dbus.ConnectSystemBus()
	if err != nil {
		slog.Debug("no system bus; sleep notices off", "err", err)
		return
	}
	defer conn.Close()
	login := conn.Object("org.freedesktop.login1", "/org/freedesktop/login1")
	if err := conn.AddMatchSignal(
		dbus.WithMatchInterface("org.freedesktop.login1.Manager"),
		dbus.WithMatchMember("PrepareForSleep"),
	); err != nil {
		slog.Debug("cannot watch PrepareForSleep", "err", err)
		return
	}
	signals := make(chan *dbus.Signal, 4)
	conn.Signal(signals)

	var lock *os.File
	take := func() {
		var fd dbus.UnixFD
		err := login.Call("org.freedesktop.login1.Manager.Inhibit", 0,
			"sleep", "Nightwatch agent", "Telling the dashboard", "delay").Store(&fd)
		if err != nil {
			slog.Debug("no sleep delay lock", "err", err)
			return
		}
		lock = os.NewFile(uintptr(fd), "nightwatch-sleep-delay")
	}
	release := func() {
		if lock != nil {
			_ = lock.Close()
			lock = nil
		}
	}
	take()
	defer release()
	for {
		select {
		case <-ctx.Done():
			return
		case s, ok := <-signals:
			if !ok {
				return
			}
			if s.Name != "org.freedesktop.login1.Manager.PrepareForSleep" || len(s.Body) != 1 {
				continue
			}
			if before, _ := s.Body[0].(bool); before {
				m.goingToSleep()
				flushNotices(m)
				release()
			} else {
				take()
			}
		}
	}
}
