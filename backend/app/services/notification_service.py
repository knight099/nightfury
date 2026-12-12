import hashlib
import html
import hmac
import json
import logging
import time
from xml.sax.saxutils import escape as xml_escape

import httpx

from app.config import settings
from app.core.egress import UnsafeURLError, assert_public_url
from app.models.alert_rule import AlertRule
from app.models.event import Event
from app.services import quick_actions

logger = logging.getLogger(__name__)


class NotificationService:
    def __init__(self):
        self.http_client = httpx.AsyncClient(timeout=10)

    async def send(
        self,
        channel: str,
        recipient: str,
        event: Event,
        rule: AlertRule,
        webhook_url: str | None = None,
    ) -> bool:
        try:
            if channel == "whatsapp":
                return await self._send_whatsapp(recipient, event)
            elif channel == "email":
                return await self._send_email(recipient, event)
            elif channel == "webhook":
                return await self._send_webhook(webhook_url or recipient, event, rule)
            elif channel == "sms":
                return await self._send_sms(recipient, event)
            elif channel == "call":
                return await self._send_call(recipient, event)
            else:
                logger.warning(f"Unknown channel: {channel}")
                return False
        except Exception as e:
            logger.error(f"Notification failed [{channel}→{recipient}]: {e}")
            return False

    @staticmethod
    def short_text(event: Event) -> str:
        """One-line alert text for SMS and voice. Templated, never model-written."""
        what = event.event_type.replace("_", " ")
        text = f"Nightwatch {event.severity} alert: {what}. {event.description or ''}".strip()
        return text[:300]

    async def _twilio_post(self, resource: str, data: dict) -> bool:
        if not (settings.twilio_account_sid and settings.twilio_auth_token and settings.twilio_from_number):
            logger.warning("SMS/call not configured (no Twilio credentials)")
            return False
        resp = await self.http_client.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{settings.twilio_account_sid}/{resource}.json",
            data={"From": settings.twilio_from_number, **data},
            auth=(settings.twilio_account_sid, settings.twilio_auth_token),
        )
        return 200 <= resp.status_code < 300

    async def _send_sms(self, phone: str, event: Event) -> bool:
        body = f"{self.short_text(event)} Respond: {quick_actions.link(event.id, phone)}"
        return await self._twilio_post("Messages", {"To": phone, "Body": body})

    async def _send_call(self, phone: str, event: Event) -> bool:
        spoken = xml_escape(self.short_text(event))
        # Say it twice: the first words are often lost while the callee
        # brings the phone to their ear.
        twiml = f"<Response><Say>{spoken}</Say><Pause length=\"1\"/><Say>{spoken}</Say></Response>"
        return await self._twilio_post("Calls", {"To": phone, "Twiml": twiml})

    async def _send_whatsapp(self, phone: str, event: Event) -> bool:
        if not settings.gupshup_api_key:
            logger.warning("WhatsApp not configured (no Gupshup API key)")
            return False

        message = (
            f"🚨 *{event.severity.upper()} Alert*\n\n"
            f"📷 Camera: {event.camera_id}\n"
            f"🕐 Time: {event.timestamp.strftime('%H:%M:%S')}\n"
            f"⚡ Event: {event.event_type.replace('_', ' ').title()}\n"
            f"📝 {event.description}\n\n"
            f"Confidence: {event.confidence:.0%}\n\n"
            f"👉 Acknowledge / False alarm / Sound siren:\n{quick_actions.link(event.id, phone)}"
        )

        payload = {
            "channel": "whatsapp",
            "source": settings.whatsapp_business_number,
            "destination": phone,
            "message": json.dumps({"type": "text", "text": message}),
            "src.name": settings.gupshup_app_name,
        }

        resp = await self.http_client.post(
            "https://api.gupshup.io/wa/api/v1/msg",
            data=payload,
            headers={"apikey": settings.gupshup_api_key},
        )
        return resp.status_code == 200

    async def send_text_whatsapp(self, phone: str, text: str) -> bool:
        """Send a free-form text WhatsApp message (used by digests, not alerts)."""
        if not settings.gupshup_api_key:
            logger.warning("WhatsApp not configured (no Gupshup API key)")
            return False
        try:
            payload = {
                "channel": "whatsapp",
                "source": settings.whatsapp_business_number,
                "destination": phone,
                "message": json.dumps({"type": "text", "text": text}),
                "src.name": settings.gupshup_app_name,
            }
            resp = await self.http_client.post(
                "https://api.gupshup.io/wa/api/v1/msg",
                data=payload,
                headers={"apikey": settings.gupshup_api_key},
            )
            return resp.status_code == 200
        except Exception as e:
            logger.error("send_text_whatsapp failed: %s", e)
            return False

    async def send_text_email(self, email: str, subject: str, text: str) -> bool:
        """Send a free-form plain-text email (used by the onboarding test, not alerts)."""
        if not settings.sendgrid_api_key:
            logger.warning("Email not configured (no SendGrid API key)")
            return False
        try:
            payload = {
                "personalizations": [{"to": [{"email": email}]}],
                "from": {"email": settings.sendgrid_from_email, "name": "Nightwatch Alerts"},
                "subject": subject,
                "content": [{"type": "text/plain", "value": text}],
            }
            resp = await self.http_client.post(
                "https://api.sendgrid.com/v3/mail/send",
                json=payload,
                headers={
                    "Authorization": f"Bearer {settings.sendgrid_api_key}",
                    "Content-Type": "application/json",
                },
            )
            return resp.status_code in (200, 202)
        except Exception as e:
            logger.error("send_text_email failed: %s", e)
            return False

    async def _send_email(self, email: str, event: Event) -> bool:
        if not settings.sendgrid_api_key:
            logger.warning("Email not configured (no SendGrid API key)")
            return False

        subject = f"[{event.severity.upper()}] {event.event_type.replace('_', ' ').title()} detected"
        # Description and labels come from the detector/model: escape them
        # so they can't inject markup into the email.
        esc = html.escape
        respond = esc(quick_actions.link(event.id, email), quote=True)
        html_body = f"""
        <div style="font-family: sans-serif; background: #0D0D0D; color: #F5F5F5; padding: 20px;">
            <h2 style="color: #1E90FF;">🚨 {esc(event.severity.upper())} Alert</h2>
            <p><strong>Event:</strong> {esc(event.event_type.replace('_', ' ').title())}</p>
            <p><strong>Time:</strong> {event.timestamp.strftime('%Y-%m-%d %H:%M:%S')}</p>
            <p><strong>Description:</strong> {esc(event.description or '')}</p>
            <p><strong>Confidence:</strong> {event.confidence:.0%}</p>
            <p><img src="{esc(event.snapshot_url or '', quote=True)}" style="max-width: 600px; border-radius: 8px;" /></p>
            <p><a href="{respond}" style="color: #1E90FF;">Acknowledge / False alarm / Sound siren</a></p>
        </div>
        """

        payload = {
            "personalizations": [{"to": [{"email": email}]}],
            "from": {"email": settings.sendgrid_from_email, "name": "Nightwatch Alerts"},
            "subject": subject,
            "content": [{"type": "text/html", "value": html_body}],
        }

        resp = await self.http_client.post(
            "https://api.sendgrid.com/v3/mail/send",
            json=payload,
            headers={
                "Authorization": f"Bearer {settings.sendgrid_api_key}",
                "Content-Type": "application/json",
            },
        )
        return resp.status_code in (200, 202)

    async def _send_webhook(self, url: str, event: Event, rule: AlertRule | None = None) -> bool:
        payload = {
            "event_id": str(event.id),
            "event_type": event.event_type,
            "severity": event.severity,
            "confidence": event.confidence,
            "description": event.description,
            "camera_id": str(event.camera_id),
            "site_id": str(event.site_id),
            "timestamp": event.timestamp.isoformat(),
            "snapshot_url": event.snapshot_url,
            "clip_url": event.clip_url,
        }

        try:
            await assert_public_url(url)
        except UnsafeURLError as exc:
            logger.warning("webhook refused for rule %s: %s", getattr(rule, "id", None), exc)
            return False

        secret = getattr(rule, "webhook_secret", None)
        if not secret:
            logger.warning("webhook skipped for rule %s: no webhook_secret", getattr(rule, "id", None))
            return False

        body = json.dumps(payload, sort_keys=True)
        timestamp = str(int(time.time()))
        # Sign "<timestamp>.<body>" so a captured delivery can't be replayed
        # later with the same signature.
        signature = hmac.new(
            secret.encode(), f"{timestamp}.{body}".encode(), hashlib.sha256
        ).hexdigest()

        resp = await self.http_client.post(
            url,
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Nightwatch-Timestamp": timestamp,
                "X-Nightwatch-Signature": signature,
            },
            follow_redirects=False,
        )
        return 200 <= resp.status_code < 300


notification_service = NotificationService()
