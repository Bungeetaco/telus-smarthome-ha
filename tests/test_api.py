"""Tests for the integration's API client (api.py): the 401/403 refresh-and-retry
path and the login status split. Stdlib unittest + aiohttp only, no Home
Assistant: api.py and const.py are loaded by path under a stub package, because
the real package __init__ imports homeassistant. The host has no aiohttp, so
run it in the bridge test image:

    docker run --rm --network none -v $PWD:/w:ro -w /w gst_bridge-test python3 -m unittest discover -s tests
"""
import importlib.util
import json
import pathlib
import sys
import types
import unittest
from unittest.mock import AsyncMock

from multidict import CIMultiDict

_PKG = pathlib.Path(__file__).resolve().parent.parent / (
    "custom_components/telus_smarthome_plus"
)


def _load(name):
    spec = importlib.util.spec_from_file_location(
        f"telus_stub.{name}", _PKG / f"{name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


sys.modules["telus_stub"] = types.ModuleType("telus_stub")
sys.modules["telus_stub"].__path__ = []
_load("const")
api = _load("api")


class _Resp:
    def __init__(self, status, body="", headers=()):
        self.status = status
        self._text = body if isinstance(body, str) else json.dumps(body)
        self.headers = CIMultiDict(headers)

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    """Answers each request with the next scripted response; records the calls."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, *, headers=None, **kwargs):
        self.calls.append((method, url, dict(headers or {})))
        return self.responses.pop(0)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)


_TOKEN = {"returnCode": 0, "data": {"accessToken": "new", "refreshToken": "r2"}}


def _client(*responses):
    session = _Session(*responses)
    client = api.TelusSmartHomeApi(
        session, username="u", password="p",
        access_token="old", refresh_token="r1", household_id="hh",
    )
    return client, session


class RequestRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_403_refreshes_once_and_retries_with_the_new_bearer(self):
        client, session = _client(_Resp(403), _Resp(200, _TOKEN), _Resp(200, {"ok": 1}))
        # Callers pass headers that already carry the (now stale) bearer.
        data = await client._request(
            "GET", "/x", headers=client._base_headers(with_household=True)
        )
        self.assertEqual(data, {"ok": 1})
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(session.calls[0][2]["Authorization"], "Bearer old")
        self.assertTrue(session.calls[1][1].endswith(api.PATH_ACR_REFRESH))
        self.assertEqual(session.calls[2][2]["Authorization"], "Bearer new")
        self.assertEqual(session.calls[2][2]["x-unified-household-id"], "hh")

    async def test_second_403_is_an_api_error_without_a_second_refresh(self):
        client, session = _client(_Resp(403), _Resp(200, _TOKEN), _Resp(403))
        with self.assertRaises(api.TelusApiError):
            await client._request("GET", "/x")
        self.assertEqual(len(session.calls), 3)

    async def test_nonzero_return_code_on_200_is_an_api_error(self):
        client, _ = _client(_Resp(200, {"returnCode": 17100}))
        with self.assertRaises(api.TelusApiError):
            await client._request("GET", "/x")

    async def test_failed_refresh_falls_back_to_login(self):
        client, _ = _client(_Resp(500))
        client.async_login = AsyncMock()
        await client.refresh_access_token()
        client.async_login.assert_awaited_once()

    async def test_timeout_is_an_api_error(self):
        client, session = _client()
        session.request = lambda *a, **k: (_ for _ in ()).throw(TimeoutError())
        with self.assertRaises(api.TelusApiError):
            await client._request("GET", "/x")

    async def test_token_response_without_a_token_keeps_the_old_one(self):
        client, _ = _client()
        for payload in ({"returnCode": 0, "body": {}}, ["x"], {"body": "x"}):
            with self.assertRaises(api.TelusAuthError):
                client._store_token(payload)
        self.assertEqual(client.tokens["access_token"], "old")


class LoginStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_outage_is_not_a_credential_error(self):
        for status in (429, 500, 503):
            client, _ = _client(_Resp(status))
            with self.assertRaises(api.TelusApiError):
                await client._post_credentials("https://login.invalid/x")

    async def test_rejected_credentials_are_an_auth_error(self):
        for status in (400, 401, 403, 404, 423):
            client, _ = _client(_Resp(status))
            with self.assertRaises(api.TelusAuthError):
                await client._post_credentials("https://login.invalid/x")

    async def test_a_rejected_password_is_never_sent_again(self):
        client, session = _client(_Resp(200, {"loginUrl": "https://login.invalid/x"}), _Resp(401))
        for _ in range(2):
            with self.assertRaises(api.TelusAuthError):
                await client.async_login()
        self.assertEqual(len(session.calls), 2)
        # ... and nothing else is sent either: no 401 + refresh POST per call.
        with self.assertRaises(api.TelusAuthError):
            await client._request("GET", "/x")
        self.assertEqual(len(session.calls), 2)

    async def test_gateway_outage_backs_off_the_next_login(self):
        self.addCleanup(api._LOGIN_RETRY_AT.clear)
        url = _Resp(200, {"loginUrl": "https://login.invalid/x"})
        for failing in (
            (url, _Resp(429)),                                        # credentials POST
            (url, _Resp(200, headers=[("Set-Cookie", "a=1")]), _Resp(503)),  # acr/token
            (_Resp(503),),                                            # acr/idpurl
        ):
            api._LOGIN_RETRY_AT.clear()
            client, session = _client(*failing)
            for _ in range(2):
                with self.assertRaises(api.TelusApiError):
                    await client.async_login()
            self.assertEqual(len(session.calls), len(failing))
            # A setup retry builds a new client; the pause must outlive it.
            retry, retry_session = _client()
            with self.assertRaises(api.TelusApiError):
                await retry.async_login()
            self.assertEqual(retry_session.calls, [])

    async def test_timeout_on_the_credentials_post_backs_off_too(self):
        self.addCleanup(api._LOGIN_RETRY_AT.clear)
        client, session = _client(_Resp(200, {"loginUrl": "https://login.invalid/x"}))
        session.post = lambda *a, **k: (_ for _ in ()).throw(TimeoutError())
        for _ in range(2):
            with self.assertRaises(api.TelusApiError):
                await client.async_login()
        self.assertEqual(len(session.calls), 1)

    async def test_cookies_come_back_as_one_header(self):
        client, _ = _client(
            _Resp(200, headers=[("Set-Cookie", "a=1; Path=/"), ("Set-Cookie", "b=2")])
        )
        self.assertEqual(
            await client._post_credentials("https://login.invalid/x"), "a=1; b=2"
        )


if __name__ == "__main__":
    unittest.main()
