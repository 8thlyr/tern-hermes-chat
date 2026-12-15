"""JSON-lines bridge between Tern's hermes-chat host.luau and Hermes's live gateway.

Attaches directly to the active Telegram DM session for the chosen Hermes profile
via Hermes's canonical GatewayClient WebSocket RPC (~/.hermes/gateway.sock), so
desktop Tern and mobile Telegram stay 1:1 synced on the exact same conversation.
"""
from __future__ import annotations

import asyncio
from delivery import MAX_IMAGE_BYTES, Refused, deliver
from datetime import datetime
import json
import os
import re
import signal
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from typing import Any

HERMES_HOME = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
HERMES_AGENT = Path(os.environ.get("HERMES_CHAT_SOURCE") or HERMES_HOME / "hermes-agent")
if str(HERMES_AGENT) not in sys.path:
    sys.path.insert(0, str(HERMES_AGENT))
sys._hermes_pin_default_home = True  # type: ignore[attr-defined]
import hermes_bootstrap  # noqa: E402, F401
from hermes_cli.gateway_client import (  # noqa: E402
    GatewayClientError,
    GatewayRPCError,
)
from hermes_cli.gateway_runtime import (  # noqa: E402
    attachable,
    discover_gateway_endpoint,
    gateway_profile_home,
)
from tui_gateway.owner_forward import connect_owner  # noqa: E402

# How many grouped turns to send initially, and per "load more" page.
INITIAL_TURN_LIMIT = 24
PAGE_TURN_LIMIT = 25
# Cap individual text payloads so one giant paste cannot stall Lua surface diffing.
MAX_TEXT_CHARS = 32000
MAX_TOOL_PREVIEW = 180
MAX_THINKING_CHARS = 1600
DELTA_FLUSH_INTERVAL_S = 0.05
ROUTE_WATCH_INTERVAL_S = 2.0
CLIP_WATCH_INTERVAL_S = 0.25
STALE_RUNNING_RECONCILE_S = 90.0
WS_IDLE_PING_INTERVAL_S = 30.0
ATTACH_RETRY_ATTEMPTS = 3
CLIP_DROPBOX_DIR = Path.home() / ".cache" / "tern" / "hermes-clip"
CLIP_SAVE_DIR = Path.home() / ".cache" / "tern" / "pastes"
_MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

_IMAGE_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

_RE_IMAGE_ATTACHED = re.compile(r"\[Image attached at:\s*([^\]\n]+?)\]", re.IGNORECASE)
_RE_AT_IMAGE = re.compile(r'@image:(?:"([^"\n]+)"|\'([^\'\n]+)\'|([^\s\n]+))')
_RE_MEDIA_LINE = re.compile(r"(?m)^\s*MEDIA:\s*(\S.+?)\s*$")
_RE_MD_LOCAL_IMG = re.compile(r"!\[([^\]]*)\]\(((?:file://)?/[^)\n]+)\)")
_RE_DATA_IMG = re.compile(r"data:(image/(?:png|jpeg|jpg|gif|webp));base64,([A-Za-z0-9+/=\s]+)")
_RE_MD_LINK = re.compile(r"(?<!!)\[([^\]]+)\]\((https?://[^)\s]+)\)")
_RE_BARE_URL = re.compile(r"(?<![(\w])(https?://[^\s<>)\]`\"']+)")
_RE_BACKTICK_URL = re.compile(r"`(https?://[^\s<>`\"']+)`")
_RE_FENCE = re.compile(r"^\s*(```|~~~)")
_RE_LOCAL_FILE = re.compile(r"(?:(?<=^)|(?<=[\s`(]))((?:/home/[^/\s]+/|~/)[A-Za-z0-9._/\-]+\.[A-Za-z0-9]{1,8}(?::\d+(?:-\d+)?)?)")
MAX_LINKS_PER_MSG = 6

_RE_SILENT_ONLY = re.compile(r"^\s*`?(?:\[SILENT\]|NO_REPLY)`?\s*$", re.IGNORECASE)
_RE_TRAILING_SILENT = re.compile(r"(?:\r?\n)+\s*`?(?:\[SILENT\]|NO_REPLY)`?\s*$", re.IGNORECASE)
_SILENCE_MARKERS = ("[SILENT]", "NO_REPLY", "`[SILENT]`", "`NO_REPLY`")

_RE_INTERNAL_FOOTER = re.compile(
    r"\n*\[INTERNAL NOTIFICATION\s*[—–-][^\]]*\]\s*$",
    re.DOTALL | re.IGNORECASE,
)
_RE_PROC_BATCH_HEADER = re.compile(
    r"^\s*\[IMPORTANT:\s*\d+\s+background process(?:es completed| results arrived while this session was busy)[^\]]*\]\s*\n*",
    re.IGNORECASE,
)
_RE_DELEG_BATCH_HEADER = re.compile(
    r"^\s*\[IMPORTANT:\s*\d+\s+background subagent delegations completed[^\]]*\]\s*\n*",
    re.IGNORECASE,
)
_RE_PROC_BLOCK = re.compile(
    r"\[IMPORTANT:\s*Background process\s+(\S+)\s+([^\n\]]+?)(?:\s*\(exit code\s+(-?\d+)(?:,\s*([^)]+))?\))?\.?\s*\n(.*?)\](?=\s*(?:\n+\[IMPORTANT:|\Z))",
    re.DOTALL | re.IGNORECASE,
)
_RE_WATCH_BLOCK = re.compile(
    r'\[IMPORTANT:\s*Background process\s+(\S+)\s+matched watch pattern\s+"([^"]+)"\.?\s*\n(.*?)\](?=\s*(?:\n+\[IMPORTANT:|\Z))',
    re.DOTALL | re.IGNORECASE,
)
_RE_ASYNC_DELEG = re.compile(
    r"^\s*\[ASYNC DELEGATION\s+(BATCH COMPLETE|COMPLETE|TASK FAILED)\s*[—–-]\s*([^\]\n]+)\]\s*\n?(.*)$",
    re.DOTALL | re.IGNORECASE,
)
_RE_BG_HEARTBEAT = re.compile(
    r"^\s*\[Background process\s+(\S+)\s+heartbeat\s+#(\S+)\s*[—–-]\s*([^\n]+)\n(.*?)\]\s*$",
    re.DOTALL | re.IGNORECASE,
)
_RE_GENERIC_IMPORTANT = re.compile(r"^\s*\[IMPORTANT:\s*(.+?)\]\s*$", re.DOTALL | re.IGNORECASE)
_RE_BRIEF_STEM = re.compile(r"(?:/|^)([A-Za-z0-9._-]+)\.(?:brief|REPORT)\.md\b")
_RE_MODEL_FLAG = re.compile(r"(?:--model|-m)\s+([^\s\"']+)")
_RE_STTY_NOISE = re.compile(r"^\s*stty:\s*['\"]?standard input['\"]?:\s*Inappropriate ioctl for device\s*$", re.MULTILINE)
_RE_PUA_PREFIX = re.compile(r"^[\s\uE000-\uF8FF\U000F0000-\U0010FFFF]+")
_RE_RELAY_TERN_WATCH = re.compile(
    r'^Message from\s+(?:🤖\s*)?([^\s(:]+)\s*\(tern-watch,\s*session\s+"([^"]+)"'
    r'(?:\s+on\s+([^,)]+))?(?:,\s*cwd\s+([^)]+))?\):\s*(.*)$',
    re.DOTALL,
)
_RE_RELAY_CODING_AGENT = re.compile(
    r"^Message from\s+(?:🤖\s*)?([^\s(:]+)\s*\([^()\n]+?'s coding agent"
    r"(?:\s+on\s+([^,)]+))?(?:,\s*in\s+([^)]+))?\):\s*(.*)$",
    re.DOTALL,
)
_RE_RELAY_GENERIC = re.compile(
    r"^Message from\s+(?:🤖\s*)?([^:(\n]+?)(?:\s*\(([^)\n]+)\))?:\s*(.*)$",
    re.DOTALL,
)
_RE_OMP_SESSION_OPEN = re.compile(r"^\s*<<<omp-session-text[^\n]*\n?", re.IGNORECASE)
_RE_OMP_SESSION_CLOSE = re.compile(r"\n?>>>\s*$")
_GENERIC_CWD_NAMES = frozenset({"", Path.home().name, "wt", "tmp", ".hermes", "projects", "home"})


def _is_silent_reply(text: str) -> bool:
    return bool(text and _RE_SILENT_ONLY.match(text))


def _clean_silent_reply(text: str) -> tuple[str, bool]:
    """Return (cleaned_text, was_entirely_silent)."""
    if not text:
        return "", False
    if _RE_SILENT_ONLY.match(text):
        return "", True
    stripped = _RE_TRAILING_SILENT.sub("", text).rstrip()
    return stripped, False


def _could_be_silent_prefix(text: str) -> bool:
    """True while a streaming start could still become bare [SILENT] or NO_REPLY."""
    s = text.lstrip()
    if not s:
        return True
    if len(s) > 12:
        return False
    up = s.upper()
    return any(marker.startswith(up) for marker in _SILENCE_MARKERS)


def _short_model_name(model: str) -> str:
    m = model.strip()
    if "/" in m:
        return m.split("/", 1)[1]
    return m


def _summarize_bg_command(command: str) -> tuple[str, str, str]:
    """Return (kind, label, detail) for a background process command.

    kind is 'subagent' for agent CLI workers (omp/claude/codex/agy/hermes) and 'process' otherwise.
    """
    cmd = " ".join(command.split()).strip()
    if not cmd:
        return "process", "Background process", ""

    runner = ""
    low = cmd.lower()
    for name in ("omp", "claude", "codex", "agy", "hermes"):
        if re.search(rf"(?:^|\s|/)(?:agents-run\s+)?{name}(?:\s|$)", low):
            runner = name
            break
    is_agent = bool(runner) or low.startswith("agents-run ")
    kind = "subagent" if is_agent else "process"

    model_m = _RE_MODEL_FLAG.search(cmd)
    model_short = _short_model_name(model_m.group(1)) if model_m else ""
    detail_parts = [p for p in (runner, model_short) if p]
    detail = " · ".join(detail_parts)

    brief_m = _RE_BRIEF_STEM.search(cmd)
    if brief_m:
        label = brief_m.group(1)
        return kind, label, detail

    # Strip boilerplate wrappers and output redirections for a crisp label.
    cleaned = re.sub(r"\s+\d*>&\d+\s*$", "", cmd)
    cleaned = re.sub(r"\s+>\s*\S+(?:\s+2>&1)?\s*$", "", cleaned)
    cleaned = re.sub(r"^(?:cd\s+\S+\s*(?:&&|;)\s*)+", "", cleaned)
    if is_agent:
        quoted = re.search(r'"([^"]{6,})"', cleaned)
        if quoted:
            snippet = quoted.group(1).strip()
            snippet = re.sub(r"^Read\s+\S+\s+(?:and\s+)?", "", snippet, flags=re.IGNORECASE)
            label = snippet[:57].rstrip() + "..." if len(snippet) > 60 else snippet
            return kind, label, detail
        cleaned = re.sub(r"^agents-run\s+", "", cleaned)
    label = cleaned[:61].rstrip() + "..." if len(cleaned) > 64 else cleaned
    return kind, (label or "Background process"), detail


def _strip_internal_footer(text: str) -> str:
    return _RE_INTERNAL_FOOTER.sub("", text).rstrip()


def _split_cmd_output(body: str) -> tuple[str, str]:
    cmd = ""
    out = ""
    cmd_m = re.search(
        r"(?m)^Command:\s*(.*?)(?=\n(?:Output|Matched output|Output since last heartbeat):|\Z)",
        body,
        re.DOTALL,
    )
    if cmd_m:
        cmd = cmd_m.group(1).strip()
    out_m = re.search(
        r"(?m)^(?:Output|Matched output|Output since last heartbeat):\s*\n?(.*)$",
        body,
        re.DOTALL,
    )
    if out_m:
        out = out_m.group(1).strip()
    return cmd, out


def _clean_output_noise(out: str) -> str:
    cleaned = _RE_STTY_NOISE.sub("", out).strip()
    return cleaned


def _strip_pua_prefix(text: str) -> str:
    return _RE_PUA_PREFIX.sub("", text).strip()


def _shorten_cwd(cwd: str) -> tuple[str, str]:
    """Return (display_cwd_with_tilde, basename)."""
    c = cwd.strip().rstrip("/")
    if not c:
        return "", ""
    home = str(Path.home())
    short = "~" + c[len(home):] if c.startswith(home + "/") else ("~" if c == home else c)
    base = c.rsplit("/", 1)[-1]
    return short, base


def _unwrap_omp_session_text(text: str) -> str:
    s = text.strip()
    if not s:
        return ""
    if s.lower().startswith("<<<omp-session-text"):
        s = _RE_OMP_SESSION_OPEN.sub("", s, count=1)
        s = _RE_OMP_SESSION_CLOSE.sub("", s, count=1)
    return s.strip()


def _clean_preview_line(text: str, limit: int = 56) -> str:
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # Strip light inline markdown markers for a clean single-line header preview.
        line = re.sub(r"^#{1,6}\s+", "", line)
        line = line.replace("**", "").replace("__", "").replace("`", "")
        line = " ".join(line.split())
        if not line:
            continue
        return line[: limit - 3].rstrip() + "..." if len(line) > limit else line
    return ""


def _parse_agent_relay(text: str) -> dict[str, Any] | None:
    """Parse agent-to-Hermes relays ('Message from ...') into compact collapsible notice cards."""
    if not text.startswith("Message from "):
        return None

    # 1. tern-watch session updates (TURN FINISHED / ASKING / WAITING ON APPROVAL / etc.)
    tw_m = _RE_RELAY_TERN_WATCH.match(text)
    if tw_m:
        sender = tw_m.group(1).strip() or "omp"
        raw_session = tw_m.group(2).strip()
        host = (tw_m.group(3) or "").strip()
        cwd = (tw_m.group(4) or "").strip()
        rest = tw_m.group(5).strip()

        session_clean = _strip_pua_prefix(raw_session) or raw_session
        session_short = session_clean[:53].rstrip() + "..." if len(session_clean) > 56 else session_clean
        short_cwd, cwd_base = _shorten_cwd(cwd)

        first_line, _, tail = rest.partition("\n")
        first_line = first_line.strip()
        unwrapped = _unwrap_omp_session_text(tail) if tail.strip() else ""
        low_first = first_line.lower()

        icon = "agent"
        tone = "muted"
        meta_parts: list[str] = []
        body = unwrapped

        if low_first.startswith("turn finished"):
            title = f"Agent finished: {session_short}"
            dur_m = re.search(r"\bafter\s+([^.\n]+)", first_line, re.IGNORECASE)
            if dur_m:
                meta_parts.append(dur_m.group(1).strip())
            meta_parts.append(sender)
            if not body:
                body = first_line
        elif low_first.startswith("asking"):
            title = f"Agent asking: {session_short}"
            icon = "bell"
            meta_parts.append(sender)
            if not body:
                body = first_line.rstrip(":")
        elif low_first.startswith("waiting on approval"):
            title = f"Approval needed: {session_short}"
            icon = "shield-alert"
            tool_m = re.search(r"waiting on approval\s+for\s+([^\s(]+)", first_line, re.IGNORECASE)
            if tool_m:
                meta_parts.append(tool_m.group(1).strip())
            meta_parts.append(sender)
            body = f"{first_line}\n\n{unwrapped}".strip() if unwrapped else first_line
        else:
            failed = any(word in low_first for word in ("failed", "error", "crashed"))
            title = f"Agent {'failed' if failed else 'update'}: {session_short}"
            if failed:
                tone = "error"
                icon = "shield-alert"
            meta_parts.append(sender)
            body = f"{first_line}\n\n{unwrapped}".strip() if unwrapped else first_line

        if cwd_base and cwd_base.lower() not in _GENERIC_CWD_NAMES and cwd_base.lower() not in session_short.lower():
            meta_parts.append(cwd_base)

        subtitle = " · ".join(p for p in (sender, host, short_cwd) if p)
        return {
            "kind": "relay",
            "tone": tone,
            "icon": icon,
            "title": title,
            "meta": " · ".join(meta_parts),
            "subtitle": subtitle,
            "body": _clip(_linkify_backtick_urls(body), MAX_TEXT_CHARS),
        }

    # 2. Coding agent direct updates.
    ca_m = _RE_RELAY_CODING_AGENT.match(text)
    if ca_m:
        sender = ca_m.group(1).strip() or "omp"
        host = (ca_m.group(2) or "").strip()
        cwd = (ca_m.group(3) or "").strip()
        body = ca_m.group(4).strip()
        short_cwd, cwd_base = _shorten_cwd(cwd)
        preview = _clean_preview_line(body, 56)
        title = f"Agent update: {preview}" if preview else f"Agent update: {cwd_base or sender}"
        meta_parts = [sender]
        if cwd_base and cwd_base.lower() not in _GENERIC_CWD_NAMES and cwd_base.lower() not in title.lower():
            meta_parts.append(cwd_base)
        subtitle = " · ".join(p for p in (sender, host, short_cwd) if p)
        return {
            "kind": "relay",
            "tone": "muted",
            "icon": "agent",
            "title": title,
            "meta": " · ".join(meta_parts),
            "subtitle": subtitle,
            "body": _clip(_linkify_backtick_urls(body), MAX_TEXT_CHARS),
        }

    # 3. Generic agent/bot relays
    gen_m = _RE_RELAY_GENERIC.match(text)
    if gen_m:
        sender = gen_m.group(1).strip()
        ctx = (gen_m.group(2) or "").strip()
        body = gen_m.group(3).strip()
        preview = _clean_preview_line(body, 52)
        title = f"{sender}: {preview}" if preview else f"Message from {sender}"
        meta = ctx if (ctx and len(ctx) <= 28) else "Agent relay"
        subtitle = f"{sender} ({ctx})" if ctx else sender
        return {
            "kind": "relay",
            "tone": "muted",
            "icon": "agent",
            "title": title,
            "meta": meta,
            "subtitle": subtitle,
            "body": _clip(_linkify_backtick_urls(body), MAX_TEXT_CHARS),
        }

    return None


def _parse_system_notification(raw_text: str, display_kind: str | None = None) -> dict[str, Any] | None:
    """Parse Hermes internal/system notifications ([IMPORTANT: ...], [ASYNC DELEGATION ...],
    and 'Message from ...' agent relays) into structured dicts for compact collapsible cards,
    or None for normal user/cron messages.
    """
    if not raw_text:
        return None
    text = _strip_internal_footer(raw_text).strip()
    if not text:
        return None
    # Cron deliveries have their own dedicated renderer in host.luau.
    if text.startswith("[Cron delivery:"):
        return None

    relay = _parse_agent_relay(text)
    if relay is not None:
        return relay

    # 1. Background process completions (single or batched)
    body_no_hdr = _RE_PROC_BATCH_HEADER.sub("", text)
    proc_matches = list(_RE_PROC_BLOCK.finditer(body_no_hdr))
    if proc_matches:
        items: list[dict[str, Any]] = []
        any_failed = False
        all_subagents = True
        for m in proc_matches:
            proc_id = m.group(1).strip()
            status_phrase = m.group(2).strip()
            exit_raw = m.group(3)
            sig_raw = m.group(4)
            exit_code: int | None = int(exit_raw) if exit_raw is not None else None
            command, output = _split_cmd_output(m.group(5))
            kind, label, detail = _summarize_bg_command(command)
            if kind != "subagent":
                all_subagents = False
            low_st = status_phrase.lower()
            failed = (
                (exit_code is not None and exit_code != 0)
                or "lost" in low_st
                or "terminated" in low_st
                or "failed" in low_st
            )
            if failed:
                any_failed = True
            meaningful_out = _clean_output_noise(output)
            status_label = status_phrase
            if exit_code is not None:
                sig_part = f", {sig_raw}" if sig_raw else ""
                status_label = f"exit {exit_code}{sig_part}"
            items.append({
                "id": proc_id,
                "kind": kind,
                "label": label,
                "detail": detail,
                "status": status_label,
                "exit_code": exit_code,
                "failed": failed,
                "command": _clip(command, 2000),
                "output": _clip(meaningful_out, 4000),
            })

        noun_s = "Subagent" if all_subagents else "Background process"
        noun_p = "subagents" if all_subagents else "background processes"
        if len(items) == 1:
            it = items[0]
            verb = "failed" if it["failed"] else "finished"
            title = f"{noun_s} {verb}: {it['label']}"
            meta_parts: list[str] = []
            if it["failed"] and it["status"]:
                meta_parts.append(it["status"])
            if it["detail"]:
                meta_parts.append(it["detail"])
            meta = " · ".join(meta_parts)
        else:
            n_fail = sum(1 for it in items if it["failed"])
            suffix = f" ({n_fail} failed)" if n_fail else ""
            title = f"{len(items)} {noun_p} finished{suffix}"
            labels = ", ".join(it["label"] for it in items[:3])
            if len(items) > 3:
                labels += f" +{len(items) - 3}"
            meta = labels
        return {
            "kind": "process",
            "tone": "error" if any_failed else "muted",
            "icon": "shield-alert" if any_failed else ("agent" if all_subagents else "layers"),
            "title": title,
            "meta": meta,
            "items": items,
        }

    # 2. Watch pattern match
    watch_m = _RE_WATCH_BLOCK.match(body_no_hdr)
    if watch_m:
        proc_id = watch_m.group(1).strip()
        pattern = watch_m.group(2).strip()
        command, output = _split_cmd_output(watch_m.group(3))
        kind, label, detail = _summarize_bg_command(command)
        return {
            "kind": "process",
            "tone": "info",
            "icon": "bell",
            "title": f"Watch matched: {label}",
            "meta": f'"{pattern}"' + (f" · {detail}" if detail else ""),
            "items": [{
                "id": proc_id,
                "kind": kind,
                "label": label,
                "detail": detail,
                "status": f'matched "{pattern}"',
                "failed": False,
                "command": _clip(command, 2000),
                "output": _clip(output, 4000),
            }],
        }

    # 3. Async delegation completions / failures
    deleg_body = _RE_DELEG_BATCH_HEADER.sub("", text)
    deleg_m = _RE_ASYNC_DELEG.match(deleg_body)
    if deleg_m or display_kind == "async_delegation_complete":
        if deleg_m:
            tag = deleg_m.group(1).upper()
            deleg_id = deleg_m.group(2).strip()
            rest = deleg_m.group(3).strip()
        else:
            tag = "COMPLETE"
            deleg_id = ""
            rest = deleg_body
        failed = "FAILED" in tag
        goal_m = re.search(r"(?m)^(?:Original goal|Task):\s*(.+)$", rest)
        dur_m = re.search(r"(?:Total duration|Duration):\s*([^\s\n]+)", rest)
        goal = goal_m.group(1).strip() if goal_m else ""
        if len(goal) > 64:
            goal = goal[:61].rstrip() + "..."
        if "BATCH" in tag:
            title = f"Subagent batch finished{': ' + goal if goal else ''}"
        elif failed:
            title = f"Subagent failed{': ' + goal if goal else ''}"
        else:
            title = f"Subagent finished{': ' + goal if goal else ''}"
        meta_parts = [p for p in (deleg_id, dur_m.group(1) if dur_m else "") if p]
        return {
            "kind": "delegation",
            "tone": "error" if failed else "muted",
            "icon": "shield-alert" if failed else "agent",
            "title": title,
            "meta": " · ".join(meta_parts),
            "body": _clip(rest, MAX_TEXT_CHARS),
        }

    # 4. Background process heartbeat
    hb_m = _RE_BG_HEARTBEAT.match(text)
    if hb_m:
        proc_id = hb_m.group(1).strip()
        summary = hb_m.group(3).strip()
        command, output = _split_cmd_output(hb_m.group(4))
        kind, label, detail = _summarize_bg_command(command)
        return {
            "kind": "process",
            "tone": "muted",
            "icon": "clock",
            "title": f"Still running: {label}",
            "meta": detail or summary[:48],
            "items": [{
                "id": proc_id,
                "kind": kind,
                "label": label,
                "detail": detail,
                "status": summary,
                "failed": False,
                "command": _clip(command, 2000),
                "output": _clip(_clean_output_noise(output), 4000),
            }],
        }

    # 5. Generic [IMPORTANT: ...] or gateway internal_notification fallback
    imp_m = _RE_GENERIC_IMPORTANT.match(text)
    if imp_m:
        inner = imp_m.group(1).strip()
        first_line = inner.splitlines()[0].strip() if inner else "System notice"
        title = first_line[:69].rstrip() + "..." if len(first_line) > 72 else first_line
        body = "\n".join(inner.splitlines()[1:]).strip() if "\n" in inner else ""
        return {
            "kind": "system",
            "tone": "muted",
            "icon": "info",
            "title": title,
            "meta": "System notice",
            "body": _clip(body, MAX_TEXT_CHARS),
        }

    if display_kind in ("internal_notification", "process_complete"):
        first_line = text.splitlines()[0].strip()
        title = first_line[:69].rstrip() + "..." if len(first_line) > 72 else first_line
        return {
            "kind": "system",
            "tone": "muted",
            "icon": "info",
            "title": title,
            "meta": "System notice",
            "body": _clip(text, MAX_TEXT_CHARS),
        }

    return None


def _linkify_backtick_urls(text: str) -> str:
    """Turn Telegram-style backticked bare URLs into native clickable Markdown links.

    Skips fenced code blocks so code examples remain untouched.
    """
    if "`http" not in text:
        return text
    out_lines: list[str] = []
    in_fence = False
    fence_char = ""
    for line in text.splitlines(keepends=True):
        m = _RE_FENCE.match(line)
        if m:
            marker = m.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
            elif marker[0] == fence_char:
                in_fence = False
                fence_char = ""
            out_lines.append(line)
            continue
        if not in_fence and "`http" in line:
            line = _RE_BACKTICK_URL.sub(
                lambda hit: f"[{hit.group(1)}]({hit.group(1)})",
                line,
            )
        out_lines.append(line)
    return "".join(out_lines)


def _short_url_label(url: str) -> str:
    s = re.sub(r"^https?://", "", url)
    s = re.sub(r"^www\.", "", s)
    s = s.rstrip("/")
    return s if len(s) <= 36 else s[:33] + "..."


def _extract_links(text: str) -> list[dict[str, str]]:
    """Extract up to MAX_LINKS_PER_MSG unique clickable URLs and existing local file paths."""
    links: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(href: str, label: str) -> None:
        if len(links) >= MAX_LINKS_PER_MSG or href in seen:
            return
        seen.add(href)
        links.append({"href": href, "label": label})

    for m in _RE_MD_LINK.finditer(text):
        url = m.group(2).rstrip(".,;:!?")
        lbl = m.group(1).strip()
        if not lbl or lbl.startswith("http"):
            lbl = _short_url_label(url)
        elif len(lbl) > 36:
            lbl = lbl[:33] + "..."
        add(url, lbl)

    for m in _RE_BARE_URL.finditer(text):
        url = m.group(1).rstrip(".,;:!?*_")
        if url:
            add(url, _short_url_label(url))

    for m in _RE_LOCAL_FILE.finditer(text):
        raw = m.group(1)
        base_path = re.sub(r":\d+(?:-\d+)?$", "", raw)
        resolved = Path(base_path).expanduser()
        try:
            if resolved.is_file():
                add(raw, resolved.name)
        except OSError:
            pass

    return links


def _mime_for_path(path: Path) -> str | None:
    return _IMAGE_MIMES.get(path.suffix.lower())


def _extract_images(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Extract local image paths and inline data-URI images from Hermes message text.

    Returns (cleaned_text, images) where each image entry is
    {path, mime, name} or {data_b64, mime, name}.
    """
    images: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    def add_path(raw_path: str) -> bool:
        p_str = raw_path.strip().strip("\"'")
        if p_str.startswith("file://"):
            p_str = p_str[7:]
        if p_str.startswith("~/"):
            p_str = str(Path.home() / p_str[2:])
        p = Path(p_str)
        mime = _mime_for_path(p)
        if mime is None:
            return False
        try:
            st = p.stat()
            if not p.is_file() or st.st_size <= 0 or st.st_size > MAX_IMAGE_BYTES:
                return False
        except OSError:
            return False
        key = str(p)
        if key not in seen_paths:
            seen_paths.add(key)
            images.append({"path": key, "mime": mime, "name": p.name})
        return True

    def _sub_attached(m: re.Match[str]) -> str:
        return "" if add_path(m.group(1)) else m.group(0)

    def _sub_at_image(m: re.Match[str]) -> str:
        raw = m.group(1) or m.group(2) or m.group(3) or ""
        return "" if add_path(raw) else m.group(0)

    def _sub_media(m: re.Match[str]) -> str:
        return "" if add_path(m.group(1)) else m.group(0)

    def _sub_md_img(m: re.Match[str]) -> str:
        return "" if add_path(m.group(2)) else m.group(0)

    def _sub_data_img(m: re.Match[str]) -> str:
        mime = m.group(1).lower()
        if mime == "image/jpg":
            mime = "image/jpeg"
        b64 = re.sub(r"\s+", "", m.group(2))
        if 0 < len(b64) <= (MAX_IMAGE_BYTES * 4) // 3:
            ext = mime.split("/", 1)[1]
            images.append({"data_b64": b64, "mime": mime, "name": f"image.{ext}"})
            return ""
        return m.group(0)

    cleaned = _RE_IMAGE_ATTACHED.sub(_sub_attached, text)
    cleaned = _RE_AT_IMAGE.sub(_sub_at_image, cleaned)
    cleaned = _RE_MEDIA_LINE.sub(_sub_media, cleaned)
    cleaned = _RE_MD_LOCAL_IMG.sub(_sub_md_img, cleaned)
    cleaned = _RE_DATA_IMG.sub(_sub_data_img, cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, images


_LOCAL_SLASH_Q = {"text": "q", "display": "/q", "meta": "Queue a message for the next turn"}


def _with_local_slash_items(items: list[Any]) -> list[dict[str, Any]]:
    """Expose Tern's `/q` shortcut in slash completion and `/help`."""
    out = [it for it in items if isinstance(it, dict)]
    def name_of(it: dict[str, Any]) -> str:
        raw = str(it.get("text") or it.get("display") or "").strip()
        return raw.lstrip("/").split(None, 1)[0].lower() if raw else ""
    if not any(name_of(it) == "q" for it in out):
        out.insert(0, dict(_LOCAL_SLASH_Q))
    return out


def emit(obj: dict[str, Any]) -> None:
    try:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        os._exit(0)


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n\n... (truncated)"


def _served_profiles() -> list[str]:
    state_path = HERMES_HOME / "gateway_state.json"
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        served = data.get("served_profiles")
        if isinstance(served, list) and served:
            return [str(p) for p in served]
    except Exception:
        pass
    return ["default"]


def _profile_to_agent_prefix(profile: str) -> str:
    return "main" if profile == "default" else profile


def _discover_telegram_routes() -> dict[str, dict[str, Any]]:
    """Return {profile: {session_key, session_id, updated_at, label}} for served profiles."""
    served = _served_profiles()
    db_path = HERMES_HOME / "state.db"
    routes: dict[str, dict[str, Any]] = {}
    if not db_path.exists():
        return routes
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        rows = conn.execute(
            "SELECT session_key, json_extract(entry_json, '$.session_id'), updated_at "
            "FROM gateway_routing "
            "WHERE session_key LIKE 'agent:%:telegram:dm:%' "
            "ORDER BY updated_at DESC"
        ).fetchall()
        conn.close()
    except Exception:
        return routes

    by_prefix: dict[str, tuple[str, str, float]] = {}
    for session_key, session_id, updated_at in rows:
        if not isinstance(session_key, str) or not isinstance(session_id, str) or not session_id:
            continue
        parts = session_key.split(":")
        if len(parts) < 5 or parts[0] != "agent":
            continue
        prefix = parts[1]
        if prefix not in by_prefix:
            by_prefix[prefix] = (session_key, session_id, float(updated_at or 0.0))

    for profile in served:
        prefix = _profile_to_agent_prefix(profile)
        hit = by_prefix.get(prefix)
        if hit is not None:
            routes[profile] = {
                "profile": profile,
                "label": "Hermes" if profile == "default" else profile.capitalize(),
                "session_key": hit[0],
                "session_id": hit[1],
                "updated_at": hit[2],
            }
    return routes


def _lookup_route_session_id(session_key: str) -> str | None:
    db_path = HERMES_HOME / "state.db"
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
        row = conn.execute(
            "SELECT json_extract(entry_json, '$.session_id') "
            "FROM gateway_routing WHERE session_key = ?",
            (session_key,),
        ).fetchone()
        conn.close()
        return row[0] if row and isinstance(row[0], str) and row[0] else None
    except Exception:
        return None


def _profile_state_db(profile: str) -> Path | None:
    home = HERMES_HOME if profile == "default" else (HERMES_HOME / "profiles" / profile)
    db_path = home / "state.db"
    if not db_path.exists():
        db_path = HERMES_HOME / "state.db"
    return db_path if db_path.exists() else None


def _lookup_session_model(profile: str, session_id: str) -> str:
    db_path = _profile_state_db(profile)
    if db_path is None:
        return ""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
        row = conn.execute("SELECT model FROM sessions WHERE id = ?", (session_id,)).fetchone()
        conn.close()
        return str(row[0]) if row and row[0] else ""
    except Exception:
        return ""


def _lookup_session_head(profile: str, session_id: str) -> tuple[int, int]:
    """Return (max_message_id, message_count) for session_id from state.db."""
    db_path = _profile_state_db(profile)
    if db_path is None or not session_id:
        return (0, 0)
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
        row = conn.execute(
            "SELECT COALESCE(MAX(id), 0), COUNT(*) FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        conn.close()
        if row:
            return (int(row[0] or 0), int(row[1] or 0))
    except Exception:
        pass
    return (0, 0)


def _tool_target(msg: dict[str, Any]) -> str:
    ctx = msg.get("context")
    if isinstance(ctx, str) and ctx.strip():
        return _clip(ctx.strip().replace("\n", " "), MAX_TOOL_PREVIEW)
    args = msg.get("args")
    if isinstance(args, dict):
        for key in ("command", "path", "file_path", "query", "url", "pattern", "task", "prompt"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                first = val.strip().splitlines()[0]
                return _clip(first, MAX_TOOL_PREVIEW)
    return ""


def _normalize_turns(display_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group raw display_messages (user / assistant / tool) into clean chat turns."""
    turns: list[dict[str, Any]] = []
    current_asst: dict[str, Any] | None = None
    seen_turn_ids: set[str] = set()
    seen_tool_ids: set[str] = set()
    seq = 0
    last_turn_start_ts = 0.0

    def unique_turn_id(prefix: str, row_id: Any) -> str:
        nonlocal seq
        seq += 1
        base = f"{prefix}-{row_id}" if row_id is not None else f"{prefix}-{seq}"
        if base in seen_turn_ids:
            base = f"{base}-{seq}"
        seen_turn_ids.add(base)
        return base

    def flush_asst() -> None:
        nonlocal current_asst
        if current_asst is None:
            return
        parts = current_asst["parts"]
        was_silent = bool(current_asst.pop("_silent", False))
        # Drop pure [SILENT] turns that had no user-visible text, images, or tool calls.
        if was_silent and not any(p.get("kind") in ("md", "tool") for p in parts):
            current_asst = None
            seen_tool_ids.clear()
            return
        if parts:
            # Stamp approximate per-step `at` (ms) and `took` (ms) from consecutive timestamps
            # so Tern's native Work Fold displays accurate "Worked for Xs" / "Thought for Ys".
            start_ts = float(current_asst.get("_start_ts") or 0.0)
            prev_ts = start_ts
            end_ts = float(current_asst.get("ts") or 0.0)
            for part in parts:
                pts = float(part.pop("_ts", 0.0) or 0.0)
                if pts > 0:
                    # Only advance prev_ts monotonically and ignore out-of-order /
                    # pre-turn cached rows whose timestamps precede this turn.
                    if start_ts <= 0 or pts >= start_ts:
                        part["at"] = int(pts * 1000)
                        if prev_ts > 0 and pts >= prev_ts:
                            delta_ms = int((pts - prev_ts) * 1000)
                            if 0 < delta_ms < 600_000:
                                part["took"] = delta_ms
                        if pts > prev_ts:
                            prev_ts = pts
                        if pts > end_ts:
                            end_ts = pts
            if start_ts > 0 and end_ts > start_ts:
                turn_ms = int((end_ts - start_ts) * 1000)
                if 1000 <= turn_ms < 3_600_000:
                    current_asst["took_ms"] = turn_ms
            current_asst.pop("_start_ts", None)
            turns.append(current_asst)
        current_asst = None
        seen_tool_ids.clear()

    for raw in display_messages:
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "")
        ts = raw.get("timestamp")
        ts_num = float(ts) if isinstance(ts, (int, float)) else 0.0
        row_id = raw.get("row_id")
        display_kind = raw.get("display_kind")
        if display_kind == "hidden":
            continue

        if role == "user":
            flush_asst()
            raw_text = str(raw.get("text") or raw.get("content") or "").strip()
            if not raw_text:
                continue
            notice = _parse_system_notification(raw_text, display_kind if isinstance(display_kind, str) else None)
            if notice is not None:
                last_turn_start_ts = ts_num
                turns.append({
                    "id": unique_turn_id("u", row_id),
                    "role": "user",
                    "ts": ts_num,
                    "notice": notice,
                })
                continue
            stripped_text = _strip_internal_footer(raw_text)
            cleaned_text, images = _extract_images(stripped_text)
            if not cleaned_text and not images:
                continue
            last_turn_start_ts = ts_num
            turn_obj: dict[str, Any] = {
                "id": unique_turn_id("u", row_id),
                "role": "user",
                "ts": ts_num,
                "text": _clip(cleaned_text, MAX_TEXT_CHARS),
            }
            if images:
                turn_obj["images"] = images
            if cleaned_text:
                links = _extract_links(cleaned_text)
                if links:
                    turn_obj["links"] = links
            turns.append(turn_obj)
        elif role == "assistant":
            raw_text = str(raw.get("text") or raw.get("content") or "").strip()
            reasoning = str(raw.get("reasoning") or raw.get("reasoning_content") or "").strip()
            cleaned_text, images = _extract_images(raw_text) if raw_text else ("", [])
            cleaned_text, was_silent = _clean_silent_reply(cleaned_text)
            if was_silent and not images:
                if current_asst is not None:
                    current_asst["_silent"] = True
                    if ts_num > 0:
                        current_asst["ts"] = ts_num
                    if reasoning:
                        current_asst["parts"].append({
                            "kind": "thinking",
                            "text": _clip(reasoning, MAX_THINKING_CHARS),
                            "_ts": ts_num,
                        })
                continue
            if not cleaned_text and not images and not reasoning:
                continue
            if current_asst is None:
                current_asst = {
                    "id": unique_turn_id("a", row_id),
                    "role": "assistant",
                    "ts": ts_num,
                    "_start_ts": last_turn_start_ts or ts_num,
                    "parts": [],
                }
            if ts_num > 0:
                current_asst["ts"] = ts_num
            if reasoning:
                current_asst["parts"].append({
                    "kind": "thinking",
                    "text": _clip(reasoning, MAX_THINKING_CHARS),
                    "_ts": ts_num,
                })
            if cleaned_text or images:
                formatted_text = _linkify_backtick_urls(cleaned_text) if cleaned_text else ""
                md_part: dict[str, Any] = {
                    "kind": "md",
                    "text": _clip(formatted_text, MAX_TEXT_CHARS),
                    "_ts": ts_num,
                }
                if images:
                    md_part["images"] = images
                current_asst["parts"].append(md_part)
        elif role == "tool":
            name = str(raw.get("name") or "tool")
            target = _tool_target(raw)
            raw_call_id = raw.get("tool_call_id")
            if isinstance(raw_call_id, str) and raw_call_id:
                if raw_call_id in seen_tool_ids:
                    continue
                seen_tool_ids.add(raw_call_id)
                call_id = raw_call_id
            else:
                call_id = f"t-{seq}-{len(turns)}"
            if current_asst is None:
                current_asst = {
                    "id": unique_turn_id("a", None),
                    "role": "assistant",
                    "ts": ts_num,
                    "_start_ts": last_turn_start_ts or ts_num,
                    "parts": [],
                }
            if ts_num > 0:
                current_asst["ts"] = ts_num
            current_asst["parts"].append({
                "kind": "tool",
                "id": call_id,
                "name": name,
                "target": target,
                "status": "done",
                "_ts": ts_num,
            })

    flush_asst()
    return turns


def _normalize_pending(raw_pending: Any) -> list[dict[str, Any]]:
    """Extract visible queued/steering admissions from session.resume / session.info pending lists."""
    out: list[dict[str, Any]] = []
    if not isinstance(raw_pending, list):
        return out
    for row in raw_pending:
        if not isinstance(row, dict):
            continue
        if row.get("display_kind") == "hidden":
            continue
        status = str(row.get("status") or "")
        steering = bool(row.get("steering"))
        if status != "queued" and not steering:
            continue
        text = str(row.get("text") or row.get("user") or "").strip()
        if not text:
            continue
        out.append({
            "id": str(row.get("admission_id") or row.get("input_id") or ""),
            "text": _clip(text, 400),
            "status": "steered" if steering else "queued",
        })
    return out


class HermesBridge:
    def __init__(self, profile: str = "default", pane: str = "0") -> None:
        self.profile = profile
        self.dropbox = CLIP_DROPBOX_DIR / pane
        self.binding = ""
        self._compress_requests: dict[str, tuple[str, str]] = {}
        self.epoch = None
        self.sequence = 0
        self.last_request = 0
        self.stopping = False
        self.session_key: str | None = None
        self.session_id: str | None = None
        self.stored_session_id: str | None = None
        self.subscription_id: str | None = None
        self.execution_generation: int | None = None
        self.revision: int = 0
        self.client: Any = None
        self.running = False
        self.model = ""
        self.provider = ""
        self.reasoning = ""
        self.context_used = 0
        self.context_max = 0
        self.all_turns: list[dict[str, Any]] = []
        self.bg_workers: list[dict[str, Any]] = []
        self._bg_workers_sig: tuple[Any, ...] = ()
        self.history_start = 0
        self.routes: dict[str, dict[str, Any]] = {}
        self.stop_event = asyncio.Event()
        self.rpc_lock = asyncio.Lock()
        self._last_db_head: tuple[int, int] = (0, 0)
        self._last_event_mono: float = 0.0
        self._running_since_mono: float = 0.0

        # Streaming state for an in-flight turn
        self._delta_buf: list[str] = []
        self._reasoning_buf: list[str] = []
        self._silence_hold: str = ""
        self._stream_emitted: bool = False
        self._last_flush = 0.0
        self._flush_task: asyncio.Task[Any] | None = None
        self._resync_task: asyncio.Task[Any] | None = None
        self._catalog_task: asyncio.Task[Any] | None = None

    def _profile_params(self) -> dict[str, Any]:
        return {} if self.profile == "default" else {"profile": self.profile}

    def _profiles_list(self) -> list[dict[str, str]]:
        return [
            {"id": p, "label": info["label"]}
            for p, info in self.routes.items()
        ]

    async def _detach_current(self) -> None:
        if self.client is not None and self.session_id and self.subscription_id:
            try:
                await self.client.rpc(
                    "session.detach",
                    session_id=self.session_id,
                    subscription_id=self.subscription_id,
                    **self._profile_params(),
                )
            except Exception:
                pass
        self.subscription_id = None

    async def attach(
        self,
        profile: str | None = None,
        *,
        preserve_window: bool = False,
    ) -> bool:
        if self.client is None:
            return False
        async with self.rpc_lock:
            self.routes = _discover_telegram_routes()
            if not self.routes:
                emit({
                    "type": "error",
                    "message": "No active Telegram DM routes found in ~/.hermes/state.db.",
                })
                return False

            target_profile = profile or self.profile
            if target_profile not in self.routes:
                emit({"type": "error", "message": "No Telegram DM for the selected profile."})
                return False

            route = self.routes[target_profile]
            # A newer DM must never steal an open pane. Only follow rotation of its own key.
            if self.session_key and target_profile == self.profile:
                sid = _lookup_route_session_id(self.session_key)
                if not sid:
                    emit({"type": "error", "message": "DM unavailable. Waiting for the route to return."})
                    return False
                route.update(session_key=self.session_key, session_id=sid)
            switching = target_profile != self.profile or (
                self.session_id is not None
                and self.stored_session_id != route["session_id"]
            )
            if switching:
                await self._detach_current()

            target_sid = route["session_id"]
            # A write during resume must still be visible to the route watcher.
            head = _lookup_session_head(target_profile, target_sid)

            res: dict[str, Any] | None = None
            reason = "unavailable"
            for attempt in range(ATTACH_RETRY_ATTEMPTS):
                try:
                    res = await self.client.rpc(
                        "session.resume",
                        session_id=target_sid,
                        display_projection=True,
                        **self._profile_params(),
                    )
                    break
                except GatewayClientError as exc:
                    # Transport dropped: let run()'s reconnect loop handle it.
                    if not isinstance(exc, GatewayRPCError):
                        raise
                    reason = str(exc)
                    if attempt + 1 < ATTACH_RETRY_ATTEMPTS:
                        await asyncio.sleep(0.25 * (2**attempt))

            if res is None:
                emit({"type": "error", "message": f"Session attach failed ({reason})."})
                return False

            if switching or not self.binding:
                self._compress_requests.clear()
                self.binding = uuid.uuid4().hex
                self.provider = self.reasoning = ""
                self.context_used = self.context_max = 0
            if switching or not res.get("running") or self.execution_generation != res.get("execution_generation"):
                self._clear_stream_buffers()
                self.stopping = False
            self.epoch = res.get("replay_epoch")
            self.sequence = res.get("last_sequence", 0)
            self.session_key = route["session_key"]
            self.session_id = str(res.get("session_id") or target_sid)
            # Compression can map the physical route tip to a different logical RPC owner.
            self.stored_session_id = target_sid
            self.subscription_id = res.get("subscription_id")
            was_running = self.running
            self.running = bool(res.get("running"))
            now_mono = time.monotonic()
            if self.running and not was_running:
                self._running_since_mono = now_mono
            elif not self.running:
                self._running_since_mono = 0.0
            self._last_event_mono = now_mono
            self.execution_generation = res.get("execution_generation")
            rev = res.get("revision")
            if isinstance(rev, int):
                self.revision = rev
            self.model = _lookup_session_model(self.profile, self.stored_session_id or self.session_id)
            await self._fetch_session_meta_locked()
            self.bg_workers = await self._fetch_bg_workers_locked()
            self._bg_workers_sig = self._workers_signature(self.bg_workers)

            raw_msgs = res.get("display_messages", res.get("messages")) or []
            turns = _normalize_turns(raw_msgs)
            # Pin the first loaded turn, not the distance from the moving tail.
            # Rotation or a rewritten transcript starts a fresh page.
            start = self.history_start
            if (switching or not preserve_window or start >= len(self.all_turns)
                    or start >= len(turns) or turns[start]["id"] != self.all_turns[start]["id"]):
                self.history_start = max(0, len(turns) - INITIAL_TURN_LIMIT)
            self.all_turns = turns
            self._last_db_head = head
            self._emit_snapshot(
                res.get("prompts") or [],
                _normalize_pending(res.get("pending")),
                bool(res.get("queue_held")),
            )
            if switching:
                self._schedule_catalogs()
            return True
    async def _fetch_session_meta_locked(self) -> None:
        if self.client is None or not self.session_id:
            return
        try:
            stats = await self.client.rpc(
                "session.stats",
                session_id=self.session_id,
                **self._profile_params(),
            )
            if isinstance(stats, dict):
                m = stats.get("model")
                if isinstance(m, str) and m:
                    self.model = m
                p = stats.get("provider")
                if isinstance(p, str) and p:
                    self.provider = p
                ctx_used = stats.get("context_tokens")
                if not isinstance(ctx_used, int) or ctx_used <= 0:
                    ctx_used = stats.get("last_prompt_tokens")
                if isinstance(ctx_used, int) and ctx_used >= 0:
                    self.context_used = ctx_used
                ctx_max = stats.get("context_length")
                if isinstance(ctx_max, int) and ctx_max > 0:
                    self.context_max = ctx_max
        except Exception:
            pass
        try:
            rc = await self.client.rpc(
                "session.info",
                session_id=self.session_id,
                **self._profile_params(),
            )
            if isinstance(rc, dict):
                val = rc.get("reasoning_effort")
                if isinstance(val, str):
                    self.reasoning = val.strip().lower()
        except Exception:
            pass

    @staticmethod
    def _workers_signature(workers: list[dict[str, Any]]) -> tuple[Any, ...]:
        return tuple(
            (w.get("id"), w.get("kind"), w.get("label"), w.get("detail"), int(w.get("started_at") or 0))
            for w in workers
        )

    async def _fetch_bg_workers_locked(self) -> list[dict[str, Any]]:
        if self.client is None or not self.session_id:
            return []
        workers: list[dict[str, Any]] = []
        seen: set[str] = set()
        try:
            res = await self.client.rpc(
                "process.list",
                session_id=self.session_id,
                _timeout=5,
                **self._profile_params(),
            )
            procs = res.get("processes") if isinstance(res, dict) else None
            if isinstance(procs, list):
                for p in procs:
                    if not isinstance(p, dict):
                        continue
                    if str(p.get("status") or "").lower() != "running" or p.get("exited_at") is not None:
                        continue
                    pid = str(p.get("session_id") or "")
                    if not pid or pid in seen:
                        continue
                    seen.add(pid)
                    kind, label, detail = _summarize_bg_command(str(p.get("command") or ""))
                    started = p.get("started_epoch")
                    started_num = float(started) if isinstance(started, (int, float)) else 0.0
                    workers.append({
                        "id": pid,
                        "kind": kind,
                        "label": label,
                        "detail": detail,
                        "started_at": started_num,
                    })
        except Exception:
            pass
        try:
            res = await self.client.rpc(
                "subagent.list",
                session_id=self.session_id,
                _timeout=5,
                **self._profile_params(),
            )
            subs = res.get("subagents") if isinstance(res, dict) else None
            if isinstance(subs, list):
                for sa in subs:
                    if not isinstance(sa, dict):
                        continue
                    st = str(sa.get("status") or "").lower()
                    if st in ("completed", "done", "failed", "error", "cancelled", "interrupted"):
                        continue
                    sid = str(sa.get("subagent_id") or "")
                    if not sid or sid in seen:
                        continue
                    seen.add(sid)
                    goal = " ".join(str(sa.get("goal") or "Subagent task").split())
                    label = goal[:61].rstrip() + "..." if len(goal) > 64 else goal
                    d_parts: list[str] = []
                    if sa.get("last_tool"):
                        d_parts.append(str(sa["last_tool"]))
                    if sa.get("model"):
                        d_parts.append(_short_model_name(str(sa["model"])))
                    started = sa.get("started_at")
                    started_num = float(started) if isinstance(started, (int, float)) else 0.0
                    workers.append({
                        "id": sid,
                        "kind": "subagent",
                        "label": label,
                        "detail": " · ".join(d_parts),
                        "started_at": started_num,
                    })
        except Exception:
            pass
        workers.sort(key=lambda w: (w.get("started_at") or 0.0, str(w.get("id") or "")))
        return workers

    async def _sync_bg_workers(self) -> None:
        async with self.rpc_lock:
            await self._update_workers()

    async def _update_workers(self) -> None:
        if self.client is None or not self.session_id:
            return
        workers = await self._fetch_bg_workers_locked()
        sig = self._workers_signature(workers)
        if sig != self._bg_workers_sig:
            self.bg_workers = workers
            self._bg_workers_sig = sig
            emit({"type": "bg_workers", "workers": workers})

    def _emit_meta(self) -> None:
        emit({
            "type": "meta",
            "model": self.model,
            "provider": self.provider,
            "reasoning": self.reasoning,
            "context_used": self.context_used,
            "context_max": self.context_max,
        })

    def _schedule_catalogs(self) -> None:
        if self._catalog_task is not None and not self._catalog_task.done():
            self._catalog_task.cancel()
        self._catalog_task = asyncio.create_task(self._fetch_catalogs())

    async def _fetch_catalogs(self) -> None:
        async with self.rpc_lock:
            await self._fetch_model_options()
            await self._fetch_slash_catalog()

    async def _fetch_model_options(self) -> None:
        if self.client is None or not self.session_id:
            return
        try:
            mo = await self.client.rpc(
                "model.options",
                session_id=self.session_id,
                **self._profile_params(),
            )
            if not isinstance(mo, dict):
                return
            providers_out: list[dict[str, Any]] = []
            for p in mo.get("providers") or []:
                if not isinstance(p, dict):
                    continue
                models = [str(m) for m in (p.get("models") or []) if isinstance(m, str) and m]
                if not models:
                    continue
                providers_out.append({
                    "slug": str(p.get("slug") or ""),
                    "name": str(p.get("name") or p.get("slug") or ""),
                    "is_current": bool(p.get("is_current")),
                    "models": models,
                })
            if isinstance(mo.get("model"), str) and mo["model"]:
                self.model = mo["model"]
            if isinstance(mo.get("provider"), str) and mo["provider"]:
                self.provider = mo["provider"]
            emit({
                "type": "model_options",
                "model": self.model,
                "provider": self.provider,
                "providers": providers_out,
            })
        except Exception:
            pass

    async def _fetch_slash_catalog(self) -> None:
        if self.client is None or not self.session_id:
            return
        try:
            res = await self.client.rpc(
                "complete.slash",
                session_id=self.session_id,
                text="/",
                **self._profile_params(),
            )
            items = res.get("items") if isinstance(res, dict) else []
            if isinstance(items, list):
                emit({
                    "type": "slash_catalog",
                    "items": _with_local_slash_items(items)[:160],
                })
        except Exception:
            pass

    async def _mutate_session(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.client is None or not self.session_id:
            raise RuntimeError("Not connected to Hermes gateway")
        params = {"session_id": self.session_id, "request_id": uuid.uuid4().hex,
                  "expected_revision": self.revision, "operation": operation, "payload": payload,
                  **self._profile_params()}
        if self.execution_generation is not None:
            params["expected_generation"] = self.execution_generation
        result = await self.client.rpc("session.mutate", **params)
        self.revision = result.get("revision", self.revision)
        return result

    def _emit_snapshot(
        self,
        open_requests: list[Any] | None = None,
        pending_queue: list[dict[str, Any]] | None = None,
        held: bool = False,
    ) -> None:
        total = len(self.all_turns)
        payload: dict[str, Any] = {
            "type": "snapshot",
            "profile": self.profile,
            "label": self.routes.get(self.profile, {}).get("label", "Hermes"),
            "profiles": self._profiles_list(),
            "session_id": self.session_id or "",
            "session_key": self.session_key or "",
            "running": self.running,
            "model": self.model,
            "provider": self.provider,
            "reasoning": self.reasoning,
            "context_used": self.context_used,
            "context_max": self.context_max,
            "total": total,
            "hidden": self.history_start,
            "turns": self.all_turns[self.history_start:] if self.history_start else self.all_turns,
            "bg_workers": self.bg_workers,
            "binding": self.binding,
            "generation": self.execution_generation,
            "held": held,
        }
        if pending_queue is not None:
            payload["pending_queue"] = pending_queue
            payload["approvals"] = [p for p in open_requests or [] if p.get("kind") == "approval"]
        emit(payload)

    def _schedule_flush(self) -> None:
        if self._flush_task is not None and not self._flush_task.done():
            return
        self._flush_task = asyncio.create_task(self._flush_deltas_soon())

    async def _flush_deltas_soon(self) -> None:
        elapsed = time.monotonic() - self._last_flush
        if elapsed < DELTA_FLUSH_INTERVAL_S:
            await asyncio.sleep(DELTA_FLUSH_INTERVAL_S - elapsed)
        self._flush_deltas_now()

    def _flush_deltas_now(self) -> None:
        self._last_flush = time.monotonic()
        if self._delta_buf:
            chunk = "".join(self._delta_buf)
            self._delta_buf.clear()
            emit({"type": "delta", "text": chunk})
        if self._reasoning_buf:
            chunk = "".join(self._reasoning_buf)
            self._reasoning_buf.clear()
            emit({"type": "thinking_delta", "text": chunk})

    def _clear_stream_buffers(self) -> None:
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
        self._flush_task = None
        self._delta_buf.clear()
        self._reasoning_buf.clear()
        self._silence_hold = ""
        self._stream_emitted = False

    async def _resync_after_turn(self, delay: float = 0.25) -> None:
        await asyncio.sleep(delay)
        if self.client is None or not self.session_key:
            return
        if not delay or not self.running or self.stopping:
            await self.attach(self.profile, preserve_window=True)

    def _schedule_resync(self, delay: float = 0.15) -> None:
        if self._resync_task is None or self._resync_task.done():
            self._resync_task = asyncio.create_task(self._resync_after_turn(delay))

    async def _fetch_clipboard_image(self) -> tuple[str | None, str | None]:
        """Fetch an image from the local Wayland clipboard or an explicit SSH host.

        Returns (saved_path, error_or_notice).
        """
        CLIP_SAVE_DIR.mkdir(parents=True, exist_ok=True)
        remote = os.environ.get("HERMES_CHAT_CLIPBOARD_HOST")
        if remote and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", remote):
            return None, "Invalid clipboard SSH host."
        command = (["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", remote]
                   if remote and not os.environ.get("WAYLAND_DISPLAY") else ["bash", "-lc"])
        detect_cmd = (
            'WD="${WAYLAND_DISPLAY:-$(ls /run/user/$(id -u) 2>/dev/null | grep -m1 "^wayland-[0-9]$")}"; '
            '[ -n "$WD" ] && WAYLAND_DISPLAY="$WD" wl-paste --list-types 2>/dev/null || true'
        )

        try:
            proc = await asyncio.create_subprocess_exec(
                *command, detect_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        except Exception as exc:
            return None, f"Could not inspect clipboard: {exc}"

        types = [line.strip().lower() for line in out_b.decode("utf-8", errors="replace").splitlines() if line.strip()]
        chosen_mime: str | None = None
        for cand in ("image/png", "image/jpeg", "image/webp", "image/gif"):
            if cand in types:
                chosen_mime = cand
                break
        if chosen_mime is None:
            return None, "No image in clipboard (copy a screenshot or image first)."

        grab_cmd = (
            'WD="${WAYLAND_DISPLAY:-$(ls /run/user/$(id -u) 2>/dev/null | grep -m1 "^wayland-[0-9]$")}"; '
            f'WAYLAND_DISPLAY="$WD" wl-paste --type {chosen_mime} 2>/dev/null'
        )

        try:
            proc2 = await asyncio.create_subprocess_exec(
                *command, grab_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            img_bytes, _ = await asyncio.wait_for(proc2.communicate(), timeout=8.0)
        except Exception as exc:
            return None, f"Clipboard image read failed: {exc}"

        if not img_bytes or len(img_bytes) > MAX_IMAGE_BYTES:
            return None, "Clipboard image is empty or exceeds 10 MB."

        ext = _MIME_TO_EXT.get(chosen_mime, ".png")
        dest = CLIP_SAVE_DIR / f"hermes-clip-{uuid.uuid4().hex[:12]}{ext}"
        dest.write_bytes(img_bytes)
        return str(dest), None

    async def clipboard_watcher(self) -> None:
        """Pick up clipboard images staged by window.luau for this pane."""
        try:
            self.dropbox.mkdir(parents=True, exist_ok=True)
            CLIP_SAVE_DIR.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        while not self.stop_event.is_set():
            await asyncio.sleep(CLIP_WATCH_INTERVAL_S)
            try:
                entries = sorted(self.dropbox.iterdir(), key=lambda p: p.stat().st_mtime)
            except OSError:
                continue
            for entry in entries:
                if entry.name.startswith(".") or entry.suffix.lower() not in _IMAGE_MIMES:
                    continue
                try:
                    if not entry.is_file():
                        continue
                    dest = CLIP_SAVE_DIR / f"hermes-clip-{uuid.uuid4().hex[:12]}{entry.suffix.lower()}"
                    entry.replace(dest)
                    mime = _IMAGE_MIMES[dest.suffix.lower()]
                    emit({
                        "type": "attach_image",
                        "path": str(dest),
                        "mime": mime,
                        "name": dest.name,
                    })
                except OSError:
                    continue

    @staticmethod
    def _format_stamp(ts: Any) -> str:
        if isinstance(ts, (int, float)) and ts > 0:
            try:
                return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
            except (ValueError, OSError, OverflowError):
                pass
        return ""

    async def _exec_readonly_slash_fallback(self, cmd_name: str, cmd_arg: str) -> str | None:
        """Answer read-only slash commands via canonical read RPCs when slash.exec is refused
        (e.g. Telegram-routed sessions where session_commands.py requires Platform.LOCAL)."""
        if self.client is None or not self.session_id:
            return None
        name = cmd_name.lower()
        if name == "status":
            info: dict[str, Any] = {}
            stats: dict[str, Any] = {}
            try:
                r = await self.client.rpc(
                    "session.info",
                    session_id=self.session_id,
                    **self._profile_params(),
                )
                if isinstance(r, dict):
                    info = r
            except Exception:
                pass
            try:
                r = await self.client.rpc(
                    "session.stats",
                    session_id=self.session_id,
                    **self._profile_params(),
                )
                if isinstance(r, dict):
                    stats = r
            except Exception:
                pass
            workers = await self._fetch_bg_workers_locked()
            self.bg_workers = workers
            self._bg_workers_sig = self._workers_signature(workers)

            sid = self.stored_session_id or self.session_id
            profile_name = str(info.get("profile_name") or self.profile or "default")
            source = str(info.get("source") or "telegram")
            title = str(info.get("title") or "").strip()
            model = str(stats.get("model") or info.get("model") or self.model or "(unknown)")
            provider = str(stats.get("provider") or info.get("provider") or self.provider or "")
            effort = str(info.get("reasoning_effort") or self.reasoning or "")
            usage = info.get("usage") if isinstance(info.get("usage"), dict) else {}

            ctx_used = stats.get("context_tokens") or stats.get("last_prompt_tokens") or self.context_used or 0
            ctx_max = stats.get("context_length") or self.context_max or 0

            lines: list[str] = [f"**Session:** `{sid}` ({profile_name} · {source})"]
            if title:
                lines.append(f"**Title:** {title}")
            model_line = f"**Model:** `{model}`"
            if provider:
                model_line += f" (`{provider}`)"
            if effort:
                model_line += f" · reasoning: `{effort}`"
            if info.get("fast") is True:
                model_line += " · fast"
            lines.append(model_line)

            if isinstance(ctx_used, int) and ctx_used > 0:
                if isinstance(ctx_max, int) and ctx_max > 0:
                    pct = min(100, round((ctx_used / ctx_max) * 100))
                    lines.append(f"**Context:** {ctx_used:,} / {ctx_max:,} tokens ({pct}%)")
                else:
                    lines.append(f"**Context:** {ctx_used:,} tokens")

            total_tok = usage.get("total") or stats.get("total_tokens") or 0
            in_tok = usage.get("input") or stats.get("input_tokens") or 0
            out_tok = usage.get("output") or stats.get("output_tokens") or 0
            calls = usage.get("calls") or stats.get("api_calls") or 0
            cache_pct = usage.get("cache_hit_pct")
            if total_tok or calls:
                tok_parts: list[str] = []
                if in_tok:
                    tok_parts.append(f"{int(in_tok):,} in")
                if out_tok:
                    tok_parts.append(f"{int(out_tok):,} out")
                if isinstance(cache_pct, (int, float)) and cache_pct > 0:
                    tok_parts.append(f"{int(round(cache_pct))}% cache hit")
                if calls:
                    tok_parts.append(f"{int(calls):,} calls")
                detail = f" ({' · '.join(tok_parts)})" if tok_parts else ""
                lines.append(f"**Tokens:** {int(total_tok):,} total{detail}")

            state_parts = ["Running" if self.running else "Idle"]
            if workers:
                state_parts.append(f"{len(workers)} active background {'job' if len(workers) == 1 else 'jobs'}")
            lines.append(f"**State:** {' · '.join(state_parts)}")

            mcps = info.get("mcp_servers")
            if isinstance(mcps, list) and mcps:
                connected = [
                    f"{m.get('name')} ({m.get('tools', 0)} tools)"
                    for m in mcps
                    if isinstance(m, dict) and m.get("connected")
                ]
                if connected:
                    lines.append(f"**MCP:** {', '.join(connected)}")

            created = self._format_stamp(info.get("started_at"))
            last_act = self._format_stamp(info.get("last_active_at"))
            ver = str(info.get("version") or "")
            meta_tail: list[str] = []
            if created:
                meta_tail.append(f"created {created}")
            if last_act:
                meta_tail.append(f"last active {last_act}")
            if ver:
                meta_tail.append(f"Hermes {ver}")
            if meta_tail:
                lines.append(f"**Activity:** {' · '.join(meta_tail)}")
            return "\n".join(lines)

        if name == "usage" and not cmd_arg:
            info = {}
            acct: dict[str, Any] = {}
            try:
                r = await self.client.rpc("session.info", session_id=self.session_id, **self._profile_params())
                if isinstance(r, dict):
                    info = r
            except Exception:
                pass
            try:
                r = await self.client.rpc("session.account_usage", session_id=self.session_id, **self._profile_params())
                if isinstance(r, dict):
                    acct = r
            except Exception:
                pass
            lines = []
            usage = info.get("usage") if isinstance(info.get("usage"), dict) else {}
            if usage:
                total_tok = int(usage.get("total") or 0)
                in_tok = int(usage.get("input") or 0)
                out_tok = int(usage.get("output") or 0)
                calls = int(usage.get("calls") or 0)
                cache_pct = usage.get("cache_hit_pct")
                lines.append(
                    f"**Session usage:** {total_tok:,} tokens "
                    f"({in_tok:,} in · {out_tok:,} out · {calls:,} calls"
                    + (f" · {int(round(cache_pct))}% cache hit" if isinstance(cache_pct, (int, float)) else "")
                    + ")"
                )
            acct_lines: list[str] = []
            for key in ("lines", "nous_lines"):
                raw_l = acct.get(key)
                if isinstance(raw_l, list):
                    acct_lines.extend(str(x) for x in raw_l if str(x).strip())
            if acct_lines:
                lines.append("```text\n" + "\n".join(acct_lines) + "\n```")
            return "\n\n".join(lines) if lines else "No usage data available for this session."

        if name in ("context", "ctx"):
            info = {}
            stats = {}
            try:
                r = await self.client.rpc("session.info", session_id=self.session_id, **self._profile_params())
                if isinstance(r, dict):
                    info = r
            except Exception:
                pass
            try:
                r = await self.client.rpc("session.stats", session_id=self.session_id, **self._profile_params())
                if isinstance(r, dict):
                    stats = r
            except Exception:
                pass
            model = str(stats.get("model") or info.get("model") or self.model or "(unknown)")
            provider = str(stats.get("provider") or info.get("provider") or self.provider or "")
            ctx_used = int(stats.get("context_tokens") or stats.get("last_prompt_tokens") or self.context_used or 0)
            ctx_max = int(stats.get("context_length") or self.context_max or 0)
            comp = int(stats.get("compression_count") or 0)
            lines = [f"**Model:** `{model}`" + (f" (`{provider}`)" if provider else "")]
            if ctx_used and ctx_max:
                pct = min(100, round((ctx_used / ctx_max) * 100))
                lines.append(f"**Context:** {ctx_used:,} / {ctx_max:,} tokens ({pct}%)")
            elif ctx_used:
                lines.append(f"**Context:** {ctx_used:,} tokens")
            else:
                lines.append("**Context:** session idle (no active in-memory context count yet)")
            if comp:
                lines.append(f"**Compressions:** {comp}")
            return "\n".join(lines)

        if name == "version" and not cmd_arg:
            try:
                info = await self.client.rpc("session.info", session_id=self.session_id, **self._profile_params())
            except Exception:
                info = {}
            ver = str(info.get("version") or "unknown") if isinstance(info, dict) else "unknown"
            rel = str(info.get("release_date") or "") if isinstance(info, dict) else ""
            out = f"**Hermes:** `{ver}`" + (f" ({rel})" if rel else "")
            behind = info.get("update_behind") if isinstance(info, dict) else None
            if isinstance(behind, int) and behind > 0:
                out += f" · {behind} commits behind"
            return out

        if name == "help" and not cmd_arg:
            try:
                res = await self.client.rpc(
                    "complete.slash",
                    session_id=self.session_id,
                    text="/",
                    **self._profile_params(),
                )
            except Exception:
                res = {}
            items = res.get("items") if isinstance(res, dict) else []
            if isinstance(items, list) and items:
                items = _with_local_slash_items(items)
                shown: list[str] = []
                for it in items[:24]:
                    if not isinstance(it, dict):
                        continue
                    disp = str(it.get("display") or ("/" + str(it.get("text") or ""))).strip()
                    meta = str(it.get("meta") or "").strip()
                    if disp:
                        shown.append(f"- `{disp}`" + (f" - {meta}" if meta else ""))
                if shown:
                    extra = f"\n\n*...and {len(items) - len(shown)} more (type `/` in the composer to search).*" if len(items) > len(shown) else ""
                    return "**Available slash commands:**\n" + "\n".join(shown) + extra
            return "Type `/` in the composer to search available slash commands. Use `/q <message>` to queue a message for the next turn."

        return None

    async def _try_slash_exec(self, text: str, request_id: str) -> str | None:
        """Only an explicit skill/send directive becomes a model prompt."""
        parts = text.strip().split(None, 1)
        cmd_name = parts[0].lstrip("/").lower() if parts else ""
        cmd_arg = parts[1].strip() if len(parts) > 1 else ""
        if not cmd_name:
            return (False, None)

        try:
            reply = await self.client.rpc(
                "slash.exec",
                session_id=self.session_id,
                command=text,
                **self._profile_params(),
            )
        except GatewayRPCError as exc:
            data = getattr(exc, "data", None)
            reason = str(data.get("reason") or "").strip().lower() if isinstance(data, dict) else ""
            if not reason:
                reason = str(exc).strip().lower()
            if reason not in ("permission_denied", "unsupported_command", "unknown_method"):
                raise
            output = await self._exec_readonly_slash_fallback(cmd_name, cmd_arg)
            if output is None:
                raise Refused("Command unavailable. Nothing sent to the model.") from exc
        else:
            if reply.get("type") in ("skill", "send"):
                rewritten = str(reply.get("message") or "").strip()
                if rewritten:
                    if reply.get("notice"):
                        emit({"type": "notice", "text": reply["notice"]})
                    return rewritten
            output = str(reply.get("output") or reply.get("notice") or "Done.")
        emit({"type": "slash_result", "request_id": request_id, "command": text,
              "output": _clip(output, MAX_TEXT_CHARS), "ok": True})
        if cmd_name in ("model", "reasoning", "title", "fast", "yolo", "personality", "footer", "busy"):
            await self._fetch_session_meta_locked()
            self._emit_meta()
        return None

    async def handle_command(self, cmd: dict[str, Any]) -> None:
        op = cmd.get("op")
        if op == "refresh":
            await self.attach(self.profile, preserve_window=True)
            return
        async with self.rpc_lock:
            request = cmd.get("request_id")
            try:
                if op == "send":
                    number = int(request)
                    if number <= self.last_request:
                        return
                    self.last_request = number
                if not self.client or not self.subscription_id or cmd.get("binding") != self.binding:
                    raise Refused("Connection changed. Check history before sending.")
                if op in ("send", "interrupt", "approve", "clarify", "set_model", "set_reasoning"):
                    if _lookup_route_session_id(self.session_key) != self.stored_session_id:
                        raise Refused("Session changed. Wait for the new history before sending.")
                    # FIFO prompts target this binding and route, never a generation.
                    # Compression may start or settle while the input crosses the pipe.
                    if cmd.get("generation") != self.execution_generation and not (op == "send" and cmd.get("queue") is True):
                        raise Refused("Turn changed. Review before sending.")
                await self._dispatch(cmd)
            except Exception as exc:
                known = isinstance(exc, (Refused, GatewayRPCError))
                if isinstance(exc, Refused):
                    message = str(exc)
                elif isinstance(exc, GatewayRPCError):
                    # GatewayClient exposes a bounded reason code, not raw server diagnostics.
                    message = f"Gateway refused the request ({exc}). Check history before retrying."
                else:
                    message = "Delivery unknown. Check history before sending again."
                emit({"type": "submit_error" if op == "send" else "error", "request_id": request,
                      "uncertain": not known, "message": message})
                if isinstance(exc, GatewayRPCError):
                    self._schedule_resync()

    async def _dispatch(self, cmd: dict[str, Any]) -> None:
        op = cmd.get("op")
        if op == "load_more":
            end = self.history_start
            start = max(0, end - PAGE_TURN_LIMIT)
            self.history_start = start
            emit({"type": "history", "turns": self.all_turns[start:end], "hidden": start})
            return
        if op == "paste_clipboard_image":
            saved_path, err = await self._fetch_clipboard_image()
            if saved_path:
                p = Path(saved_path)
                emit({
                    "type": "attach_image",
                    "path": saved_path,
                    "mime": _IMAGE_MIMES.get(p.suffix.lower(), "image/png"),
                    "name": p.name,
                })
            elif err:
                emit({"type": "notice", "text": err})
            return
        if op == "send":
            text = str(cmd.get("text") or "").strip()
            images = cmd.get("images") or []
            request = cmd["request_id"]
            queue = cmd.get("queue") is True
            if self.stopping:
                raise Refused("Wait for Stop to finish.")
            command = "" if queue else (text.split(None, 1)[0].lower() if text.startswith("/") else "")
            reset = command in ("/new", "/reset")
            if command and images:
                raise Refused("Remove images before using a command.")
            if reset and self.running:
                raise Refused("Stop the active turn before resetting.")
            if command == "/steer":
                if not self.running:
                    raise Refused("No active turn to steer.")
                text = text[len(command):].strip()
            elif command in ("/compress", "/compact"):
                if self.running:
                    raise Refused("Wait for the active turn to finish before compressing.")
            elif command and not reset:
                rewritten = await self._try_slash_exec(text, request)
                if rewritten is None:
                    return
                text = rewritten
            if not queue and self.running and self.execution_generation is None:
                raise Refused("Wait for the active turn before steering.")
            if not queue and bool(cmd.get("running")) != self.running:
                raise Refused("Turn changed. Review before sending.")
            result = await deliver(self.client.rpc, {"session_id": self.session_id, **self._profile_params()},
                                   self.execution_generation if self.running else None,
                                   text, images, f"{self.binding}-{request}", queue=queue)
            if command in ("/compress", "/compact") and result.get("admission_id"):
                # Messaging commands settle outside persisted history. Keep their answer
                # as a slash card when the authoritative transcript replaces live turns.
                self._compress_requests[result["admission_id"]] = (request, text)
            emit({"type": "submitted", "request_id": request, **result})
            if reset or result["status"] == "terminal":
                self._schedule_resync()
        elif op == "load_models":
            await self._fetch_model_options()
        elif op == "set_model":
            model_name = str(cmd.get("model") or "").strip()
            provider_slug = str(cmd.get("provider") or "").strip()
            if not model_name:
                return
            try:
                payload: dict[str, Any] = {"model": model_name}
                if provider_slug:
                    payload["provider"] = provider_slug
                res = await self._mutate_session("model", payload)
                if res.get("status") == "confirmation_required":
                    reason = str(res.get("message") or res.get("detail") or "Model switch requires confirmation via /model.")
                    emit({"type": "notice", "text": reason})
                    return
                if isinstance(res.get("model"), str) and res["model"]:
                    self.model = res["model"]
                else:
                    self.model = model_name
                if isinstance(res.get("provider"), str) and res["provider"]:
                    self.provider = res["provider"]
                elif provider_slug:
                    self.provider = provider_slug
                if isinstance(res.get("effort"), str) and res["effort"]:
                    self.reasoning = res["effort"].strip().lower()
                await self._fetch_session_meta_locked()
                self._emit_meta()
                await self._fetch_model_options()
            except Exception as exc:
                emit({"type": "error", "message": f"Model switch failed: {exc}"})
        elif op == "set_reasoning":
            effort_raw = str(cmd.get("effort") or "").strip().lower()
            if effort_raw == "off":
                effort_raw = "none"
            elif effort_raw == "max":
                effort_raw = "xhigh"
            if not effort_raw:
                return
            try:
                res = await self._mutate_session("reasoning", {"effort": effort_raw})
                eff = res.get("effort")
                self.reasoning = str(eff).strip().lower() if isinstance(eff, str) and eff else effort_raw
                self._emit_meta()
            except Exception as exc:
                emit({"type": "error", "message": f"Reasoning update failed: {exc}"})
        elif op == "complete":
            text = str(cmd.get("text") or "")
            try:
                res = await self.client.rpc(
                    "complete.slash",
                    session_id=self.session_id,
                    text=text,
                    **self._profile_params(),
                )
                items = res.get("items") if isinstance(res, dict) else []
                emit({
                    "type": "completions",
                    "text": text,
                    "items": (items or [])[:12],
                })
            except Exception:
                emit({"type": "completions", "text": text, "items": []})
        elif op == "interrupt":
            if not self.running or self.execution_generation is None or self.stopping:
                return
            await self.client.rpc("session.interrupt", session_id=self.session_id,
                                  execution_generation=self.execution_generation, hold_queue=True,
                                  **self._profile_params())
            self.stopping = True
            emit({"type": "notice", "text": "Stopping. Queued messages will wait for your next send."})
            self._schedule_resync()
        elif op == "approve":
            try:
                await self.client.rpc(
                    "approval.respond",
                    session_id=self.session_id,
                    execution_generation=cmd.get("execution_generation", self.execution_generation),
                    prompt_id=str(cmd.get("prompt_id") or ""),
                    choice=str(cmd.get("choice") or "deny"),
                    **self._profile_params(),
                )
                emit({"type": "approval_settled", "prompt_id": str(cmd.get("prompt_id") or "")})
            except Exception as exc:
                emit({"type": "error", "message": f"Approval response failed: {exc}"})
        elif op == "clarify":
            try:
                await self.client.rpc(
                    "clarify.respond",
                    session_id=self.session_id,
                    execution_generation=cmd.get("execution_generation", self.execution_generation),
                    prompt_id=str(cmd.get("prompt_id") or ""),
                    answer=str(cmd.get("answer") or ""),
                    **self._profile_params(),
                )
                emit({"type": "clarify_settled", "prompt_id": str(cmd.get("prompt_id") or "")})
            except Exception as exc:
                emit({"type": "error", "message": f"Clarify response failed: {exc}"})

    async def handle_gateway_frame(self, frame: dict[str, Any]) -> None:
        method = frame.get("method")
        params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
        if method != "event" or not self.subscription_id:
            return
        if not params.get("session_id") or params["session_id"] not in (self.session_id, self.stored_session_id):
            return
        etype = str(params.get("type") or "")
        if etype == "session.replay_gap" or params.get("replay_epoch", self.epoch) != self.epoch:
            self._schedule_resync(0)
            return
        seq = params.get("seq")
        if isinstance(seq, int):
            if seq <= self.sequence:
                return
            self.sequence = seq
        payload = params.get("payload") if isinstance(params.get("payload"), dict) else {}
        gen = params.get("execution_generation")
        if isinstance(gen, int) and self.execution_generation is not None and gen < self.execution_generation:
            return
        if etype != "message.start" and etype.startswith(("message.", "thinking.", "reasoning.", "tool.", "approval.")):
            if not self.running or gen != self.execution_generation:
                if isinstance(gen, int) and gen != self.execution_generation:
                    self._schedule_resync(0)
                return
        self._last_event_mono = time.monotonic()
        if etype == "message.start":
            if not isinstance(gen, int) or gen == self.execution_generation:
                return
            self.execution_generation = gen
            self._clear_stream_buffers()
            self.stopping = False
            self.running = True
            self._running_since_mono = time.monotonic()
            raw_user = str(payload.get("text") or payload.get("display_text") or "").strip()
            dk = payload.get("display_kind")
            notice = _parse_system_notification(raw_user, dk if isinstance(dk, str) else None)
            start_evt: dict[str, Any] = {
                "type": "turn_start",
                "user_text": "" if notice is not None else (_clip(_strip_internal_footer(raw_user), MAX_TEXT_CHARS) if raw_user else ""),
                "generation": self.execution_generation,
                "admission_id": params.get("admission_id"),
            }
            if notice is not None:
                start_evt["user_notice"] = notice
            emit(start_evt)
        elif etype == "message.delta":
            raw_delta = payload.get("delta") if "delta" in payload else payload.get("text")
            if raw_delta is None:
                if self._silence_hold:
                    self._delta_buf.append(self._silence_hold)
                    self._silence_hold = ""
                    self._stream_emitted = True
                self._flush_deltas_now()
                emit({"type": "delta_break"})
            else:
                delta = str(raw_delta or "")
                if delta:
                    if not self._stream_emitted:
                        cand = self._silence_hold + delta
                        if _could_be_silent_prefix(cand):
                            self._silence_hold = cand
                            return
                        delta = cand
                        self._silence_hold = ""
                        self._stream_emitted = True
                    self._delta_buf.append(delta)
                    self._schedule_flush()
        elif etype == "message.interim":
            self._flush_deltas_now()
            text = str(payload.get("text") or "")
            cleaned_interim, was_silent = _clean_silent_reply(text)
            if cleaned_interim and not was_silent:
                emit({"type": "interim", "text": _clip(cleaned_interim, MAX_TEXT_CHARS)})
        elif etype in ("thinking.delta", "reasoning.delta", "reasoning.available"):
            text = str(payload.get("text") or payload.get("delta") or "")
            if text:
                self._reasoning_buf.append(text)
                self._schedule_flush()
        elif etype in ("tool.start", "tool.started", "tool.generating"):
            self._flush_deltas_now()
            name = str(payload.get("tool") or payload.get("name") or payload.get("tool_name") or "tool")
            target = str(payload.get("preview") or payload.get("context") or "")
            call_id = str(payload.get("tool_call_id") or payload.get("call_id") or payload.get("tool_id") or f"live-{name}-{time.monotonic_ns()}")
            emit({
                "type": "tool_event",
                "status": "running",
                "id": call_id,
                "name": name,
                "target": _clip(target.replace("\n", " "), MAX_TOOL_PREVIEW),
            })
        elif etype in ("tool.complete", "tool.completed", "tool.failed"):
            self._flush_deltas_now()
            name = str(payload.get("tool") or payload.get("name") or payload.get("tool_name") or "tool")
            target = str(payload.get("preview") or payload.get("context") or "")
            call_id = str(payload.get("tool_call_id") or payload.get("call_id") or payload.get("tool_id") or "")
            is_err = etype == "tool.failed" or bool(payload.get("is_error"))
            emit({
                "type": "tool_event",
                "status": "error" if is_err else "done",
                "id": call_id,
                "name": name,
                "target": _clip(target.replace("\n", " "), MAX_TOOL_PREVIEW),
            })
            if name in ("terminal", "delegate_task", "process"):
                asyncio.create_task(self._sync_bg_workers())
        elif etype == "message.complete":
            self.running = False
            self.stopping = False
            self._running_since_mono = 0.0
            raw_final = str(
                payload.get("final_response")
                or payload.get("text")
                or payload.get("content")
                or payload.get("response")
                or ""
            )
            cleaned_final, final_images = _extract_images(raw_final) if raw_final else ("", [])
            cleaned_final, was_silent = _clean_silent_reply(cleaned_final)
            if not was_silent and self._silence_hold:
                if _is_silent_reply(self._silence_hold) and not cleaned_final and not final_images:
                    was_silent = True
                else:
                    self._delta_buf.append(self._silence_hold)
            self._silence_hold = ""
            if was_silent and not final_images:
                self._delta_buf.clear()
                self._flush_deltas_now()
                formatted_final = ""
            else:
                self._flush_deltas_now()
                formatted_final = _linkify_backtick_urls(cleaned_final) if cleaned_final else ""
            warning = str(payload.get("warning") or "")
            if payload.get("status") == "interrupted":
                warning = "Stopped."
            elif payload.get("status") == "error":
                warning = warning or "Turn failed. Check history before retrying."
            out: dict[str, Any] = {
                "type": "turn_complete",
                "text": _clip(formatted_final, MAX_TEXT_CHARS) if formatted_final else "",
                "warning": warning,
            }
            if was_silent and not final_images:
                out["silent"] = True
            if final_images:
                out["images"] = final_images
            if cleaned_final:
                links = _extract_links(cleaned_final)
                if links:
                    out["links"] = links
            compression = self._compress_requests.pop(str((payload or {}).get("admission_id") or ""), None)
            if compression:
                out["text"] = ""
            emit(out)
            if compression:
                request, command = compression
                emit({"type": "slash_result", "request_id": request, "command": command,
                      "output": _clip(formatted_final or warning or "No compression result returned.", MAX_TEXT_CHARS),
                      "ok": bool(formatted_final) and not warning})
            asyncio.create_task(self._sync_bg_workers())
            # Re-read authoritative transcript shortly after settlement so tool cards,
            # timestamps, and phone-originated turns stay 100% in sync.
            self._schedule_resync(0.25)
        elif etype == "terminal.close" or etype.startswith("subagent."):
            asyncio.create_task(self._sync_bg_workers())
        elif etype == "approval.request":
            self._flush_deltas_now()
            emit({
                "type": "approval_request",
                "prompt_id": str(payload.get("prompt_id") or payload.get("id") or ""),
                "execution_generation": self.execution_generation,
                "command": str(payload.get("command") or payload.get("description") or payload.get("text") or ""),
                "reason": str(payload.get("reason") or ""),
            })
        elif etype == "approval.settled":
            emit({
                "type": "approval_settled",
                "prompt_id": str(payload.get("prompt_id") or payload.get("id") or ""),
            })
        elif etype in ("session.updated", "session.info"):
            model = payload.get("model")
            if isinstance(model, str) and model:
                self.model = model
            provider = payload.get("provider")
            if isinstance(provider, str) and provider:
                self.provider = provider
            effort = payload.get("reasoning_effort") or payload.get("effort")
            if isinstance(effort, str) and effort:
                self.reasoning = effort.strip().lower()
            self._emit_meta()
            if etype == "session.info" and "pending" in payload:
                self.revision = payload.get("revision", self.revision)
                if payload.get("running", self.running) != self.running:
                    self._schedule_resync(0)
                emit({
                    "type": "pending_queue",
                    "held": bool(payload.get("queue_held")),
                    "items": _normalize_pending(payload.get("pending")),
                })
            if etype == "session.updated":
                self._schedule_resync(0.4)
        elif etype == "session.usage":
            ctx_used = payload.get("context_used") or payload.get("context_tokens")
            if isinstance(ctx_used, int) and ctx_used >= 0:
                self.context_used = ctx_used
            ctx_max = payload.get("context_max") or payload.get("context_length")
            if isinstance(ctx_max, int) and ctx_max > 0:
                self.context_max = ctx_max
            self._emit_meta()
        elif etype == "error":
            self._schedule_resync(0)
            msg = "Gateway error. Checking the turn."
            emit({"type": "error", "message": msg})

    async def route_watcher(self) -> None:
        while not self.stop_event.is_set():
            await asyncio.sleep(ROUTE_WATCH_INTERVAL_S)
            if self.client is None or self.rpc_lock.locked():
                continue
            try:
                # Recover if initial attach failed (e.g. post-reboot race) or subscription was dropped.
                if not self.session_key or not self.session_id or not self.subscription_id:
                    await self.attach(self.profile, preserve_window=True)
                    continue

                current = await asyncio.to_thread(_lookup_route_session_id, self.session_key)
                if current and current != (self.stored_session_id or self.session_id):
                    await self.attach(self.profile, preserve_window=False)
                    continue

                head = await asyncio.to_thread(
                    _lookup_session_head, self.profile, self.stored_session_id or self.session_id
                )
                now_mono = time.monotonic()
                idle_since_event = now_mono - self._last_event_mono

                if not self.running:
                    # Catch cron deliveries, cross-process writes, and any missed WS completions.
                    if head != self._last_db_head:
                        await self.attach(self.profile, preserve_window=True)
                    else:
                        await self._sync_bg_workers()
                else:
                    # If we think a turn is running but no WS event arrived recently and either
                    # state.db advanced or the stream went silent, reconcile against the gateway
                    # so a missed message.complete or overflowed fanout can never wedge the UI.
                    if (head != self._last_db_head and idle_since_event >= 5.0) or (
                        idle_since_event >= STALE_RUNNING_RECONCILE_S
                    ):
                        await self.attach(self.profile, preserve_window=True)
                    elif self.bg_workers:
                        await self._sync_bg_workers()
            except Exception:
                emit({"type": "error", "message": "History refresh failed. Retrying automatically."})

    async def stdin_loop(self) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
        protocol = asyncio.StreamReaderProtocol(reader)
        await loop.connect_read_pipe(lambda: protocol, sys.stdin)
        while not self.stop_event.is_set():
            raw = await reader.readline()
            if not raw:
                self.stop_event.set()
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                cmd = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(cmd, dict):
                await self.handle_command(cmd)

    async def run(self) -> None:
        stdin_task = asyncio.create_task(self.stdin_loop())
        stdin_task.add_done_callback(lambda _: self.stop_event.set())
        watch_task = asyncio.create_task(self.route_watcher())
        clip_task = asyncio.create_task(self.clipboard_watcher())
        backoff = 0.5
        try:
            while not self.stop_event.is_set():
                emit({"type": "conn", "state": "connecting"})
                try:
                    home = gateway_profile_home(HERMES_HOME)
                    runtime = await asyncio.to_thread(discover_gateway_endpoint, home)
                    if not attachable(runtime):
                        raise ConnectionError("Gateway unavailable")
                    async with connect_owner(home, runtime.endpoint, scope="host") as client:
                        self.client = client
                        if not await self.attach(self.profile, preserve_window=True):
                            raise ConnectionError("Attach failed")
                        backoff = 0.5
                        self._schedule_catalogs()

                        while not self.stop_event.is_set():
                            get_task = asyncio.create_task(client.events.get())
                            stop_task = asyncio.create_task(self.stop_event.wait())
                            done, pending = await asyncio.wait(
                                {get_task, stop_task},
                                timeout=WS_IDLE_PING_INTERVAL_S,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            for p in pending:
                                p.cancel()
                            if pending:
                                await asyncio.gather(*pending, return_exceptions=True)
                            if stop_task in done:
                                break
                            if not done:
                                # Loopback dials disable WebSocket pings; verify the RPC pipe is still alive.
                                if self.session_id:
                                    await client.rpc(
                                        "session.stats",
                                        session_id=self.session_id,
                                        _timeout=10,
                                        **self._profile_params(),
                                    )
                                continue
                            item = get_task.result()
                            if isinstance(item, Exception):
                                raise item
                            if isinstance(item, dict):
                                async with self.rpc_lock:
                                    await self.handle_gateway_frame(item)

                        await self._detach_current()
                        self.client = None
                except Exception:
                    async with self.rpc_lock:
                        self._clear_stream_buffers()
                        self.client = None
                        self.binding = ""
                        self.subscription_id = None
                        self.running = False
                    if self.stop_event.is_set():
                        break
                    emit({"type": "conn", "state": "reconnecting", "reason": "Gateway unavailable. Retrying."})
                    try:
                        await asyncio.wait_for(self.stop_event.wait(), backoff)
                    except TimeoutError:
                        backoff = min(backoff * 2.0, 10.0)
        finally:
            stdin_task.cancel()
            watch_task.cancel()
            clip_task.cancel()
            if self._flush_task:
                self._flush_task.cancel()
            if self._resync_task:
                self._resync_task.cancel()
            if self._catalog_task:
                self._catalog_task.cancel()


def main() -> None:
    bridge = HermesBridge(*sys.argv[1:])
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, bridge.stop_event.set)
        except NotImplementedError:
            pass
    try:
        loop.run_until_complete(bridge.run())
    finally:
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()
if __name__ == "__main__":
    main()
