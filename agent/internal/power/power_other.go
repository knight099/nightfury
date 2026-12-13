//go:build !linux && !darwin && !windows

package power

import (
	"context"
	"errors"
)

func inhibit(ctx context.Context) (func(), error) {
	return nil, errors.New("no sleep inhibitor on this OS")
}

func watchSleep(ctx context.Context, m *Monitor) {}
