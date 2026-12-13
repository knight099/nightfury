import asyncio
import json
import shutil
import struct
import subprocess
import time

import numpy as np
import pytest

import edge_inputs as ei


def test_payloads_and_config():
    assert ei.parse_payload('{"contact": false, "battery": 87, "name": "x"}') == {"contact": 0.0, "battery": 87.0}
    assert ei.parse_payload('{"contact": "open"}', {"open": "/contact"}) == {"open": 1.0}
    assert ei.parse_payload("temp=21.5,door=closed") == {"temp": 21.5, "door": 0.0}
    assert ei.parse_payload("42") == {"value": 42.0}
    assert ei.decode("i16", [0xFFFF]) == -1.0
    assert ei.decode("u32", [1, 2]) == 65538.0
    assert ei.decode("f32", [0x41A8, 0]) == 21.0
    assert ei.topic_matches("a/+/c", "a/b/c") and ei.topic_matches("a/#", "a/b/c") and not ei.topic_matches("a/b", "a/b/c")
    got = ei.parse_sensors('[{"id":"plc","kind":"modbus","host":"h:502","registers":[]},{"id":"x","kind":"nope"}]')
    assert [g["id"] for g in got] == ["plc"]
    assert ei.parse_sources('{"mic": "alsa:hw:0"}') == {"mic": "alsa:hw:0"}
    assert ei.input_args("alsa:hw:1,0") == ["-f", "alsa", "-i", "hw:1,0"]
    assert ei.input_args("rtsp://c/1")[:2] == ["-rtsp_transport", "tcp"]


def test_onset_python_matches_rust():
    nwframe = pytest.importorskip("nwframe")
    if not hasattr(nwframe, "AudioOnset"):
        pytest.skip("old nwframe")
    levels = [-60, -61, -59, -60, -40, -58, -20, -20, -21, -62, -10, -70, -55]
    py = ei.Onset()
    py._rust = None
    rs = nwframe.AudioOnset()
    assert [py.update(x) for x in levels] == [rs.update(x) for x in levels]
    x = (0.1 * np.sin(np.arange(7680) * 0.2)).astype(np.float32)
    assert abs(ei.rms_db(x) - nwframe.audio_rms_db(x)) < 1e-4


def test_modbus_and_mqtt_against_local_servers():
    async def main():
        regs = [215, 0xFFFF, 0x41A8, 0]

        async def slave(r, w):
            while True:
                try:
                    req = await r.readexactly(12)
                except asyncio.IncompleteReadError:
                    return
                tid, _, _, unit, fn, addr, n = struct.unpack(">HHHBBHH", req)
                data = b"".join(struct.pack(">H", v) for v in regs[addr - 100:addr - 100 + n])
                w.write(struct.pack(">HHHBBB", tid, 0, 3 + len(data), unit, fn, len(data)) + data)
                await w.drain()

        async def broker(r, w):
            t, _ = await ei._read_packet(r)
            assert t == 0x10
            w.write(b"\x20\x02\x00\x00")
            t, b = await ei._read_packet(r)
            assert t == 0x82
            w.write(b"\x90\x03" + b[:2] + b"\x00")
            body = ei._mstr("z/door") + b'{"contact": false}'
            w.write(b"\x30" + ei._mlen(len(body)) + body)
            await w.drain()
            await asyncio.sleep(5)

        s1 = await asyncio.start_server(slave, "127.0.0.1", 0)
        s2 = await asyncio.start_server(broker, "127.0.0.1", 0)
        p1, p2 = s1.sockets[0].getsockname()[1], s2.sockets[0].getsockname()[1]
        got = []
        cfg = {"id": "plc", "host": f"127.0.0.1:{p1}", "interval_s": 0.05, "registers": [
            {"key": "temp", "address": 100, "scale": 0.1}, {"key": "delta", "address": 101, "type": "i16"},
            {"key": "flow", "address": 102, "type": "f32"}]}
        t1 = asyncio.create_task(ei.run_modbus(cfg, lambda i, v: got.append((i, v))))
        t2 = asyncio.create_task(ei.run_mqtt({"id": "door", "url": f"mqtt://127.0.0.1:{p2}", "topic": "z/+",
                                              "keys": {"open": "/contact"}}, lambda i, v: got.append((i, v))))
        for _ in range(100):
            if {i for i, _ in got} == {"plc", "door"}:
                break
            await asyncio.sleep(0.02)
        t1.cancel()
        t2.cancel()
        s1.close()
        s2.close()
        return got

    got = asyncio.run(main())
    plc = next(v for i, v in got if i == "plc")
    assert abs(plc["temp"] - 21.5) < 1e-9 and plc["delta"] == -1.0 and plc["flow"] == 21.0
    assert next(v for i, v in got if i == "door") == {"open": 0.0}


def test_fused_inputs_queue_an_event_for_the_camera():
    nwagent = pytest.importorskip("nwagent")
    if not hasattr(nwagent.Host, "observe_input"):
        pytest.skip("old nwagent")
    from task_agents import TaskAgents
    spec = {"agent": "break-in", "sources": ["cam-a", "mic-1", "door"], "rules": [
        {"id": "b", "when": {"fuse": {"within_ms": 3000, "all": [
            {"audio_event": {"source": "mic-1", "onset": True}},
            {"sensor_threshold": {"sensor": "door", "key": "open", "op": ">=", "value": 1}}]}},
         "emit": "break_in", "cooldown_s": 60}]}
    plan = json.loads(nwagent.compile_spec(json.dumps(spec)))
    ta = TaskAgents()
    ta.sync([{"id": "bi", "plan": plan}])
    assert set(ta.sources()) == {"mic-1", "door"}  # cam-a only packages the event
    inputs = ei.EdgeInputs(ta, clock=lambda: 10_000)
    inputs.cameras = ["cam-a"]
    inputs.feed("mic-1", {"kind": "audio", "onset": True, "rms_db": -12.0, "classes": []})
    inputs.feed("door", {"open": 1.0})
    pending = ta.take_pending("cam-a")
    assert [p["emission"]["event_type"] for p in pending] == ["break_in"]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="no ffmpeg")
def test_audio_stream_reads_a_file(tmp_path):
    wav = tmp_path / "t.wav"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=1000:duration=2",
                    "-y", str(wav)], check=True)
    steps = []
    s = ei.AudioStream("f", str(wav), lambda i, p: steps.append(p), None, False, 0.3)
    t0 = time.time()
    while len(steps) < 4 and time.time() - t0 < 10:
        time.sleep(0.05)
    s.stop()
    assert len(steps) >= 4
    assert all(abs(p["rms_db"] + 21.1) < 1.5 for p in steps[:4])
