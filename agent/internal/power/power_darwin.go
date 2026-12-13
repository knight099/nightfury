//go:build darwin

package power

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"strconv"
)

// inhibit runs `caffeinate -i -s -w <our pid>`: no idle sleep, no system
// sleep on AC power, for as long as this process lives.
func inhibit(ctx context.Context) (func(), error) {
	cmd := exec.Command("caffeinate", "-i", "-s", "-w", strconv.Itoa(os.Getpid()))
	if err := cmd.Start(); err != nil {
		return nil, fmt.Errorf("caffeinate: %w", err)
	}
	exited := make(chan error, 1)
	go func() { exited <- cmd.Wait() }()
	select {
	case err := <-exited:
		return nil, fmt.Errorf("caffeinate exited: %v", err)
	case <-afterShort():
	}
	return func() {
		_ = cmd.Process.Kill()
		<-exited
	}, nil
}

// watchSleep: no pre-sleep hook on macOS without IOKit (cgo); wake
// detection (watchClock) still reports every sleep.
func watchSleep(ctx context.Context, m *Monitor) {}
