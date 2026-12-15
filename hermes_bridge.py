"""JSON-lines bridge between Tern's hermes-chat host.luau and Hermes's live gateway.

Attaches directly to the active Telegram DM session for the chosen Hermes profile
via Hermes's canonical GatewayClient WebSocket RPC (~/.hermes/gateway.sock), so
desktop Tern and mobile Telegram stay 1:1 synced on the exact same conversation.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from chat_clipboard import Clipboard, ClipboardError
import chat_commands as commands
import chat_routes as routes
from chat_routes import HERMES_HOME
import chat_transcript as transcript
from chat_transcript import MAX_TEXT_CHARS, MAX_TOOL_PREVIEW, clip
from delivery import Refused, Unconfirmed, deliver

HERMES_AGENT = Path(os.environ.get("HERMES_CHAT_SOURCE") or HERMES_HOME / "hermes-agent")
if str(HERMES_AGENT) not in sys.path:
    sys.path.insert(0, str(HERMES_AGENT))
sys._hermes_pin_default_home = True  # type: ignore[attr-defined]
try:
    import hermes_bootstrap  # noqa: F401
    from hermes_cli.gateway_client import GatewayClientError, GatewayRPCError, NOT_SENT
    from hermes_cli.gateway_runtime import attachable, discover_gateway_endpoint, gateway_profile_home
    from hermes_cli.gateway_runtime_discovery import DiscoveryError
    from tui_gateway.owner_forward import OwnerUnavailable, _REFUSED_BEFORE_COMMIT, connect_owner
    from websockets.exceptions import WebSocketException
except ImportError:
    if __name__ != "__main__":
        raise
    print("Hermes gateway modules unavailable. Check HERMES_CHAT_SOURCE and HERMES_CHAT_PYTHON.", file=sys.stderr)
    sys.exit(78)

# How many grouped turns to send initially, and per "load more" page.
INITIAL_TURN_LIMIT = 24
PAGE_TURN_LIMIT = 25
DELTA_FLUSH_INTERVAL_S = 0.05
ROUTE_WATCH_INTERVAL_S = 2.0
CLIP_WATCH_INTERVAL_S = 0.25
STALE_RUNNING_RECONCILE_S = 90.0
WS_IDLE_PING_INTERVAL_S = 30.0
ATTACH_RETRY_ATTEMPTS = 3


def emit(obj: dict[str, Any]) -> None:
    try:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        os._exit(0)


def _compressing(pending: list[dict[str, Any]] | None) -> bool:
    # message.start often omits the command text for turns started by another client.
    for item in pending or ():
        if item.get("status") != "started" or item.get("steering"):
            continue
        words = str(item.get("text") or "").split(None, 1)
        if words and words[0].lower() in ("/compress", "/compact"):
            return True
    return False


def _approval(raw: dict[str, Any], generation: int | None) -> dict[str, Any]:
    """Keep the same approval identity, scope and choices in live and resumed views."""
    command = raw.get("command") or raw.get("text") or ""
    description = raw.get("description") or ""
    return {
        "prompt_id": str(raw.get("prompt_id") or raw.get("id") or ""),
        "execution_generation": raw.get("execution_generation", generation),
        "command": str(command or description or "Action requires approval"),
        "reason": raw.get("reason") or (description if command else None),
        "choices": [item for item in raw.get("choices") or () if item in ("once", "session", "always", "deny")],
    }


class HermesBridge:
    def __init__(self, profile: str = "default", pane: str = "0") -> None:
        self.profile = profile
        self.clipboard = Clipboard(pane)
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
        self.history_start = 0
        self.routes: dict[str, dict[str, Any]] = {}
        self.stop_event = asyncio.Event()
        self.rpc_lock = asyncio.Lock()
        self._last_db_head: tuple[int, int] = (0, 0)
        self._last_event_mono: float = 0.0

        # Streaming state for an in-flight turn
        self._delta_buf: list[str] = []
        self._reasoning_buf: list[str] = []
        self._silence_hold: str = ""
        self._stream_emitted: bool = False
        self._last_flush = 0.0
        self._flush_task: asyncio.Task[Any] | None = None
        self._resync_task: asyncio.Task[Any] | None = None
        self._catalog_task: asyncio.Task[Any] | None = None

    def _profile_params(self) -> dict[str, str]:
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
            except (GatewayClientError, OSError):
                pass  # A closed transport also drops its subscriptions.
        self.subscription_id = None

    async def attach(
        self,
        *,
        preserve_window: bool = False,
    ) -> bool:
        if self.client is None:
            return False
        async with self.rpc_lock:
            self.routes = await asyncio.to_thread(routes.discover)
            if self.profile not in self.routes:
                emit({"type": "profiles", "profiles": self._profiles_list()})
                emit({"type": "error", "message": "No Telegram DM for this profile. Message the bot in Telegram first."})
                return False

            # A more recently active DM must never steal an open pane.
            route = self.routes[self.profile]
            key = self.session_key or route["session_key"]
            target_sid = await asyncio.to_thread(routes.session_id, key) if self.session_key else route["session_id"]
            if not target_sid:
                emit({"type": "error", "message": "DM unavailable. Waiting for the route to return."})
                return False
            switching = self.session_id is not None and self.stored_session_id != target_sid
            if switching:
                await self._detach_current()

            # Read before resume so a write during resume is still visible to the watcher.
            head = await asyncio.to_thread(routes.head, self.profile, target_sid)
            for attempt in range(ATTACH_RETRY_ATTEMPTS):
                try:
                    res = await self.client.rpc(
                        "session.resume",
                        session_id=target_sid,
                        display_projection=True,
                        **self._profile_params(),
                    )
                    break
                except GatewayRPCError as exc:
                    if attempt + 1 == ATTACH_RETRY_ATTEMPTS:
                        emit({"type": "error", "message": f"Session attach failed ({exc})."})
                        return False
                    await asyncio.sleep(0.25 * (2**attempt))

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
            self.session_key = key
            self.session_id = str(res.get("session_id") or target_sid)
            # Compression can map the physical route tip to a different logical RPC owner.
            self.stored_session_id = target_sid
            self.subscription_id = res.get("subscription_id")
            self.running = bool(res.get("running"))
            self._last_event_mono = time.monotonic()
            self.execution_generation = res.get("execution_generation")
            rev = res.get("revision")
            if isinstance(rev, int):
                self.revision = rev
            self.model = await asyncio.to_thread(routes.model, self.profile, target_sid)
            await self._fetch_session_meta_locked()
            self.bg_workers = await self._fetch_bg_workers_locked()

            raw_msgs = res.get("display_messages", res.get("messages")) or []
            turns = transcript.normalize_turns(raw_msgs)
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
                res.get("pending") or [],
                bool(res.get("queue_held")),
            )
            if switching:
                self._schedule_catalogs()
            return True

    async def _read_rpc(self, method: str, **params: Any) -> dict[str, Any]:
        """Optional projections can be unavailable on messaging sessions."""
        try:
            result = await self.client.rpc(method, session_id=self.session_id, **self._profile_params(), **params)
        except (GatewayClientError, OSError):
            return {}
        return result if isinstance(result, dict) else {}

    async def _fetch_session_meta_locked(self) -> None:
        stats = await self._read_rpc("session.stats")
        self.model = stats.get("model") or self.model
        self.provider = stats.get("provider") or self.provider
        used = stats.get("context_tokens")
        if not isinstance(used, int) or used <= 0:
            used = stats.get("last_prompt_tokens", used)
        if isinstance(used, int) and used >= 0:
            self.context_used = used
        limit = stats.get("context_length")
        if isinstance(limit, int) and limit > 0:
            self.context_max = limit
        info = await self._read_rpc("session.info")
        if isinstance(info.get("reasoning_effort"), str):
            self.reasoning = info["reasoning_effort"].strip().lower()

    async def _fetch_bg_workers_locked(self) -> list[dict[str, Any]]:
        workers = {}
        processes = await self._read_rpc("process.list", _timeout=5)
        for process in processes.get("processes") or []:
            if process.get("status") != "running" or process.get("exited_at") is not None:
                continue
            pid = process.get("session_id")
            if not pid:
                continue
            kind, label, detail = transcript.summarize_bg_command(process.get("command") or "")
            workers[pid] = {
                "id": str(pid), "kind": kind, "label": label, "detail": detail,
                "started_at": process.get("started_epoch") or 0,
            }
        agents = await self._read_rpc("subagent.list", _timeout=5)
        for agent in agents.get("subagents") or []:
            sid = agent.get("subagent_id")
            if not sid or sid in workers or agent.get("status") in (
                "completed", "done", "failed", "error", "cancelled", "interrupted"
            ):
                continue
            goal = " ".join((agent.get("goal") or "Subagent task").split())
            model = transcript.short_model_name(agent.get("model") or "")
            workers[sid] = {
                "id": str(sid), "kind": "subagent",
                "label": goal[:61].rstrip() + "..." if len(goal) > 64 else goal,
                "detail": " · ".join(filter(None, (agent.get("last_tool"), model))),
                "started_at": agent.get("started_at") or 0,
            }
        return sorted(workers.values(), key=lambda w: (w["started_at"], w["id"]))

    async def _sync_bg_workers(self) -> None:
        async with self.rpc_lock:
            await self._update_workers()

    async def _update_workers(self) -> None:
        if self.client is None or not self.session_id:
            return
        workers = await self._fetch_bg_workers_locked()
        if workers != self.bg_workers:
            self.bg_workers = workers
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
            if not self.client or not self.subscription_id:
                return
            await self._fetch_slash_catalog()
            await self._fetch_model_options()

    async def _fetch_model_options(self) -> None:
        result = await self._read_rpc("model.options")
        providers = []
        for entry in result.get("providers") or []:
            models = [name for name in entry.get("models") or [] if isinstance(name, str) and name]
            if models:
                providers.append({
                    "slug": entry.get("slug") or "",
                    "name": entry.get("name") or entry.get("slug") or "",
                    "is_current": bool(entry.get("is_current")),
                    "models": models,
                })
        self.model = result.get("model") or self.model
        self.provider = result.get("provider") or self.provider
        emit({"type": "model_options", "model": self.model, "provider": self.provider, "providers": providers})

    async def _fetch_slash_catalog(self) -> None:
        result = await self._read_rpc("complete.slash", text="/")
        emit({"type": "slash_catalog", "items": commands.catalog(result.get("items") or [])[:160]})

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
        open_requests: list[dict[str, Any]],
        pending_queue: list[dict[str, Any]],
        held: bool = False,
    ) -> None:
        payload: dict[str, Any] = {
            "type": "snapshot",
            "profile": self.profile,
            "label": self.routes.get(self.profile, {}).get("label", "Hermes"),
            "profiles": self._profiles_list(),
            "session_id": self.session_id or "",
            "running": self.running,
            "model": self.model,
            "provider": self.provider,
            "reasoning": self.reasoning,
            "context_used": self.context_used,
            "context_max": self.context_max,
            "hidden": self.history_start,
            "turns": self.all_turns[self.history_start:] if self.history_start else self.all_turns,
            "bg_workers": self.bg_workers,
            "binding": self.binding,
            "generation": self.execution_generation,
            "held": held,
        }
        payload["pending_queue"] = transcript.normalize_pending(pending_queue)
        payload["compressing"] = self.running and _compressing(pending_queue)
        payload["approvals"] = [_approval(p, self.execution_generation) for p in open_requests
                                if p.get("kind") == "approval"]
        emit(payload)
        if any(p.get("kind") == "clarify" for p in open_requests):
            emit({"type": "notice", "text": "Hermes needs clarification. Answer in Telegram."})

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
            await self.attach(preserve_window=True)

    def _schedule_resync(self, delay: float = 0.15) -> None:
        if self._resync_task is None or self._resync_task.done():
            self._resync_task = asyncio.create_task(self._resync_after_turn(delay))

    async def clipboard_watcher(self) -> None:
        try:
            await asyncio.to_thread(self.clipboard.prepare)
        except (OSError, ClipboardError):
            emit({"type": "notice", "text": "Clipboard unavailable. Check the permissions on your cache directory."})
            return
        while not self.stop_event.is_set():
            await asyncio.sleep(CLIP_WATCH_INTERVAL_S)
            try:
                for path in await asyncio.to_thread(self.clipboard.receive):
                    emit({"type": "attach_image", "path": str(path)})
            except ClipboardError as exc:
                emit({"type": "notice", "text": str(exc)})
            except OSError:
                emit({"type": "notice", "text": "Cannot read the image staging directory."})
                return

    async def _exec_readonly_slash_fallback(self, name: str, argument: str) -> str | None:
        """Never turn an unsupported command into a model prompt."""
        if argument or name not in {"help", "version", "usage", "status", "context", "ctx"}:
            return None
        if name == "help":
            catalog = await self._read_rpc("complete.slash", text="/")
            return commands.help_text(catalog.get("items") or [])

        info = await self._read_rpc("session.info")
        if name == "version":
            return commands.version(info)
        if name == "usage":
            return commands.usage(info, await self._read_rpc("session.account_usage"))

        stats = await self._read_rpc("session.stats")
        info["model"] = info.get("model") or self.model
        info["provider"] = info.get("provider") or self.provider
        stats.setdefault("context_tokens", stats.get("last_prompt_tokens") or self.context_used)
        stats.setdefault("context_length", self.context_max)
        if name in ("context", "ctx"):
            return commands.context(info, stats)

        info["profile_name"] = info.get("profile_name") or self.profile
        info["reasoning_effort"] = info.get("reasoning_effort") or self.reasoning
        await self._update_workers()
        return commands.status(info, stats, session=self.stored_session_id or self.session_id,
                               running=self.running, jobs=len(self.bg_workers))

    async def _try_slash_exec(self, text: str, request_id: str) -> str | None:
        """Only an explicit skill/send directive becomes a model prompt."""
        parts = text.strip().split(None, 1)
        cmd_name = parts[0].lstrip("/").lower() if parts else ""
        cmd_arg = parts[1].strip() if len(parts) > 1 else ""
        if not cmd_name:
            raise Refused("Enter a command after / or use /help.")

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
              "output": clip(output, MAX_TEXT_CHARS), "ok": True})
        if cmd_name in ("model", "reasoning", "title", "fast", "yolo", "personality", "footer", "busy"):
            await self._fetch_session_meta_locked()
            self._emit_meta()
        return None

    async def handle_command(self, cmd: dict[str, Any]) -> None:
        op = cmd.get("op")
        if op == "refresh":
            await self.attach(preserve_window=True)
            return
        if op == "paste_clipboard_image":
            try:
                path = await asyncio.to_thread(self.clipboard.capture)
            except ClipboardError as exc:
                emit({"type": "notice", "text": str(exc)})
            except OSError:
                emit({"type": "notice", "text": "Could not save the clipboard image."})
            else:
                emit({"type": "attach_image", "path": str(path)})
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
                if op in ("send", "interrupt", "approve", "set_model", "set_reasoning"):
                    if not self.session_key or await asyncio.to_thread(routes.session_id, self.session_key) != self.stored_session_id:
                        raise Refused("Session changed. Wait for the new history before sending.")
                    # FIFO prompts target this binding and route, never a generation.
                    # Compression may start or settle while the input crosses the pipe.
                    if cmd.get("generation") != self.execution_generation and not (op == "send" and cmd.get("queue") is True):
                        raise Refused("Turn changed. Review before sending.")
                await self._dispatch(cmd)
            except (Refused, Unconfirmed, GatewayClientError, OSError) as exc:
                # Only the owner's pre-commit refusals prove a resend won't duplicate work.
                uncertain = False
                if isinstance(exc, Refused):
                    message = str(exc)
                elif isinstance(exc, GatewayClientError) and str(exc) == NOT_SENT:
                    message = "Disconnected before sending. Wait for reconnection."
                elif (isinstance(exc, GatewayRPCError) and
                      isinstance(reason := exc.data.get("reason", str(exc)), str) and reason in _REFUSED_BEFORE_COMMIT):
                    message = f"Gateway refused the request ({reason})."
                elif op == "send":
                    uncertain = True
                    message = "Delivery unknown. Check history before sending again."
                else:
                    message = "Gateway did not confirm the action. Check the session before retrying."
                emit({"type": "submit_error" if op == "send" else "error", "request_id": request,
                      "uncertain": uncertain, "message": message})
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
            model = str(cmd.get("model") or "").strip()
            if not model:
                raise Refused("Select a model first.")
            payload = {"model": model}
            if cmd.get("provider"):
                payload["provider"] = cmd["provider"]
            result = await self._mutate_session("model", payload)
            if result.get("status") == "confirmation_required":
                reason = result.get("message") or result.get("detail") or "Model switch requires confirmation via /model."
                emit({"type": "notice", "text": reason})
                return
            self.model = result.get("model") or model
            self.provider = result.get("provider") or payload.get("provider") or self.provider
            self.reasoning = result.get("effort") or self.reasoning
            await self._fetch_session_meta_locked()
            self._emit_meta()
            await self._fetch_model_options()
        elif op == "set_reasoning":
            effort = str(cmd.get("effort") or "").strip().lower()
            effort = {"off": "none", "max": "xhigh"}.get(effort, effort)
            if not effort:
                raise Refused("Select a reasoning level first.")
            result = await self._mutate_session("reasoning", {"effort": effort})
            self.reasoning = result.get("effort") or effort
            self._emit_meta()
        elif op == "complete":
            text = str(cmd.get("text") or "")
            result = await self._read_rpc("complete.slash", text=text)
            emit({"type": "completions", "text": text, "items": (result.get("items") or [])[:12]})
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
            if not self.running or cmd.get("execution_generation") != self.execution_generation:
                raise Refused("This approval is no longer active.")
            await self.client.rpc(
                "approval.respond",
                session_id=self.session_id,
                execution_generation=self.execution_generation,
                prompt_id=cmd["prompt_id"],
                choice=cmd["choice"],
                **self._profile_params(),
            )
            emit({"type": "approval_settled", "prompt_id": cmd["prompt_id"]})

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
            raw_user = str(payload.get("text") or payload.get("display_text") or "").strip()
            dk = payload.get("display_kind")
            notice = transcript.parse_system_notification(raw_user, dk if isinstance(dk, str) else None)
            start_evt: dict[str, Any] = {
                "type": "turn_start",
                "user_text": "" if notice else clip(transcript.strip_internal_footer(raw_user), MAX_TEXT_CHARS),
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
                        if transcript.could_be_silent_prefix(cand):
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
            cleaned_interim, was_silent = transcript.clean_silent_reply(text)
            if cleaned_interim and not was_silent:
                emit({"type": "interim", "text": clip(cleaned_interim, MAX_TEXT_CHARS)})
        elif etype in ("thinking.delta", "reasoning.delta", "reasoning.available"):
            text = str(payload.get("text") or payload.get("delta") or "")
            if text:
                self._reasoning_buf.append(text)
                self._schedule_flush()
        elif etype in ("tool.start", "tool.started", "tool.generating", "tool.complete", "tool.completed", "tool.failed"):
            self._flush_deltas_now()
            starting = etype in ("tool.start", "tool.started", "tool.generating")
            name = str(payload.get("tool") or payload.get("name") or payload.get("tool_name") or "tool")
            target = str(payload.get("preview") or payload.get("context") or "")
            call_id = payload.get("tool_call_id") or payload.get("call_id") or payload.get("tool_id")
            if starting and not call_id:
                call_id = f"live-{name}-{time.monotonic_ns()}"
            failed = etype == "tool.failed" or payload.get("is_error")
            emit({
                "type": "tool_event",
                "status": "running" if starting else "error" if failed else "done",
                "id": str(call_id or ""),
                "name": name,
                "target": clip(target.replace("\n", " "), MAX_TOOL_PREVIEW),
            })
            if not starting and name in ("terminal", "delegate_task", "process"):
                asyncio.create_task(self._sync_bg_workers())
        elif etype == "message.complete":
            self.running = False
            self.stopping = False
            raw_final = str(
                payload.get("final_response")
                or payload.get("text")
                or payload.get("content")
                or payload.get("response")
                or ""
            )
            cleaned_final, final_images = transcript.extract_images(raw_final) if raw_final else ("", [])
            cleaned_final, was_silent = transcript.clean_silent_reply(cleaned_final)
            if not was_silent and self._silence_hold:
                if transcript.is_silent_reply(self._silence_hold) and not cleaned_final and not final_images:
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
                formatted_final = transcript.linkify_backtick_urls(cleaned_final) if cleaned_final else ""
            warning = str(payload.get("warning") or "")
            if payload.get("status") == "interrupted":
                warning = "Stopped."
            elif payload.get("status") == "error":
                warning = warning or "Turn failed. Check history before retrying."
            out: dict[str, Any] = {
                "type": "turn_complete",
                "text": clip(formatted_final, MAX_TEXT_CHARS),
                "warning": warning,
            }
            if was_silent and not final_images:
                out["silent"] = True
            if final_images:
                out["images"] = final_images
            if cleaned_final:
                links = transcript.extract_links(cleaned_final)
                if links:
                    out["links"] = links
            admission = params.get("admission_id") or payload.get("admission_id")
            compression = self._compress_requests.pop(str(admission or ""), None)
            if compression:
                out["text"] = ""
            emit(out)
            if compression:
                request, command = compression
                emit({"type": "slash_result", "request_id": request, "command": command,
                      "output": clip(formatted_final or warning or "No compression result returned.", MAX_TEXT_CHARS),
                      "ok": bool(formatted_final) and not warning})
            asyncio.create_task(self._sync_bg_workers())
            # Re-read authoritative transcript shortly after settlement so tool cards,
            # timestamps, and phone-originated turns stay 100% in sync.
            self._schedule_resync(0.25)
        elif etype == "terminal.close" or etype.startswith("subagent."):
            asyncio.create_task(self._sync_bg_workers())
        elif etype == "approval.request":
            self._flush_deltas_now()
            emit({"type": "approval_request", **_approval(payload, self.execution_generation)})
        elif etype == "clarify.request":
            emit({"type": "notice", "text": "Hermes needs clarification. Answer in Telegram."})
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
                    "compressing": _compressing(payload.get("pending")),
                    "items": transcript.normalize_pending(payload.get("pending")),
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
                    await self.attach(preserve_window=True)
                    continue

                current = await asyncio.to_thread(routes.session_id, self.session_key)
                if current and current != (self.stored_session_id or self.session_id):
                    await self.attach()
                    continue

                head = await asyncio.to_thread(
                    routes.head, self.profile, self.stored_session_id or self.session_id
                )
                now_mono = time.monotonic()
                idle_since_event = now_mono - self._last_event_mono

                if not self.running:
                    # Catch cron deliveries, cross-process writes, and any missed WS completions.
                    if head != self._last_db_head:
                        await self.attach(preserve_window=True)
                    else:
                        await self._sync_bg_workers()
                else:
                    # If we think a turn is running but no WS event arrived recently and either
                    # state.db advanced or the stream went silent, reconcile against the gateway
                    # so a missed message.complete or overflowed fanout can never wedge the UI.
                    if (head != self._last_db_head and idle_since_event >= 5.0) or (
                        idle_since_event >= STALE_RUNNING_RECONCILE_S
                    ):
                        await self.attach(preserve_window=True)
                    elif self.bg_workers:
                        await self._sync_bg_workers()
            except (GatewayClientError, OSError):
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
                        if not await self.attach(preserve_window=True):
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
                except (GatewayClientError, OSError, WebSocketException, DiscoveryError, OwnerUnavailable):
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
