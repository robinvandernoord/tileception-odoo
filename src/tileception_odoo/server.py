"""Newline-delimited MCP, with one bounded, debounced semantic worker."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime

from . import __version__
from .config import Config, Paths
from .embeddings import Embedder
from .inbox import RESOURCES, Watcher
from .odoo import MODELS, OdooClient, relation_name
from .progress import read_progress
from .setup import configuration_state, setup_from_prompt, setup_prompt
from .store import Store, launcher_row
from .sync import plain_text, scope


def tool(value: dict) -> dict:
    return {"structuredContent": value, "content": [{"type": "text", "text": json.dumps(value)}]}


class Server:
    def __init__(self, paths: Paths):
        self.paths = paths
        self.output = threading.Lock()
        self.condition = threading.Condition()
        self.pending = None
        self.serial = 0
        self.closed = False
        self.semantic_error = ""
        self.inbox = Watcher(paths, self.resource_updated)
        self.worker = threading.Thread(target=self.semantic_worker, name="odoo-semantic", daemon=True)
        self.worker.start()

    def send(self, value: dict):
        with self.output:
            print(json.dumps(value, ensure_ascii=False), flush=True)

    def resource_updated(self, uri: str):
        self.send({"jsonrpc": "2.0", "method": "notifications/resources/updated", "params": {"uri": uri}})

    def inbox_enabled(self) -> bool:
        try:
            return Config.load(self.paths).inbox
        except ValueError:
            # A broken configuration still shows in the panel, which says what is wrong.
            return True

    def resource(self, method: str, params: dict) -> dict:
        uri = params.get("uri")
        if method == "resources/list":
            return {
                "resources": [
                    {"uri": uri, "name": name, "mimeType": "application/json"}
                    for uri, name in RESOURCES.items()
                ]
            }
        if uri not in RESOURCES:
            raise ValueError(f"Resource not found: {uri}")
        if method == "resources/read":
            text = json.dumps(self.inbox.read(uri), ensure_ascii=False)
            return {"contents": [{"uri": uri, "mimeType": "application/json", "text": text}]}
        # Every listed resource is sent on change, so subscriptions need no bookkeeping. Checking starts
        # with the first one, after the handshake, so no notification comes before Tileception expects it.
        if method == "resources/subscribe":
            self.inbox.start()
        return {}

    def cancel(self):
        with self.condition:
            self.serial += 1
            self.pending = None
            self.condition.notify()

    def cache(self) -> Store | None:
        if not self.paths.database.exists():
            return None
        config = Config.load(self.paths)
        store = Store(self.paths.database)
        if store.get("scope") != scope(config):
            store.close()
            return None
        return store

    def status(self) -> dict:
        status = {
            "last_success": None,
            "last_error": "",
            "semantic_error": self.semantic_error,
            "records": 0,
            "sync_progress": read_progress(self.paths),
        }
        try:
            config = Config.load(self.paths)
            if self.paths.database.exists():
                store = Store(self.paths.database)
                try:
                    if store.get("scope") in {None, scope(config)}:
                        status.update(
                            {
                                "last_success": store.get("last_success"),
                                "last_error": store.get("last_error"),
                                "records": store.db.execute("SELECT count(*) FROM records").fetchone()[0],
                            }
                        )
                    else:
                        status["last_error"] = "Odoo configuration changed; synchronize to replace the cache"
                finally:
                    store.close()
        except (ValueError, OSError, sqlite3.Error) as error:
            status["last_error"] = str(error)
        return status

    def status_rows(self) -> list[dict]:
        status = self.status()
        last_success = status["last_success"]
        if last_success:
            last_success = datetime.fromisoformat(last_success).astimezone().strftime("%d %b %Y %H:%M %Z")
        rows = [
            {
                "title": "Sync Odoo now",
                "detail": "Refresh the local task and project cache",
                "icon": "glyph:globe",
                "actions": [{"title": "Sync Odoo now", "type": "tool", "name": "sync_now", "arguments": {}}],
            },
            {
                "title": f"Last successful sync: {last_success or 'never'}",
                "detail": f"{status['records']} cached records",
                "actions": [],
            },
        ]
        progress = status["sync_progress"]
        if progress and progress.get("state") != "complete":
            state = progress.get("state")
            rows.insert(
                1,
                {
                    "title": {"running": "Sync in progress", "failed": "Sync failed"}.get(
                        state, "Sync interrupted"
                    ),
                    "detail": progress["message"],
                    "actions": [],
                },
            )
        for key in ("last_error", "semantic_error"):
            if key == "last_error" and progress and progress.get("state") == "running":
                continue
            if status[key]:
                rows.append(
                    {
                        "title": "Odoo sync error" if key == "last_error" else "Semantic search unavailable",
                        "detail": status[key],
                        "actions": [],
                    }
                )
        return rows

    def setup_row(self, detail: str) -> dict:
        prompt = setup_prompt(self.paths)
        return {
            "title": "Set up Odoo search",
            "detail": detail,
            "icon": "glyph:globe",
            "actions": [{"title": "Set up", "type": "prompt", "prompt": prompt}],
        }

    def record_get(self, arguments: dict) -> dict:
        """Full cached context of one task or project, optionally with live chatter messages."""
        model = arguments.get("model", "project.task")
        record_id = arguments.get("id")
        if model not in MODELS:
            raise ValueError(f"model must be one of {', '.join(MODELS)}")
        if not isinstance(record_id, int) or isinstance(record_id, bool):
            raise ValueError("id must be an integer")
        configured, detail = configuration_state(self.paths)
        if not configured:
            raise ValueError(detail)
        store = self.cache()
        if not store:
            raise ValueError("No synchronized cache yet; run sync_now first")
        try:
            record = store.record(model, record_id)
            if not record:
                raise ValueError(
                    f"{model} {record_id} is not in the local cache; run sync_now or check the id"
                )
            parent_id = record.get("parent_id")
            parent = store.record("project.task", parent_id) if parent_id else None
            subtasks = store.subtasks(record_id) if model == "project.task" else []
        finally:
            store.close()
        result = {
            "model": model,
            "id": record_id,
            "title": record["title"],
            "project": record["project"],
            "stage": record["stage"],
            "tags": record["tags"],
            "url": record["url"],
            "write_date": record["write_date"],
            "description": record["description"],
            "parent": {"id": parent_id, "title": parent["title"] if parent else None} if parent_id else None,
            "subtasks": subtasks,
        }
        if arguments.get("include_messages"):
            messages = OdooClient(Config.load(self.paths)).messages(model, record_id)
            result["messages"] = [
                {
                    "date": message.get("date"),
                    "author": relation_name(message.get("author_id")),
                    "type": message.get("message_type"),
                    "body": plain_text(message.get("body")),
                }
                for message in messages
            ]
        return tool(result)

    def inbox_tool(self, name: str, arguments: dict) -> str:
        if not isinstance(arguments, dict):
            raise ValueError("Arguments must be an object")
        if name == "inbox_refresh":
            self.inbox.wake.set()
            return "Checking Odoo"
        if name == "inbox_mark_read":
            return self.inbox.mark_read(arguments)
        if name == "inbox_mark_chat_read":
            return self.inbox.mark_chat_read(arguments)
        if name == "inbox_mark_all":
            return self.inbox.mark_all()
        if name == "inbox_allow_mark_read":
            return self.inbox.allow_mark_read()
        raise ValueError("Unknown tool")

    def search(self, arguments: dict) -> tuple[dict, tuple | None]:
        self.cancel()
        query = arguments.get("query", "")
        if not isinstance(query, str) or len(query) > 4096:
            raise ValueError("Query must be text of at most 4096 characters")
        configured, detail = configuration_state(self.paths)
        if not configured:
            return tool({"rows": [self.setup_row(detail)]}), None
        if not query.strip():
            return tool({"rows": self.status_rows()}), None
        store = self.cache()
        records = []
        if store:
            try:
                records = store.text_search(query)
            finally:
                store.close()
        rows = [launcher_row(row, query=query) for row in records]
        if not store:
            rows += self.status_rows()
        generation = arguments.get("_meta", {}).get("tileception/generation")
        pending = None
        if generation is not None and store:
            config = Config.load(self.paths)
            pending = (
                self.serial,
                time.monotonic() + config.debounce_ms / 1000,
                generation,
                query,
                {(row["model"], row["id"]) for row in records},
                config,
            )
        return tool({"rows": rows}), pending

    def semantic_worker(self):
        embedder = None
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.closed or self.pending is not None)
                if self.closed:
                    return
                job = self.pending
                remaining = job[1] - time.monotonic()
                if remaining > 0:
                    self.condition.wait(timeout=remaining)
                    continue
                self.pending = None
            serial, _, generation, query, existing, config = job
            try:
                if embedder is None:
                    embedder = Embedder(self.paths.data / "model", threads=config.threads)
                vector = embedder.encode([query])[0]
                with self.condition:
                    if serial != self.serial:
                        continue
                store = self.cache()
                if not store:
                    continue
                try:
                    records = store.semantic_search(vector)
                finally:
                    store.close()
                rows = [
                    launcher_row(row, query=query)
                    for row in records
                    if (row["model"], row["id"]) not in existing
                ]
                self.semantic_error = ""
            except Exception as error:
                self.semantic_error = str(error) if isinstance(error, ValueError) else type(error).__name__
                rows = [
                    {"title": "Semantic search unavailable", "detail": self.semantic_error, "actions": []}
                ]
            with self.condition:
                if serial == self.serial and not self.closed:
                    try:
                        self.send(
                            {
                                "jsonrpc": "2.0",
                                "method": "notifications/tileception/launcher_append",
                                "params": {"generation": generation, "rows": rows},
                            }
                        )
                    except BrokenPipeError:
                        return

    def dispatch(self, request: dict) -> tuple[dict, tuple | None]:
        method = request.get("method")
        if method == "initialize":
            capabilities = {"tools": {}}
            if self.inbox_enabled():
                capabilities["resources"] = {"subscribe": True}
            return {
                "protocolVersion": "2025-06-18",
                "capabilities": capabilities,
                "serverInfo": {"name": "tileception-odoo", "version": __version__},
            }, None
        if method == "ping":
            return {}, None
        if method in {"resources/list", "resources/read", "resources/subscribe", "resources/unsubscribe"}:
            return self.resource(method, request.get("params", {})), None
        if method == "tools/list":
            return {
                "tools": [
                    {"name": name, "description": description, "inputSchema": schema}
                    for name, description, schema in [
                        ("launcher_info", "Odoo search metadata", {"type": "object"}),
                        (
                            "launcher_search",
                            "Search cached tasks and projects",
                            {
                                "type": "object",
                                "properties": {"prefix": {"type": "string"}, "query": {"type": "string"}},
                                "required": ["prefix", "query"],
                            },
                        ),
                        (
                            "record_get",
                            "Full context of one cached task or project: whole description, parent task "
                            "and subtasks. With include_messages, also reads its chatter comments and "
                            "emails live from Odoo (newest first, at most 50; never cached).",
                            {
                                "type": "object",
                                "properties": {
                                    "model": {
                                        "type": "string",
                                        "enum": list(MODELS),
                                        "default": "project.task",
                                    },
                                    "id": {"type": "integer"},
                                    "include_messages": {"type": "boolean", "default": False},
                                },
                                "required": ["id"],
                            },
                        ),
                        ("sync_now", "Start local background Odoo synchronization", {"type": "object"}),
                        (
                            "setup",
                            "Check and save the Odoo connection, then start the first sync",
                            {
                                "type": "object",
                                "properties": {
                                    name: {"type": "string"}
                                    for name in ("web_url", "json2_url", "database", "api_key")
                                },
                            },
                        ),
                        ("status", "Last synchronization time and errors", {"type": "object"}),
                        ("inbox_refresh", "Check Odoo for unread messages and chats now", {"type": "object"}),
                        (
                            "inbox_mark_read",
                            "Mark your Odoo inbox messages as read (needs inbox_mark_read = true)",
                            {
                                "type": "object",
                                "properties": {"ids": {"type": "array", "items": {"type": "integer"}}},
                                "required": ["ids"],
                            },
                        ),
                        (
                            "inbox_mark_chat_read",
                            "Mark an Odoo chat as read up to a message (needs inbox_mark_read = true)",
                            {
                                "type": "object",
                                "properties": {
                                    "member_id": {"type": "integer"},
                                    "message_id": {"type": "integer"},
                                },
                                "required": ["member_id", "message_id"],
                            },
                        ),
                        (
                            "inbox_mark_all",
                            "Mark the whole Odoo inbox and every unread chat as read",
                            {"type": "object"},
                        ),
                        (
                            "inbox_allow_mark_read",
                            "Let the panel mark Odoo messages as read (sets inbox_mark_read = true)",
                            {"type": "object"},
                        ),
                    ]
                ]
            }, None
        if method != "tools/call":
            raise LookupError("Method not found")
        params = request.get("params", {})
        name = params.get("name")
        if name == "launcher_info":
            return tool(
                {
                    "name": "Odoo",
                    "description": "Local task and project search",
                    "prefixes": ["odoo"],
                    "icon": "glyph:globe",
                }
            ), None
        if name == "launcher_search":
            return self.search(params.get("arguments", {}))
        if name == "status":
            return tool(self.status()), None
        if name.startswith("inbox_"):
            return tool({"text": self.inbox_tool(name, params.get("arguments") or {})}), None
        if name == "record_get":
            return self.record_get(params.get("arguments", {})), None
        if name == "setup":
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                raise ValueError("Setup arguments must be an object")
            return tool({"text": setup_from_prompt(self.paths, arguments)}), None
        if name == "sync_now":
            result = subprocess.run(
                ["systemctl", "--user", "start", "--no-block", "tileception-odoo-sync.service"],
                capture_output=True,
                timeout=1.5,
            )
            if result.returncode:
                raise ValueError(
                    "Could not start sync; install the user service with tileception-odoo install"
                )
            return tool(
                {"text": "Odoo synchronization started. Type odoo followed by a space for status."}
            ), None
        raise ValueError("Unknown tool")

    def run(self):
        try:
            while line := sys.stdin.buffer.readline(1024 * 1024 + 1):
                if len(line) > 1024 * 1024:
                    raise ValueError("MCP message exceeded 1 MiB")
                request = None
                try:
                    request = json.loads(line)
                    if not isinstance(request, dict):
                        raise ValueError("MCP request must be an object")
                    if "id" not in request:
                        if request.get("method") == "notifications/cancelled":
                            self.cancel()
                        continue
                    result, pending = self.dispatch(request)
                    self.send({"jsonrpc": "2.0", "id": request["id"], "result": result})
                    # Guarantee text response precedes any append, even when inference is already warm.
                    if pending:
                        with self.condition:
                            self.pending = pending
                            self.condition.notify()
                except LookupError:
                    self.send(
                        {
                            "jsonrpc": "2.0",
                            "id": request.get("id"),
                            "error": {"code": -32601, "message": "Method not found"},
                        }
                    )
                except Exception as error:
                    message = str(error) if isinstance(error, (ValueError, OSError)) else type(error).__name__
                    if isinstance(request, dict) and request.get("method") == "tools/call":
                        self.send(
                            {
                                "jsonrpc": "2.0",
                                "id": request.get("id"),
                                "result": {
                                    "isError": True,
                                    "content": [{"type": "text", "text": message}],
                                },
                            }
                        )
                    else:
                        self.send(
                            {
                                "jsonrpc": "2.0",
                                "id": request.get("id") if isinstance(request, dict) else None,
                                "error": {"code": -32600, "message": "Invalid request"},
                            }
                        )
        finally:
            self.inbox.close()
            with self.condition:
                self.closed = True
                self.condition.notify()
