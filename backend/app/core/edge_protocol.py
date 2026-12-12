"""Version numbers for what crosses the backend <-> edge-box boundary.

Boxes in the field upgrade on their own schedule, so the backend must keep
answering the previous version while a new one rolls out (N and N-1).

- ``PROTOCOL_VERSION``: the edge wire protocol (HTTP calls and the control
  WebSocket), sent by the box as the ``X-Nightwatch-Protocol`` header. A box
  that sends no header predates versioning and counts as 0.
- ``EVENT_SCHEMA_VERSION``: the event payload (``schema_version`` field). It
  is versioned on its own because events wait in the box's outbox and can be
  posted long after the box itself was upgraded.
- ``RULE_SCHEMA_VERSION``: the alert-rule format (``alert_rules.schema_version``),
  so a future change to conditions can migrate old rows instead of guessing.

To make a breaking change: raise the constant, keep handling the old shape,
and only raise the ``OLDEST_*`` floor once no box sends it any more.
"""
from fastapi import HTTPException, Request

HEADER = "X-Nightwatch-Protocol"

PROTOCOL_VERSION = 1
OLDEST_PROTOCOL_VERSION = 0

EVENT_SCHEMA_VERSION = 1
OLDEST_EVENT_SCHEMA_VERSION = 0

RULE_SCHEMA_VERSION = 1


def supported(version: int, oldest: int, newest: int) -> bool:
    return oldest <= version <= newest


def parse_protocol(value: str | None) -> int | None:
    """The box's protocol version, or None when unsupported/malformed."""
    if value is None or value == "":
        return 0
    try:
        version = int(value)
    except ValueError:
        return None
    return version if supported(version, OLDEST_PROTOCOL_VERSION, PROTOCOL_VERSION) else None


def require_supported_protocol(request: Request) -> int:
    """426 for a box speaking a protocol this backend does not.

    426, not 400: the request is fine, one side needs an upgrade. The edge
    outbox keeps (does not drop) events on 426.
    """
    version = parse_protocol(request.headers.get(HEADER))
    if version is None:
        raise HTTPException(
            status_code=426,
            detail=(
                f"unsupported edge protocol; this backend accepts "
                f"{OLDEST_PROTOCOL_VERSION}-{PROTOCOL_VERSION}"
            ),
        )
    return version
