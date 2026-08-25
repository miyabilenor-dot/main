"""Tests for the Telegram MCP server.

Run with:  python3 -m unittest discover -s telegram-mcp/tests
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent / "server.py"


def load_server(data_dir):
    os.environ["TELEGRAM_MCP_DATA_DIR"] = str(data_dir)
    spec = importlib.util.spec_from_file_location("telegram_mcp_server", SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def update(update_id, text, chat_id=-100, chat_title="Team", name="Ada", message_id=None):
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id if message_id is not None else update_id,
            "date": 1756080000 + update_id,
            "chat": {"id": chat_id, "type": "group", "title": chat_title},
            "from": {"id": 7, "first_name": name},
            "text": text,
        },
    }


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.server = load_server(self.tmp.name)
        self.calls = []

        def fake_call_api(method, params=None, timeout=60):
            self.calls.append((method, params))
            return self.responses.pop(0)

        self.server.call_api = fake_call_api
        self.responses = []

    def test_fetch_updates_saves_messages_and_advances_offset(self):
        self.responses = [[update(1, "hello"), update(2, "world")]]
        result = self.server.tool_fetch_updates({})

        self.assertIn("saved 2 message(s)", result)
        self.assertIn("hello", result)
        self.assertEqual(self.server.read_offset(), 3)
        self.assertEqual(len(self.server.load_records()), 2)

        # The next poll passes the stored offset so Telegram does not resend.
        self.responses = [[]]
        self.server.tool_fetch_updates({})
        self.assertEqual(self.calls[-1][1]["offset"], 3)

    def test_non_message_updates_are_reported_but_not_stored(self):
        self.responses = [[update(1, "hi"), {"update_id": 2, "poll_answer": {"poll_id": "x"}}]]
        result = self.server.tool_fetch_updates({})

        self.assertIn("1 non-message update(s) ignored", result)
        self.assertEqual(len(self.server.load_records()), 1)
        self.assertEqual(self.server.read_offset(), 3)

    def test_captions_and_media_get_a_readable_label(self):
        media = update(1, "")
        del media["message"]["text"]
        media["message"]["photo"] = [{"file_id": "abc"}]
        media["message"]["caption"] = "at the beach"
        self.responses = [[media]]
        self.server.tool_fetch_updates({})

        self.assertEqual(self.server.load_records()[0]["text"], "[photo] at the beach")

    def test_read_messages_filters_by_chat_and_time(self):
        self.responses = [
            [
                update(1, "in team", chat_id=-100, chat_title="Team"),
                update(2, "in ops", chat_id=-200, chat_title="Ops"),
            ]
        ]
        self.server.tool_fetch_updates({})

        by_id = self.server.tool_read_messages({"chat": "-200"})
        self.assertIn("in ops", by_id)
        self.assertNotIn("in team", by_id)

        # Chat titles match case-insensitively on a fragment.
        by_title = self.server.tool_read_messages({"chat": "tea"})
        self.assertIn("in team", by_title)
        self.assertNotIn("in ops", by_title)

        stored = self.server.load_records()
        after_first = self.server.tool_read_messages({"since": stored[1]["date"]})
        self.assertNotIn("in team", after_first)

    def test_read_messages_limit_keeps_the_newest(self):
        self.responses = [[update(index, f"msg{index}") for index in range(1, 6)]]
        self.server.tool_fetch_updates({})

        result = self.server.tool_read_messages({"limit": 2})
        self.assertIn("2 of 5 matching message(s)", result)
        self.assertIn("msg5", result)
        self.assertNotIn("msg1", result)

    def test_search_matches_substrings_regexes_and_japanese(self):
        self.responses = [[update(1, "Deploy is GREEN"), update(2, "テレグラムの内容"), update(3, "nothing here")]]
        self.server.tool_fetch_updates({})

        self.assertIn("Deploy is GREEN", self.server.tool_search_messages({"query": "green"}))
        self.assertIn("テレグラム", self.server.tool_search_messages({"query": "テレグラム"}))
        self.assertIn("Deploy is GREEN", self.server.tool_search_messages({"query": r"^Deploy\b", "regex": True}))

        with self.assertRaises(self.server.ToolError):
            self.server.tool_search_messages({"query": "[unclosed", "regex": True})
        with self.assertRaises(self.server.ToolError):
            self.server.tool_search_messages({})

    def test_list_chats_summarizes_the_store(self):
        self.responses = [
            [update(1, "a", chat_id=-100, chat_title="Team"), update(2, "b", chat_id=-100, chat_title="Team")]
        ]
        self.server.tool_fetch_updates({})

        result = self.server.tool_list_chats({})
        self.assertIn("Team (id -100, group) — 2 message(s)", result)

    def test_tools_report_an_empty_store_instead_of_failing(self):
        self.assertIn("store is empty", self.server.tool_list_chats({}))
        self.assertIn("No messages matched", self.server.tool_read_messages({}))

    def test_missing_token_raises_a_tool_error(self):
        server = load_server(self.tmp.name)  # a fresh module, real call_api
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        with self.assertRaises(server.ToolError) as caught:
            server.tool_get_me({})
        self.assertIn("TELEGRAM_BOT_TOKEN", str(caught.exception))


class ProtocolTests(unittest.TestCase):
    """Drive the real process over stdio, the way an MCP client does."""

    def converse(self, messages):
        with tempfile.TemporaryDirectory() as tmp:
            environment = {**os.environ, "TELEGRAM_MCP_DATA_DIR": tmp}
            environment.pop("TELEGRAM_BOT_TOKEN", None)
            process = subprocess.run(
                [sys.executable, str(SERVER)],
                input="".join(
                    (message if isinstance(message, str) else json.dumps(message)) + "\n" for message in messages
                ),
                capture_output=True,
                text=True,
                timeout=60,
                env=environment,
            )
        return [json.loads(line) for line in process.stdout.splitlines() if line.strip()]

    def test_handshake_lists_tools_and_answers_calls(self):
        responses = self.converse(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "read_messages", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 4, "method": "ping"},
            ]
        )

        # The notification must not produce a reply.
        self.assertEqual([response["id"] for response in responses], [1, 2, 3, 4])

        initialize = responses[0]["result"]
        self.assertEqual(initialize["protocolVersion"], "2025-06-18")
        self.assertEqual(initialize["serverInfo"]["name"], "telegram")
        self.assertIn("tools", initialize["capabilities"])

        names = {tool["name"] for tool in responses[1]["result"]["tools"]}
        self.assertEqual(
            names, {"get_me", "fetch_updates", "list_chats", "read_messages", "search_messages", "get_chat"}
        )
        for tool in responses[1]["result"]["tools"]:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertTrue(tool["description"])

        self.assertIn("No messages matched", responses[2]["result"]["content"][0]["text"])
        self.assertEqual(responses[3]["result"], {})

    def test_older_protocol_version_is_echoed_back(self):
        responses = self.converse(
            [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}]
        )
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2024-11-05")

    def test_unsupported_protocol_version_falls_back_to_the_default(self):
        responses = self.converse(
            [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}}]
        )
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2025-06-18")

    def test_failures_do_not_kill_the_session(self):
        responses = self.converse(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "nope", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_me", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
                "{ this is not json",
                "[1, 2, 3]",
                {"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
            ]
        )

        by_id = {response["id"]: response for response in responses}
        self.assertTrue(by_id[2]["result"]["isError"])
        self.assertIn("Unknown tool", by_id[2]["result"]["content"][0]["text"])

        # A missing token is a tool error, not a crash.
        self.assertTrue(by_id[3]["result"]["isError"])
        self.assertIn("TELEGRAM_BOT_TOKEN", by_id[3]["result"]["content"][0]["text"])

        self.assertEqual(by_id[4]["error"]["code"], -32601)
        # Malformed input is skipped and the server keeps serving.
        self.assertIn("tools", by_id[5]["result"])


if __name__ == "__main__":
    unittest.main()
