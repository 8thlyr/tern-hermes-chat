"""Command routing across the Hermes gateway boundary."""
from __future__ import annotations

import asyncio
from typing import Any
import unittest
from unittest.mock import patch

import chat_commands as commands
import hermes_bridge as bridge


class _FakeClient:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def rpc(self, method: str, **kwargs: Any) -> Any:
        self.calls.append((method, kwargs))
        handler = self.responses.get(method)
        if callable(handler):
            return handler(kwargs)
        if isinstance(handler, Exception):
            raise handler
        return handler


class SlashCommandTests(unittest.TestCase):
    def _make_bridge(self, responses: dict[str, Any]) -> tuple[Any, _FakeClient]:
        b = bridge.HermesBridge()
        b.profile = "default"
        b.subscription_id = "sub"
        b.binding = "binding"
        b.session_key = "agent:main:telegram:dm:sample"
        route = patch.object(bridge.routes, "session_id", return_value="20261212_112506_test")
        route.start()
        self.addCleanup(route.stop)
        b.session_id = "20261212_112506_test"
        b.stored_session_id = "20261212_112506_test"
        b.model = "gpt-6.3-astra"
        b.provider = "openai-codex"
        b.reasoning = "medium"
        client = _FakeClient(responses)
        b.client = client
        return b, client

    def test_empty_slash_never_becomes_a_prompt(self) -> None:
        b, client = self._make_bridge({})
        with patch.object(bridge, "emit") as emit:
            asyncio.run(b.handle_command({"op": "send", "binding": "binding", "request_id": "1", "text": "/"}))
        event = emit.call_args.args[0]
        self.assertEqual((event["type"], event["uncertain"]), ("submit_error", False))
        self.assertIn("/help", event["message"])
        self.assertEqual(client.calls, [])

    def test_status_routes_through_slash_exec(self) -> None:
        b, client = self._make_bridge({
            "slash.exec": {"type": "exec", "output": "Hermes Status\nModel: gpt-6.3-astra"},
        })
        emitted: list[dict[str, Any]] = []
        with patch.object(bridge, "emit", side_effect=emitted.append):
            asyncio.run(b.handle_command({"op": "send", "binding": "binding", "request_id": "1", "text": "/status"}))

        methods = [m for m, _ in client.calls]
        self.assertEqual(methods, ["slash.exec"])
        self.assertEqual(client.calls[0][1]["command"], "/status")
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0]["type"], "slash_result")
        self.assertEqual(emitted[0]["command"], "/status")
        self.assertTrue(emitted[0]["ok"])
        self.assertIn("Hermes Status", emitted[0]["output"])

    def test_slash_exec_skill_directive_submits_rewritten_prompt(self) -> None:
        b, client = self._make_bridge({
            "slash.exec": {
                "type": "skill",
                "name": "code-review",
                "message": "Run code-review skill on HEAD",
                "notice": "Loaded skill code-review",
            },
            "prompt.submit": {"admission_id": "adm-1", "status": "started"},
        })
        emitted: list[dict[str, Any]] = []
        with patch.object(bridge, "emit", side_effect=emitted.append):
            asyncio.run(b.handle_command({"op": "send", "binding": "binding", "request_id": "1", "text": "/code-review HEAD"}))

        methods = [m for m, _ in client.calls]
        self.assertEqual(methods, ["slash.exec", "prompt.submit"])
        self.assertEqual(client.calls[1][1]["text"], "Run code-review skill on HEAD")
        self.assertEqual([e["type"] for e in emitted], ["notice", "submitted"])
        self.assertEqual(emitted[0]["text"], "Loaded skill code-review")

    def test_unsupported_command_is_not_a_prompt(self) -> None:
        err = bridge.GatewayRPCError("unsupported_command", 4001, {"reason": "unsupported_command"})
        b, client = self._make_bridge({
            "slash.exec": err,
            "prompt.submit": {"admission_id": "adm-2", "status": "started"},
        })
        emitted: list[dict[str, Any]] = []
        with patch.object(bridge, "emit", side_effect=emitted.append):
            asyncio.run(b.handle_command({"op": "send", "binding": "binding", "request_id": "1", "text": "/custom-prompt hi"}))

        methods = [m for m, _ in client.calls]
        self.assertEqual(methods, ["slash.exec"])
        self.assertEqual(emitted[-1]["type"], "submit_error")
        self.assertFalse(emitted[-1]["uncertain"])

    def test_status_permission_denied_uses_gateway_read_rpc_fallback(self) -> None:
        perm_err = bridge.GatewayRPCError("permission_denied", 4001, {"reason": "permission_denied"})
        b, client = self._make_bridge({
            "slash.exec": perm_err,
            "session.info": {
                "profile_name": "default",
                "source": "telegram",
                "title": "Check runtime",
                "model": "gpt-6.3-astra",
                "provider": "openai-codex",
                "reasoning_effort": "medium",
                "version": "1.0.0",
                "started_at": 1797096307.0,
                "last_active_at": 1797139249.0,
                "usage": {"total": 2214028, "input": 2101634, "output": 112394, "calls": 295, "cache_hit_pct": 94},
                "mcp_servers": [{"name": "browse", "connected": True, "tools": 3}],
            },
            "session.stats": {"context_tokens": 42000, "context_length": 272000},
            "process.list": {"processes": []},
            "subagent.list": {"subagents": []},
        })
        emitted: list[dict[str, Any]] = []
        with patch.object(bridge, "emit", side_effect=emitted.append):
            asyncio.run(b.handle_command({"op": "send", "binding": "binding", "request_id": "1", "text": "/status"}))

        methods = [m for m, _ in client.calls]
        self.assertIn("slash.exec", methods)
        self.assertNotIn("prompt.submit", methods)
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0]["type"], "slash_result")
        self.assertTrue(emitted[0]["ok"])
        out = emitted[0]["output"]
        self.assertIn("20261212_112506_test", out)
        self.assertIn("gpt-6.3-astra", out)
        self.assertIn("42,000 / 272,000", out)
        self.assertIn("94% cache hit", out)
        self.assertIn("browse (3 tools)", out)

    def test_usage_and_version_permission_denied_fallback(self) -> None:
        perm_err = bridge.GatewayRPCError("permission_denied", 4001, {"reason": "permission_denied"})
        b, client = self._make_bridge({
            "slash.exec": perm_err,
            "session.info": {
                "version": "1.0.0",
                "release_date": "2026.9.24",
                "usage": {"total": 5000, "input": 4000, "output": 1000, "calls": 3, "cache_hit_pct": 50},
            },
            "session.account_usage": {"lines": ["Today [|| ] 20%"], "nous_lines": []},
        })
        emitted: list[dict[str, Any]] = []
        with patch.object(bridge, "emit", side_effect=emitted.append):
            asyncio.run(b.handle_command({"op": "send", "binding": "binding", "request_id": "1", "text": "/usage"}))
            asyncio.run(b.handle_command({"op": "send", "binding": "binding", "request_id": "2", "text": "/version"}))

        self.assertEqual([e["type"] for e in emitted], ["slash_result", "slash_result"])
        self.assertIn("5,000 tokens", emitted[0]["output"])
        self.assertIn("Today [|| ] 20%", emitted[0]["output"])
        self.assertIn("1.0.0", emitted[1]["output"])

    def test_reset_skips_slash_exec_and_uses_prompt_submit(self) -> None:
        b, client = self._make_bridge({
            "prompt.submit": {"admission_id": "adm-r", "status": "started"},
        })
        emitted: list[dict[str, Any]] = []
        with patch.object(bridge, "emit", side_effect=emitted.append), patch.object(b, "_schedule_resync"):
            asyncio.run(b.handle_command({"op": "send", "binding": "binding", "request_id": "1", "text": "/new"}))

        methods = [m for m, _ in client.calls]
        self.assertEqual(methods, ["prompt.submit"])

    def test_slash_catalog_and_help_expose_queue_shortcut(self) -> None:
        items = commands.catalog([{"text": "status", "display": "/status", "meta": "Status"}])
        self.assertEqual(items[0]["display"], "/q")
        self.assertEqual(len(commands.catalog(items)), len(items))
        b, client = self._make_bridge({
            "complete.slash": {"items": [{"text": "status", "display": "/status", "meta": "Status"}]},
        })
        out = asyncio.run(b._exec_readonly_slash_fallback("help", ""))
        self.assertIn("`/q`", out)
        self.assertIn("queue", out.lower())


if __name__ == "__main__":
    unittest.main()
