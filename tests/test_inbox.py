"""Unread Odoo notifications and chats: what is fetched, counted, shown and marked as read."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from tileception_odoo import inbox
from tileception_odoo.config import Config, Paths
from tileception_odoo.inbox import BAR, PANEL, Chat, Message, Snapshot, Watcher, bar, fetch, panel
from tileception_odoo.odoo import OdooClient
from tileception_odoo.server import Server

NOW = datetime(2026, 12, 15, 13, 0, tzinfo=UTC)
ME = [7, "Robin van der Noord"]
RIEN = [8, "Rien Everts"]


class FakeOdoo:
    """Answers the inbox's reads like Odoo 19 does for the test account."""

    def __init__(self):
        self.calls = []

    def call(self, model: str, method: str, body: dict):
        self.calls.append((model, method, body))
        if model == "discuss.channel.member":
            return [
                member(503, [210, "Robin van der Noord, Rien Everts"], unread=1),
                member(605, [147, "content-metadata"], unread=4, muted="9999-12-31 23:59:59"),
                member(632, [148, "regioplatform"], unread=0),
            ]
        if model == "discuss.channel":
            return [{"id": 210, "channel_type": "chat"}]
        if model == "mail.message" and ["needaction", "in", [True]] in body["domain"]:
            return [
                message(194956, "comment", "@Robin van der Noord test123", [7]),
                message(194955, "user_notification", "Je bent toegewezen aan de Taak", [7]),
                {**message(194900, "notification", "Stage changed", []), "res_id": 9, "record_name": "Other"},
            ]
        if model == "mail.message":
            return [{"id": 194957, "author_id": RIEN, "preview": "test1234", "date": "2026-12-15 12:52:44"}]
        raise AssertionError(f"unexpected call {model}.{method}")


def member(member_id: int, channel: list, unread: int, muted: str | bool = False) -> dict:
    return {
        "id": member_id,
        "channel_id": channel,
        "partner_id": ME,
        "message_unread_counter": unread,
        "mute_until_dt": muted,
    }


def message(message_id: int, kind: str, preview: str, partners: list[int]) -> dict:
    return {
        "id": message_id,
        "author_id": RIEN,
        "preview": preview,
        "date": "2026-12-15 12:52:32",
        "model": "project.task",
        "res_id": 11227,
        "record_name": "Testtaak robin",
        "message_type": kind,
        "partner_ids": partners,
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


def config(paths: Paths, **changes) -> Config:
    return replace(Config.load(paths, use_environment=False), **changes)


def test_fetch_counts_mentions_and_unmuted_chats_like_odoo() -> None:
    snapshot = fetch(FakeOdoo(), NOW)

    assert [m.id for m in snapshot.messages] == [194956, 194955, 194900]
    assert [m.mention for m in snapshot.messages] == [True, False, False]
    # The muted channel and the read one are left out.
    assert [(c.title, c.unread, c.last_id) for c in snapshot.chats] == [("Rien Everts", 1, 194957)]
    assert snapshot.important == 2


def test_inbox_messages_in_chats_are_counted_once_per_chat() -> None:
    odoo = FakeOdoo()
    fetch(odoo, NOW)

    inbox_query = next(
        body for model, _, body in odoo.calls if ["needaction", "in", [True]] in body.get("domain", [])
    )
    assert ["model", "!=", "discuss.channel"] in inbox_query["domain"]


def test_the_chip_shows_only_what_is_aimed_at_you() -> None:
    snapshot = fetch(FakeOdoo(), NOW)

    assert bar(snapshot) == {"chips": [{"label": "2", "icon": "glyph:bell", "tint": "accent"}]}
    assert bar(replace(snapshot, chats=(), messages=snapshot.messages[1:])) == {"chips": []}


def test_the_panel_groups_messages_per_record(paths: Paths) -> None:
    block = panel(fetch(FakeOdoo(), NOW), config(paths), (True, ""))

    chats, records = block["views"][0]["items"]
    assert (chats["title"], chats["detail"]) == ("Chats", "1")
    assert (records["title"], records["detail"]) == ("Inbox", "3")
    task, other = records["items"]
    assert task["id"] == "record/project.task/11227"
    assert task["detail"].startswith("2 new · Rien Everts: @Robin van der Noord test123")
    assert task["tint"] == "accent" and other["tint"] == "muted"
    assert block["summary"] == "4 unread"
    assert block["active"] == 2


def test_read_buttons_appear_only_once_marking_is_allowed(paths: Paths) -> None:
    snapshot = fetch(FakeOdoo(), NOW)

    off = panel(snapshot, config(paths), (True, ""))
    on = panel(snapshot, config(paths, inbox_mark_read=True), (True, ""))

    task_off = off["views"][0]["items"][1]["items"][0]
    task_on = on["views"][0]["items"][1]["items"][0]
    assert [b["title"] for b in task_off["buttons"]] == ["Open"]
    assert task_on["buttons"][1]["action"] == {
        "type": "tool",
        "name": "inbox_mark_read",
        "arguments": {"ids": [194956, 194955]},
    }
    assert [a["title"] for a in off["footer"]["actions"]] == ["Refresh", "Allow marking read"]
    assert [a["title"] for a in on["footer"]["actions"]] == ["Refresh", "Mark all read"]


def test_the_panel_explains_setup_and_empty_states(paths: Paths) -> None:
    assert "notice" in panel(Snapshot(), config(paths), (False, "Enter your Odoo URL and API key"))
    assert panel(Snapshot(), config(paths), (True, ""))["notice"]["text"] == "Checking Odoo…"
    empty = panel(Snapshot(updated=NOW, loaded=True), config(paths), (True, ""))
    assert empty["notice"]["text"] == "Nothing unread in Odoo"
    assert empty["summary"] == "nothing unread"


def test_cards_are_capped_and_the_rest_counted(paths: Paths) -> None:
    messages = tuple(
        Message(i, "Rien", "hi", "2026-12-15 12:00:00", "project.task", i, f"Task {i}", False)
        for i in range(1, 21)
    )
    block = panel(Snapshot(messages=messages, updated=NOW, loaded=True), config(paths), (True, ""))

    assert len(block["views"][0]["items"][0]["items"]) == inbox.CARD_LIMIT
    assert "8 more in Odoo" in block["footer"]["text"]


def test_marking_is_refused_until_allowed(paths: Paths) -> None:
    watcher = Watcher(paths, lambda uri: None)

    with pytest.raises(ValueError, match="inbox_mark_read"):
        watcher.mark_read({"ids": [194956]})


def test_allowing_marks_keeps_the_rest_of_the_configuration(paths: Paths) -> None:
    Watcher(paths, lambda uri: None).allow_mark_read()

    loaded = Config.load(paths, use_environment=False)
    assert loaded.inbox_mark_read is True
    assert loaded.web_url == "https://odoo.example"


def test_marking_read_calls_odoo_and_hides_the_messages(paths: Paths, monkeypatch) -> None:
    sent = []
    monkeypatch.setattr(
        OdooClient, "send", lambda self, model, method, body: sent.append((model, method, body))
    )
    (paths.config / "config.toml").write_text('web_url = "https://odoo.example"\ninbox_mark_read = true\n')
    updated = []
    watcher = Watcher(paths, updated.append)
    watcher.snapshot = fetch(FakeOdoo(), NOW)

    watcher.mark_read({"ids": [194956, 194955]})
    watcher.mark_chat_read({"member_id": 503, "message_id": 194957})

    assert sent == [
        ("mail.message", "set_message_done", {"ids": [194956, 194955]}),
        (
            "discuss.channel.member",
            "write",
            {"ids": [503], "vals": {"seen_message_id": 194957, "new_message_separator": 194958}},
        ),
    ]
    assert [m.id for m in watcher.snapshot.messages] == [194900]
    assert watcher.snapshot.chats == ()
    assert BAR in updated and PANEL in updated


@pytest.mark.parametrize("arguments", [{"ids": []}, {"ids": ["1"]}, {"ids": [True]}, {}])
def test_mark_read_rejects_invalid_ids(paths: Paths, arguments: dict) -> None:
    (paths.config / "config.toml").write_text('web_url = "https://odoo.example"\ninbox_mark_read = true\n')

    with pytest.raises(ValueError, match="ids"):
        Watcher(paths, lambda uri: None).mark_read(arguments)


@pytest.mark.parametrize(
    ("model", "method", "body"),
    [
        ("mail.message", "write", {"ids": [1], "vals": {"body": "x"}}),
        ("discuss.channel.member", "write", {"ids": [1], "vals": {"partner_id": 9}}),
        ("discuss.channel.member", "unlink", {"ids": [1]}),
        ("res.partner", "write", {"ids": [1], "vals": {}}),
    ],
)
def test_only_read_state_can_be_written(paths: Paths, model: str, method: str, body: dict) -> None:
    client = OdooClient(Config.load(paths, use_environment=False))

    with pytest.raises(ValueError):
        client.mark(model, method, body)


def test_the_server_offers_the_inbox_resources(paths: Paths) -> None:
    server = Server(paths)

    initialized, _ = server.dispatch({"method": "initialize"})
    listed, _ = server.dispatch({"method": "resources/list"})
    read, _ = server.dispatch({"method": "resources/read", "params": {"uri": BAR}})

    assert initialized["capabilities"]["resources"] == {"subscribe": True}
    assert [r["uri"] for r in listed["resources"]] == [PANEL, BAR]
    assert read["contents"][0]["text"] == '{"chips": []}'


def test_turning_the_inbox_off_offers_no_resources(paths: Paths) -> None:
    (paths.config / "config.toml").write_text('web_url = "https://odoo.example"\ninbox = false\n')

    initialized, _ = Server(paths).dispatch({"method": "initialize"})

    assert "resources" not in initialized["capabilities"]


def test_chat_cards_leave_out_the_author_of_a_direct_chat(paths: Paths) -> None:
    chat = Chat(503, 210, "Rien Everts", 1, 194957, "Rien Everts", "test1234", "2026-12-15 12:52:44")

    card = inbox.chat_card(chat, config(paths))

    assert card["detail"].startswith("test1234 · ")
