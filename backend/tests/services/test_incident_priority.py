from app.models.event import Event
from app.services.alert_service import alert_service
from tests.services.test_action_dispatcher import _setup


async def test_low_then_critical(db_session, test_org):
    cam, rule, first = await _setup(db_session, test_org, [{"type": "sms", "value": "test"}])
    rule.min_severity = "high"
    first.severity = "low"
    second = Event(org_id=test_org.id, camera_id=cam.id, site_id=first.site_id,
                   timestamp=first.timestamp, event_type="person", confidence=.99,
                   severity="critical", description="second", snapshot_url="gs://b/test.jpg")
    db_session.add(second)
    await db_session.flush()
    assert await alert_service.evaluate_event(first, db_session) == 0
    assert await alert_service.evaluate_event(second, db_session) == 1


async def test_upgrades_bypass_cooldown_once(db_session, test_org):
    _, rule, first = await _setup(db_session, test_org, [{"type": "sms", "value": "test"}])
    rule.cooldown_seconds = 600
    assert await alert_service.evaluate_event(first, db_session) == 1
    for severity, expected in [("critical", 1), ("critical", 0), ("high", 0)]:
        event = Event(org_id=test_org.id, camera_id=first.camera_id, site_id=first.site_id,
                      timestamp=first.timestamp, event_type="person", confidence=.99,
                      severity=severity, description="follow-up", snapshot_url="gs://b/test.jpg")
        db_session.add(event)
        await db_session.flush()
        assert await alert_service.evaluate_event(event, db_session) == expected


async def test_shadow_does_not_mute_live_activation(db_session, test_org):
    _, rule, first = await _setup(db_session, test_org, [{"type": "sms", "value": "test"}])
    rule.mode = "shadow"
    rule.cooldown_seconds = 600
    assert await alert_service.evaluate_event(first, db_session) == 0
    rule.mode = "live"
    second = Event(
        org_id=test_org.id, camera_id=first.camera_id, site_id=first.site_id,
        timestamp=first.timestamp, event_type="person", confidence=.99,
        severity="high", description="second", snapshot_url="gs://b/test.jpg",
    )
    db_session.add(second)
    await db_session.flush()
    assert await alert_service.evaluate_event(second, db_session) == 1
