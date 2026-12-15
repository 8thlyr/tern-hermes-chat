"""Read Hermes routing metadata without creating or modifying a profile database."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

HERMES_HOME = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").absolute()


def _served_profiles() -> list[str]:
    try:
        state = json.loads((HERMES_HOME / "gateway_state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    served = state.get("served_profiles") if isinstance(state, dict) else None
    if not isinstance(served, list) or not served:
        # Standalone owners publish an empty multiplex list.
        return [HERMES_HOME.name if HERMES_HOME.parent.name == "profiles" else "default"]
    return [p for p in served if isinstance(p, str) and p not in ("", ".", "..") and "/" not in p]


def _query(sql: str, params: tuple[str, ...] = (), *, profile: str = "default") -> list[tuple]:
    path = HERMES_HOME / "state.db"
    if profile != "default":
        scoped = HERMES_HOME / "profiles" / profile / "state.db"
        if scoped.is_file():
            path = scoped
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1.5)) as db:
            return db.execute(sql, params).fetchall()
    except sqlite3.Error:
        # The gateway may not have started yet. Never allow a send on stale routing data.
        return []


def discover() -> dict[str, dict[str, str]]:
    """Choose the newest usable Telegram DM for each served profile, once per pane."""
    # Hermes reserves "main" for the default route, escaping an actual profile named main.
    namespaces = {"default": "main", "main": "main~"}
    profiles = {namespaces.get(p, p): p for p in _served_profiles()}
    rows = _query(
        "SELECT session_key, json_extract(entry_json, '$.session_id') FROM gateway_routing "
        "WHERE session_key LIKE 'agent:%:telegram:dm:%' AND json_valid(entry_json) "
        "ORDER BY updated_at DESC, session_key"
    )
    routes = {}
    for key, sid in rows:
        parts = key.split(":", 4)
        if len(parts) != 5 or parts[0] != "agent" or parts[2:4] != ["telegram", "dm"] or not parts[4]:
            continue
        profile = profiles.get(parts[1])
        if profile is None or profile in routes or not isinstance(sid, str) or not sid:
            continue
        routes[profile] = {"session_key": key, "session_id": sid,
                           "label": "Hermes" if profile == "default" else profile.capitalize()}
    return {p: routes[p] for p in profiles.values() if p in routes}


def session_id(key: str) -> str | None:
    rows = _query("SELECT json_extract(entry_json, '$.session_id') FROM gateway_routing WHERE session_key = ?", (key,))
    sid = rows[0][0] if rows else None
    return sid if isinstance(sid, str) and sid else None


def model(profile: str, sid: str) -> str:
    rows = _query("SELECT model FROM sessions WHERE id = ?", (sid,), profile=profile)
    return str(rows[0][0] or "") if rows else ""


def head(profile: str, sid: str) -> tuple[int, int]:
    """A count as well as a watermark catches history rewrites that keep the last row."""
    rows = _query("SELECT COALESCE(MAX(id), 0), COUNT(*) FROM messages WHERE session_id = ?", (sid,), profile=profile)
    return rows[0] if rows else (0, 0)
