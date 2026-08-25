#!/usr/bin/env python3
"""Telegram MCP server (stdio, Bot API, read-only).

Exposes the messages a Telegram bot can see as MCP tools. The Bot API has no
endpoint for fetching chat history, so `fetch_updates` polls getUpdates and
appends what it receives to a local JSONL store; the other tools read from
that store.

Environment:
  TELEGRAM_BOT_TOKEN     required, the token from @BotFather
  TELEGRAM_MCP_DATA_DIR  optional, defaults to ~/.telegram-mcp
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SERVER_NAME = "telegram"
SERVER_VERSION = "0.1.0"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}

API_ROOT = "https://api.telegram.org"
MESSAGE_KEYS = ("message", "edited_message", "channel_post", "edited_channel_post")


def log(message):
    print(f"[telegram-mcp] {message}", file=sys.stderr, flush=True)


def data_dir():
    path = Path(os.environ.get("TELEGRAM_MCP_DATA_DIR") or (Path.home() / ".telegram-mcp"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def store_path():
    return data_dir() / "messages.jsonl"


def offset_path():
    return data_dir() / "offset"


class ToolError(Exception):
    """A failure that should be reported to the model rather than crashing."""


# --- Telegram Bot API ---------------------------------------------------------


def bot_token():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise ToolError(
            "TELEGRAM_BOT_TOKEN is not set. Create a bot with @BotFather and put the "
            "token in the environment (see telegram-mcp/README.md)."
        )
    return token


def call_api(method, params=None, timeout=60):
    url = f"{API_ROOT}/bot{bot_token()}/{method}"
    body = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None}).encode()
    request = urllib.request.Request(url, data=body, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise ToolError(f"Telegram API {method} failed with HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise ToolError(f"Could not reach the Telegram API: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise ToolError(f"Telegram API {method} returned a non-JSON response.") from exc

    if not payload.get("ok"):
        raise ToolError(
            f"Telegram API {method} returned an error: "
            f"{payload.get('description', 'unknown error')} (code {payload.get('error_code')})"
        )
    return payload["result"]


# --- local message store ------------------------------------------------------


def read_offset():
    try:
        return int(offset_path().read_text().strip())
    except (OSError, ValueError):
        return 0


def write_offset(value):
    offset_path().write_text(str(value))


def person_name(user):
    if not user:
        return None
    name = " ".join(part for part in (user.get("first_name"), user.get("last_name")) if part)
    return name or user.get("username") or str(user.get("id"))


def describe_content(message):
    """A short label for messages whose payload is not plain text."""
    for key, label in (
        ("photo", "[photo]"),
        ("video", "[video]"),
        ("document", "[document]"),
        ("audio", "[audio]"),
        ("voice", "[voice]"),
        ("sticker", "[sticker]"),
        ("animation", "[animation]"),
        ("location", "[location]"),
        ("poll", "[poll]"),
        ("contact", "[contact]"),
    ):
        if key in message:
            caption = message.get("caption")
            return f"{label} {caption}".strip() if caption else label
    if "new_chat_members" in message:
        return "[joined the chat]"
    if "left_chat_member" in message:
        return "[left the chat]"
    return ""


def normalize(update):
    for key in MESSAGE_KEYS:
        message = update.get(key)
        if message:
            break
    else:
        return None

    chat = message.get("chat", {})
    timestamp = message.get("date")
    return {
        "update_id": update["update_id"],
        "kind": key,
        "chat_id": chat.get("id"),
        "chat_type": chat.get("type"),
        "chat_title": chat.get("title") or person_name(chat) or str(chat.get("id")),
        "message_id": message.get("message_id"),
        "date": datetime.fromtimestamp(timestamp, timezone.utc).isoformat() if timestamp else None,
        "from_id": (message.get("from") or {}).get("id"),
        "from_name": person_name(message.get("from")),
        "reply_to_message_id": (message.get("reply_to_message") or {}).get("message_id"),
        "text": message.get("text") or describe_content(message) or message.get("caption") or "",
    }


def append_records(records):
    with store_path().open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def load_records():
    path = store_path()
    if not path.exists():
        return []
    records = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def match_chat(record, chat):
    """Match a record against a chat id or a case-insensitive title fragment."""
    if chat in (None, ""):
        return True
    chat = str(chat)
    if str(record.get("chat_id")) == chat:
        return True
    return chat.casefold() in (record.get("chat_title") or "").casefold()


def within_range(record, since, until):
    date = record.get("date") or ""
    if since and date < since:
        return False
    if until and date > until:
        return False
    return True


def format_records(records):
    if not records:
        return "No messages matched."
    lines = []
    for record in records:
        stamp = (record.get("date") or "")[:19].replace("T", " ")
        edited = " (edited)" if record.get("kind", "").startswith("edited") else ""
        reply = f" ↳#{record['reply_to_message_id']}" if record.get("reply_to_message_id") else ""
        lines.append(
            f"[{stamp}] {record.get('chat_title')} / {record.get('from_name')}"
            f" (#{record.get('message_id')}{reply}){edited}: {record.get('text')}"
        )
    return "\n".join(lines)


# --- tools --------------------------------------------------------------------


def tool_get_me(_arguments):
    me = call_api("getMe")
    return (
        f"Connected as @{me.get('username')} ({me.get('first_name')}, id {me.get('id')}).\n"
        f"can_join_groups={me.get('can_join_groups')} "
        f"can_read_all_group_messages={me.get('can_read_all_group_messages')}\n"
        f"Store: {store_path()} ({len(load_records())} messages saved)."
    )


def tool_fetch_updates(arguments):
    limit = int(arguments.get("limit", 100))
    wait_seconds = int(arguments.get("wait_seconds", 0))
    offset = read_offset()

    updates = call_api(
        "getUpdates",
        {"offset": offset or None, "limit": max(1, min(limit, 100)), "timeout": max(0, min(wait_seconds, 50))},
        timeout=max(0, min(wait_seconds, 50)) + 30,
    )
    if not updates:
        return (
            "No new updates. Note that getUpdates only returns messages sent after the bot "
            "joined, and each update is delivered once."
        )

    records = [record for record in (normalize(update) for update in updates) if record]
    append_records(records)
    write_offset(max(update["update_id"] for update in updates) + 1)

    skipped = len(updates) - len(records)
    summary = f"Fetched {len(updates)} update(s), saved {len(records)} message(s)."
    if skipped:
        summary += f" {skipped} non-message update(s) ignored."
    return f"{summary}\n\n{format_records(records[-20:])}"


def tool_list_chats(_arguments):
    chats = {}
    for record in load_records():
        chat_id = record.get("chat_id")
        entry = chats.setdefault(
            chat_id,
            {"title": record.get("chat_title"), "type": record.get("chat_type"), "count": 0, "last": ""},
        )
        entry["count"] += 1
        entry["last"] = max(entry["last"], record.get("date") or "")
        entry["title"] = record.get("chat_title") or entry["title"]

    if not chats:
        return "The store is empty. Run fetch_updates first."
    lines = [
        f"{entry['title']} (id {chat_id}, {entry['type']}) — "
        f"{entry['count']} message(s), last {entry['last'][:19].replace('T', ' ')}"
        for chat_id, entry in sorted(chats.items(), key=lambda item: item[1]["last"], reverse=True)
    ]
    return "\n".join(lines)


def tool_read_messages(arguments):
    limit = max(1, min(int(arguments.get("limit", 50)), 500))
    records = [
        record
        for record in load_records()
        if match_chat(record, arguments.get("chat")) and within_range(record, arguments.get("since"), arguments.get("until"))
    ]
    records.sort(key=lambda record: (record.get("date") or "", record.get("message_id") or 0))
    selected = records[-limit:]
    header = f"{len(selected)} of {len(records)} matching message(s), oldest first:\n"
    return header + format_records(selected)


def tool_search_messages(arguments):
    query = arguments.get("query")
    if not query:
        raise ToolError("`query` is required.")

    if arguments.get("regex"):
        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error as exc:
            raise ToolError(f"Invalid regular expression: {exc}") from exc
        matches = lambda text: bool(pattern.search(text))
    else:
        needle = query.casefold()
        matches = lambda text: needle in text.casefold()

    limit = max(1, min(int(arguments.get("limit", 50)), 500))
    records = [
        record
        for record in load_records()
        if match_chat(record, arguments.get("chat")) and matches(record.get("text") or "")
    ]
    records.sort(key=lambda record: (record.get("date") or "", record.get("message_id") or 0))
    selected = records[-limit:]
    return f"{len(selected)} of {len(records)} hit(s) for {query!r}:\n" + format_records(selected)


def tool_get_chat(arguments):
    chat_id = arguments.get("chat_id")
    if chat_id in (None, ""):
        raise ToolError("`chat_id` is required.")
    chat = call_api("getChat", {"chat_id": chat_id})
    count = call_api("getChatMemberCount", {"chat_id": chat_id})
    title = chat.get("title") or person_name(chat)
    return (
        f"{title} (id {chat.get('id')}, {chat.get('type')})\n"
        f"members: {count}\n"
        f"username: @{chat.get('username')}\n"
        f"description: {chat.get('description') or chat.get('bio') or '-'}"
    )


TOOLS = [
    {
        "name": "get_me",
        "description": (
            "Check the bot connection and show its identity, permissions, and how many "
            "messages are in the local store. Use this first to verify the setup."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": tool_get_me,
    },
    {
        "name": "fetch_updates",
        "description": (
            "Poll Telegram for new messages the bot can see and append them to the local "
            "store. Telegram delivers each update only once, so messages are only readable "
            "after this has saved them. Nothing sent before the bot joined a chat is available."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Maximum updates to retrieve (1-100).", "default": 100},
                "wait_seconds": {
                    "type": "integer",
                    "description": "Long-poll this many seconds (0-50) waiting for a new message.",
                    "default": 0,
                },
            },
            "additionalProperties": False,
        },
        "handler": tool_fetch_updates,
    },
    {
        "name": "list_chats",
        "description": "List the chats present in the local store with message counts and last activity.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": tool_list_chats,
    },
    {
        "name": "read_messages",
        "description": "Read stored messages, most recent last. Filter by chat and by time range.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat": {"type": "string", "description": "Chat id, or part of the chat title. Omit for all chats."},
                "since": {"type": "string", "description": "ISO 8601 lower bound, e.g. 2026-08-01T00:00:00+00:00."},
                "until": {"type": "string", "description": "ISO 8601 upper bound."},
                "limit": {"type": "integer", "description": "Maximum messages to return (1-500).", "default": 50},
            },
            "additionalProperties": False,
        },
        "handler": tool_read_messages,
    },
    {
        "name": "search_messages",
        "description": "Search the stored message text, case-insensitively by substring or regular expression.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Text to look for."},
                "chat": {"type": "string", "description": "Restrict to a chat id or title fragment."},
                "regex": {"type": "boolean", "description": "Treat the query as a regular expression.", "default": False},
                "limit": {"type": "integer", "description": "Maximum hits to return (1-500).", "default": 50},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "handler": tool_search_messages,
    },
    {
        "name": "get_chat",
        "description": "Fetch live metadata for one chat from Telegram: title, type, member count, description.",
        "inputSchema": {
            "type": "object",
            "properties": {"chat_id": {"type": "string", "description": "Numeric chat id or @channelusername."}},
            "required": ["chat_id"],
            "additionalProperties": False,
        },
        "handler": tool_get_chat,
    },
]

TOOLS_BY_NAME = {tool["name"]: tool for tool in TOOLS}


# --- JSON-RPC plumbing --------------------------------------------------------


def public_tools():
    return [{key: tool[key] for key in ("name", "description", "inputSchema")} for tool in TOOLS]


def handle_initialize(params):
    requested = params.get("protocolVersion")
    return {
        "protocolVersion": requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
    }


def handle_tools_call(params):
    name = params.get("name")
    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
    try:
        text = tool["handler"](params.get("arguments") or {})
    except ToolError as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    except Exception as exc:  # a bug here must not take the server down
        log(f"tool {name} raised {exc!r}")
        return {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}], "isError": True}
    return {"content": [{"type": "text", "text": text}]}


def dispatch(method, params):
    if method == "initialize":
        return handle_initialize(params)
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": public_tools()}
    if method == "tools/call":
        return handle_tools_call(params)
    raise LookupError(method)


def serve(stdin=sys.stdin, stdout=sys.stdout):
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            log(f"ignoring malformed JSON: {line[:200]}")
            continue
        if not isinstance(message, dict):
            log(f"ignoring non-object JSON-RPC message: {line[:200]}")
            continue

        request_id = message.get("id")
        method = message.get("method")
        if method is None:
            continue  # a response to something we sent; nothing to do

        try:
            result = dispatch(method, message.get("params") or {})
            response = {"jsonrpc": "2.0", "id": request_id, "result": result}
        except LookupError:
            response = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:
            log(f"{method} raised {exc!r}")
            response = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"},
            }

        if request_id is None:
            continue  # notifications get no reply
        stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        stdout.flush()


if __name__ == "__main__":
    log(f"ready, store at {store_path()}")
    try:
        serve()
    except KeyboardInterrupt:
        pass
