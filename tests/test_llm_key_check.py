import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestServer

from utils import llm_key_check


class LlmKeyRejectedTest(unittest.IsolatedAsyncioTestCase):
    async def _probe(self, status: int, key: str = "a-key\n") -> tuple[bool, list[str]]:
        seen: list[str] = []

        async def models(request: web.Request) -> web.Response:
            seen.append(request.headers["Authorization"])
            return web.Response(status=status)

        app = web.Application()
        app.router.add_get("/models", models)
        async with TestServer(app) as server:
            requests = {"openai": (str(server.make_url("/models")), lambda k: {"Authorization": k})}
            with mock.patch.object(llm_key_check, "_MODELS_REQUESTS", requests):
                return await llm_key_check.llm_key_rejected("openai", key), seen

    async def test_only_a_401_rejects_and_the_key_is_sent_stripped(self) -> None:
        self.assertEqual(await self._probe(401), (True, ["a-key"]))
        for status in (200, 403, 429, 500):
            self.assertFalse((await self._probe(status))[0])

    async def test_unreachable_provider_unknown_provider_and_blank_key_pass(self) -> None:
        requests = {"openai": ("http://127.0.0.1:1/models", lambda k: {"Authorization": k})}
        with mock.patch.object(llm_key_check, "_MODELS_REQUESTS", requests):
            self.assertFalse(await llm_key_check.llm_key_rejected("openai", "a-key"))
            self.assertFalse(await llm_key_check.llm_key_rejected("openai", " "))
        self.assertFalse(await llm_key_check.llm_key_rejected("zai", "a-key"))
