"""Render read-only commands for messaging sessions that disallow slash.exec."""
from datetime import datetime
from typing import Any


_QUEUE = {"text": "q", "display": "/q", "meta": "Queue a message for the next turn"}


def catalog(items: list[Any]) -> list[dict[str, Any]]:
    """The composer handles /q locally, even when the owner has no completion for it."""
    out = [item for item in items if isinstance(item, dict)]
    for item in out:
        name = str(item.get("text") or item.get("display") or "").strip().lstrip("/").split(None, 1)
        if name and name[0].lower() == "q":
            return out
    out.insert(0, _QUEUE)
    return out


def help_text(items: list[Any]) -> str:
    commands = catalog(items)
    lines = ["**Available slash commands:**"]
    for item in commands[:24]:
        name = item.get("display") or "/" + str(item.get("text") or "").lstrip("/")
        meta = item.get("meta")
        lines.append(f"- `{name}`" + (f" - {meta}" if meta else ""))
    if len(commands) > 24:
        lines.append(f"\n*{len(commands) - 24} more. Type `/` in the composer to search.*")
    return "\n".join(lines)


def version(info: dict) -> str:
    text = f"**Hermes:** `{info.get('version') or 'unknown'}`"
    if info.get("release_date"):
        text += f" ({info['release_date']})"
    behind = info.get("update_behind")
    if isinstance(behind, int) and behind > 0:
        text += f" · {behind} commits behind"
    return text


def _tokens(usage: dict, stats: dict) -> str:
    total = usage.get("total") or stats.get("total_tokens") or 0
    parts = []
    for field, fallback, label in (("input", "input_tokens", "in"), ("output", "output_tokens", "out"),
                                   ("calls", "api_calls", "calls")):
        count = usage.get(field) or stats.get(fallback)
        if count:
            parts.append(f"{int(count):,} {label}")
    pct = usage.get("cache_hit_pct")
    if isinstance(pct, (int, float)):
        parts.append(f"{round(pct)}% cache hit")
    if not total and not parts:
        return ""
    return f"{int(total):,} tokens" + (f" ({' · '.join(parts)})" if parts else "")


def usage(info: dict, account: dict) -> str:
    sections = []
    tokens = _tokens(info.get("usage") or {}, {})
    if tokens:
        sections.append(f"**Session usage:** {tokens}")
    lines = [str(line) for key in ("lines", "nous_lines") for line in account.get(key) or [] if str(line).strip()]
    if lines:
        sections.append("```text\n" + "\n".join(lines) + "\n```")
    return "\n\n".join(sections) or "No usage data available for this session."


def _stamp(timestamp: float | None) -> str:
    if not isinstance(timestamp, (int, float)) or timestamp <= 0:
        return ""
    try:
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")
    except (ValueError, OSError, OverflowError):
        return ""


def context(info: dict, stats: dict, *, summary: bool = False) -> str:
    model = stats.get("model") or info.get("model") or "(unknown)"
    provider = stats.get("provider") or info.get("provider")
    model_line = f"**Model:** `{model}`" + (f" (`{provider}`)" if provider else "")
    if summary and info.get("reasoning_effort"):
        model_line += f" · reasoning: {info['reasoning_effort']}"
    if summary and info.get("fast"):
        model_line += " · fast"
    lines = [model_line]
    used = stats.get("context_tokens") or stats.get("last_prompt_tokens") or 0
    limit = stats.get("context_length") or 0
    if used and limit:
        pct = min(100, round(used / limit * 100))
        lines.append(f"**Context:** {used:,} / {limit:,} tokens ({pct}%)")
    elif used:
        lines.append(f"**Context:** {used:,} tokens")
    elif not summary:
        lines.append("**Context:** session idle (no active in-memory context count yet)")
    if not summary and stats.get("compression_count"):
        lines.append(f"**Compressions:** {stats['compression_count']}")
    return "\n".join(lines)


def status(info: dict, stats: dict, *, session: str, running: bool, jobs: int) -> str:
    lines = [f"**Session:** `{session}` ({info['profile_name']} · {info.get('source') or 'telegram'})"]
    if info.get("title"):
        lines.append(f"**Title:** {info['title']}")
    lines.append(context(info, stats, summary=True))
    tokens = _tokens(info.get("usage") or {}, stats)
    if tokens:
        lines.append(f"**Tokens:** {tokens}")
    state = "Running" if running else "Idle"
    if jobs:
        state += f" · {jobs} active background {'job' if jobs == 1 else 'jobs'}"
    lines.append(f"**State:** {state}")
    connected = [f"{m.get('name')} ({m.get('tools', 0)} tools)" for m in info.get("mcp_servers") or []
                 if isinstance(m, dict) and m.get("connected")]
    if connected:
        lines.append(f"**MCP:** {', '.join(connected)}")
    activity = []
    for key, label in (("started_at", "created"), ("last_active_at", "last active")):
        if stamp := _stamp(info.get(key)):
            activity.append(f"{label} {stamp}")
    if info.get("version"):
        activity.append(f"Hermes {info['version']}")
    if activity:
        lines.append(f"**Activity:** {' · '.join(activity)}")
    return "\n".join(lines)
