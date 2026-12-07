"""
M3 Exit Gate burst test: fires 20 concurrent signed PR webhooks to Gateway
and verifies all 20 are accepted (HTTP 202) with zero lost events.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sys
import uuid

import httpx


def _sign(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


async def send_one(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    secret: str,
    pr_number: int,
) -> int:
    delivery_id = str(uuid.uuid4())
    payload = {
        "action": "opened",
        "sender": {"login": "burst-tester", "type": "User"},
        "installation": {"id": 999999},
        "repository": {"id": 888888, "full_name": "reviewmesh/burst-test"},
        "pull_request": {
            "number": pr_number,
            "draft": False,
            "user": {"login": "burst-tester", "type": "User"},
            "head": {"sha": f"{pr_number:040x}"},
        },
    }
    body = json.dumps(payload).encode("utf-8")
    resp = await client.post(
        f"{base_url.rstrip('/')}/webhooks/github",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Delivery": delivery_id,
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(body, secret),
        },
    )
    return resp.status_code


async def main() -> int:
    base_url = os.environ.get("GATEWAY_BASE_URL", "http://localhost:8000")
    secret = os.environ.get("GITHUB_WEBHOOK_SECRET", "")
    concurrency = int(os.environ.get("BURST_COUNT", "20"))

    if not secret:
        print("GITHUB_WEBHOOK_SECRET must be set.", file=sys.stderr)
        return 1

    async with httpx.AsyncClient(timeout=15.0) as client:
        codes = await asyncio.gather(
            *(
                send_one(client, base_url=base_url, secret=secret, pr_number=i + 1)
                for i in range(concurrency)
            )
        )

    accepted = sum(1 for c in codes if c == 202)
    print(
        f"Burst result: {accepted}/{concurrency} accepted (HTTP 202), codes={set(codes)}"
    )
    return 0 if accepted == concurrency else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
