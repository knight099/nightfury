package pipeline

import (
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
)

// Choice is the pipeline process to supervise.
type Choice struct {
	Kind    string // "rust" (nwpipe) or "python"
	Command string
	Args    []string
}

// NwpipePath is where the native pipeline binary is looked for:
// AGENT_NWPIPE when set, else <pipelineDir>/bin/nwpipe(.exe).
func NwpipePath(pipelineDir, override string) string {
	if override != "" {
		return override
	}
	name := "nwpipe"
	if runtime.GOOS == "windows" {
		name += ".exe"
	}
	return filepath.Join(pipelineDir, "bin", name)
}

// VenvPython is the pipeline venv's interpreter (Scripts\python.exe on
// Windows, bin/python3 elsewhere).
func VenvPython(pipelineDir string) string {
	if runtime.GOOS == "windows" {
		return filepath.Join(pipelineDir, ".venv", "Scripts", "python.exe")
	}
	return filepath.Join(pipelineDir, ".venv", "bin", "python3")
}

func executable(path string) bool {
	fi, err := os.Stat(path)
	// Windows has no execute bit; existing is enough there.
	return err == nil && !fi.IsDir() && (runtime.GOOS == "windows" || fi.Mode()&0111 != 0)
}

// PythonInstalled: the pipeline directory has main.py and a runnable venv.
func PythonInstalled(pipelineDir, pythonPath string) bool {
	if fi, err := os.Stat(pipelineDir); err != nil || !fi.IsDir() {
		return false
	}
	if _, err := os.Stat(filepath.Join(pipelineDir, "main.py")); err != nil {
		return false
	}
	return executable(pythonPath)
}

// Choose picks the pipeline for mode (AGENT_PIPELINE): "auto" (default:
// nwpipe when installed, else Python), "rust" or "python". A mode whose
// pipeline is missing falls back to the other one; ok is false when
// neither is installed.
func Choose(mode, pipelineDir, nwpipe, python string) (c Choice, ok bool, note string) {
	rust := Choice{Kind: "rust", Command: nwpipe}
	py := Choice{Kind: "python", Command: python, Args: []string{"main.py"}}
	haveRust, havePy := executable(nwpipe), PythonInstalled(pipelineDir, python)
	switch strings.ToLower(strings.TrimSpace(mode)) {
	case "python":
		if havePy {
			return py, true, ""
		}
		if haveRust {
			return rust, true, fmt.Sprintf("AGENT_PIPELINE=python but %s is missing; running %s", python, nwpipe)
		}
	case "rust":
		if haveRust {
			return rust, true, ""
		}
		if havePy {
			return py, true, fmt.Sprintf("AGENT_PIPELINE=rust but %s is missing; running the Python pipeline", nwpipe)
		}
	default:
		if haveRust {
			return rust, true, ""
		}
		if havePy {
			return py, true, ""
		}
	}
	return Choice{}, false, ""
}
