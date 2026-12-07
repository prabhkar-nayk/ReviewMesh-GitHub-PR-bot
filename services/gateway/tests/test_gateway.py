"""Unit tests for the ReviewMesh Gateway service."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Generator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from gateway import admin as gateway_admin_module
from gateway import app as gateway_app_module
from gateway.config import GatewaySettings
from gateway.security import compute_payload_hash, verify_github_signature

TEST_SECRET = "test-webhook-secret"
TEST_ADMIN_TOKEN = "test-admin-token"


def _sign(body: bytes, secret: str = TEST_SECRET) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _test_settings() -> GatewaySettings:
    return GatewaySettings(
        github_webhook_secret=TEST_SECRET,
        admin_api_token=TEST_ADMIN_TOKEN,
        database_url="postgresql+psycopg://reviewmesh:reviewmesh@localhost:5432/reviewmesh",
        redis_url="redis://localhost:6379/0",
        json_logs=False,
    )


def test_verify_github_signature_valid() -> None:
    body = b'{"action":"opened"}'
    assert verify_github_signature(body, _sign(body), TEST_SECRET) is True


def test_verify_github_signature_invalid_and_missing() -> None:
    body = b'{"action":"opened"}'
    assert verify_github_signature(body, None, TEST_SECRET) is False
    assert verify_github_signature(body, "sha1=abc", TEST_SECRET) is False
    assert verify_github_signature(body, "sha256=wrong", TEST_SECRET) is False


def test_compute_payload_hash() -> None:
    body = b'{"hello":"world"}'
    assert compute_payload_hash(body) == hashlib.sha256(body).hexdigest()


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient, None, None]:
    app = gateway_app_module.app
    app.dependency_overrides[gateway_app_module.get_settings] = _test_settings

    mock_session = AsyncMock()

    async def _fake_db_dep():
        yield mock_session

    app.dependency_overrides[gateway_app_module._db_session_dep] = _fake_db_dep
    app.dependency_overrides[gateway_admin_module.get_settings] = _test_settings
    app.dependency_overrides[gateway_admin_module._db_session_dep] = _fake_db_dep

    mock_redis = MagicMock()
    mock_redis.xadd = AsyncMock(return_value=b"1700000000000-0")
    mock_redis.get = AsyncMock(return_value=None)
    mock_redis.set = AsyncMock(return_value=True)
    mock_redis.delete = AsyncMock(return_value=1)
    mock_redis.ping = AsyncMock(return_value=True)

    monkeypatch.setattr(
        gateway_app_module,
        "update_delivery_status",
        AsyncMock(),
    )
    monkeypatch.setattr(
        gateway_app_module,
        "is_repository_paused",
        AsyncMock(return_value=False),
    )

    with TestClient(app, raise_server_exceptions=True) as test_client:
        app.state.redis = mock_redis
        yield test_client

    app.dependency_overrides.clear()


def test_health_endpoint(client: TestClient) -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "service": "gateway"}


def test_metrics_endpoint(client: TestClient) -> None:
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "reviewmesh_gateway_webhook_requests_total" in resp.text


def test_admin_routes_require_valid_bearer_token(client: TestClient) -> None:
    assert client.post("/admin/pause").status_code == 401
    assert (
        client.post(
            "/admin/pause",
            headers={"Authorization": "Bearer wrong-token"},
        ).status_code
        == 401
    )


def test_admin_global_pause_and_resume(client: TestClient) -> None:
    headers = {"Authorization": f"Bearer {TEST_ADMIN_TOKEN}"}
    pause_resp = client.post("/admin/pause", headers=headers)
    assert pause_resp.status_code == 200
    assert pause_resp.json() == {"global_paused": True}

    resume_resp = client.post("/admin/resume", headers=headers)
    assert resume_resp.status_code == 200
    assert resume_resp.json() == {"global_paused": False}


def test_admin_repo_pause_and_resume(client: TestClient) -> None:
    headers = {"Authorization": f"Bearer {TEST_ADMIN_TOKEN}"}
    mock_result = MagicMock()
    mock_result.first.return_value = SimpleNamespace(
        repository_id=456,
        repository_name="acme/repo",
        pause_state=True,
    )

    async def _fake_db_dep():
        session = AsyncMock()
        session.execute = AsyncMock(return_value=mock_result)
        yield session

    gateway_app_module.app.dependency_overrides[
        gateway_admin_module._db_session_dep
    ] = _fake_db_dep

    resp = client.post("/admin/repositories/456/pause", headers=headers)
    assert resp.status_code == 200
    assert resp.json() == {
        "repository_id": 456,
        "repository_name": "acme/repo",
        "pause_state": True,
    }


def test_admin_replay_run(client: TestClient) -> None:
    headers = {"Authorization": f"Bearer {TEST_ADMIN_TOKEN}"}
    run_id = uuid4()
    fake_run = SimpleNamespace(
        id=run_id,
        repository_id=456,
        pull_request_number=7,
        head_commit_sha="b" * 40,
    )
    fake_repo = SimpleNamespace(
        installation_id=123,
        repository_name="acme/repo",
    )
    mock_result = MagicMock()
    mock_result.first.return_value = (fake_run, fake_repo)

    async def _fake_db_dep():
        session = AsyncMock()
        session.execute = AsyncMock(return_value=mock_result)
        yield session

    gateway_app_module.app.dependency_overrides[
        gateway_admin_module._db_session_dep
    ] = _fake_db_dep

    resp = client.post(f"/admin/runs/{run_id}/replay", headers=headers)
    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "replayed"
    assert data["replay_of_run_id"] == str(run_id)
    assert data["stream_entry_id"] == "1700000000000-0"


def test_webhook_rejects_invalid_signature(client: TestClient) -> None:
    body = json.dumps({"action": "opened"}).encode("utf-8")
    resp = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "11111111-1111-1111-1111-111111111111",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": "sha256=bad",
        },
    )
    assert resp.status_code == 401


def test_webhook_accepts_pr_opened_and_enqueues_to_jobs_stream(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gateway_app_module,
        "record_webhook_delivery",
        AsyncMock(return_value=True),
    )
    payload = {
        "action": "opened",
        "sender": {"login": "alice", "type": "User"},
        "installation": {"id": 123},
        "repository": {"id": 456, "full_name": "acme/repo"},
        "pull_request": {
            "number": 7,
            "draft": False,
            "user": {"login": "alice", "type": "User"},
            "head": {"sha": "a" * 40},
        },
    }
    body = json.dumps(payload).encode("utf-8")
    resp = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "22222222-2222-2222-2222-222222222222",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "accepted"
    assert data["delivery_id"] == "22222222-2222-2222-2222-222222222222"
    assert data["stream_entry_id"] == "1700000000000-0"

    xadd_call = gateway_app_module.app.state.redis.xadd.await_args
    assert xadd_call.kwargs["name"] == "reviewmesh:jobs"
    fields = xadd_call.kwargs["fields"]
    assert fields["delivery_id"] == "22222222-2222-2222-2222-222222222222"
    assert fields["installation_id"] == "123"
    assert fields["repo"] == "acme/repo"
    assert fields["pr_number"] == "7"
    assert fields["head_sha"] == "a" * 40
    assert fields["trace_id"] == data["trace_id"]


def test_webhook_deduplicates_repeat_delivery(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gateway_app_module,
        "record_webhook_delivery",
        AsyncMock(return_value=False),
    )
    body = json.dumps({"action": "opened"}).encode("utf-8")
    resp = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "33333333-3333-3333-3333-333333333333",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "duplicate"


def test_webhook_ignores_non_trigger_pr_action(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gateway_app_module,
        "record_webhook_delivery",
        AsyncMock(return_value=True),
    )
    body = json.dumps({"action": "labeled"}).encode("utf-8")
    resp = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "44444444-4444-4444-4444-444444444444",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "ignored"
    assert resp.json()["reason"] == "unsupported_action"


def test_webhook_ignores_draft_pr(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gateway_app_module,
        "record_webhook_delivery",
        AsyncMock(return_value=True),
    )
    payload = {
        "action": "opened",
        "sender": {"login": "alice", "type": "User"},
        "pull_request": {"number": 8, "draft": True},
    }
    body = json.dumps(payload).encode("utf-8")
    resp = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "55555555-5555-5555-5555-555555555555",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "ignored"
    assert resp.json()["reason"] == "draft_pr"


def test_webhook_ignores_bot_author(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gateway_app_module,
        "record_webhook_delivery",
        AsyncMock(return_value=True),
    )
    payload = {
        "action": "opened",
        "sender": {"login": "dependabot[bot]", "type": "Bot"},
        "pull_request": {"number": 9, "draft": False},
    }
    body = json.dumps(payload).encode("utf-8")
    resp = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "66666666-6666-6666-6666-666666666666",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "ignored"
    assert resp.json()["reason"] == "bot_author"


def test_webhook_respects_global_pause_in_redis(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gateway_app_module,
        "record_webhook_delivery",
        AsyncMock(return_value=True),
    )
    gateway_app_module.app.state.redis.get = AsyncMock(return_value=b"true")

    payload = {
        "action": "opened",
        "sender": {"login": "alice", "type": "User"},
        "repository": {"id": 456, "full_name": "acme/repo"},
        "pull_request": {"number": 10, "draft": False},
    }
    body = json.dumps(payload).encode("utf-8")
    resp = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "77777777-7777-7777-7777-777777777777",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "paused"
    assert resp.json()["reason"] == "global_pause"


def test_webhook_respects_repo_pause_flag(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gateway_app_module,
        "record_webhook_delivery",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        gateway_app_module,
        "is_repository_paused",
        AsyncMock(return_value=True),
    )

    payload = {
        "action": "opened",
        "sender": {"login": "alice", "type": "User"},
        "repository": {"id": 456, "full_name": "acme/repo"},
        "pull_request": {"number": 11, "draft": False},
    }
    body = json.dumps(payload).encode("utf-8")
    resp = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "88888888-8888-8888-8888-888888888888",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "paused"
    assert resp.json()["reason"] == "repo_paused"
