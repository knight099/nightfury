"""Journeys: correlate events across physically adjacent cameras.

Given a seed event on camera A, walk the operator-drawn adjacency graph and
collect events on connected cameras that happened shortly afterwards. The
result reads like a path through the building.

**What this is not.** It is not person re-identification. There are no
appearance embeddings, no biometrics, no visual matching of any kind — only
"these two cameras are joined by a hallway, and something happened on one and
then the other within a few minutes". That is a *probabilistic correlation*,
never an identity claim, and every string this module produces is written to
say so. Appearance-based matching across cameras is a separate, opt-in
feature (`services/reid.py`); journeys stay independent of it.

Computed on demand — no background job, no materialised table. Revisit only
if this becomes a measured performance problem, not a suspected one.
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.camera import Camera
from app.models.camera_connection import CameraConnection
from app.models.event import Event

# How long after an event on camera A we still consider an event on an
# adjacent camera B to plausibly be the same visitor. Roughly the time to walk
# across a building. A starting guess, not a validated constant — worth tuning
# against real pilot data.
DEFAULT_WINDOW = timedelta(minutes=10)

# Bounds the traversal so one seed cannot walk an entire mall.
MAX_CHAIN = 5


@dataclass
class JourneyStep:
    camera_id: uuid.UUID
    camera_name: str
    event_id: uuid.UUID
    timestamp: datetime
    event_type: str
    severity: str
    # The operator's label for the connection walked to reach this step
    # ("Back hallway"), when they gave it one.
    via: str | None = None
    # Clothing similarity to the previous step (re-identification on), else None.
    appearance_score: float | None = None
    is_seed: bool = False


@dataclass
class Journey:
    seed_event_id: uuid.UUID
    steps: list[JourneyStep] = field(default_factory=list)
    summary: str = ""

    @property
    def has_journey(self) -> bool:
        # One step is just the seed event — not a journey. Most events will
        # correlate with nothing, and that is a normal outcome, not an error.
        return len(self.steps) > 1


async def _adjacency(db: AsyncSession, site_id: uuid.UUID) -> dict[uuid.UUID, list[tuple[uuid.UUID, str | None]]]:
    """Undirected adjacency map for one site: camera -> [(neighbour, label)]."""
    rows = (
        (
            await db.execute(
                select(CameraConnection).where(CameraConnection.site_id == site_id)
            )
        )
        .scalars()
        .all()
    )
    graph: dict[uuid.UUID, list[tuple[uuid.UUID, str | None]]] = {}
    for conn in rows:
        graph.setdefault(conn.camera_a_id, []).append((conn.camera_b_id, conn.label))
        graph.setdefault(conn.camera_b_id, []).append((conn.camera_a_id, conn.label))
    return graph


def _summarise(steps: list[JourneyStep]) -> str:
    """A templated sentence — deliberately not LLM-generated.

    The wording carries the epistemic status of the whole feature, so it is
    fixed text rather than something a model could restate as a certainty.
    """
    if len(steps) < 2:
        return ""
    first, last = steps[0], steps[-1]
    minutes = max(0, int((last.timestamp - first.timestamp).total_seconds() // 60))
    names = " → ".join(s.camera_name for s in steps)
    cameras = len({s.camera_id for s in steps})
    if any(s.appearance_score is not None for s in steps):
        how = "camera adjacency, timing and clothing similarity"
    else:
        how = "camera adjacency and timing"
    return (
        f"{len(steps)} sightings on {cameras} connected cameras over {minutes} min: {names}. "
        f"Linked by {how}, so this may or may not be the same person."
    )


# Event types that are about a person. A journey only links events about the
# same kind of thing: a person's path must not turn into a car's or a cat's.
PERSON_TYPES = {
    "person", "intrusion", "loitering", "person_down", "crowd_spike", "tailgating",
    "step_skipped", "step_timeout", "sequence_completed", "fight", "theft",
}

# A camera may appear twice in a journey (someone walks 1 -> 2 -> 3 -> 2 -> 1),
# but only after this long away from it. Shorter returns are what one person
# standing where two views overlap looks like, and would turn into a fake
# back-and-forth path.
MIN_RETURN = timedelta(seconds=60)

CANDIDATES_PER_STEP = 25


def family(event: Event) -> str:
    """What the event is about: "person", "vehicle", "animal" or its own type."""
    if event.event_type in PERSON_TYPES:
        return "person"
    if event.event_type in ("vehicle", "animal"):
        return event.event_type
    labels = {b.get("label") for b in (event.bounding_boxes or []) if isinstance(b, dict)}
    if "person" in labels:
        return "person"
    if labels & {"car", "truck", "bus", "motorcycle", "vehicle"}:
        return "vehicle"
    return event.event_type


async def _sightings(db: AsyncSession, event_ids) -> dict[uuid.UUID, list]:
    """Appearance vectors per event, when the org has re-identification on."""
    from app.models.person_sighting import PersonSighting

    ids = list(event_ids)
    if not ids:
        return {}
    out: dict[uuid.UUID, list] = {}
    for s in (await db.execute(select(PersonSighting).where(PersonSighting.event_id.in_(ids)))).scalars():
        out.setdefault(s.event_id, []).append(s)
    return out


def _similarity(a: list, b: list) -> tuple[float, str] | None:
    """Best cosine between any person in ``a`` and any in ``b`` (same
    descriptor), with the descriptor it was measured with."""
    from app.services.reid import cosine

    best = None
    for x in a:
        for y in b:
            if x.model == y.model:
                score = cosine(x.embedding, y.embedding)
                if best is None or score > best[0]:
                    best = (score, x.model)
    return best


async def build_journey(
    db: AsyncSession,
    seed: Event,
    window: timedelta = DEFAULT_WINDOW,
    max_chain: int = MAX_CHAIN,
    min_score: float | None = None,
) -> Journey:
    """The path through ``seed``: walked backwards to where it probably came
    from, then forwards to where it went, across operator-drawn connections.

    Each step goes to a connected camera with an event about the same kind of
    thing within ``window`` of the previous step; the closest in time wins.
    When both events carry appearance vectors (re-identification on), a
    candidate scoring below its descriptor's ``rule_out`` (or ``min_score``
    when given) is skipped as clearly somebody else. ``max_chain`` bounds the
    whole path, seed included.
    """
    from app.services.reid import thresholds

    graph = await _adjacency(db, seed.site_id)
    names = dict(
        (await db.execute(select(Camera.id, Camera.name).where(Camera.site_id == seed.site_id))).all()
    )

    def step(e: Event, via: str | None = None, score: float | None = None, is_seed: bool = False) -> JourneyStep:
        return JourneyStep(
            camera_id=e.camera_id, camera_name=names.get(e.camera_id, "Unknown camera"),
            event_id=e.id, timestamp=e.timestamp, event_type=e.event_type, severity=e.severity,
            via=via, appearance_score=score, is_seed=is_seed,
        )

    journey = Journey(seed_event_id=seed.id)
    seed_step = step(seed, is_seed=True)
    if not graph:
        journey.steps = [seed_step]
        return journey

    kind = family(seed)
    used: set[uuid.UUID] = {seed.id}
    vectors = await _sightings(db, [seed.id])

    async def walk(forward: bool, budget: int) -> list[JourneyStep]:
        out: list[JourneyStep] = []
        # Times each camera was seen on this side of the walk, for MIN_RETURN.
        seen_at: dict[uuid.UUID, list[datetime]] = {seed.camera_id: [seed.timestamp]}
        cur = seed
        while len(out) < budget:
            neighbours = dict(graph.get(cur.camera_id, []))
            if not neighbours:
                break
            if forward:
                when = (Event.timestamp > cur.timestamp, Event.timestamp <= cur.timestamp + window)
                order = Event.timestamp
            else:
                when = (Event.timestamp < cur.timestamp, Event.timestamp >= cur.timestamp - window)
                order = Event.timestamp.desc()
            rows = (await db.execute(
                select(Event)
                .where(Event.camera_id.in_(list(neighbours)), Event.id.notin_(used), *when)
                .order_by(order)
                .limit(CANDIDATES_PER_STEP)
            )).scalars().all()
            candidates = []
            for e in rows:
                if family(e) != kind:
                    continue
                last = seen_at.get(e.camera_id)
                if last and min(abs(e.timestamp - t) for t in last) < MIN_RETURN:
                    continue
                candidates.append(e)
            if not candidates:
                break
            vectors.update(await _sightings(db, [e.id for e in candidates if e.id not in vectors]))
            here = vectors.get(cur.id)
            chosen, chosen_score = None, None
            if here:
                scored = []
                for e in candidates:
                    there = vectors.get(e.id)
                    sim = _similarity(here, there) if there else None
                    score = sim[0] if sim else None
                    # Ruled out only when clearly somebody else: the same
                    # person, turned round or under other light, scores well
                    # under the match threshold on real footage.
                    floor = min_score if min_score is not None else (thresholds(sim[1]).rule_out if sim else 0)
                    if score is not None and score < floor:
                        continue
                    scored.append((e, score))
                # Appearance only rules people out; the next sighting in time
                # still wins, or a better-lit camera further on would make the
                # walk skip the one in between.
                if scored:
                    chosen, chosen_score = scored[0]
            else:
                chosen = candidates[0]
            if chosen is None:
                break
            out.append(step(chosen, via=neighbours.get(chosen.camera_id), score=chosen_score))
            used.add(chosen.id)
            seen_at.setdefault(chosen.camera_id, []).append(chosen.timestamp)
            cur = chosen
        return out

    budget = max(0, max_chain - 1)
    after = await walk(True, budget)
    before = await walk(False, budget - len(after))
    # ``via`` and the score describe the link between a step and the one
    # before it in time. Walking backwards found them on the earlier event,
    # so shift them one place later.
    before.reverse()
    links = [(s.via, s.appearance_score) for s in before]
    if before:
        for i in range(len(before) - 1):
            before[i + 1].via, before[i + 1].appearance_score = links[i]
        seed_step.via, seed_step.appearance_score = links[-1]
        before[0].via, before[0].appearance_score = None, None
    journey.steps = before + [seed_step] + after
    journey.summary = _summarise(journey.steps)
    return journey


def normalise_pair(a: uuid.UUID, b: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """Order a camera pair so (A,B) and (B,A) store as the same row."""
    return (a, b) if str(a) < str(b) else (b, a)


async def connections_for_site(db: AsyncSession, site_id: uuid.UUID) -> list[CameraConnection]:
    return list(
        (
            await db.execute(
                select(CameraConnection)
                .where(CameraConnection.site_id == site_id)
                .order_by(CameraConnection.created_at)
            )
        )
        .scalars()
        .all()
    )
