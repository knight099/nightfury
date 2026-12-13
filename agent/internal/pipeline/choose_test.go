package pipeline

import (
	"os"
	"path/filepath"
	"testing"
)

func touch(t *testing.T, p string, mode os.FileMode) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte("x"), mode); err != nil {
		t.Fatal(err)
	}
}

func TestChoose(t *testing.T) {
	dir := t.TempDir()
	nw, py := NwpipePath(dir, ""), VenvPython(dir)

	if _, ok, _ := Choose("auto", dir, nw, py); ok {
		t.Fatal("nothing installed should not be ok")
	}

	touch(t, filepath.Join(dir, "main.py"), 0o644)
	touch(t, py, 0o755)
	c, ok, _ := Choose("auto", dir, nw, py)
	if !ok || c.Kind != "python" || c.Args[0] != "main.py" {
		t.Fatalf("python only: %+v %v", c, ok)
	}
	c, _, note := Choose("rust", dir, nw, py)
	if c.Kind != "python" || note == "" {
		t.Fatalf("rust missing should fall back with a note: %+v %q", c, note)
	}

	touch(t, nw, 0o755)
	if c, _, _ := Choose("auto", dir, nw, py); c.Kind != "rust" || c.Command != nw {
		t.Fatalf("auto prefers nwpipe: %+v", c)
	}
	if c, _, _ := Choose("python", dir, nw, py); c.Kind != "python" {
		t.Fatalf("python asked: %+v", c)
	}
	if got := NwpipePath(dir, "/x/nwpipe"); got != "/x/nwpipe" {
		t.Fatal(got)
	}
}
