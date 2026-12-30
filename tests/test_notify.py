"""Telegram notifications: who gets what, and that Telegram can never break the work."""

import json
import logging
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from karvon import notify
from karvon.config import Settings
from karvon.main import create_app
from tests.conftest import ADMIN_PASSWORD, gate_in, login

TOKEN = "123456:TEST-TOKEN"
CUSTOMS, YARD, WAREHOUSE, OPERATOR, ACCOUNTANT, ALL = (
    "-1001",
    "-1002",
    "-1003",
    "-1004",
    "-1005",
    "-1009",
)
CHATS = (
    f"customs:{CUSTOMS} yard:{YARD} warehouse:{WAREHOUSE} operator:{OPERATOR} "
    f"accountant:{ACCOUNTANT} all:{ALL}"
)


class FakeTelegram:
    """A local stand-in for api.telegram.org that records what the bot sends."""

    def __init__(self):
        self.sent: list[dict] = []
        self.paths: list[str] = []
        self.fail = False
        self.no_updates = False
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                fake.paths.append(self.path)
                if fake.fail:
                    self._reply(400, {"ok": False, "description": "Bad Request: chat not found"})
                    return
                if self.path.endswith("/getUpdates") and fake.no_updates:
                    self._reply(200, {"ok": True, "result": []})
                    return
                if self.path.endswith("/getUpdates"):
                    chat = {"id": -1001234, "title": "Customs desk", "type": "supergroup"}
                    self._reply(200, {"ok": True, "result": [{"message": {"chat": chat}}]})
                    return
                fake.sent.append(body)
                self._reply(200, {"ok": True, "result": {}})

            def _reply(self, code, payload):
                data = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()

    def to(self, chat):
        return [m["text"] for m in self.sent if m["chat_id"] == chat]

    def wait(self, chat, count, timeout=5.0):
        """Messages to `chat` once there are `count` of them. The app commits, and so
        queues its messages, just after the response, so tests wait rather than look."""
        end = time.monotonic() + timeout
        while len(self.to(chat)) < count and time.monotonic() < end:
            time.sleep(0.02)
        assert len(self.to(chat)) == count, self.to(chat)
        return self.to(chat)


@pytest.fixture
def telegram():
    fake = FakeTelegram()
    yield fake
    fake.server.shutdown()


def make_client(tmp_path, api, **extra):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'tg.db'}",
        seed_demo=extra.pop("seed_demo", False),
        admin_password=ADMIN_PASSWORD,
        telegram_token=TOKEN,
        telegram_chats=extra.pop("chats", CHATS),
        telegram_api=api,
        **extra,
    )
    return TestClient(create_app(settings))


def test_parse_chats():
    chats = notify.parse_chats("customs:-100 accountant:-200, customs:@desk")
    assert chats == {"customs": ["-100", "@desk"], "accountant": ["-200"]}
    assert notify.parse_chats("") == {}
    for bad in ("customs", "customs:", "captain:-1"):
        with pytest.raises(notify.ConfigError):
            notify.parse_chats(bad)


def test_bad_chats_stop_the_app(tmp_path):
    with pytest.raises(SystemExit, match="unknown role"):
        make_client(tmp_path, "http://127.0.0.1:9", chats="captain:-1")


def test_the_whole_visit(tmp_path, telegram):
    with make_client(tmp_path, telegram.url, base_url="https://karvon.example.uz/") as c:
        login(c, "admin", ADMIN_PASSWORD)

        visit = gate_in(
            c,
            "KBL-4521",
            country="af",
            tir_carnet_number="XK-55102231",
            cargo_description="Dried fruit",
        )
        vid = visit["id"]
        telegram.wait(ALL, 1)
        arrived = telegram.to(CUSTOMS)
        assert len(arrived) == 1
        assert arrived[0].startswith("🚛 KBL-4521 (AF) arrived at the gate.")
        assert "Driver: Test Driver" in arrived[0] and "Cargo: Dried fruit" in arrived[0]
        assert "TIR carnet: XK-55102231" in arrived[0]
        assert arrived[0].endswith(f"https://karvon.example.uz/visits/{vid}")
        assert telegram.to(YARD) == arrived and telegram.to(ALL) == arrived
        assert telegram.to(ACCOUNTANT) == []

        assert c.post(f"/api/v1/visits/{vid}/park", json={}).status_code == 200
        op = c.post(
            f"/api/v1/visits/{vid}/operations",
            json={"type": "warehouse_unload", "weight_kg": "18000", "cargo_owner": "Fruit LLC"},
        ).json()
        telegram.wait(ALL, 2)
        planned = telegram.to(WAREHOUSE)[-1]
        assert "Warehouse unloading planned, 18000 kg" in planned
        assert "Needs customs clearance." in planned
        assert telegram.to(CUSTOMS)[-1] == planned

        c.post(f"/api/v1/operations/{op['id']}/customs", json={"cleared": True})
        telegram.wait(ALL, 3)
        assert "customs cleared for Warehouse unloading" in telegram.to(OPERATOR)[-1]
        assert telegram.to(WAREHOUSE)[-1] == telegram.to(OPERATOR)[-1]

        assert c.post(f"/api/v1/operations/{op['id']}/start").status_code == 200
        assert c.post(f"/api/v1/operations/{op['id']}/complete").status_code == 200
        telegram.wait(ALL, 4)
        assert "Warehouse unloading completed" in telegram.to(OPERATOR)[-1]

        c.post(f"/api/v1/visits/{vid}/request-exit")
        telegram.wait(ALL, 5)
        due = telegram.to(ACCOUNTANT)
        assert len(due) == 1 and "is waiting for payment: 105.00 USD" in due[0]

        assert c.post(f"/api/v1/visits/{vid}/pay").status_code == 200
        telegram.wait(ALL, 6)
        assert "has paid and may leave" in telegram.to(OPERATOR)[-1]

        before = {chat: len(telegram.to(chat)) for chat in (CUSTOMS, OPERATOR, ACCOUNTANT)}
        assert c.post(f"/api/v1/visits/{vid}/gate-out").status_code == 200
        telegram.wait(ALL, 7)
        assert "left the terminal" in telegram.to(ALL)[-1]
        assert {chat: len(telegram.to(chat)) for chat in before} == before

    # Nothing outside the visit flow is announced: park, start, weigh, documents...
    assert len(telegram.to(ALL)) == 7
    assert all(path == f"/bot{TOKEN}/sendMessage" for path in telegram.paths)


def test_nothing_to_pay(tmp_path, telegram):
    """A terminal with free parking: the exit is cleared at once, so the gate is told."""
    from sqlalchemy import update

    from karvon.models import Tariff

    with make_client(tmp_path, telegram.url) as c:
        login(c, "admin", ADMIN_PASSWORD)
        with c.app.state.sessionmaker() as s, s.begin():
            s.execute(update(Tariff).where(Tariff.code == "parking_day").values(price=0))
        vid = gate_in(c)["id"]
        c.post(f"/api/v1/visits/{vid}/request-exit")
        telegram.wait(ALL, 2)
        assert telegram.to(ACCOUNTANT) == []
        assert "has nothing to pay and may leave" in telegram.to(OPERATOR)[-1]


def test_one_message_per_chat_and_language(tmp_path, telegram):
    chats = f"customs:{CUSTOMS} yard:{CUSTOMS} all:{CUSTOMS}"
    with make_client(tmp_path, telegram.url, chats=chats, telegram_language="ru") as c:
        login(c, "admin", ADMIN_PASSWORD)
        gate_in(c, "01A777AA")
        assert telegram.wait(CUSTOMS, 1) == [
            "🚛 01A777AA заехала на терминал.\nВодитель: Test Driver\nГруз: —"
        ]


def test_failed_action_sends_nothing(tmp_path, telegram):
    with make_client(tmp_path, telegram.url) as c:
        login(c, "admin", ADMIN_PASSWORD)
        gate_in(c, "01A777AA")
        r = c.post(
            "/api/v1/visits",
            json={"plate_number": "01A777AA", "driver_name": "X", "driver_passport": "P"},
        )
        assert r.status_code == 409  # already on site
        gate_in(c, "30B456CD", "P2")  # a later success, so we know the failure sent nothing
        texts = telegram.wait(ALL, 2)
        assert "01A777AA" in texts[0] and "30B456CD" in texts[1]


def test_web_ui_actions_notify(tmp_path, telegram):
    with make_client(tmp_path, telegram.url) as c:
        login(c, "admin", ADMIN_PASSWORD)
        r = c.post(
            "/gate",
            data={"plate_number": "40C908BB", "driver_name": "Ali", "driver_passport": "AB1"},
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert "40C908BB" in telegram.wait(CUSTOMS, 1)[0]


def test_demo_data_is_not_announced(tmp_path, telegram):
    with make_client(tmp_path, telegram.url, seed_demo=True) as c:
        login(c, "admin", "admin")  # the demo admin
        gate_in(c, "NEW-1")
        # Only the truck that came through the API; none of the demo trucks.
        assert "NEW-1" in telegram.wait(ALL, 1)[0]


def test_telegram_down_does_not_break_the_gate(tmp_path, caplog):
    with socket.create_server(("127.0.0.1", 0)) as s:
        dead = f"http://127.0.0.1:{s.getsockname()[1]}"
    with make_client(tmp_path, dead) as c, caplog.at_level(logging.WARNING, "karvon.notify"):
        login(c, "admin", ADMIN_PASSWORD)
        assert gate_in(c)["id"]
    # Leaving the block shuts the app down, which waits for queued messages.
    assert "Telegram message to chat" in caplog.text
    assert TOKEN not in caplog.text


def test_telegram_error_is_logged_without_the_token(tmp_path, telegram, caplog):
    telegram.fail = True
    with (
        make_client(tmp_path, telegram.url) as c,
        caplog.at_level(logging.WARNING, "karvon.notify"),
    ):
        login(c, "admin", ADMIN_PASSWORD)
        gate_in(c)
    assert "chat not found" in caplog.text
    assert TOKEN not in caplog.text


def test_no_token_no_notifier(client):
    assert client.app.state.notifier is None
    assert gate_in(client)["id"]


def test_token_is_not_in_settings_repr():
    assert TOKEN not in repr(Settings(telegram_token=TOKEN))


def test_cli(monkeypatch, telegram, capsys):
    monkeypatch.setenv("KARVON_TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setenv("KARVON_TELEGRAM_API", telegram.url)
    monkeypatch.setenv("KARVON_TELEGRAM_CHATS", f"customs:{CUSTOMS}")
    notify.main(["chats"])
    assert "-1001234\tCustoms desk" in capsys.readouterr().out
    notify.main(["test"])
    assert "sent to customs: -1001" in capsys.readouterr().out
    assert telegram.to(CUSTOMS)[0].startswith("Karvon test message")

    monkeypatch.delenv("KARVON_TELEGRAM_TOKEN")
    with pytest.raises(SystemExit, match="BotFather"):
        notify.main(["test"])


def test_cli_explains_how_a_group_is_seen(monkeypatch, telegram, capsys):
    telegram.no_updates = True
    monkeypatch.setenv("KARVON_TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setenv("KARVON_TELEGRAM_API", telegram.url)
    notify.main(["chats"])
    assert "/start@<bot username>" in capsys.readouterr().out
