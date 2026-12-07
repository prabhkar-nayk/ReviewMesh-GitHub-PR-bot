"""
ReviewMesh — Test PR Creator
============================
Creates a branch with intentional bugs and opens a PR on your GitHub test repo.
ReviewMesh will auto-review it and post inline comments.

Usage:
    uv run python scripts/open_test_pr.py

Requirements:
    - GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY_PATH (or GITHUB_PERSONAL_TOKEN) in .env
    - OR just set GITHUB_PERSONAL_TOKEN in .env for the simplest setup

Easiest: create a Personal Access Token (classic) at
    https://github.com/settings/tokens/new
    with scopes: repo (full)
Then add to .env:  GITHUB_PERSONAL_TOKEN=ghp_xxxx
"""

import base64
import os
import random
import string
import time
from datetime import datetime

import httpx
from dotenv import load_dotenv

load_dotenv()

# ─────────────────────────────────────────────────────────────────────────────
# CONFIGURE THESE TWO VALUES
# ─────────────────────────────────────────────────────────────────────────────
GITHUB_OWNER = "your-github-username"   # <- your GitHub username
TEST_REPO    = "reviewmesh-test"        # <- your test repo name
# ─────────────────────────────────────────────────────────────────────────────

GITHUB_TOKEN = os.getenv("GITHUB_PERSONAL_TOKEN") or os.getenv("GITHUB_TOKEN")
if not GITHUB_TOKEN:
    raise SystemExit(
        "\n❌ No GITHUB_PERSONAL_TOKEN found in .env\n"
        "   Create one at: https://github.com/settings/tokens/new  (scope: repo)\n"
        "   Then add to .env:  GITHUB_PERSONAL_TOKEN=ghp_xxxx\n"
    )

BASE = "https://api.github.com"
HEADERS = {
    "Authorization": f"Bearer {GITHUB_TOKEN}",
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}

# ── Buggy file content (all 6 defect categories ReviewMesh knows) ─────────────
suffix = "".join(random.choices(string.ascii_lowercase, k=4))
BRANCH   = f"reviewmesh-test-{suffix}"
FILENAME = f"buggy_{suffix}.py"

BUGGY_CODE = f'''\
"""
Auto-generated test file for ReviewMesh – {datetime.now().isoformat()}
Contains intentional defects so the agents have something to find.
"""
import os
import pickle
import yaml


# ── 1. Hardcoded secret (agent-security) ──────────────────────────────────────
API_KEY    = "sk-prod-{suffix}-1234567890abcdef"
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"


# ── 2. SQL injection (agent-security) ─────────────────────────────────────────
def get_user(conn, username):
    query = f"SELECT * FROM users WHERE name = \'{{username}}\'"
    return conn.execute(query).fetchall()


# ── 3. Unsafe pickle deserialization (agent-security) ─────────────────────────
def load_session(blob: bytes):
    return pickle.loads(blob)          # noqa: S301


# ── 4. Unsafe yaml.load (agent-security) ──────────────────────────────────────
def load_config(path: str):
    with open(path) as f:
        return yaml.load(f)            # missing Loader= argument


# ── 5. Missing null check / off-by-one (agent-logic) ─────────────────────────
def first_item(items):
    return items[0].strip()            # crashes if items is empty


def calculate_average(numbers):
    total = 0
    for i in range(len(numbers) + 1):  # off-by-one: IndexError on last iter
        total += numbers[i]
    return total / len(numbers)


# ── 6. Resource leak (agent-logic) ───────────────────────────────────────────
def read_file(path: str) -> str:
    f = open(path)                     # file handle never closed
    return f.read()


# ── 7. Missing tests for new branch (agent-tests) ────────────────────────────
def divide(a: float, b: float) -> float:
    if b != 0:
        return a / b
    # the b == 0 branch has no test coverage


def parse_int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None                    # no test for the ValueError path
'''


def api(method: str, path: str, **kwargs) -> dict:
    url = f"{BASE}{path}"
    r = httpx.request(method, url, headers=HEADERS, **kwargs)
    if r.status_code not in (200, 201, 204):
        raise SystemExit(f"\n❌ GitHub API error {r.status_code} on {method} {url}\n{r.text}\n")
    return r.json() if r.content else {}


def main() -> None:
    print(f"\n🔍 ReviewMesh Test PR Creator")
    print(f"   Repo  : {GITHUB_OWNER}/{TEST_REPO}")
    print(f"   Branch: {BRANCH}\n")

    # 1. Get default branch SHA
    repo   = api("GET", f"/repos/{GITHUB_OWNER}/{TEST_REPO}")
    default_branch = repo["default_branch"]
    ref    = api("GET", f"/repos/{GITHUB_OWNER}/{TEST_REPO}/git/ref/heads/{default_branch}")
    sha    = ref["object"]["sha"]
    print(f"✅ Base branch '{default_branch}' at {sha[:7]}")

    # 2. Create new branch
    api("POST", f"/repos/{GITHUB_OWNER}/{TEST_REPO}/git/refs", json={
        "ref": f"refs/heads/{BRANCH}",
        "sha": sha,
    })
    print(f"✅ Created branch '{BRANCH}'")

    # 3. Commit buggy file
    content_b64 = base64.b64encode(BUGGY_CODE.encode()).decode()
    api("PUT", f"/repos/{GITHUB_OWNER}/{TEST_REPO}/contents/{FILENAME}", json={
        "message": f"test: add intentional defects for ReviewMesh ({suffix})",
        "content": content_b64,
        "branch":  BRANCH,
    })
    print(f"✅ Committed '{FILENAME}' with 7 defect categories")

    # 4. Open the PR
    pr = api("POST", f"/repos/{GITHUB_OWNER}/{TEST_REPO}/pulls", json={
        "title": f"[ReviewMesh Test] Buggy module {suffix}",
        "body":  (
            "🤖 **Auto-generated PR to test ReviewMesh**\n\n"
            "This PR contains intentional defects:\n"
            "- Hardcoded API key & AWS secret\n"
            "- SQL injection via f-string\n"
            "- `pickle.loads()` on untrusted data\n"
            "- `yaml.load()` without `Loader=`\n"
            "- Missing null check & off-by-one error\n"
            "- Resource leak (unclosed file handle)\n"
            "- Untested branches (`divide` and `parse_int`)\n\n"
            "_ReviewMesh should post inline comments on each issue._"
        ),
        "head": BRANCH,
        "base": default_branch,
    })
    pr_url = pr["html_url"]
    print(f"✅ Opened PR #{pr['number']}: {pr_url}")

    print(f"\n🚀 Done! ReviewMesh should post comments within ~30 seconds.")
    print(f"   👉 Watch here: {pr_url}")
    print(f"\n📋 To watch logs live, run in another terminal:")
    print(f"   docker logs -f reviewmesh-orchestrator")


if __name__ == "__main__":
    main()
