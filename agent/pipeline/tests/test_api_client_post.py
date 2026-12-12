import asyncio

import httpx

from api_client import PROTOCOL_HEADER, PROTOCOL_VERSION, ApiClient


def _client_with(status: int):
    seen = {}

    def handler(request: httpx.Request):
        seen["protocol"] = request.headers.get(PROTOCOL_HEADER)
        return httpx.Response(status, json={})

    api = ApiClient()
    api.client = httpx.AsyncClient(
        base_url="http://backend", headers=api.headers, transport=httpx.MockTransport(handler)
    )
    return api, seen


def test_post_event_outcomes():
    for status, expected in [(201, "sent"), (200, "sent"), (422, "rejected"), (404, "rejected"),
                             (426, "retry"), (429, "retry"), (401, "retry"), (503, "retry")]:
        api, seen = _client_with(status)
        assert asyncio.run(api.post_event({"camera_id": "c"})) == expected, status
        assert seen["protocol"] == PROTOCOL_VERSION
