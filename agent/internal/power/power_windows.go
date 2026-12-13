//go:build windows

package power

import (
	"context"
	"fmt"
	"runtime"
	"syscall"
)

const (
	esContinuous     = 0x80000000
	esSystemRequired = 0x00000001
)

// inhibit calls SetThreadExecutionState(ES_CONTINUOUS|ES_SYSTEM_REQUIRED)
// from one locked OS thread that stays parked until release: the flag
// belongs to the thread that set it.
func inhibit(ctx context.Context) (func(), error) {
	proc := syscall.NewLazyDLL("kernel32.dll").NewProc("SetThreadExecutionState")
	if err := proc.Find(); err != nil {
		return nil, fmt.Errorf("SetThreadExecutionState: %w", err)
	}
	result := make(chan error, 1)
	stop := make(chan struct{})
	done := make(chan struct{})
	go func() {
		runtime.LockOSThread()
		defer runtime.UnlockOSThread()
		defer close(done)
		if r, _, err := proc.Call(uintptr(esContinuous | esSystemRequired)); r == 0 {
			result <- fmt.Errorf("SetThreadExecutionState failed: %v", err)
			return
		}
		result <- nil
		<-stop
		proc.Call(uintptr(esContinuous))
	}()
	if err := <-result; err != nil {
		return nil, err
	}
	return func() {
		close(stop)
		<-done
	}, nil
}

// watchSleep: the pre-sleep broadcast needs a window message loop; wake
// detection (watchClock) still reports every sleep.
func watchSleep(ctx context.Context, m *Monitor) {}
