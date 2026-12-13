"""The tool-calling loop that runs one user turn end to end.

Ties together the tool registry (Task 2) and the Gemini client (Task 4):
build contents from history, call the model, dispatch any function calls it
asks for, feed the results back, and repeat until the model stops calling
tools or the iteration bound is hit.

Bounded and metered by design — see MAX_ITERATIONS and the per-iteration
``spend.try_charge`` call below. Both are load-bearing: an unbounded
tool-calling loop against a paid API is a cost incident and a latency
failure, and a spend cap that only sees the first call of a multi-iteration
turn is not a cap.
"""

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Sequence

from app.services.assistant.gemini import APPROX_COST_PER_TURN_USD
from app.services.assistant import guardrails
from app.services.assistant.registry import ToolContext, declarations_for, dispatch
from app.services.chat_service import ChatTurn

MAX_ITERATIONS = guardrails.MAX_ITERATIONS
MAX_TOOL_CALLS = guardrails.MAX_TOOL_CALLS
TURN_SECONDS = guardrails.TURN_SECONDS


class SpendCapReached(Exception):
    """Raised when a per-org/site spend cap would be exceeded mid-turn.

    Deliberately does NOT subclass RuntimeError: Task 6 catches this
    separately (-> 429) from RuntimeError (-> 503, raised by
    AssistantGeminiClient.generate() when Gemini itself is unavailable).
    Collapsing the two into one exception type would collapse that HTTP
    status distinction too.
    """


@dataclass
class AssistantResult:
    text: str
    proposal_ids: list[uuid.UUID] = field(default_factory=list)
    navigate: str | None = None
    turns: int = 0
    stopped_early: bool = False


def _function_calls(response: Any) -> list:
    """Return the function calls in a Gemini response, or [] if none.

    Reads ``response.candidates[0].content.parts[*].function_call`` directly
    rather than relying on the SDK's own ``response.function_calls``
    convenience property, so this also works against the plain fake response
    objects used in manual verification (which mimic the attribute shape but
    aren't real ``GenerateContentResponse`` instances).
    """
    candidates = getattr(response, "candidates", None)
    if not candidates:
        return []
    content = candidates[0].content
    if not content or not content.parts:
        return []
    return [part.function_call for part in content.parts if part.function_call is not None]


def _model_turn(response: Any) -> Any:
    """Echo the model's own content (the turn that requested tool calls)
    back into ``contents`` verbatim, so the next call sees exactly what it
    said, including the function_call parts.
    """
    return response.candidates[0].content


def _tool_result_turn(name: str, result: dict) -> Any:
    """Build a contents entry carrying a tool's result back to the model.

    Per the google-genai SDK (see Models._generate_content's handling of
    automatic function calling in models.py), function response parts are
    wrapped in a Content with role="user" — there is no separate "function"
    or "tool" role in the Content.role contract (it only accepts "user" or
    "model").
    """
    from google.genai import types  # type: ignore

    return types.Content(
        role="user",
        parts=[types.Part.from_function_response(name=name, response=result)],
    )


def _current_time_notice() -> str:
    """Build the per-turn "what time is it right now" notice.

    The SYSTEM_PROMPT is a module-level constant built once at import time,
    so baking today's date into it would be wrong on every subsequent day.
    Instead this is computed fresh for each turn and injected into
    ``contents`` here. Always UTC, and says so explicitly, so the model
    never silently assumes the viewer's local timezone when resolving
    relative-time phrases like "last night" or "today".
    """
    now = datetime.now(timezone.utc)
    return (
        "[Current date/time: "
        f"{now.strftime('%Y-%m-%d %H:%M:%S')} UTC. "
        "Use this to resolve relative time references like 'today', "
        "'last night', or 'this week', and state the absolute date range "
        "you are reporting on.]"
    )


def _build_contents(history: Sequence[ChatTurn], user_message: str) -> list:
    """Turn prior chat history plus the new user message into the initial
    ``contents`` list for the first model call of this turn.

    The system prompt is NOT included here — the client attaches it via
    ``config.system_instruction`` (Task 4), so prepending it into contents
    would duplicate it. The current-time notice IS included here (as opposed
    to the static SYSTEM_PROMPT) precisely because it must be fresh per turn.
    """
    from google.genai import types  # type: ignore

    contents: list = []
    for turn in history:
        role = "user" if turn.role == "user" else "model"
        contents.append(types.Content(role=role, parts=[types.Part.from_text(text=turn.content)]))
    contents.append(
        types.Content(
            role="user",
            parts=[
                types.Part.from_text(text=_current_time_notice()),
                types.Part.from_text(text=user_message),
            ],
        )
    )
    return contents


async def run_turn(*, client, spend, ctx: ToolContext, history, user_message: str) -> AssistantResult:
    """Run one user turn to completion.

    Bounded at MAX_ITERATIONS for both cost and latency. Every iteration is
    charged against the spend cap — a five-iteration turn costs roughly five
    times a single chat turn, and a cap that only sees the opening call is
    not a cap.
    """
    contents = _build_contents(history, user_message)
    proposal_ids: list[uuid.UUID] = []
    navigate: str | None = None
    turns = 0
    remaining_calls = MAX_TOOL_CALLS
    deadline = time.monotonic() + TURN_SECONDS
    seen: dict[str, int] = {}
    tools = declarations_for(getattr(ctx, "user", None))

    def _stop(text: str) -> AssistantResult:
        return AssistantResult(
            text=text, proposal_ids=proposal_ids, navigate=navigate,
            turns=turns, stopped_early=True,
        )

    while turns < MAX_ITERATIONS:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _stop("I ran out of time for this request. Could you narrow it down?")
        if not await spend.try_charge(ctx.org_id, APPROX_COST_PER_TURN_USD, site_id=None):
            raise SpendCapReached()

        turns += 1
        try:
            response = await asyncio.wait_for(
                client.generate(contents=contents, tools=tools), timeout=remaining
            )
        except asyncio.TimeoutError:
            return _stop("I ran out of time for this request. Could you narrow it down?")
        calls = _function_calls(response)
        if not calls:
            text = (response.text or "").strip()
            if not text:
                # The model returned no tool calls and no text. This is a
                # transient blip, not an unavailable-Gemini condition, so we
                # must NOT raise RuntimeError here — that maps to 503 and
                # would wrongly swap the whole home page to the fallback
                # dashboard over one empty reply.
                text = (
                    "I wasn't able to produce an answer that time. "
                    "Could you try rephrasing your question?"
                )
            return AssistantResult(
                text=text,
                proposal_ids=proposal_ids,
                navigate=navigate,
                turns=turns,
                stopped_early=False,
            )

        if len(calls) > remaining_calls:
            break  # Reject the entire batch before executing any part of it.
        remaining_calls -= len(calls)
        contents.append(_model_turn(response))
        for call in calls:
            args = dict(call.args or {})
            key = guardrails.call_key(call.name, args)
            seen[key] = seen.get(key, 0) + 1
            if seen[key] > guardrails.MAX_REPEATS:
                # Stuck asking the same thing: stop paying for it.
                return _stop(
                    "I kept repeating the same step without getting further. "
                    "Could you rephrase or narrow the request?"
                )
            if seen[key] > 1:
                result = {"error": "Same call already made this turn; use its earlier result."}
            elif time.monotonic() >= deadline:
                # Not cancelled mid-flight: a cancelled query can leave the
                # request's DB session unusable. Calls just stop starting.
                result = {"error": "Out of time for this turn; tool not run."}
            else:
                result = await dispatch(call.name, args, ctx)
            if "proposal_id" in result:
                proposal_ids.append(uuid.UUID(result["proposal_id"]))
            if "navigate" in result:
                navigate = result["navigate"]
            contents.append(_tool_result_turn(call.name, guardrails.bound_result(result)))

    # Hit the bound. Say so rather than implying the answer is complete —
    # this is a security product, and a conclusive-sounding but unfinished
    # answer is worse than an honest admission of failure.
    return _stop(
        "I stopped after several steps without finishing. "
        "Could you narrow the question?"
    )
