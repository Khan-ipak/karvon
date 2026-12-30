"""Telegram notifications: tell the right chat when a truck needs someone.

Set a bot token and say which chat gets which role's messages:

    KARVON_TELEGRAM_TOKEN=123456:ABC...          from @BotFather
    KARVON_TELEGRAM_CHATS="customs:-1001234567890 accountant:-1009876543210 all:-1005550001111"

| Event                                 | Goes to                      |
|---------------------------------------|------------------------------|
| A truck arrives at the gate           | customs, yard                |
| An operation is planned               | warehouse, and customs if it still needs clearance |
| Customs clears an operation           | warehouse, operator          |
| An operation is completed             | operator                     |
| Exit requested: payment due           | accountant                   |
| Exit requested with nothing to pay, or paid | operator               |
| A truck leaves                        | only `all`                   |

`all` gets every message. A role may be listed more than once. Messages go out
after the action is saved, from a background thread: a slow or unreachable
Telegram never holds up or breaks the work at the terminal, it is only logged.

To find a chat's id, add the bot to the group, write anything there and run:

    python -m karvon.notify chats

`python -m karvon.notify test` sends a test message to every configured chat.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

from karvon.i18n import translator
from karvon.models import Operation, Role, Visit, VisitStatus

log = logging.getLogger("karvon.notify")

ROLES = {r.value for r in Role} | {"all"}

# action -> who gets it. A callable decides per visit/operation.
Recipients = tuple[str, ...] | Callable[[Visit, Operation | None], tuple[str, ...]]
EVENTS: dict[str, Recipients] = {
    "gate_in": ("customs", "yard"),
    "plan_operation": lambda v, op: (
        ("warehouse",) if op is not None and op.customs_cleared else ("warehouse", "customs")
    ),
    "customs": ("warehouse", "operator"),
    "complete_operation": ("operator",),
    "request_exit": lambda v, op: (
        ("accountant",) if v.status == VisitStatus.awaiting_payment else ("operator",)
    ),
    "pay": ("operator",),
    "gate_out": (),
}


class ConfigError(ValueError):
    pass


def parse_chats(value: str) -> dict[str, list[str]]:
    """'customs:-100123 accountant:-100456' -> {'customs': ['-100123'], ...}"""
    chats: dict[str, list[str]] = {}
    for item in value.replace(",", " ").split():
        role, sep, chat = item.partition(":")
        role = role.strip().lower()
        if not sep or not chat.strip():
            raise ConfigError(f"KARVON_TELEGRAM_CHATS: expected role:chat_id, got {item!r}")
        if role not in ROLES:
            raise ConfigError(
                f"KARVON_TELEGRAM_CHATS: unknown role {role!r}, use one of {sorted(ROLES)}"
            )
        chats.setdefault(role, []).append(chat.strip())
    return chats


# --- messages ----------------------------------------------------------------


def message(
    action: str,
    visit: Visit,
    op: Operation | None,
    lang: str,
    currency: str,
    base_url: str = "",
) -> str | None:
    """The text for one event, or None if the event is not announced."""
    t = translator(lang)
    key = f"tg.{action}"
    if action == "request_exit" and visit.status == VisitStatus.cleared:
        key = "tg.exit_cleared"
    template = t(key)
    if template == key:
        return None
    plate = visit.vehicle.plate_number
    if visit.vehicle.country:
        plate += f" ({visit.vehicle.country})"
    values = {
        "plate": plate,
        "driver": visit.driver.full_name,
        "cargo": visit.cargo_description or "—",
        "amount": f"{visit.total_due} {currency}",
        "operation": t(f"optype.{op.type.value}") if op is not None else "",
        "weight": f"{op.weight_kg:.0f}" if op is not None else "",
    }
    text = template.format(**values)
    if op is not None and action == "plan_operation" and not op.customs_cleared:
        text += "\n" + t("tg.needs_customs")
    if visit.tir_carnet_number and action == "gate_in":
        text += f"\n{t('visit.tir')}: {visit.tir_carnet_number}"
    if base_url:
        text += f"\n{base_url.rstrip('/')}/visits/{visit.id}"
    return text


def recipients(action: str, visit: Visit, op: Operation | None) -> tuple[str, ...]:
    rule = EVENTS.get(action)
    if rule is None:
        return ()
    roles = rule(visit, op) if callable(rule) else rule
    return (*roles, "all")


# --- sending -----------------------------------------------------------------


@dataclass
class Outgoing:
    chat_id: str
    text: str


class Telegram:
    """Sends messages through the Bot API from one background thread."""

    def __init__(self, token: str, api: str = "https://api.telegram.org", timeout: float = 10):
        self._url = f"{api.rstrip('/')}/bot{token}"
        self._timeout = timeout
        self._queue: queue.Queue[Outgoing | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def call(self, method: str, payload: dict | None = None) -> dict:
        """One Bot API call. Raises OSError with Telegram's description on failure."""
        data = json.dumps(payload or {}).encode()
        request = urllib.request.Request(
            f"{self._url}/{method}", data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            try:
                reason = json.loads(exc.read()).get("description", exc.reason)
            except ValueError:
                reason = exc.reason
            # Never put the URL in the message: it contains the token.
            raise OSError(f"HTTP {exc.code}: {reason}") from None
        except urllib.error.URLError as exc:
            raise OSError(str(exc.reason)) from None

    def send(self, chat_id: str, text: str) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="telegram", daemon=True)
                self._thread.start()
        self._queue.put(Outgoing(chat_id, text))

    def _run(self) -> None:
        while (item := self._queue.get()) is not None:
            try:
                self.call(
                    "sendMessage",
                    {"chat_id": item.chat_id, "text": item.text, "disable_web_page_preview": True},
                )
            except OSError as exc:
                log.warning("Telegram message to chat %s failed: %s", item.chat_id, exc)
            finally:
                self._queue.task_done()
        self._queue.task_done()

    def flush(self, timeout: float = 5) -> None:
        """Wait (up to `timeout` seconds) until queued messages are sent. For shutdown and tests."""
        done = threading.Event()
        threading.Thread(target=lambda: (self._queue.join(), done.set()), daemon=True).start()
        done.wait(timeout)

    def close(self, timeout: float = 5) -> None:
        if self._thread is not None and self._thread.is_alive():
            self._queue.put(None)
            self._thread.join(timeout)


class Notifier:
    def __init__(
        self,
        sender: Telegram,
        chats: dict[str, list[str]],
        *,
        lang: str = "en",
        currency: str = "USD",
        base_url: str = "",
    ):
        self.sender = sender
        self.chats = chats
        self.lang = lang
        self.currency = currency
        self.base_url = base_url

    def prepare(self, action: str, visit: Visit, op: Operation | None) -> list[Outgoing]:
        chat_ids: list[str] = []
        for role in recipients(action, visit, op):
            for chat in self.chats.get(role, []):
                if chat not in chat_ids:  # one message per chat, even if it has several roles
                    chat_ids.append(chat)
        if not chat_ids:
            return []
        text = message(action, visit, op, self.lang, self.currency, self.base_url)
        return [Outgoing(chat, text) for chat in chat_ids] if text else []


def from_settings(settings) -> Notifier | None:
    if not settings.telegram_token:
        return None
    chats = parse_chats(settings.telegram_chats)
    if not chats:
        log.warning("KARVON_TELEGRAM_TOKEN is set but KARVON_TELEGRAM_CHATS is empty")
    return Notifier(
        Telegram(settings.telegram_token, settings.telegram_api),
        chats,
        lang=settings.telegram_language or settings.default_language,
        currency=settings.currency,
        base_url=settings.base_url,
    )


# --- session hooks -----------------------------------------------------------
#
# services.audit() puts (action, visit, operation) in session.info["notify"] when
# the session has a notifier (web and API requests). The texts are built just
# before the commit, while the data can still be read, and sent only once the
# commit succeeded. A rollback drops them.


def queue_event(session: Session, action: str, visit: Visit | None, op: Operation | None) -> None:
    if visit is not None and session.info.get("notifier") is not None and action in EVENTS:
        session.info.setdefault("notify", []).append((action, visit, op))


def install(factory: sessionmaker) -> None:
    @event.listens_for(factory, "before_commit")
    def _build(session: Session) -> None:
        pending = session.info.pop("notify", None)
        notifier: Notifier | None = session.info.get("notifier")
        if not pending or notifier is None:
            return
        session.flush()
        outgoing = []
        for action, visit, op in pending:
            try:
                outgoing += notifier.prepare(action, visit, op)
            except Exception:  # a broken message must never block saving the work
                log.exception("Could not build the Telegram message for %s", action)
        session.info["notify_ready"] = outgoing

    @event.listens_for(factory, "after_commit")
    def _send(session: Session) -> None:
        notifier: Notifier | None = session.info.get("notifier")
        for item in session.info.pop("notify_ready", []):
            notifier.sender.send(item.chat_id, item.text)

    @event.listens_for(factory, "after_rollback")
    def _drop(session: Session) -> None:
        session.info.pop("notify", None)
        session.info.pop("notify_ready", None)


# --- command line ------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    import argparse

    from karvon.config import Settings

    parser = argparse.ArgumentParser(prog="python -m karvon.notify")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("chats", help="list the chats that wrote to the bot recently, with their ids")
    sub.add_parser("test", help="send a test message to every chat in KARVON_TELEGRAM_CHATS")
    args = parser.parse_args(argv)

    settings = Settings()
    if not settings.telegram_token:
        raise SystemExit("Set KARVON_TELEGRAM_TOKEN first (get one from @BotFather)")
    bot = Telegram(settings.telegram_token, settings.telegram_api)
    try:
        if args.command == "chats":
            updates = bot.call("getUpdates").get("result", [])
            seen = {}
            for update in updates:
                for key in ("message", "channel_post", "my_chat_member"):
                    chat = (update.get(key) or {}).get("chat")
                    if chat:
                        seen[chat["id"]] = chat.get("title") or chat.get("username") or ""
            if not seen:
                print(
                    "No chats yet. Add the bot to a group and send /start@<bot username> there:\n"
                    "in groups a bot only sees commands, not ordinary messages. Then try again."
                )
            for chat_id, title in seen.items():
                print(f"{chat_id}\t{title}")
        else:
            chats = parse_chats(settings.telegram_chats)
            if not chats:
                raise SystemExit("KARVON_TELEGRAM_CHATS is empty")
            text = translator(settings.telegram_language or settings.default_language)("tg.test")
            for role, ids in chats.items():
                for chat_id in ids:
                    bot.call("sendMessage", {"chat_id": chat_id, "text": f"{text} ({role})"})
                    print(f"sent to {role}: {chat_id}")
    except (OSError, ConfigError) as exc:
        raise SystemExit(f"error: {exc}") from exc


if __name__ == "__main__":
    main()
