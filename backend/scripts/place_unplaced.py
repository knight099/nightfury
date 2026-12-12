"""After a migration: place cameras that no edge box is analysing.

    python -m scripts.place_unplaced [--dry-run]

Assignments are agent-scoped, so a camera with agent_id NULL is analysed by
nobody. For every org that has such cameras this re-runs the placement
reconciler (sticky, pin-respecting, idempotent; the same one heartbeats and
camera edits run), then prints what is still unplaced and why: no box at the
site, or every box full. Always exits 0: an unplaced camera is a capacity
fact for the customer, not a failed deploy.
"""
import argparse
import asyncio

from sqlalchemy import func, select

from app.core.database import async_session_factory
from app.models.camera import Camera
from app.models.organization import Organization
from app.services.camera_placement import reconcile_site


async def unplaced_by_org(db) -> dict:
    rows = await db.execute(
        select(Camera.org_id, func.count())
        .where(Camera.agent_id.is_(None), Camera.deleted_at.is_(None))
        .group_by(Camera.org_id)
    )
    return dict(rows.all())


async def run(dry_run: bool = False, session_factory=async_session_factory) -> dict:
    async with session_factory() as db:
        before = await unplaced_by_org(db)
        if not before:
            print("place_unplaced: every camera is placed on an edge box")
            return {}
        if not dry_run:
            for org_id in before:
                await reconcile_site(db, org_id)
            await db.commit()
        after = await unplaced_by_org(db)
        names = dict((await db.execute(select(Organization.id, Organization.name))).all())
        for org_id, n in before.items():
            left = after.get(org_id, 0)
            print(f"place_unplaced: {names.get(org_id, org_id)}: {n} unplaced"
                  + ("" if dry_run else f", {n - left} placed, {left} still unplaced"
                     + (" (no edge box with room at their site)" if left else "")))
        return after


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dry-run", action="store_true")
    asyncio.run(run(p.parse_args().dry_run))


if __name__ == "__main__":
    main()
