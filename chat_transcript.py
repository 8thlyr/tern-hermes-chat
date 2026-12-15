"""Pure display projection for Hermes Chat: turns, notices, links and images.

No gateway state or delivery side effects live here.  Paths are checked only where a
rendered image or local file link needs to exist.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from delivery import MAX_IMAGE_BYTES

MAX_TEXT_CHARS = 32000
MAX_TOOL_PREVIEW = 180
MAX_THINKING_CHARS = 1600
IMAGE_MIMES = {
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


def is_silent_reply(text: str) -> bool:
    return bool(text and _RE_SILENT_ONLY.match(text))


def clean_silent_reply(text: str) -> tuple[str, bool]:
    """Return (cleaned_text, was_entirely_silent)."""
    if not text:
        return "", False
    if _RE_SILENT_ONLY.match(text):
        return "", True
    stripped = _RE_TRAILING_SILENT.sub("", text).rstrip()
    return stripped, False


def could_be_silent_prefix(text: str) -> bool:
    """True while a streaming start could still become bare [SILENT] or NO_REPLY."""
    s = text.lstrip()
    if not s:
        return True
    if len(s) > 12:
        return False
    up = s.upper()
    return any(marker.startswith(up) for marker in _SILENCE_MARKERS)


def short_model_name(model: str) -> str:
    m = model.strip()
    if "/" in m:
        return m.split("/", 1)[1]
    return m


def summarize_bg_command(command: str) -> tuple[str, str, str]:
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
    model_short = short_model_name(model_m.group(1)) if model_m else ""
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


def strip_internal_footer(text: str) -> str:
    return _RE_INTERNAL_FOOTER.sub("", text).rstrip()


def split_cmd_output(body: str) -> tuple[str, str]:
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


def clean_output_noise(out: str) -> str:
    cleaned = _RE_STTY_NOISE.sub("", out).strip()
    return cleaned


def strip_pua_prefix(text: str) -> str:
    return _RE_PUA_PREFIX.sub("", text).strip()


def shorten_cwd(cwd: str) -> tuple[str, str]:
    """Return (display_cwd_with_tilde, basename)."""
    c = cwd.strip().rstrip("/")
    if not c:
        return "", ""
    home = str(Path.home())
    short = "~" + c[len(home):] if c.startswith(home + "/") else ("~" if c == home else c)
    base = c.rsplit("/", 1)[-1]
    return short, base


def unwrap_omp_session_text(text: str) -> str:
    s = text.strip()
    if not s:
        return ""
    if s.lower().startswith("<<<omp-session-text"):
        s = _RE_OMP_SESSION_OPEN.sub("", s, count=1)
        s = _RE_OMP_SESSION_CLOSE.sub("", s, count=1)
    return s.strip()


def clean_preview_line(text: str, limit: int = 56) -> str:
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


def _relay_notice(
    *,
    title: str,
    meta: str,
    subtitle: str,
    body: str,
    tone: str = "muted",
    icon: str = "agent",
) -> dict[str, Any]:
    return {
        "kind": "relay",
        "tone": tone,
        "icon": icon,
        "title": title,
        "meta": meta,
        "subtitle": subtitle,
        "body": clip(linkify_backtick_urls(body), MAX_TEXT_CHARS),
    }


def _is_agent_relay(text: str) -> bool:
    match = _RE_RELAY_GENERIC.match(text)
    return bool(match and match.group(1).strip())


def parse_agent_relay(text: str) -> dict[str, Any] | None:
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

        session_clean = strip_pua_prefix(raw_session) or raw_session
        session_short = session_clean[:53].rstrip() + "..." if len(session_clean) > 56 else session_clean
        short_cwd, cwd_base = shorten_cwd(cwd)

        first_line, _, tail = rest.partition("\n")
        first_line = first_line.strip()
        unwrapped = unwrap_omp_session_text(tail) if tail.strip() else ""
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
        return _relay_notice(
            title=title,
            meta=" · ".join(meta_parts),
            subtitle=subtitle,
            body=body,
            tone=tone,
            icon=icon,
        )

    # 2. Coding agent direct updates.
    ca_m = _RE_RELAY_CODING_AGENT.match(text)
    if ca_m:
        sender = ca_m.group(1).strip() or "omp"
        host = (ca_m.group(2) or "").strip()
        cwd = (ca_m.group(3) or "").strip()
        body = ca_m.group(4).strip()
        short_cwd, cwd_base = shorten_cwd(cwd)
        preview = clean_preview_line(body, 56)
        title = f"Agent update: {preview}" if preview else f"Agent update: {cwd_base or sender}"
        meta_parts = [sender]
        if cwd_base and cwd_base.lower() not in _GENERIC_CWD_NAMES and cwd_base.lower() not in title.lower():
            meta_parts.append(cwd_base)
        subtitle = " · ".join(p for p in (sender, host, short_cwd) if p)
        return _relay_notice(title=title, meta=" · ".join(meta_parts), subtitle=subtitle, body=body)

    # 3. Generic agent/bot relays
    gen_m = _RE_RELAY_GENERIC.match(text)
    if gen_m:
        sender = gen_m.group(1).strip()
        ctx = (gen_m.group(2) or "").strip()
        body = gen_m.group(3).strip()
        preview = clean_preview_line(body, 52)
        title = f"{sender}: {preview}" if preview else f"Message from {sender}"
        meta = ctx if (ctx and len(ctx) <= 28) else "Agent relay"
        subtitle = f"{sender} ({ctx})" if ctx else sender
        return _relay_notice(title=title, meta=meta, subtitle=subtitle, body=body)

    return None


def _process_item(
    proc_id: str,
    *,
    kind: str,
    label: str,
    detail: str,
    status: str,
    command: str,
    output: str,
    exit_code: int | None = None,
    failed: bool = False,
) -> dict[str, Any]:
    return {
        "id": proc_id, "kind": kind, "label": label, "detail": detail,
        "status": status, "exit_code": exit_code, "failed": failed,
        "command": clip(command, 2000), "output": clip(output, 4000),
    }


def parse_system_notification(raw_text: str, display_kind: str | None = None) -> dict[str, Any] | None:
    """Parse Hermes internal/system notifications ([IMPORTANT: ...], [ASYNC DELEGATION ...],
    and 'Message from ...' agent relays) into structured dicts for compact collapsible cards,
    or None for normal user/cron messages.
    """
    if not raw_text:
        return None
    text = strip_internal_footer(raw_text).strip()
    if not text:
        return None
    # Cron deliveries have their own dedicated renderer in host.luau.
    if text.startswith("[Cron delivery:"):
        return None

    relay = parse_agent_relay(text)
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
            command, output = split_cmd_output(m.group(5))
            kind, label, detail = summarize_bg_command(command)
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
            meaningful_out = clean_output_noise(output)
            status_label = status_phrase
            if exit_code is not None:
                sig_part = f", {sig_raw}" if sig_raw else ""
                status_label = f"exit {exit_code}{sig_part}"
            items.append(_process_item(
                proc_id,
                kind=kind,
                label=label,
                detail=detail,
                status=status_label,
                exit_code=exit_code,
                failed=failed,
                command=command,
                output=meaningful_out,
            ))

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
        command, output = split_cmd_output(watch_m.group(3))
        kind, label, detail = summarize_bg_command(command)
        return {
            "kind": "process",
            "tone": "info",
            "icon": "bell",
            "title": f"Watch matched: {label}",
            "meta": f'"{pattern}"' + (f" · {detail}" if detail else ""),
            "items": [_process_item(
                proc_id,
                kind=kind,
                label=label,
                detail=detail,
                status=f'matched "{pattern}"',
                command=command,
                output=output,
            )],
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
            "body": clip(rest, MAX_TEXT_CHARS),
        }

    # 4. Background process heartbeat
    hb_m = _RE_BG_HEARTBEAT.match(text)
    if hb_m:
        proc_id = hb_m.group(1).strip()
        summary = hb_m.group(3).strip()
        command, output = split_cmd_output(hb_m.group(4))
        kind, label, detail = summarize_bg_command(command)
        return {
            "kind": "process",
            "tone": "muted",
            "icon": "clock",
            "title": f"Still running: {label}",
            "meta": detail or summary[:48],
            "items": [_process_item(
                proc_id,
                kind=kind,
                label=label,
                detail=detail,
                status=summary,
                command=command,
                output=clean_output_noise(output),
            )],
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
            "body": clip(body, MAX_TEXT_CHARS),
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
            "body": clip(text, MAX_TEXT_CHARS),
        }

    return None


def linkify_backtick_urls(text: str) -> str:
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


def short_url_label(url: str) -> str:
    s = re.sub(r"^https?://", "", url)
    s = re.sub(r"^www\.", "", s)
    s = s.rstrip("/")
    return s if len(s) <= 36 else s[:33] + "..."


def extract_links(text: str) -> list[dict[str, str]]:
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
            lbl = short_url_label(url)
        elif len(lbl) > 36:
            lbl = lbl[:33] + "..."
        add(url, lbl)

    for m in _RE_BARE_URL.finditer(text):
        url = m.group(1).rstrip(".,;:!?*_")
        if url:
            add(url, short_url_label(url))

    for m in _RE_LOCAL_FILE.finditer(text):
        raw = m.group(1)
        base_path = re.sub(r":\d+(?:-\d+)?$", "", raw)
        try:
            resolved = Path(base_path).expanduser()
            if resolved.is_file():
                add(raw, resolved.name)
        except (OSError, ValueError, RuntimeError):
            pass

    return links


def mime_for_path(path: Path) -> str | None:
    return IMAGE_MIMES.get(path.suffix.lower())


def extract_images(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Extract local image paths and inline data-URI images from Hermes message text.

    Returns (cleaned_text, images) where each image entry is
    {path, mime, name} or {data_b64, mime, name}.
    """
    images: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    def add_path(raw_path: str) -> bool:
        try:
            p_str = raw_path.strip().strip("\"'")
            if p_str.startswith("file://"):
                p_str = p_str[7:]
            if p_str.startswith("~/"):
                p_str = str(Path.home() / p_str[2:])
            p = Path(p_str)
            mime = mime_for_path(p)
            if mime is None:
                return False
            st = p.stat()
            if not p.is_file() or st.st_size <= 0 or st.st_size > MAX_IMAGE_BYTES:
                return False
        except (OSError, ValueError, RuntimeError):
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


def clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n\n... (truncated)"


def tool_target(msg: dict[str, Any]) -> str:
    ctx = msg.get("context")
    if isinstance(ctx, str) and ctx.strip():
        return clip(ctx.strip().replace("\n", " "), MAX_TOOL_PREVIEW)
    args = msg.get("args")
    if isinstance(args, dict):
        for key in ("command", "path", "file_path", "query", "url", "pattern", "task", "prompt"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                first = val.strip().splitlines()[0]
                return clip(first, MAX_TOOL_PREVIEW)
    return ""


def normalize_turns(display_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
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

    def ensure_assistant(row_id: Any, ts_num: float) -> dict[str, Any]:
        nonlocal current_asst
        if current_asst is None:
            current_asst = {
                "id": unique_turn_id("a", row_id),
                "role": "assistant",
                "ts": ts_num,
                "_start_ts": last_turn_start_ts or ts_num,
                "parts": [],
            }
        elif ts_num > 0:
            current_asst["ts"] = ts_num
        return current_asst

    def add_thinking(asst: dict[str, Any], reasoning: str, ts_num: float) -> None:
        if reasoning:
            asst["parts"].append({
                "kind": "thinking",
                "text": clip(reasoning, MAX_THINKING_CHARS),
                "_ts": ts_num,
            })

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
            notice = parse_system_notification(raw_text, display_kind if isinstance(display_kind, str) else None)
            if notice is not None:
                last_turn_start_ts = ts_num
                turns.append({
                    "id": unique_turn_id("u", row_id),
                    "role": "user",
                    "ts": ts_num,
                    "notice": notice,
                })
                continue
            stripped_text = strip_internal_footer(raw_text)
            cleaned_text, images = extract_images(stripped_text)
            if not cleaned_text and not images:
                continue
            last_turn_start_ts = ts_num
            turn_obj: dict[str, Any] = {
                "id": unique_turn_id("u", row_id),
                "role": "user",
                "ts": ts_num,
                "text": clip(cleaned_text, MAX_TEXT_CHARS),
            }
            if images:
                turn_obj["images"] = images
            if cleaned_text:
                links = extract_links(cleaned_text)
                if links:
                    turn_obj["links"] = links
            turns.append(turn_obj)
        elif role == "assistant":
            raw_text = str(raw.get("text") or raw.get("content") or "").strip()
            reasoning = str(raw.get("reasoning") or raw.get("reasoning_content") or "").strip()
            cleaned_text, images = extract_images(raw_text) if raw_text else ("", [])
            cleaned_text, was_silent = clean_silent_reply(cleaned_text)
            if was_silent and not images:
                if current_asst is not None:
                    current_asst["_silent"] = True
                    if ts_num > 0:
                        current_asst["ts"] = ts_num
                    add_thinking(current_asst, reasoning, ts_num)
                continue
            if not cleaned_text and not images and not reasoning:
                continue
            asst = ensure_assistant(row_id, ts_num)
            add_thinking(asst, reasoning, ts_num)
            if cleaned_text or images:
                formatted_text = linkify_backtick_urls(cleaned_text) if cleaned_text else ""
                md_part: dict[str, Any] = {
                    "kind": "md",
                    "text": clip(formatted_text, MAX_TEXT_CHARS),
                    "_ts": ts_num,
                }
                if images:
                    md_part["images"] = images
                asst["parts"].append(md_part)
        elif role == "tool":
            name = str(raw.get("name") or "tool")
            target = tool_target(raw)
            raw_call_id = raw.get("tool_call_id")
            if isinstance(raw_call_id, str) and raw_call_id:
                if raw_call_id in seen_tool_ids:
                    continue
                seen_tool_ids.add(raw_call_id)
                call_id = raw_call_id
            else:
                call_id = f"t-{seq}-{len(turns)}"
            asst = ensure_assistant(None, ts_num)
            asst["parts"].append({
                "kind": "tool",
                "id": call_id,
                "name": name,
                "target": target,
                "status": "done",
                "_ts": ts_num,
            })

    flush_asst()
    return turns


def normalize_pending(raw_pending: Any) -> list[dict[str, Any]]:
    """Extract visible queued/steering admissions from session.resume / session.info pending lists.

    Agent relays keep their full body for expansion; other input stays compact. Hermes pending
    rows carry no attachments, so an image-only admission arrives with blank text: keep it (and
    its id) so the composer can still reconcile its local item, without inventing placeholder text.
    """
    out: list[dict[str, Any]] = []
    if not isinstance(raw_pending, list):
        return out
    for row in raw_pending:
        if not isinstance(row, dict) or row.get("display_kind") == "hidden":
            continue
        status = str(row.get("status") or "")
        steering = bool(row.get("steering"))
        if status != "queued" and not steering:
            continue
        text = str(row.get("text") or row.get("user") or "").strip()
        admission_id = str(row.get("admission_id") or row.get("input_id") or "")
        if not text and not admission_id:
            continue
        out.append({
            "id": admission_id,
            "text": clip(text, MAX_TEXT_CHARS if _is_agent_relay(text) else 400),
            "status": "steered" if steering else "queued",
        })
    return out

