"""Gemini confirms a YOLO detection before a call or siren goes out."""
import cv2
import numpy as np
import pytest

from app.config import settings
from app.services import action_dispatcher, alert_verification
from app.services.alert_service import alert_service
from tests.services.test_action_dispatcher import _rows, _setup


def _jpeg() -> bytes:
    return cv2.imencode(".jpg", np.zeros((100, 200, 3), np.uint8))[1].tobytes()


@pytest.fixture
def sent(monkeypatch):
    out = []

    async def fake_send(**kw):
        out.append(kw["channel"])
        return True

    monkeypatch.setattr(action_dispatcher.notification_service, "send", fake_send)
    monkeypatch.setattr(settings, "gemini_api_key", "test-key")
    monkeypatch.setattr(alert_verification, "_charge", _charge_ok)
    import app.services.gcs as gcs
    monkeypatch.setattr(gcs, "fetch_gcs_object", lambda uri: (_jpeg(), "image/jpeg"))
    return out


async def _charge_ok(event):
    return True


def _gemini(monkeypatch, answer=None, exc=None):
    calls = []

    async def fake(event, image):
        calls.append(image)
        if exc:
            raise exc
        return (*alert_verification.parse_verdict(answer), 0, 0)

    monkeypatch.setattr(alert_verification, "_ask_gemini", fake)
    return calls


async def _yolo_event(db, org, contacts):
    _, _, event = await _setup(db, org, contacts)
    event.ai_model = "yolo26n"
    event.bounding_boxes = [{"x1": 10, "y1": 10, "x2": 50, "y2": 60}]
    await alert_service.evaluate_event(event, db)
    return event


CALL_AND_SMS = [{"type": "call", "value": "+911"}, {"type": "sms", "value": "+912"}]


@pytest.mark.asyncio
async def test_rejected_suppresses_call_but_not_sms(db_session, test_org, sent, monkeypatch):
    calls = _gemini(monkeypatch, '{"real": false, "reason": "a shadow"}')
    event = await _yolo_event(db_session, test_org, CALL_AND_SMS)
    await action_dispatcher.drain_once(db_session)

    by_channel = {r.channel: r for r in await _rows(db_session)}
    assert by_channel["call"].status == "suppressed"
    assert "a shadow" in by_channel["call"].last_error
    assert by_channel["sms"].status == "sent"
    assert sent == ["sms"]
    assert event.verification == "rejected"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_confirmed_delivers(db_session, test_org, sent, monkeypatch):
    _gemini(monkeypatch, '```json\n{"real": true, "reason": "person at gate"}\n```')
    event = await _yolo_event(db_session, test_org, CALL_AND_SMS)
    await action_dispatcher.drain_once(db_session)
    assert sorted(sent) == ["call", "sms"]
    assert event.verification == "confirmed"


@pytest.mark.asyncio
async def test_gemini_down_fails_open(db_session, test_org, sent, monkeypatch):
    _gemini(monkeypatch, exc=TimeoutError())
    event = await _yolo_event(db_session, test_org, CALL_AND_SMS)
    await action_dispatcher.drain_once(db_session)
    assert sorted(sent) == ["call", "sms"]
    assert event.verification == "unverified"
    assert "TimeoutError" in event.verification_reason


@pytest.mark.asyncio
async def test_budget_spent_fails_open_without_call(db_session, test_org, sent, monkeypatch):
    calls = _gemini(monkeypatch, '{"real": false, "reason": "x"}')

    async def no_budget(event):
        return False

    monkeypatch.setattr(alert_verification, "_charge", no_budget)
    event = await _yolo_event(db_session, test_org, CALL_AND_SMS)
    await action_dispatcher.drain_once(db_session)
    assert sorted(sent) == ["call", "sms"]
    assert event.verification == "unverified"
    assert calls == []


@pytest.mark.asyncio
async def test_vision_model_event_needs_no_check(db_session, test_org, sent, monkeypatch):
    calls = _gemini(monkeypatch, '{"real": false, "reason": "x"}')
    _, _, event = await _setup(db_session, test_org, CALL_AND_SMS)
    event.ai_model = "gemini-2.5-flash"
    await alert_service.evaluate_event(event, db_session)
    await action_dispatcher.drain_once(db_session)
    assert sorted(sent) == ["call", "sms"]
    assert event.verification == "confirmed"
    assert calls == []


@pytest.mark.asyncio
async def test_one_check_per_event_across_channels(db_session, test_org, sent, monkeypatch):
    calls = _gemini(monkeypatch, '{"real": false, "reason": "rain"}')
    await _yolo_event(db_session, test_org, [
        {"type": "call", "value": "+911"}, {"type": "call", "value": "+913"},
    ])
    await action_dispatcher.drain_once(db_session)
    assert [r.status for r in await _rows(db_session)] == ["suppressed", "suppressed"]
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_sms_only_never_asks(db_session, test_org, sent, monkeypatch):
    calls = _gemini(monkeypatch, '{"real": false, "reason": "x"}')
    event = await _yolo_event(db_session, test_org, [{"type": "sms", "value": "+912"}])
    await action_dispatcher.drain_once(db_session)
    assert sent == ["sms"]
    assert calls == [] and event.verification is None


def test_crop_to_boxes_pads_and_clamps():
    img = cv2.imencode(".jpg", np.zeros((100, 200, 3), np.uint8))[1].tobytes()
    out = alert_verification.crop_to_boxes(img, [{"x1": 0, "y1": 10, "x2": 40, "y2": 50}])
    crop = cv2.imdecode(np.frombuffer(out, np.uint8), cv2.IMREAD_COLOR)
    assert crop.shape[:2] == (60, 50)  # y 0..60, x 0..50
    whole = alert_verification.crop_to_boxes(img, [])
    assert cv2.imdecode(np.frombuffer(whole, np.uint8), cv2.IMREAD_COLOR).shape[:2] == (100, 200)


def test_parse_verdict_rejects_garbage():
    with pytest.raises(Exception):
        alert_verification.parse_verdict('{"real": "maybe"}')
