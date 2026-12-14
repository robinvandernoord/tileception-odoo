"""Full record context from the local cache, and the read-only guard around Odoo calls."""

from __future__ import annotations

import sqlite3

import numpy as np
import pytest

from tileception_odoo.config import Config, Paths
from tileception_odoo.odoo import OdooClient
from tileception_odoo.server import Server
from tileception_odoo.store import Store
from tileception_odoo.sync import scope

LONG_DESCRIPTION = "Accounts direct verwijderen en een ping naar Odoo sturen (alleen gid). " * 20


class NoEmbeddings:
    """Stands in for the ONNX model; these tests need no vectors."""

    def chunks(self, title: str, description: str) -> list[str]:
        return []

    def encode(self, texts: list[str]) -> np.ndarray:
        return np.zeros((len(texts), 4), dtype="<f4")


def record(record_id: int, title: str, parent_id: int | None = None, description: str = "") -> dict:
    return {
        "model": "project.task",
        "id": record_id,
        "title": title,
        "project": "Open Keuzecatalogus",
        "stage": "Inbox",
        "tags": "",
        "description": description,
        "url": f"https://odoo.example/web#id={record_id}&model=project.task&view_type=form",
        "write_date": "2026-12-14 12:00:00",
        "parent_id": parent_id,
    }


@pytest.fixture()
def paths(tmp_path) -> Paths:
    paths = Paths(tmp_path / "config", tmp_path / "cache", tmp_path / "data")
    for directory in (paths.config, paths.cache, paths.data):
        directory.mkdir(mode=0o700)
    (paths.config / "config.toml").write_text('web_url = "https://odoo.example"\n')
    key = paths.config / "api-key"
    key.write_text("test-key\n")
    key.chmod(0o600)
    return paths


@pytest.fixture()
def cached(paths: Paths) -> Paths:
    store = Store(paths.database, writable=True)
    with store.transaction():
        store.set("scope", scope(Config.load(paths, use_environment=False)))
    store.put(record(7752, "Privacyverklaring per 1-1 '27"), NoEmbeddings())
    store.put(record(11125, "Ping naar Odoo", parent_id=7752, description=LONG_DESCRIPTION), NoEmbeddings())
    store.put(record(11124, "Laatste inlogmoment", parent_id=7752), NoEmbeddings())
    store.close()
    return paths


def result_of(server: Server, arguments: dict) -> dict:
    return server.record_get(arguments)["structuredContent"]


def test_subtasks_are_found_through_their_parent(cached: Paths) -> None:
    store = Store(cached.database)
    try:
        assert [task["id"] for task in store.subtasks(7752)] == [11124, 11125]
        assert store.subtasks(11125) == []
    finally:
        store.close()


def test_record_get_returns_the_whole_description_and_the_parent(cached: Paths) -> None:
    server = Server(cached)

    result = result_of(server, {"id": 11125})

    assert result["description"] == LONG_DESCRIPTION
    assert result["parent"] == {"id": 7752, "title": "Privacyverklaring per 1-1 '27"}
    assert result["subtasks"] == []
    assert "messages" not in result


def test_record_get_lists_subtasks_of_an_epic(cached: Paths) -> None:
    result = result_of(Server(cached), {"model": "project.task", "id": 7752})

    assert result["parent"] is None
    assert [(task["id"], task["title"]) for task in result["subtasks"]] == [
        (11124, "Laatste inlogmoment"),
        (11125, "Ping naar Odoo"),
    ]


@pytest.mark.parametrize(
    "arguments",
    [{"id": 999}, {"id": "11125"}, {"id": True}, {"model": "res.partner", "id": 1}],
)
def test_record_get_rejects_unknown_or_invalid_records(cached: Paths, arguments: dict) -> None:
    with pytest.raises(ValueError):
        Server(cached).record_get(arguments)


def test_an_old_cache_gains_parents_on_the_next_full_listing(paths: Paths) -> None:
    db = sqlite3.connect(paths.database)
    db.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE records (
            model TEXT NOT NULL, id INTEGER NOT NULL, title TEXT NOT NULL,
            project TEXT NOT NULL, stage TEXT NOT NULL, tags TEXT NOT NULL,
            description TEXT NOT NULL, url TEXT NOT NULL, content_hash TEXT NOT NULL,
            write_date TEXT NOT NULL, embedding_complete INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY(model,id)
        );
        INSERT INTO meta VALUES ('checkpoint', '2026-12-14T12:00:00+00:00');
        """
    )
    db.close()

    reader = Store(paths.database)
    assert reader.subtasks(7752) == []
    reader.close()

    store = Store(paths.database, writable=True)
    try:
        columns = {row[1] for row in store.db.execute("PRAGMA table_info(records)")}
        assert "parent_id" in columns
        assert store.get("checkpoint") is None
    finally:
        store.close()


@pytest.mark.parametrize(
    ("model", "method"),
    [("mail.message", "write"), ("mail.message", "unlink"), ("res.partner", "search_read")],
)
def test_odoo_client_only_reads_allowed_models(paths: Paths, model: str, method: str) -> None:
    client = OdooClient(Config.load(paths, use_environment=False))

    with pytest.raises(ValueError, match="read-only"):
        client.call(model, method, {})
