"""Unread Odoo notifications and chats: what is fetched, counted, shown and marked as read."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from tileception_odoo import inbox
from tileception_odoo.config import Config, Paths
from tileception_odoo.inbox import BAR, Chat, Message, Snapshot, Watcher, bar, fetch, popover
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


def test_the_chip_badge_counts_only_what_is_aimed_at_you(paths: Paths) -> None:
    snapshot = fetch(FakeOdoo(), NOW)

    (chip,) = bar(snapshot, config(paths), (True, ""))["chips"]
    assert (chip["icon_only"], chip["badge"], chip["tint"]) == (True, 2, "accent")
    assert chip["tooltip"]["text"] == "1 mention, 1 unread chat; 4 unread in all"
    assert chip["popover"]["summary"] == "4 unread"


def test_the_chip_is_quiet_without_mentions_and_gone_without_anything(paths: Paths) -> None:
    snapshot = fetch(FakeOdoo(), NOW)

    (notices,) = bar(replace(snapshot, chats=(), messages=snapshot.messages[1:]), config(paths), (True, ""))[
        "chips"
    ]
    assert (notices["badge"], notices["tint"]) == (0, "muted")
    assert bar(Snapshot(updated=NOW, loaded=True), config(paths), (True, "")) == {"chips": []}
    assert bar(Snapshot(), config(paths), (True, "")) == {"chips": []}


def test_the_chip_says_when_setup_or_the_first_check_fails(paths: Paths) -> None:
    (setup,) = bar(Snapshot(), config(paths), (False, "Enter your Odoo URL and API key"))["chips"]
    assert setup["tooltip"]["text"] == "Enter your Odoo URL and API key"
    assert "notice" in setup["popover"]
    (failed,) = bar(Snapshot(error="HTTP 500"), config(paths), (True, ""))["chips"]
    assert failed["tint"] == "danger"


def test_chats_and_records_share_one_list_newest_first(paths: Paths) -> None:
    block = popover(fetch(FakeOdoo(), NOW), config(paths), (True, ""))

    chat, task, other = block["views"][0]["items"]
    assert [card["icon"] for card in (chat, task, other)] == ["glyph:message", "glyph:at", "glyph:globe"]
    assert chat["id"] == "chat/210"
    assert task["id"] == "record/project.task/11227"
    assert task["detail"].startswith("2 new · Rien Everts: @Robin van der Noord test123")
    assert task["tint"] == "accent" and other["tint"] == "muted"
    assert block["summary"] == "4 unread"
    assert block["active"] == 2


def test_cards_and_footer_mark_as_read(paths: Paths) -> None:
    block = popover(fetch(FakeOdoo(), NOW), config(paths), (True, ""))

    task = block["views"][0]["items"][1]
    assert [b["title"] for b in task["buttons"]] == ["Open", "Read"]
    assert all(button["hover"] and "primary" not in button for button in task["buttons"])
    assert task["buttons"][1]["action"] == {
        "type": "tool",
        "name": "inbox_mark_read",
        "arguments": {"ids": [194956, 194955]},
    }
    assert [a["title"] for a in block["footer"]["actions"]] == ["Read all"]
    assert block["buttons"][0]["icon"] == "glyph:restart"


def test_the_popover_explains_setup_and_empty_states(paths: Paths) -> None:
    assert "notice" in popover(Snapshot(), config(paths), (False, "Enter your Odoo URL and API key"))
    assert popover(Snapshot(), config(paths), (True, ""))["notice"]["text"] == "Checking Odoo…"
    empty = popover(Snapshot(updated=NOW, loaded=True), config(paths), (True, ""))
    assert empty["notice"]["text"] == "Nothing unread in Odoo"
    assert empty["summary"] == "nothing unread"


def test_cards_are_capped_and_the_rest_counted(paths: Paths) -> None:
    messages = tuple(
        Message(i, "Rien", "hi", "2026-12-15 12:00:00", "project.task", i, f"Task {i}", False)
        for i in range(1, 21)
    )
    block = popover(Snapshot(messages=messages, updated=NOW, loaded=True), config(paths), (True, ""))

    assert len(block["views"][0]["items"]) == inbox.CARD_LIMIT
    assert "12 more in Odoo" in block["footer"]["text"]


def test_marking_read_calls_odoo_and_hides_the_messages(paths: Paths, monkeypatch) -> None:
    sent = []
    monkeypatch.setattr(
        OdooClient, "send", lambda self, model, method, body: sent.append((model, method, body))
    )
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
    assert BAR in updated


@pytest.mark.parametrize("arguments", [{"ids": []}, {"ids": ["1"]}, {"ids": [True]}, {}])
def test_mark_read_rejects_invalid_ids(paths: Paths, arguments: dict) -> None:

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
    assert [r["uri"] for r in listed["resources"]] == [BAR]
    assert read["contents"][0]["text"] == '{"chips": []}'


def test_turning_the_inbox_off_offers_no_resources(paths: Paths) -> None:
    (paths.config / "config.toml").write_text('web_url = "https://odoo.example"\ninbox = false\n')

    initialized, _ = Server(paths).dispatch({"method": "initialize"})

    assert "resources" not in initialized["capabilities"]


def test_chat_cards_leave_out_the_author_of_a_direct_chat(paths: Paths) -> None:
    chat = Chat(503, 210, "Rien Everts", 1, 194957, "Rien Everts", "test1234", "2026-12-15 12:52:44")

    card = inbox.chat_card(chat, config(paths))

    assert card["detail"].startswith("test1234 · ")
