"""Gemini/OpenAI provider routing and the OpenAI client's two transports."""
import asyncio
import base64
import json

import httpx
import pytest

import openai_client
from config import config
from models import CameraConfig
from vision_router import VisionRouter


def cam():
    return CameraConfig(camera_id="c1", org_id="o1", name="Dock", ingest_mode="rtsp_pull", rtsp_url="rtsp://x", enabled_events=["person"], sensitivity="medium")


class FakeProvider:
    def __init__(self, events, fail=False, up=True):
        self.events, self.fail, self.up = events, fail, up
        self.calls = 0
        self.last_failed = False

    def available(self):
        return self.up

    def configured(self):
        return True

    async def analyze_frame(self, frame, cfg):
        self.calls += 1
        self.last_failed = self.fail
        return [] if self.fail else self.events

    async def generate_text_with_images(self, prompt, images, usage_out=None):
        if self.fail:
            raise RuntimeError("down")
        if usage_out is not None:
            usage_out.update(model="m", calls=1, input_tokens=100, output_tokens=7)
        return "ok"

    @property
    def stats(self):
        return {"calls": self.calls}


def router(*providers):
    r = VisionRouter.__new__(VisionRouter)
    r.providers = list(providers)
    r.last_provider = None
    r.fallbacks = 0
    return r


def test_falls_back_only_on_failure():
    g, o = FakeProvider([], fail=True), FakeProvider(["evt"])
    r = router(("gemini", g), ("openai", o))
    assert asyncio.run(r.analyze_frame(b"x", cam())) == ["evt"]
    assert r.last_provider == "openai" and r.fallbacks == 1


def test_no_events_is_an_answer_not_a_failure():
    g, o = FakeProvider([]), FakeProvider(["evt"])
    r = router(("gemini", g), ("openai", o))
    assert asyncio.run(r.analyze_frame(b"x", cam())) == []
    assert o.calls == 0


def test_skips_unavailable_provider():
    g, o = FakeProvider(["g"], up=False), FakeProvider(["o"])
    r = router(("gemini", g), ("openai", o))
    assert asyncio.run(r.analyze_frame(b"x", cam())) == ["o"]
    assert g.calls == 0


def test_scene_analysis_falls_back():
    r = router(("gemini", FakeProvider([], fail=True)), ("openai", FakeProvider([])))
    usage = {}
    assert asyncio.run(r.generate_text_with_images("p", [b"x"], usage_out=usage)) == "ok"
    assert usage == {"model": "m", "calls": 1, "input_tokens": 100, "output_tokens": 7}


def test_order_from_config(monkeypatch):
    r = VisionRouter(api_client=None, order="openai, gemini, bogus")
    assert [n for n, _ in r.providers] == ["openai", "gemini"]


REPLY = json.dumps({"events": [{"event_type": "person", "confidence": 0.9, "severity": "low", "description": "d"}]})


class FakeApi:
    def __init__(self, handler):
        self.client = httpx.AsyncClient(base_url="http://backend", transport=httpx.MockTransport(handler))


def test_edge_box_goes_through_backend(monkeypatch):
    monkeypatch.setattr(config, "device_token", "dev-token")
    monkeypatch.setattr(config, "openai_api_key", "sk-should-not-be-used")
    seen = {}

    def handler(req):
        seen["path"] = req.url.path
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"text": REPLY, "model": "m"})

    c = openai_client.OpenAIVisionClient(FakeApi(handler))
    events = asyncio.run(c.analyze_frame(b"\xff\xd8jpeg", cam()))
    assert seen["path"] == "/api/edge/vision/openai"
    assert base64.b64decode(seen["body"]["images"][0]) == b"\xff\xd8jpeg"
    assert [e.event_type for e in events] == ["person"] and not c.last_failed
    assert events[0].ai_model == config.openai_vision_model


def test_backend_error_marks_failure(monkeypatch):
    monkeypatch.setattr(config, "device_token", "dev-token")
    c = openai_client.OpenAIVisionClient(FakeApi(lambda r: httpx.Response(503)))
    assert asyncio.run(c.analyze_frame(b"\xff\xd8", cam())) == []
    assert c.last_failed


def test_worker_vm_without_key_is_not_available(monkeypatch):
    monkeypatch.setattr(config, "device_token", "")
    monkeypatch.setattr(config, "openai_api_key", "")
    assert not openai_client.OpenAIVisionClient(None).available()


def test_worker_vm_calls_openai_directly(monkeypatch):
    monkeypatch.setattr(config, "device_token", "")
    monkeypatch.setattr(config, "openai_api_key", "sk-test")
    seen = {}

    def handler(req):
        seen["auth"] = req.headers["authorization"]
        seen["url"] = str(req.url)
        return httpx.Response(200, json={"choices": [{"message": {"content": REPLY}}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(openai_client.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    c = openai_client.OpenAIVisionClient(None)
    events = asyncio.run(c.analyze_frame(b"\xff\xd8", cam()))
    assert seen["auth"] == "Bearer sk-test"
    assert seen["url"].endswith("/chat/completions")
    assert len(events) == 1


def test_usage_is_metered_per_camera_and_drained_once(monkeypatch):
    monkeypatch.setattr(config, "device_token", "dev-token")

    def handler(req):
        return httpx.Response(200, json={"text": REPLY, "model": "m",
                                         "usage": {"prompt_tokens": 800, "completion_tokens": 40}})

    r = VisionRouter(FakeApi(handler), order="openai")
    asyncio.run(r.analyze_frame(b"\xff\xd8", cam()))
    asyncio.run(r.analyze_frame(b"\xff\xd8", cam()))
    rows = r.drain_usage("c1")
    assert rows == [{"provider": "openai", "model": config.openai_vision_model,
                     "calls": 2, "input_tokens": 1600, "output_tokens": 80}]
    assert r.drain_usage("c1") == []


def test_failed_call_records_no_usage(monkeypatch):
    monkeypatch.setattr(config, "device_token", "dev-token")
    r = VisionRouter(FakeApi(lambda req: httpx.Response(503)), order="openai")
    asyncio.run(r.analyze_frame(b"\xff\xd8", cam()))
    assert r.drain_usage("c1") == []


def test_gemini_usage_metadata_is_recorded():
    from types import SimpleNamespace
    from gemini_client import GeminiClient
    from usage_meter import UsageMeter

    class Models:
        async def generate_content(self, **kw):
            return SimpleNamespace(text=REPLY, usage_metadata=SimpleNamespace(
                prompt_token_count=1290, candidates_token_count=55))

    g = GeminiClient.__new__(GeminiClient)
    g.client = SimpleNamespace(aio=SimpleNamespace(models=Models()))
    g.model = "gemini-test"
    g.usage = UsageMeter()
    asyncio.run(g._call_gemini("p", b"\xff\xd8", "c1"))
    assert g.usage.drain("c1") == [{"provider": "gemini", "model": "gemini-test",
                                    "calls": 1, "input_tokens": 1290, "output_tokens": 55}]
