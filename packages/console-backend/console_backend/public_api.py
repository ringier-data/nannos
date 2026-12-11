"""What this console offers to API clients such as the ``nannos`` CLI (ADR-0019).

``/api/v1/config`` carries it, so a client can tell "this console does not offer that yet" (an
older deployment: environments run different versions) from a real "not found". The operations
are read from the routes tagged ``public``, the same operation ids the generated client uses, so
there is no second list to keep in step. The version is for people to read: unreleased builds
carry the last release's number, so clients decide by operation, never by version.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from fastapi import FastAPI
from fastapi.routing import APIRoute

PUBLIC_TAG = "public"
_PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def console_version() -> str | None:
    try:
        return tomllib.loads(_PYPROJECT.read_text())["project"]["version"]
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return None


def public_operations(app: FastAPI) -> list[str]:
    """The operation ids of the public API subset, sorted."""
    return sorted(
        {
            r.operation_id
            for r in app.routes
            if isinstance(r, APIRoute) and PUBLIC_TAG in (r.tags or []) and r.operation_id
        }
    )


def describe(app: FastAPI) -> dict:
    return {"version": console_version(), "publicApi": {"operations": public_operations(app)}}
