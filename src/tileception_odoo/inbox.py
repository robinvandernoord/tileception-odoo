"""Unread Odoo notifications and chats, checked every minute and shown as a chip in the bar.

Odoo's own badge counts inbox messages (needaction on records) plus one for every chat or channel with
unread messages that you have not muted. The chip's badge counts only what is aimed at you: mentions and
unread chats. Clicking the chip opens a popover listing everything unread, one card per record or chat.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from .config import Config, Paths
from .odoo import OdooClient, relation_id, relation_name
from .setup import configuration_state

BAR = "tileception://bar"
RESOURCES = {BAR: "Odoo inbox"}
# Inbox messages fetched per check; more than this shows as a count in the footer.
MESSAGE_LIMIT = 200
# Cards in the popover, chats first; the footer says how many more there are.
CARD_LIMIT = 8
PREVIEW_LENGTH = 120
# Marking as read answers inside Tileception's three-second tool deadline.
WRITE_TIMEOUT = 2.5
FETCH_TIMEOUT = 20
# Chat messages that are not system notices, as Odoo counts unread chat messages.
HIDDEN_CHAT_TYPES = ["notification", "user_notification"]


@dataclass(frozen=True)
class Message:
    id: int
    author: str
    preview: str
    date: str
    model: str
    res_id: int
    record: str
    # Written to you by name, not a notice such as an assignment or a followed record's news.
    mention: bool


@dataclass(frozen=True)
class Chat:
    member_id: int
    channel_id: int
    title: str
    unread: int
    last_id: int
    author: str
    preview: str
    date: str


@dataclass(frozen=True)
class Snapshot:
    messages: tuple[Message, ...] = ()
    chats: tuple[Chat, ...] = ()
    # More inbox messages than MESSAGE_LIMIT were unread.
    truncated: bool = False
    updated: datetime | None = None
    error: str = ""
    loaded: bool = False

    @property
    def important(self) -> int:
        return sum(message.mention for message in self.messages) + len(self.chats)


@dataclass(frozen=True)
class Record:
    """Inbox messages on one record, newest first."""

    model: str
    res_id: int
    title: str
    messages: list[Message] = field(default_factory=list)


def odoo_time(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value).replace(tzinfo=UTC)
    except TypeError, ValueError:
        return None


def when(value: str, now: datetime | None = None) -> str:
    """Local time today, otherwise day-month and time."""
    moment = odoo_time(value)
    if not moment:
        return ""
    local = moment.astimezone()
    today = (now or datetime.now(UTC)).astimezone().date()
    return local.strftime("%H:%M") if local.date() == today else local.strftime("%d-%m %H:%M")


def shorten(text: str, length: int = PREVIEW_LENGTH) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= length else text[: length - 1].rstrip() + "…"


def muted(member: dict, now: datetime) -> bool:
    until = odoo_time(member.get("mute_until_dt") or "")
    return until is not None and until > now


def chat_title(name: str, channel_type: str, own_name: str) -> str:
    """A direct chat is named after the others in it; a channel gets its # back."""
    if channel_type == "chat":
        others = [part for part in name.split(", ") if part != own_name]
        return ", ".join(others) or name
    if channel_type == "channel":
        return f"#{name}"
    return name


def search(client: OdooClient, model: str, body: dict) -> list[dict]:
    rows = client.call(model, "search_read", body)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"Invalid {model} list from Odoo")
    return rows


def fetch(client: OdooClient, now: datetime) -> Snapshot:
    members = search(
        client,
        "discuss.channel.member",
        {
            "domain": [["is_self", "in", [True]]],
            "fields": ["channel_id", "partner_id", "message_unread_counter", "mute_until_dt"],
            "limit": 2000,
        },
    )
    partner = next((relation_id(member.get("partner_id")) for member in members), None)
    own_name = next((relation_name(member.get("partner_id")) for member in members), "")
    rows = search(
        client,
        "mail.message",
        {
            # Messages in chats and channels count once per chat, below, as Odoo counts them.
            "domain": [["needaction", "in", [True]], ["model", "!=", "discuss.channel"]],
            "fields": [
                "author_id",
                "preview",
                "date",
                "model",
                "res_id",
                "record_name",
                "message_type",
                "partner_ids",
            ],
            "order": "id desc",
            "limit": MESSAGE_LIMIT + 1,
        },
    )
    messages = tuple(
        Message(
            id=row["id"],
            author=relation_name(row.get("author_id")),
            preview=shorten(row.get("preview")),
            date=str(row.get("date") or ""),
            model=str(row.get("model") or ""),
            res_id=row.get("res_id") or 0,
            record=str(row.get("record_name") or ""),
            mention=row.get("message_type") == "comment" and partner in (row.get("partner_ids") or []),
        )
        for row in rows[:MESSAGE_LIMIT]
        if isinstance(row.get("id"), int)
    )
    unread = [
        member
        for member in members
        if member.get("message_unread_counter")
        and not muted(member, now)
        and relation_id(member["channel_id"])
    ]
    types = {}
    if unread:
        channels = client.call(
            "discuss.channel",
            "read",
            {"ids": [relation_id(member["channel_id"]) for member in unread], "fields": ["channel_type"]},
        )
        types = {row["id"]: row.get("channel_type") for row in channels if isinstance(row, dict)}
    chats = []
    for member in unread:
        channel = relation_id(member["channel_id"])
        last = search(
            client,
            "mail.message",
            {
                "domain": [
                    ["model", "=", "discuss.channel"],
                    ["res_id", "=", channel],
                    ["message_type", "not in", HIDDEN_CHAT_TYPES],
                ],
                "fields": ["author_id", "preview", "date"],
                "order": "id desc",
                "limit": 1,
            },
        )
        if not last:
            continue
        chats.append(
            Chat(
                member_id=member["id"],
                channel_id=channel,
                title=chat_title(relation_name(member["channel_id"]), types.get(channel, ""), own_name),
                unread=member["message_unread_counter"],
                last_id=last[0]["id"],
                author=relation_name(last[0].get("author_id")),
                preview=shorten(last[0].get("preview")),
                date=str(last[0].get("date") or ""),
            )
        )
    chats.sort(key=lambda chat: chat.last_id, reverse=True)
    return Snapshot(
        messages=messages,
        chats=tuple(chats),
        truncated=len(rows) > MESSAGE_LIMIT,
        updated=now,
        loaded=True,
    )


def records(messages: tuple[Message, ...]) -> list[Record]:
    """Messages grouped per record, the most recently active record first."""
    grouped: dict[tuple[str, int], Record] = {}
    for message in messages:
        key = (message.model, message.res_id)
        if key not in grouped:
            grouped[key] = Record(message.model, message.res_id, message.record or "Untitled")
        grouped[key].messages.append(message)
    return list(grouped.values())


def tool_action(name: str, arguments: dict | None = None) -> dict:
    return {"type": "tool", "name": name, "arguments": arguments or {}}


def chat_card(chat: Chat, config: Config) -> dict:
    count = f"{chat.unread} new · " if chat.unread > 1 else ""
    # A direct chat is already named after its author.
    author = f"{chat.author}: " if chat.author and chat.author != chat.title else ""
    url = f"{config.web_url}/odoo/discuss?active_id=discuss.channel_{chat.channel_id}"
    return card(
        f"chat/{chat.channel_id}",
        chat.title,
        f"{count}{author}{chat.preview} · {when(chat.date)}",
        url,
        tool_action("inbox_mark_chat_read", {"member_id": chat.member_id, "message_id": chat.last_id}),
        icon="glyph:message",
        important=True,
    )


def record_card(record: Record, config: Config) -> dict:
    newest = record.messages[0]
    count = f"{len(record.messages)} new · " if len(record.messages) > 1 else ""
    author = f"{newest.author}: " if newest.author else ""
    url = f"{config.web_url}/web#id={record.res_id}&model={record.model}&view_type=form"
    mentioned = any(message.mention for message in record.messages)
    return card(
        f"record/{record.model}/{record.res_id}",
        record.title,
        f"{count}{author}{newest.preview} · {when(newest.date)}",
        url,
        tool_action("inbox_mark_read", {"ids": [message.id for message in record.messages]}),
        icon="glyph:at" if mentioned else "glyph:globe",
        important=mentioned,
    )


def card(key: str, title: str, detail: str, url: str, read: dict, icon: str, important: bool) -> dict:
    open_action = {"type": "open", "target": url}
    # Both show only while the pointer is on the card, so the list stays calm.
    buttons = [
        {"title": "Open", "icon": "glyph:external", "hover": True, "enabled": True, "action": open_action},
        {"title": "Read", "icon": "glyph:check", "hover": True, "enabled": True, "action": read},
    ]
    return {
        "type": "card",
        "id": key,
        "title": shorten(title, 80),
        "detail": detail,
        "icon": icon,
        "tint": "accent" if important else "muted",
        "enabled": True,
        "title_action": open_action,
        "buttons": buttons,
    }


def popover(snapshot: Snapshot, config: Config, configured: tuple[bool, str]) -> dict:
    """The chip's popover: a block in Tileception's panel format."""
    refresh = {
        "title": "Check Odoo now",
        "icon": "glyph:restart",
        "enabled": True,
        "action": tool_action("inbox_refresh"),
    }
    block = {
        "title": "Odoo",
        "icon": "glyph:at",
        "summary": "",
        "active": snapshot.important,
        "buttons": [refresh],
    }
    ready, detail = configured
    if not ready:
        return {**block, "notice": {"text": f"{detail}: type odoo in the launcher to set it up"}}
    if not snapshot.loaded:
        text = f"Could not check Odoo: {snapshot.error}" if snapshot.error else "Checking Odoo…"
        return {**block, "notice": {"text": text, "action": tool_action("inbox_refresh")}}
    grouped = records(snapshot.messages)
    total = len(snapshot.chats) + len(snapshot.messages)
    block["summary"] = f"{total}{'+' if snapshot.truncated else ''} unread" if total else "nothing unread"
    # Chats and records in one list, the latest first; the icon tells them apart.
    unread = [(chat.date, chat_card(chat, config)) for chat in snapshot.chats]
    unread += [(record.messages[0].date, record_card(record, config)) for record in grouped]
    unread.sort(key=lambda entry: entry[0], reverse=True)
    items = [card for _, card in unread[:CARD_LIMIT]]
    if items:
        block["views"] = [{"title": "Unread", "items": items}]
    else:
        block["notice"] = {"text": "Nothing unread in Odoo"}
    hidden = len(unread) - len(items)
    parts = []
    if snapshot.error:
        parts.append(f"Could not check Odoo: {snapshot.error}")
    elif snapshot.updated:
        parts.append(f"Checked {snapshot.updated.astimezone().strftime('%H:%M')}")
    if hidden:
        parts.append(f"{hidden} more in Odoo")
    actions = []
    if total:
        actions.append({"title": "Read all", "enabled": True, "action": tool_action("inbox_mark_all")})
    block["footer"] = {"text": " · ".join(parts), "good": not snapshot.error, "actions": actions}
    return block


def plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def bar(snapshot: Snapshot, config: Config, configured: tuple[bool, str]) -> dict:
    """The chip: an @ whose badge counts what is aimed at you, opening the list of everything unread.

    It shows while anything is unread, or when setup or a failed first check needs saying; otherwise
    the bar stays quiet.
    """
    ready, detail = configured
    total = len(snapshot.chats) + len(snapshot.messages)
    if not ready:
        tint, text = "muted", detail
    elif not snapshot.loaded and snapshot.error:
        tint, text = "danger", f"Could not check Odoo: {snapshot.error}"
    elif not total:
        return {"chips": []}
    else:
        mentions = sum(message.mention for message in snapshot.messages)
        tint = "accent" if snapshot.important else "muted"
        text = (
            f"{plural(mentions, 'mention')}, {plural(len(snapshot.chats), 'unread chat')}; "
            f"{total}{'+' if snapshot.truncated else ''} unread in all"
        )
    chip = {
        "label": "Odoo",
        "icon": "glyph:at",
        "icon_only": True,
        "tint": tint,
        "badge": snapshot.important,
        "tooltip": {"title": "Odoo", "text": text},
        "popover": popover(snapshot, config, configured),
    }
    return {"chips": [chip]}


def ids_argument(value) -> list[int]:
    if (
        not isinstance(value, list)
        or not 0 < len(value) <= MESSAGE_LIMIT
        or not all(isinstance(item, int) and not isinstance(item, bool) and item > 0 for item in value)
    ):
        raise ValueError(f"ids must be a list of 1 to {MESSAGE_LIMIT} message IDs")
    return value


def id_argument(arguments: dict, name: str) -> int:
    value = arguments.get(name)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


class Watcher:
    """Checks Odoo in the background, so reading a resource never waits for the network."""

    def __init__(self, paths: Paths, notify: Callable[[str], None]):
        self.paths = paths
        self.notify = notify
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.snapshot = Snapshot()
        self.shown: dict[str, str] = {}
        self.closed = False
        self.thread = threading.Thread(target=self.run, name="odoo-inbox", daemon=True)

    def start(self):
        with self.lock:
            if self.thread.ident is not None or self.closed:
                return
            self.thread.start()

    def close(self):
        self.closed = True
        self.wake.set()

    def config(self) -> Config:
        return Config.load(self.paths)

    def read(self, uri: str) -> dict:
        with self.lock:
            snapshot = self.snapshot
        try:
            config = self.config()
        except ValueError as error:
            notice = {"title": "Odoo", "icon": "glyph:at", "notice": {"text": str(error)}}
            chip = {"label": "Odoo", "icon": "glyph:at", "icon_only": True, "tint": "danger"}
            return {"chips": [{**chip, "tooltip": {"title": "Odoo", "text": str(error)}, "popover": notice}]}
        return bar(snapshot, config, configuration_state(self.paths))

    def publish(self):
        """Tells Tileception about each resource that now reads differently."""
        for uri in RESOURCES:
            text = json.dumps(self.read(uri), sort_keys=True)
            if self.shown.get(uri) != text:
                self.shown[uri] = text
                self.notify(uri)

    def run(self):
        while not self.closed:
            self.refresh()
            try:
                interval = self.config().inbox_interval
            except ValueError:
                interval = 60
            self.wake.wait(interval)
            self.wake.clear()

    def refresh(self):
        now = datetime.now(UTC)
        if configuration_state(self.paths)[0]:
            try:
                snapshot = fetch(OdooClient(self.config(), timeout=FETCH_TIMEOUT), now)
            except (ValueError, OSError, KeyError, TypeError) as error:
                message = str(error) if isinstance(error, (ValueError, OSError)) else type(error).__name__
                with self.lock:
                    snapshot = replace(self.snapshot, error=message)
            with self.lock:
                self.snapshot = snapshot
        try:
            self.publish()
        except BrokenPipeError:
            self.closed = True

    def writer(self) -> OdooClient:
        return OdooClient(self.config(), timeout=WRITE_TIMEOUT)

    def forget(self, messages: set[int] = frozenset(), chats: set[int] = frozenset(), everything=False):
        """Shows what was just marked as read as gone, before the next check confirms it."""
        with self.lock:
            snapshot = self.snapshot
            self.snapshot = replace(
                snapshot,
                messages=() if everything else tuple(m for m in snapshot.messages if m.id not in messages),
                chats=() if everything else tuple(c for c in snapshot.chats if c.member_id not in chats),
                truncated=False if everything else snapshot.truncated,
            )
        self.publish()
        self.wake.set()

    def mark_read(self, arguments: dict) -> str:
        ids = ids_argument(arguments.get("ids"))
        self.writer().mark("mail.message", "set_message_done", {"ids": ids})
        self.forget(messages=set(ids))
        return "Marked as read in Odoo"

    def mark_chat_read(self, arguments: dict) -> str:
        member = id_argument(arguments, "member_id")
        message = id_argument(arguments, "message_id")
        self.mark_chat(self.writer(), member, message)
        self.forget(chats={member})
        return "Chat marked as read in Odoo"

    @staticmethod
    def mark_chat(client: OdooClient, member: int, message: int):
        # What Odoo's own "mark as read" sets: the last message seen, and the unread line after it.
        client.mark(
            "discuss.channel.member",
            "write",
            {"ids": [member], "vals": {"seen_message_id": message, "new_message_separator": message + 1}},
        )

    def mark_all(self) -> str:
        """Marks the inbox and every unread chat shown; runs in the background, past the tool deadline."""
        client = self.writer()
        with self.lock:
            chats = self.snapshot.chats

        def work():
            try:
                client.mark("mail.message", "mark_all_as_read", {})
                for chat in chats:
                    self.mark_chat(client, chat.member_id, chat.last_id)
            except ValueError as error:
                with self.lock:
                    self.snapshot = replace(self.snapshot, error=str(error))
                self.publish()
                return
            self.forget(everything=True)

        threading.Thread(target=work, name="odoo-mark-all", daemon=True).start()
        return "Marking everything as read in Odoo"
