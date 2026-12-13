"""Tool registry for the assistant.

Two rules govern everything in this package:

1. Tools never take an `org_id` parameter. It is bound from the session in
   `ToolContext`. A tool the model *can* pass an org_id to is a tool the model
   can be argued into passing someone else's org_id to, and no prompt
   instruction substitutes for the parameter not existing.

2. Tools call the existing service/query helpers rather than writing their own
   queries, so `org_id` + `scope_to_sites()` scoping is inherited rather than
   re-implemented (and therefore cannot drift out of sync with it).
"""

import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import ROLE_LEVELS
from app.models.user import User


@dataclass
class ToolContext:
    db: AsyncSession
    user: User
    org_id: uuid.UUID
    conversation_id: uuid.UUID
    # Proposals created so far in this turn (guardrail: MAX_PROPOSALS_PER_TURN).
    proposals_made: int = 0


ToolFn = Callable[..., Awaitable[dict]]

_REGISTRY: dict[str, ToolFn] = {}
_MIN_ROLE: dict[str, str] = {}
TOOL_DECLARATIONS: list[dict] = []


def register(declaration: dict, *, min_role: str = "viewer") -> Callable[[ToolFn], ToolFn]:
    """Register a tool function under its declaration's name.

    `min_role` is enforced twice: a user below it is never shown the tool
    (the model cannot ask for what it was not offered) and `dispatch`
    refuses it anyway, so a hallucinated call to a hidden tool still fails.
    """

    def wrap(fn: ToolFn) -> ToolFn:
        name = declaration["name"]
        if name in _REGISTRY:
            raise ValueError(f"duplicate tool name: {name}")
        _REGISTRY[name] = fn
        _MIN_ROLE[name] = min_role
        TOOL_DECLARATIONS.append(declaration)
        return fn

    return wrap


def _allowed(name: str, user: User | None) -> bool:
    need = ROLE_LEVELS.get(_MIN_ROLE.get(name, "viewer"), 0)
    have = ROLE_LEVELS.get(getattr(user, "role", None), 0) if user is not None else 0
    return have >= need


def declarations_for(user: User | None) -> list[dict]:
    """The tools this user's role may see."""
    return [d for d in TOOL_DECLARATIONS if _allowed(d["name"], user)]


async def dispatch(name: str, args: dict[str, Any], ctx: ToolContext) -> dict:
    """Execute a tool by name.

    Unknown tools and tool errors are returned as data, not raised: the loop
    feeds the result back to the model, which can then correct itself or tell
    the user plainly. A raised exception would abort the whole turn.
    """
    fn = _REGISTRY.get(name)
    if fn is None:
        return {"error": f"unknown tool: {name}"}
    if ctx is not None and not _allowed(name, ctx.user):
        return {"error": "Your role cannot use this tool"}
    try:
        return await fn(ctx, **args)
    except (TypeError, ValueError):
        return {"error": "Invalid tool arguments"}
    except Exception:  # Never forward internal exception text to a provider.
        return {"error": "Tool unavailable"}
