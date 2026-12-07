"""Unit tests for Gateway slash commands, collaborator permissions, and feedback capture."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Generator
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from gateway import app as gateway_app_module
from gateway.commands import parse_comment_command
from gateway.config import GatewaySettings
from gateway.feedback import record_reaction_feedback, record_reply_feedback

TEST_SECRET = "test-webhook-secret"


def _sign(body: bytes) -> str:
    digest = hmac.new(TEST_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _test_settings() -> GatewaySettings:
    return GatewaySettings(
        github_webhook_secret=TEST_SECRET,
        database_url="postgresql+psycopg://reviewmesh:reviewmesh@localhost:5432/reviewmesh",
        redis_url="redis://localhost:6379/0",
        json_logs=False,
    )


def test_parse_comment_command() -> None:
    assert parse_comment_command("/review").name == "review"  # type: ignore[union-attr]
    assert parse_comment_command("/review").arg is None  # type: ignore[union-attr]
    cmd_sec = parse_comment_command("please\n/review security")
    assert (
        cmd_sec is not None and cmd_sec.name == "review" and cmd_sec.arg == "security"
    )
    cmd_exp = parse_comment_command("/explain finding-42")
    assert (
        cmd_exp is not None
        and cmd_exp.name == "explain"
        and cmd_exp.arg == "finding-42"
    )
    cmd_dis = parse_comment_command("/dismiss finding-99")
    assert (
        cmd_dis is not None
        and cmd_dis.name == "dismiss"
        and cmd_dis.arg == "finding-99"
    )
    assert parse_comment_command("looks good to me!") is None


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient, None, None]:
    app = gateway_app_module.app
    app.dependency_overrides[gateway_app_module.get_settings] = _test_settings

    mock_session = AsyncMock()

    async def _fake_db_dep():
        yield mock_session

    app.dependency_overrides[gateway_app_module._db_session_dep] = _fake_db_dep

    mock_redis = MagicMock()
    mock_redis.xadd = AsyncMock(return_value=b"1700000000000-0")
    mock_redis.get = AsyncMock(return_value=None)
    mock_redis.ping = AsyncMock(return_value=True)

    monkeypatch.setattr(
        gateway_app_module, "record_webhook_delivery", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(gateway_app_module, "update_delivery_status", AsyncMock())
    monkeypatch.setattr(
        gateway_app_module, "is_repository_paused", AsyncMock(return_value=False)
    )

    with TestClient(app, raise_server_exceptions=True) as tc:
        app.state.redis = mock_redis
        yield tc

    app.dependency_overrides.clear()


def test_issue_comment_authorized_enqueues_command(client: TestClient) -> None:
    fake_checker = MagicMock()
    fake_checker.has_write_or_admin = AsyncMock(return_value=True)
    gateway_app_module.app.dependency_overrides[
        gateway_app_module.get_permission_checker
    ] = lambda: fake_checker

    payload = {
        "action": "created",
        "sender": {"login": "maintainer", "type": "User"},
        "installation": {"id": 10},
        "repository": {"id": 20, "full_name": "acme/api"},
        "issue": {"number": 42, "pull_request": {"url": "https://api.github.com/..."}},
        "comment": {"body": "/review security"},
    }
    body = json.dumps(payload).encode("utf-8")
    resp = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "cmd-1",
            "X-GitHub-Event": "issue_comment",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert resp.status_code == 202
    xadd_call = gateway_app_module.app.state.redis.xadd.await_args
    assert xadd_call is not None
    enqueued = json.loads(xadd_call.kwargs["fields"]["data"])
    assert enqueued["command"] == "review"
    assert enqueued["command_arg"] == "security"
    assert enqueued["pr_number"] == 42


def test_issue_comment_unauthorized_is_silently_ignored(client: TestClient) -> None:
    fake_checker = MagicMock()
    fake_checker.has_write_or_admin = AsyncMock(return_value=False)
    gateway_app_module.app.dependency_overrides[
        gateway_app_module.get_permission_checker
    ] = lambda: fake_checker

    payload = {
        "action": "created",
        "sender": {"login": "random-user", "type": "User"},
        "installation": {"id": 10},
        "repository": {"id": 20, "full_name": "acme/api"},
        "issue": {"number": 42, "pull_request": {"url": "https://api.github.com/..."}},
        "comment": {"body": "/review"},
    }
    body = json.dumps(payload).encode("utf-8")
    resp = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "cmd-2",
            "X-GitHub-Event": "issue_comment",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "ignored"
    assert resp.json()["reason"] == "unauthorized_commenter"
    gateway_app_module.app.state.redis.xadd.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_reply_and_reaction_feedback() -> None:
    finding_id = uuid4()
    session = MagicMock()
    session.add = MagicMock()
    session.flush = AsyncMock()

    # Reply lookup returns finding_id
    reply_res = MagicMock()
    reply_res.scalar_one_or_none.return_value = finding_id
    session.execute = AsyncMock(return_value=reply_res)

    ok_reply = await record_reply_feedback(
        session,
        in_reply_to_id=555,
        reply_body="Good catch, fixing!",
        user_login="alice",
    )
    assert ok_reply is True
    assert session.add.call_count == 1

    # Reaction lookup: first execute returns finding_id, second (dup check) returns None
    res_find = MagicMock()
    res_find.scalar_one_or_none.return_value = finding_id
    res_dup = MagicMock()
    res_dup.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(side_effect=[res_find, res_dup])

    ok_react = await record_reaction_feedback(
        session,
        github_comment_id=555,
        reaction="+1",
        user_login="alice",
    )
    assert ok_react is True
    assert session.add.call_count == 2
