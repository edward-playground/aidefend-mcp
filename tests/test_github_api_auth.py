"""GitHub API authentication for the latest-commit lookup.

Anonymous api.github.com requests share a 60/hour limit per IP address, which
shared CI runners and office networks exhaust. GITHUB_TOKEN raises that limit
and must reach api.github.com only.
"""

import logging

import httpx
import pytest
from pydantic import SecretStr

import app.sync as sync_module
from app.config import Settings, settings

pytestmark = pytest.mark.unit

COMMIT_SHA = "0123456789abcdef0123456789abcdef01234567"


class _FakeAsyncClient:
    def __init__(self, response):
        self.response = response
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        return self.response


def _response(status: int, *, json_body=None, headers=None) -> httpx.Response:
    request = httpx.Request("GET", "https://api.github.com/repos/o/r/commits/main")
    return httpx.Response(status, json=json_body, headers=headers, request=request)


@pytest.fixture
def github_source(monkeypatch):
    monkeypatch.setattr(settings, "LOCAL_FRAMEWORK_PATH", None)
    monkeypatch.setattr(settings, "GITHUB_TOKEN", None)


def _install_client(monkeypatch, response) -> _FakeAsyncClient:
    client = _FakeAsyncClient(response)
    monkeypatch.setattr(sync_module.httpx, "AsyncClient", lambda *_a, **_k: client)
    return client


@pytest.mark.asyncio
async def test_commit_lookup_is_anonymous_without_token(github_source, monkeypatch):
    client = _install_client(monkeypatch, _response(200, json_body={"sha": COMMIT_SHA}))

    assert await sync_module.fetch_latest_commit_sha() == COMMIT_SHA

    url, kwargs = client.requests[0]
    assert url.startswith("https://api.github.com/")
    assert "Authorization" not in kwargs["headers"]


@pytest.mark.asyncio
async def test_commit_lookup_sends_configured_token(github_source, monkeypatch):
    monkeypatch.setattr(settings, "GITHUB_TOKEN", SecretStr("  ghs_example  "))
    client = _install_client(monkeypatch, _response(200, json_body={"sha": COMMIT_SHA}))

    assert await sync_module.fetch_latest_commit_sha() == COMMIT_SHA

    url, kwargs = client.requests[0]
    assert url.startswith("https://api.github.com/")
    assert kwargs["headers"]["Authorization"] == "Bearer ghs_example"


@pytest.mark.asyncio
async def test_blank_token_is_treated_as_unset(github_source, monkeypatch):
    monkeypatch.setattr(settings, "GITHUB_TOKEN", SecretStr("   "))
    client = _install_client(monkeypatch, _response(200, json_body={"sha": COMMIT_SHA}))

    assert await sync_module.fetch_latest_commit_sha() == COMMIT_SHA

    assert "Authorization" not in client.requests[0][1]["headers"]


@pytest.mark.asyncio
async def test_raw_downloads_never_receive_the_token(github_source, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "GITHUB_TOKEN", SecretStr("ghs_example"))
    monkeypatch.setattr(settings, "RAW_PATH", tmp_path)
    monkeypatch.setattr(sync_module, "set_secure_file_permissions", lambda _path: None)
    request = httpx.Request("GET", "https://raw.githubusercontent.com/o/r/sha/main.js")
    client = _install_client(
        monkeypatch, httpx.Response(200, content=b"export {};", request=request)
    )

    assert await sync_module.download_manifest_file(COMMIT_SHA) is not None
    assert await sync_module.download_intro_file(COMMIT_SHA) is not None

    for url, kwargs in client.requests:
        assert url.startswith("https://raw.githubusercontent.com/")
        assert "Authorization" not in kwargs.get("headers", {})


@pytest.mark.asyncio
async def test_anonymous_rate_limit_suggests_token(github_source, monkeypatch, caplog):
    _install_client(
        monkeypatch,
        _response(
            403,
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1764543600"},
        ),
    )

    with caplog.at_level(logging.ERROR, logger=sync_module.logger.name):
        assert await sync_module.fetch_latest_commit_sha() is None

    assert "Set GITHUB_TOKEN" in caplog.text
    assert "1764543600" in caplog.text


@pytest.mark.asyncio
async def test_rejected_token_is_reported_without_leaking_it(
    github_source, monkeypatch, caplog
):
    monkeypatch.setattr(settings, "GITHUB_TOKEN", SecretStr("ghs_should_not_leak"))
    _install_client(monkeypatch, _response(401))

    with caplog.at_level(logging.DEBUG):
        assert await sync_module.fetch_latest_commit_sha() is None

    assert "GITHUB_TOKEN was rejected" in caplog.text
    assert "ghs_should_not_leak" not in caplog.text


def test_token_is_loaded_from_environment_and_masked(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_from_env")

    loaded = Settings(_env_file=None)

    assert loaded.GITHUB_TOKEN is not None
    assert loaded.GITHUB_TOKEN.get_secret_value() == "ghs_from_env"
    assert "ghs_from_env" not in repr(loaded)
