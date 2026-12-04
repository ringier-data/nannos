"""Seed scenarios and browser-free calls for a running local stack (ADR-0016, ADR-0018).

Run through just (console-backend's environment provides httpx and itsdangerous):

    just seed                          # the scenario for the stack's providers; idempotent
    just api GET /api/v1/connections
    just api POST /api/v1/scheduler/jobs '{"...": "..."}'
    just connect demo-oauth            # the connect flow against the fake OAuth server

Each takes ``--slot N`` (default: this worktree's slot, else slot 0).

Everything goes through the console API, as the stack's signed-in administrator. A slot's
identity provider is the real one, so a person signs in to the stack's console once (the first
user is its administrator); the calls then use that session. The session cookie is the one
the browser holds: its id read from the stack's own database and signed with the stack's
``SECRET_KEY``, the cookie the backend set. ``NANNOS_SEED_COOKIE`` names one explicitly
instead (copied from the browser).

The scenario, from the stack's providers (``stack.json``):

* ``demo-oauth`` held by Nannos: registered as a connection server against the fake OAuth
  server (pre-registered client; the fake server accepts any client).
* LiteLLM serving test servers: a group ``local-tools`` with the administrator as manager,
  granting each of them (Contract 5: a user's LiteLLM access is the union of their groups').
* The front door on: a profile ``local`` naming the test servers' tools.

Never printed: a token, a cookie, a client secret.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urljoin

import httpx
from itsdangerous import URLSafeTimedSerializer

SLOTS_DIR = Path(os.environ.get("NANNOS_SLOTS_DIR", Path.home() / ".nannos" / "slots"))
PG_CONSOLE = "nannos-local-postgres-console"
#: The fake OAuth server's client for demo-oauth. It accepts any client; these are not secrets.
DEMO_CLIENT_ID = "nannos-local"
DEMO_CLIENT_SECRET = "local-only"
GROUP = "local-tools"
PROFILE = "local"


class SeedError(RuntimeError):
    pass


def _stack(slot: int) -> dict:
    path = SLOTS_DIR / str(slot) / "stack.json"
    try:
        return json.loads(path.read_text())
    except OSError:
        raise SeedError(f"Slot {slot} has no stack.json; start it first ('just up')") from None


def _slot_of_worktree(root: Path) -> int:
    for n in range(1, 9):
        claim = SLOTS_DIR / str(n) / "claim.json"
        try:
            if json.loads(claim.read_text()).get("worktree") == str(root):
                return n
        except (OSError, ValueError):
            continue
    return 0


def _cookie(slot: int, stack: dict) -> tuple[str, str]:
    """The administrator's session cookie for the stack: (name, value)."""
    name = "a2a-chatui" if slot == 0 else f"a2a-chatui-s{slot}"
    explicit = os.environ.get("NANNOS_SEED_COOKIE")
    if explicit:
        return name, explicit
    database = stack["databases"]["console"]
    # Local dev makes every user an administrator (migrate.sh), but only users that exist when
    # the migration step runs: whoever signs in to a fresh slot afterwards would not be one
    # until the next restart. Apply the same local rule here first.
    subprocess.run(
        [
            "docker", "exec", "-i", PG_CONSOLE, "psql", "-U", "postgres", "-d", database, "-Atc",
            "UPDATE users SET is_administrator = true WHERE is_administrator = false AND deleted_at IS NULL",
        ],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    query = (
        "SELECT s.session_id FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.expires_at > NOW() AND u.is_administrator AND u.deleted_at IS NULL "
        "ORDER BY s.created_at DESC LIMIT 1"
    )
    done = subprocess.run(
        ["docker", "exec", "-i", PG_CONSOLE, "psql", "-U", "postgres", "-d", database, "-Atc", query],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    session_id = done.stdout.strip()
    if done.returncode != 0 or not session_id:
        raise SeedError(
            f"No signed-in administrator in slot {slot}. Sign in once at {stack['console']} "
            "(the first user is the administrator), then run this again."
        )
    secret = os.environ.get("SECRET_KEY", "change-me-in-production")
    return name, URLSafeTimedSerializer(secret_key=secret, salt="cookie-signature").dumps(session_id)


class Console:
    """The console API as the stack's signed-in administrator."""

    def __init__(self, slot: int) -> None:
        self.slot = slot
        self.stack = _stack(slot)
        self.base = self.stack["backend"]
        name, value = _cookie(slot, self.stack)
        self.http = httpx.Client(base_url=self.base, cookies={name: value}, timeout=60.0)

    def call(self, method: str, path: str, body: object = None, *, admin: bool = False) -> httpx.Response:
        headers = {"X-Admin-Mode": "true"} if admin else {}
        return self.http.request(method, path, json=body, headers=headers)

    def ok(self, method: str, path: str, body: object = None, *, admin: bool = False) -> object:
        response = self.call(method, path, body, admin=admin)
        if response.status_code >= 400:
            raise SeedError(f"{method} {path} answered {response.status_code}: {response.text[:300]}")
        return response.json() if response.content else None


# ---------------------------------------------------------------------- the scenario


def seed(console: Console) -> list[str]:
    stack = console.stack
    me = console.ok("GET", "/api/v1/auth/me")
    if not me.get("is_administrator"):
        raise SeedError("The signed-in user is not an administrator of this stack")
    done: list[str] = []
    servers = stack.get("test_servers") or {}

    demo = servers.get("demo-oauth")
    if demo and demo.get("holder") == "nannos":
        done.append(_connection_server(console, demo["oauth_issuer"]))

    litellm_served = sorted(slug for slug, s in servers.items() if s.get("gateway") == "litellm")
    if litellm_served:
        done.append(_grants(console, me["id"], litellm_served))

    if (stack.get("providers") or {}).get("front_door") == "on":
        done.append(_front_door_profile(console, sorted(servers)))
    return done


def _connection_server(console: Console, issuer: str) -> str:
    listed = console.ok("GET", "/api/v1/admin/connection-servers", admin=True)
    if any(s["server"] == "demo-oauth" for s in listed["servers"]):
        return "connection server demo-oauth: present"
    console.ok(
        "POST",
        "/api/v1/admin/connection-servers",
        {
            "server": "demo-oauth",
            "display_name": "Demo OAuth (local)",
            "description": "Local test server; its tools need a token from the fake OAuth server.",
            "auth_mode": "preregistered",
            "client_id": DEMO_CLIENT_ID,
            "client_secret": DEMO_CLIENT_SECRET,
            "authorize_url": f"{issuer}/authorize",
            "token_url": f"{issuer}/token",
            "revocation_url": f"{issuer}/revoke",
            "token_endpoint_auth_method": "client_secret_post",
            "scopes": ["openid", "offline_access"],
        },
        admin=True,
    )
    return "connection server demo-oauth: registered"


def _grants(console: Console, user_id: str, servers: list[str]) -> str:
    found = console.ok("GET", f"/api/v1/admin/groups?search={GROUP}&limit=100", admin=True)
    group = next((g for g in found["data"] if g["name"] == GROUP), None)
    if group is None:
        group = console.ok(
            "POST",
            "/api/v1/admin/groups",
            {"name": GROUP, "description": "Local test tool servers (just seed)"},
            admin=True,
        )["data"]
    members = console.ok("GET", f"/api/v1/groups/{group['id']}/members?limit=100", admin=True)["data"]
    if not any(m.get("user_id") == user_id or m.get("id") == user_id for m in members):
        console.ok(
            "POST", f"/api/v1/groups/{group['id']}/members", {"user_ids": [user_id], "role": "manager"}, admin=True
        )
    for server in servers:
        console.ok("PUT", f"/api/v1/admin/groups/{group['id']}/tool-grants/{server}", {"tools": None}, admin=True)
    return f"group {GROUP} (id {group['id']}) grants {', '.join(servers)}"


def _front_door_profile(console: Console, servers: list[str]) -> str:
    listed = console.ok("GET", "/api/v1/admin/front-door/profiles", admin=True)
    tools = [f"{s}/*" for s in servers]
    profile = next((p for p in listed["profiles"] if p["name"] == PROFILE), None)
    if profile is None:
        profile = console.ok(
            "POST",
            "/api/v1/admin/front-door/profiles",
            {"name": PROFILE, "description": "Local test servers (just seed)", "tools": tools},
            admin=True,
        )
        return f"front-door profile {PROFILE} (id {profile['id']}): created"
    console.ok("PATCH", f"/api/v1/admin/front-door/profiles/{profile['id']}", {"tools": tools}, admin=True)
    return f"front-door profile {PROFILE} (id {profile['id']}): present"


# ---------------------------------------------------------------------- connect, browser-free


def connect(console: Console, server: str) -> str:
    """The connect flow a browser would follow, against an authorization server that asks
    nothing (the fake one): authorize → upstream → callback, each redirect taken by hand."""
    response = console.call("GET", f"/api/v1/connections/{server}/authorize")
    for _ in range(5):
        if response.status_code not in (301, 302, 303, 307, 308):
            break
        location = urljoin(str(response.url), response.headers["location"])
        if location.startswith(console.stack["console"]):
            # The console's own URL (the dev server proxies /api to the backend).
            location = console.base + location[len(console.stack["console"]) :]
        if location.startswith(console.base):
            response = console.http.get(location[len(console.base) :])
        else:
            response = httpx.get(location, follow_redirects=False, timeout=30.0)
    final = response.headers.get("location", "") if response.is_redirect else ""
    if "connection_status=connected" not in final:
        state = [c for c in console.ok("GET", "/api/v1/connections") if c["server"] == server]
        if not state or state[0]["state"] != "connected":
            raise SeedError(f"The connect of {server} did not complete (last answer {response.status_code})")
    return f"{server}: connected"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["seed", "api", "connect"])
    parser.add_argument("args", nargs="*")
    parser.add_argument("--slot", type=int, default=None)
    ns = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    slot = ns.slot if ns.slot is not None else _slot_of_worktree(root)
    try:
        console = Console(slot)
        if ns.command == "seed":
            for line in seed(console):
                print(f"✓ {line}")
        elif ns.command == "connect":
            if len(ns.args) != 1:
                raise SeedError("connect takes one server slug")
            print(f"✓ {connect(console, ns.args[0])}")
        else:
            if len(ns.args) not in (2, 3):
                raise SeedError("api takes METHOD PATH [JSON]")
            method, path = ns.args[0].upper(), ns.args[1]
            body = json.loads(ns.args[2]) if len(ns.args) == 3 else None
            response = console.call(method, path, body, admin="/admin/" in path)
            try:
                print(json.dumps(response.json(), indent=2))
            except ValueError:
                print(response.text)
            return 0 if response.status_code < 400 else 1
    except SeedError as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
