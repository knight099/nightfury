// Package pipeline supervises the detection pipeline (agent/pipeline/) as a
// restarting child process: the native nwpipe binary or the Python sidecar. It is a process supervisor, distinct from
// the camera-transport orchestration in internal/supervisor.
package pipeline

import (
	"context"
	"log"
	"os/exec"
	"time"
)

// Supervisor runs the detection pipeline as a child process, restarting it
// on crash/exit with exponential backoff capped at 30s.
type Supervisor struct {
	command     string
	args        []string
	pipelineDir string
	env         []string
}

// NewSupervisor constructs a Supervisor that will run pythonPath main.py
// with cwd pipelineDir and the given environment (which should include a
// base environment such as os.Environ() plus any pipeline-specific vars).
func NewSupervisor(pythonPath, pipelineDir string, env []string) *Supervisor {
	return NewCommandSupervisor(pythonPath, []string{"main.py"}, pipelineDir, env)
}

// NewCommandSupervisor runs command with args, cwd pipelineDir.
func NewCommandSupervisor(command string, args []string, pipelineDir string, env []string) *Supervisor {
	return &Supervisor{command: command, args: args, pipelineDir: pipelineDir, env: env}
}

// Run blocks, spawning the pipeline process and restarting it on exit until
// ctx is cancelled. It respects ctx cancellation both between runs and
// during the backoff wait.
func (s *Supervisor) Run(ctx context.Context) error {
	backoff := time.Second
	for {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		cmd := exec.CommandContext(ctx, s.command, s.args...)
		cmd.Dir = s.pipelineDir
		cmd.Env = s.env
		cmd.Stdout = log.Writer()
		cmd.Stderr = log.Writer()
		err := cmd.Run()
		if ctx.Err() != nil {
			return ctx.Err()
		}
		log.Printf("pipeline sidecar exited (%v), restarting in %s", err, backoff)
		select {
		case <-time.After(backoff):
		case <-ctx.Done():
			return ctx.Err()
		}
		if backoff < 30*time.Second {
			backoff *= 2
			if backoff > 30*time.Second {
				backoff = 30 * time.Second
			}
		}
	}
}
