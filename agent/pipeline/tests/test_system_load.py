import builtins
import io

import capacity


def _fake_open(stat: str, meminfo: str):
    real = builtins.open

    def fake(path, *a, **kw):
        if path == "/proc/stat":
            return io.StringIO(stat)
        if path == "/proc/meminfo":
            return io.StringIO(meminfo)
        return real(path, *a, **kw)
    return fake


MEMINFO = "MemTotal:        8000000 kB\nMemFree: 1 kB\nMemAvailable:    6000000 kB\n"


def test_system_load_interval(monkeypatch):
    load = capacity.SystemLoad()
    # user nice system idle iowait
    monkeypatch.setattr(builtins, "open", _fake_open("cpu  100 0 100 700 100 0 0\n", MEMINFO))
    assert load.read() is None  # first reading only sets the baseline
    monkeypatch.setattr(builtins, "open", _fake_open("cpu  250 0 150 800 100 0 0\n", MEMINFO))
    out = load.read()
    # 300 ticks elapsed, 100 idle -> 66.7% busy
    assert out == {"cpu_percent": 66.7, "memory_used_mb": 1953, "memory_total_mb": 7812}


def test_system_load_without_proc(monkeypatch):
    def missing(path, *a, **kw):
        raise OSError("no /proc")
    monkeypatch.setattr(builtins, "open", missing)
    assert capacity.SystemLoad().read() is None
