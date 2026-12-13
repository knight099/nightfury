"""get_db must commit before the response is sent.

FastAPI runs the exit code of a ``yield`` dependency after the response by
default (``scope="request"``), so a client could get a 200 for a write that
was not yet durable, or that then failed to commit. Every use of get_db is
``Depends(get_db, scope="function")``: the commit runs when the endpoint
returns, before the response goes out, and a failed commit becomes a 500.
"""

from fastapi import Depends, FastAPI
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.main import app


def _walk(dependant, seen):
    for dep in dependant.dependencies:
        if dep.call is get_db:
            seen.append(dep.scope)
        _walk(dep, seen)


def _routes(routes):
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from _routes(inner.routes)
        else:
            yield route


def test_every_route_uses_function_scoped_get_db():
    scopes: list = []
    routes = 0
    for route in _routes(app.routes):
        if isinstance(route, (APIRoute, APIWebSocketRoute)):
            before = len(scopes)
            _walk(route.dependant, scopes)
            routes += len(scopes) > before
    assert routes > 50
    assert set(scopes) == {"function"}, "a route uses get_db without scope='function'"


def test_function_scope_exits_before_the_response():
    order: list[str] = []

    async def dep():
        yield None
        order.append("commit")

    probe = FastAPI()

    @probe.middleware("http")
    async def mark(request, call_next):
        response = await call_next(request)
        order.append("response")
        return response

    @probe.get("/w")
    async def write(_=Depends(dep, scope="function")):
        return {}

    TestClient(probe).get("/w")
    assert order == ["commit", "response"]
