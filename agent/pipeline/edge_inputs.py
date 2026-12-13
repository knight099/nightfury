"""Audio sources and sensors for task agents on the Python pipeline; mirrors
nwpipe's `audio.rs` and `sensors.rs` (same env vars, same observations).

Started only while a placed agent reads the source, every 5 s by the
supervisor. Audio is analysed on the box and never recorded: FFmpeg decodes
16 kHz mono, every 0.48 s gives a level (dBFS), an onset flag and, when an
agent needs `audio_classify` and `AUDIO_MODEL_PATH` is set, the classifier's
classes (nwframe.AudioClassifier). Sensors (`SENSORS`): mqtt, modbus, http,
serial. Each reading is one observation into `nwagent.Host`; its events are
queued for a camera of the agent and packaged there.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import struct
import subprocess
import threading
import time
import uuid
from collections import deque
from typing import Callable

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16_000
HOP = SAMPLE_RATE * 48 // 100
PATCH = 15_600


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# ---------- audio ----------

def input_args(spec: str) -> list[str]:
    for prefix, fmt in (("alsa:", "alsa"), ("pulse:", "pulse"), ("avfoundation:", "avfoundation"), ("dshow:", "dshow")):
        if spec.startswith(prefix):
            return ["-f", fmt, "-i", spec[len(prefix):]]
    pre = ["-rtsp_transport", "tcp"] if spec.startswith(("rtsp://", "rtsps://")) else []
    return pre + ["-i", spec]


def ffmpeg_args(spec: str) -> list[str]:
    return ["-hide_banner", "-loglevel", "error", "-nostdin", *input_args(spec), "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"]


def parse_sources(v: str) -> dict[str, str]:
    if not v:
        return {}
    try:
        out = json.loads(v)
        return {str(k): str(s) for k, s in out.items()} if isinstance(out, dict) else {}
    except ValueError:
        logger.warning("AUDIO_SOURCES ignored: not a JSON object")
        return {}


def rms_db(x: np.ndarray) -> float:
    if x.size == 0:
        return -120.0
    r = float(np.sqrt(np.mean(np.square(x.astype(np.float64)))))
    return max(20.0 * np.log10(r), -120.0) if r > 0 else -120.0


class Onset:
    """Python twin of nwframe's Onset: a level jump over the recent median."""

    def __init__(self, keep: int = 21, threshold_db: float = 12.0, floor_db: float = -50.0) -> None:
        self.hist: deque[float] = deque(maxlen=max(keep, 3))
        self.threshold, self.floor = threshold_db, floor_db
        self._rust = None
        try:
            import nwframe  # type: ignore
            self._rust = nwframe.AudioOnset(keep, threshold_db, floor_db)
        except (ImportError, AttributeError):
            pass

    def update(self, level: float) -> bool:
        if self._rust is not None:
            return bool(self._rust.update(level))
        base = sorted(self.hist)[len(self.hist) // 2] if self.hist else level
        hit = len(self.hist) >= 3 and level >= self.floor and level - base >= self.threshold
        self.hist.append(level)
        return hit


class Analyzer:
    def __init__(self) -> None:
        self.buf: deque[float] = deque(maxlen=PATCH)
        self.onset = Onset()

    def push(self, hop: np.ndarray) -> tuple[float, bool, np.ndarray | None]:
        self.buf.extend(hop.tolist())
        level = rms_db(hop)
        on = self.onset.update(level)
        patch = np.asarray(self.buf, dtype=np.float32) if len(self.buf) == PATCH else None
        return level, on, patch


def load_classifier():
    path = _env("AUDIO_MODEL_PATH")
    if not path:
        return None
    try:
        import nwframe  # type: ignore
        from edge_skills import class_list
        return nwframe.AudioClassifier(path, class_list(_env("AUDIO_CLASSES")), _env("INFERENCE_PROVIDER", "cpu"))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"audio_classify unavailable: {e}")
        return None


class AudioStream:
    def __init__(self, source_id: str, spec: str, on_step: Callable, classifier, classify: bool, min_score: float) -> None:
        self.id, self.spec, self.on_step = source_id, spec, on_step
        self.classifier, self.classify, self.min_score = classifier, classify, min_score
        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None
        threading.Thread(target=self._run, name=f"audio-{source_id}", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        if self._proc is not None:
            self._proc.kill()

    def _run(self) -> None:
        backoff = 1
        ffmpeg = _env("FFMPEG_PATH", "ffmpeg")
        while not self._stop.is_set():
            try:
                self._proc = subprocess.Popen([ffmpeg, *ffmpeg_args(self.spec)], stdin=subprocess.DEVNULL,
                                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError:
                logger.warning(f"audio source {self.id}: FFmpeg failed to start")
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 60)
                continue
            an, got = Analyzer(), False
            while not self._stop.is_set():
                b = self._proc.stdout.read(HOP * 2)
                if not b or len(b) < HOP * 2:
                    break
                got = True
                level, on, patch = an.push(np.frombuffer(b, dtype="<i2").astype(np.float32) / 32768.0)
                classes = []
                if self.classify and self.classifier is not None and patch is not None:
                    try:
                        classes = [(str(c), float(s)) for c, s in self.classifier.classify(patch, self.min_score)]
                    except Exception as e:  # noqa: BLE001
                        logger.debug(f"audio classify failed: {e}")
                self.on_step(self.id, {"kind": "audio", "onset": on, "rms_db": level, "classes": classes})
            self._proc.kill()
            self._proc.wait()
            if got:
                backoff = 1
            else:
                logger.warning(f"audio source {self.id}: no audio (retrying in {backoff}s)")
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 60)


# ---------- sensors ----------

_ON = {"on", "open", "true", "yes", "active", "detected"}
_OFF = {"off", "closed", "close", "false", "no", "inactive", "clear"}


def as_number(v) -> float | None:
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        t = v.strip().lower()
        if t in _ON:
            return 1.0
        if t in _OFF:
            return 0.0
        try:
            return float(t)
        except ValueError:
            return None
    return None


def _pointer(doc, ptr: str):
    if ptr in ("", "/"):
        return doc
    for part in ptr.lstrip("/").split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(doc, dict):
            doc = doc.get(part)
        elif isinstance(doc, list) and part.isdigit() and int(part) < len(doc):
            doc = doc[int(part)]
        else:
            return None
    return doc


def extract(doc, keys: dict[str, str]) -> dict[str, float]:
    out: dict[str, float] = {}
    if keys:
        for k, p in keys.items():
            n = as_number(_pointer(doc, p))
            if n is not None:
                out[k] = n
        return out
    if isinstance(doc, dict):
        for k, v in doc.items():
            n = as_number(v)
            if n is not None:
                out[k] = n
    else:
        n = as_number(doc)
        if n is not None:
            out["value"] = n
    return out


def parse_payload(text: str, keys: dict[str, str] | None = None) -> dict[str, float]:
    t = text.strip()
    try:
        return extract(json.loads(t), keys or {})
    except ValueError:
        pass
    out: dict[str, float] = {}
    if "=" in t:
        for part in re.split(r"[,; ]", t):
            if "=" in part:
                k, v = part.split("=", 1)
                n = as_number(v)
                if n is not None:
                    out[k.strip()] = n
    else:
        n = as_number(t)
        if n is not None:
            out["value"] = n
    return out


def parse_sensors(v: str) -> list[dict]:
    if not v:
        return []
    try:
        text = v if v.lstrip().startswith("[") else open(v).read()
        raw = json.loads(text)
    except (OSError, ValueError) as e:
        logger.warning(f"SENSORS ignored: {e}")
        return []
    kinds = {"mqtt": ("url", "topic"), "modbus": ("host", "registers"), "http": ("url",), "serial": ("port",)}
    out = []
    for r in raw if isinstance(raw, list) else []:
        need = kinds.get(r.get("kind")) if isinstance(r, dict) else None
        if need is None or not r.get("id") or any(k not in r for k in need):
            logger.warning(f"sensor ignored: {r!r:.80}")
            continue
        out.append(r)
    return out


def modbus_request(tid: int, unit: int, function: int, address: int, count: int) -> bytes:
    return struct.pack(">HHHBBHH", tid, 0, 6, unit, function, address, count)


def decode(kind: str, regs: list[int]) -> float | None:
    try:
        if kind == "u16":
            return float(regs[0])
        if kind == "i16":
            return float(struct.unpack(">h", struct.pack(">H", regs[0]))[0])
        raw = struct.pack(">HH", regs[0], regs[1])
        return float(struct.unpack({"u32": ">I", "i32": ">i", "f32": ">f"}[kind], raw)[0])
    except (IndexError, KeyError):
        return None


async def modbus_read(reader, writer, tid: int, unit: int, inp: bool, address: int, count: int) -> list[int]:
    writer.write(modbus_request(tid, unit, 0x04 if inp else 0x03, address, count))
    await writer.drain()
    head = await reader.readexactly(7)
    t, _, length, _ = struct.unpack(">HHHB", head)
    body = await reader.readexactly(length - 1)
    if t != tid:
        raise IOError("transaction id mismatch")
    if body[0] & 0x80:
        raise ValueError(f"exception code {body[1]}")
    n = body[1]
    data = body[2:2 + n]
    return [int.from_bytes(data[i:i + 2], "big") for i in range(0, len(data), 2)]


async def run_modbus(cfg: dict, on: Callable) -> None:
    host, _, port = cfg["host"].rpartition(":")
    unit, interval = int(cfg.get("unit", 1)), max(float(cfg.get("interval_s", 1.0)), 0.1)
    tid, backoff = 0, 1
    while True:
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host or cfg["host"], int(port or 502)), 5)
        except (OSError, asyncio.TimeoutError):
            logger.warning(f"sensor {cfg['id']}: Modbus connect failed (retry in {backoff}s)")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)
            continue
        backoff = 1
        try:
            while True:
                values = {}
                for r in cfg["registers"]:
                    tid = (tid + 1) & 0xFFFF
                    kind = r.get("type", "u16")
                    try:
                        w = await asyncio.wait_for(modbus_read(reader, writer, tid, unit, bool(r.get("input")), int(r["address"]),
                                                               2 if kind in ("u32", "i32", "f32") else 1), 3)
                    except ValueError as e:
                        logger.warning(f"sensor {cfg['id']}: register {r['address']}: {e}")
                        continue
                    v = decode(kind, w)
                    if v is not None:
                        values[r["key"]] = v * float(r.get("scale", 1.0))
                if values:
                    on(cfg["id"], values)
                await asyncio.sleep(interval)
        except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            logger.warning(f"sensor {cfg['id']}: Modbus read failed, reconnecting")
        finally:
            writer.close()


async def run_http(cfg: dict, on: Callable) -> None:
    import httpx
    async with httpx.AsyncClient(timeout=5) as c:
        while True:
            try:
                v = parse_payload((await c.get(cfg["url"])).text, cfg.get("keys") or {})
                if v:
                    on(cfg["id"], v)
            except httpx.HTTPError:
                logger.warning(f"sensor {cfg['id']}: HTTP poll failed")
            await asyncio.sleep(max(float(cfg.get("interval_s", 1.0)), 0.2))


def _mstr(s: str) -> bytes:
    b = s.encode()
    return struct.pack(">H", len(b)) + b


def _mlen(n: int) -> bytes:
    out = bytearray()
    while True:
        b, n = n % 128, n // 128
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def mqtt_connect(client_id: str, user: str | None, password: str | None, keepalive: int = 60) -> bytes:
    flags = 0x02 | (0x80 if user else 0) | (0x40 if password else 0)
    body = _mstr("MQTT") + bytes([4, flags]) + struct.pack(">H", keepalive) + _mstr(client_id)
    body += (_mstr(user) if user else b"") + (_mstr(password) if password else b"")
    return b"\x10" + _mlen(len(body)) + body


def mqtt_subscribe(pid: int, topic: str) -> bytes:
    body = struct.pack(">H", pid) + _mstr(topic) + b"\x00"
    return b"\x82" + _mlen(len(body)) + body


async def _read_packet(reader) -> tuple[int, bytes]:
    h = (await reader.readexactly(1))[0]
    n, mult = 0, 1
    for _ in range(4):
        b = (await reader.readexactly(1))[0]
        n += (b & 0x7F) * mult
        mult *= 128
        if not b & 0x80:
            break
    if n > 1 << 20:
        raise IOError("packet too large")
    return h, await reader.readexactly(n)


def topic_matches(filt: str, topic: str) -> bool:
    f, t = filt.split("/"), topic.split("/")
    for i, p in enumerate(f):
        if p == "#":
            return True
        if p == "+":
            if i >= len(t):
                return False
        elif i >= len(t) or t[i] != p:
            return False
    return len(f) == len(t)


async def run_mqtt(cfg: dict, on: Callable) -> None:
    host = re.sub(r"^(mqtt|tcp)://", "", cfg["url"]).rstrip("/")
    h, _, port = host.rpartition(":") if ":" in host else (host, "", "1883")
    topic, keys = cfg["topic"], cfg.get("keys") or {}
    backoff = 1
    while True:
        writer = None
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(h, int(port)), 5)
            writer.write(mqtt_connect(f"pipeline-{uuid.uuid4().hex[:12]}", cfg.get("username"), cfg.get("password")))
            await writer.drain()
            t, b = await _read_packet(reader)
            if t >> 4 != 2 or (len(b) > 1 and b[1] != 0):
                raise IOError("CONNACK refused")
            writer.write(mqtt_subscribe(1, topic))
            await writer.drain()
            backoff = 1
            last_ping = time.monotonic()
            while True:
                try:
                    t, b = await asyncio.wait_for(_read_packet(reader), 30)
                except asyncio.TimeoutError:
                    t, b = 0, b""
                if time.monotonic() - last_ping > 30:
                    writer.write(b"\xc0\x00")
                    await writer.drain()
                    last_ping = time.monotonic()
                if t >> 4 != 3:
                    continue
                tl = struct.unpack(">H", b[:2])[0]
                tp = b[2:2 + tl].decode(errors="replace")
                at = 2 + tl + (2 if (t >> 1) & 3 else 0)
                if topic_matches(topic, tp):
                    v = parse_payload(b[at:].decode(errors="replace"), keys)
                    if v:
                        on(cfg["id"], v)
                if (t >> 1) & 3 == 1:
                    writer.write(b"\x40\x02" + b[2 + tl:4 + tl])
                    await writer.drain()
        except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError) as e:
            logger.warning(f"sensor {cfg['id']}: MQTT {e} (retry in {backoff}s)")
        finally:
            if writer is not None:
                writer.close()
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 60)


def run_serial(cfg: dict, on: Callable, stop: threading.Event) -> None:
    backoff = 1
    while not stop.is_set():
        try:
            fd = os.open(cfg["port"], os.O_RDWR | getattr(os, "O_NOCTTY", 0))
            try:
                import termios
                import tty
                tty.setraw(fd)
                attrs = termios.tcgetattr(fd)
                speed = getattr(termios, f"B{int(cfg.get('baud', 9600))}", termios.B9600)
                attrs[4] = attrs[5] = speed
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
            except (ImportError, OSError):
                pass
            backoff = 1
            with os.fdopen(fd, "rb", buffering=0) as f:
                buf = b""
                while not stop.is_set():
                    c = f.read(256)
                    if not c:
                        break
                    buf += c
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        v = parse_payload(line.decode(errors="replace"))
                        if v:
                            on(cfg["id"], v)
        except OSError as e:
            logger.warning(f"sensor {cfg['id']}: serial {e}")
        stop.wait(backoff)
        backoff = min(backoff * 2, 60)


# ---------- manager ----------

class EdgeInputs:
    def __init__(self, host, clock=lambda: int(time.time() * 1000)) -> None:
        """host: task_agents.TaskAgents."""
        self.agents = host
        self.clock = clock
        self.audio_sources = parse_sources(_env("AUDIO_SOURCES"))
        self.sensors = parse_sensors(_env("SENSORS"))
        self.min_score = float(_env("AUDIO_MIN_SCORE", "0.3") or 0.3)
        self.classifier = load_classifier()
        self.cameras: list[str] = []
        self.audio: dict[str, AudioStream] = {}
        self.running: dict[str, object] = {}

    def feed(self, source: str, payload: dict) -> None:
        if payload.get("kind") != "audio":
            payload = {"kind": "sensor", "values": payload}
        self.agents.observe_input({"source": source, "ts_ms": self.clock(), **payload}, list(self.cameras))

    def sync(self, cameras: dict[str, str | None]) -> None:
        """cameras: camera id -> RTSP URL of the cameras running here."""
        self.cameras = list(cameras)
        sources = set(self.agents.sources())
        wanted: dict[str, tuple[str, bool]] = {}
        for s in sources:
            d = self.agents.demand(s)
            skills = set(d.get("skills") or [])
            if not skills & {"audio_onset", "audio_classify"}:
                continue
            spec = cameras.get(s) or self.audio_sources.get(s)
            if spec:
                wanted[s] = (spec, "audio_classify" in skills)
        for sid in [k for k, a in self.audio.items() if k not in wanted or wanted[k][0] != a.spec]:
            self.audio.pop(sid).stop()
            logger.info(f"audio source {sid} stopped")
        for sid, (spec, classify) in wanted.items():
            if sid in self.audio:
                self.audio[sid].classify = classify
            else:
                self.audio[sid] = AudioStream(sid, spec, self.feed, self.classifier, classify, self.min_score)
                logger.info(f"audio source {sid} started (analysed on this box, not recorded)")
        for sid in [k for k in self.running if k not in sources]:
            h = self.running.pop(sid)
            h.set() if isinstance(h, threading.Event) else h.cancel()
            logger.info(f"sensor {sid} stopped")
        for cfg in self.sensors:
            if cfg["id"] in sources and cfg["id"] not in self.running:
                self.running[cfg["id"]] = self._start(cfg)
                logger.info(f"sensor {cfg['id']} started")

    def _start(self, cfg: dict):
        kind = cfg["kind"]
        if kind == "serial":
            stop = threading.Event()
            threading.Thread(target=run_serial, args=(cfg, self.feed, stop), daemon=True).start()
            return stop
        fn = {"mqtt": run_mqtt, "modbus": run_modbus, "http": run_http}[kind]
        return asyncio.get_event_loop().create_task(fn(cfg, self.feed))

    def stop(self) -> None:
        for a in self.audio.values():
            a.stop()
        for h in self.running.values():
            h.set() if isinstance(h, threading.Event) else h.cancel()
        self.audio.clear()
        self.running.clear()

    def status(self) -> dict:
        return {"audio": sorted(self.audio), "sensors": sorted(self.running)}
