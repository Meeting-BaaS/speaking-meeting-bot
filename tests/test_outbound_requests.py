"""Outbound requests built from caller input stay on the host they were meant for."""

import asyncio
import os
from types import SimpleNamespace
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestServer

from app.peer_forwarding import forward_scoped_request, peer_path
from utils.url import weather_lookup_url


def test_peer_path_encodes_each_segment_and_refuses_dot_segments():
    assert peer_path("/bots/b1/usage") == "/bots/b1/usage"
    assert peer_path("/bots/a?b#c/usage") == "/bots/a%3Fb%23c/usage"
    assert peer_path("/bots/a%2Fb") == "/bots/a%252Fb"
    assert peer_path("/bots/../admin") is None
    assert peer_path("/bots/./x") is None
    assert peer_path("/bots//x") is None
    assert peer_path("bots/x") is None


def _peer_env(port: int) -> dict:
    return {
        "POD_NAME": "speaking-bot-0",
        "SPEAKING_REPLICAS": "2",
        "SPEAKING_PEER_URL_TEMPLATE": f"http://127.0.0.1:{port}/peer{{ordinal}}",
    }


def test_peer_requests_keep_the_bot_id_in_one_segment_and_do_not_follow_redirects():
    async def scenario():
        seen = []

        async def bot(request):
            seen.append(request.match_info["bot_id"])
            return web.json_response({"ok": True})

        async def anything(request):
            seen.append(f"other:{request.path}")
            return web.json_response({"ok": False})

        async def redirect(request):
            seen.append("redirect")
            raise web.HTTPFound("/peer1/bots/elsewhere/usage")

        app = web.Application()
        app.router.add_get("/peer1/bots/moved/usage", redirect)
        app.router.add_get("/peer1/bots/{bot_id}/usage", bot)
        app.router.add_route("*", "/{tail:.*}", anything)
        request = SimpleNamespace(headers={}, state=SimpleNamespace(api_key="k"))
        async with TestServer(app) as server:
            with mock.patch.dict(os.environ, _peer_env(server.port)):
                answer = await forward_scoped_request("GET", "/bots/a?b/usage", None, request)
                assert answer.status_code == 200
                assert seen == ["a?b"]
                seen.clear()

                # A dot segment is never sent: it would land on another route.
                assert await forward_scoped_request("GET", "/bots/../usage", None, request) is None
                assert seen == []

                moved = await forward_scoped_request("GET", "/bots/moved/usage", None, request)
                # Relayed as an unreadable answer, not followed to the new location.
                assert moved.status_code == 502
                assert seen == ["redirect"]

    asyncio.run(scenario())


def test_sidecar_config_fetch_does_not_follow_redirects():
    from app import sidecar_worker

    async def scenario():
        hits = []

        async def moved(request):
            hits.append("moved")
            raise web.HTTPFound("/elsewhere")

        async def elsewhere(request):
            hits.append(request.headers.get("Authorization"))
            return web.json_response({"client_id": "x"})

        app = web.Application()
        app.router.add_get("/sidecar-config/x", moved)
        app.router.add_get("/elsewhere", elsewhere)
        async with TestServer(app) as server:
            url = str(server.make_url("/sidecar-config/x"))
            assert await sidecar_worker._fetch(url, "tok") is None
        assert hits == ["moved"]

    asyncio.run(scenario())


def test_weather_location_is_one_encoded_path_segment():
    assert weather_lookup_url("Paris", metric=True) == (
        "https://wttr.in/Paris?format=%t+%C&m"
    )
    assert weather_lookup_url("New York", metric=False) == (
        "https://wttr.in/New%20York?format=%t+%C&u"
    )
    url = weather_lookup_url("../x@evil.example/?a#b", metric=True)
    assert url.startswith("https://wttr.in/..%2Fx%40evil.example%2F%3Fa%23b?")
