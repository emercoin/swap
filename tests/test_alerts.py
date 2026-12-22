"""Operator Telegram alerts: off without config, never raise, never leak the token,
and fire on the right pipeline events (sale, failed delivery once, unmatched payment,
low reserve once per episode)."""
import logging

import httpx
import pytest

from swap import repository
from swap.clients.adapter import AdapterError
from swap.clients.trongrid import Trc20Transfer
from swap.config import settings
from swap.models import OrderStatus
from swap.services import alerts, watcher
from swap.services.monitor import ReserveMonitor

TOKEN = "123456:SECRET-token"


@pytest.fixture
def tg(monkeypatch):
    """Enable alerts and route Telegram through a mock transport; returns the requests."""
    monkeypatch.setattr(settings, "telegram_bot_token", TOKEN)
    monkeypatch.setattr(settings, "telegram_chat_id", "42")
    box = {"requests": [], "status": 200, "error": None}

    def handler(request: httpx.Request) -> httpx.Response:
        if box["error"]:
            raise box["error"]
        box["requests"].append(request)
        return httpx.Response(box["status"], json={"ok": box["status"] == 200})

    real = httpx.AsyncClient
    monkeypatch.setattr(alerts.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return box


@pytest.fixture
def sent(monkeypatch):
    """Capture alert texts at the send() seam (for pipeline wiring tests)."""
    texts = []

    async def fake_send(text):
        texts.append(text)
        return True

    monkeypatch.setattr(alerts, "send", fake_send)
    return texts


async def test_disabled_without_config(monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_token", "")
    monkeypatch.setattr(settings, "telegram_chat_id", "")
    assert await alerts.send("hi") is False


async def test_send_posts_to_chat(tg):
    assert await alerts.send("hello") is True
    (req,) = tg["requests"]
    assert req.url.path == f"/bot{TOKEN}/sendMessage"
    body = req.read().decode()
    assert '"chat_id":"42"' in body.replace(" ", "")
    assert "[swap] hello" in body


async def test_network_error_is_swallowed_without_leaking_token(tg, caplog):
    tg["error"] = httpx.ConnectError(f"cannot reach https://api.telegram.org/bot{TOKEN}/x")
    with caplog.at_level(logging.WARNING, logger="swap.alerts"):
        assert await alerts.send("hello") is False
    assert "ConnectError" in caplog.text
    assert TOKEN not in caplog.text


async def test_http_error_status_is_swallowed(tg):
    tg["status"] = 403
    assert await alerts.send("hello") is False


# --- pipeline wiring ---------------------------------------------------------

async def _confirmed_order(ref="r") -> int:
    sid = await repository.create_service(f"svc-{ref}", f"k-{ref}", "s")
    oid = await repository.insert_order(
        service_id=sid, ref=ref, amount_usdt=10.0, emc_amount=100.0,
        destination_emc="EMCdest", callback_url="", expires_at="2999-01-01T00:00:00Z",
    )
    await repository.update_status(oid, OrderStatus.CONFIRMED)
    return oid


class OkAdapter:
    async def send_emc(self, address, amount, comment=None, idempotency_key=None):
        return "emc-tx-1"


class FailingAdapter:
    async def send_emc(self, address, amount, comment=None, idempotency_key=None):
        raise AdapterError(400, "insufficient funds")


async def test_sale_alert_after_delivery(fresh_db, sent):
    oid = await _confirmed_order()
    await watcher._deliver_confirmed(OkAdapter())
    assert len(sent) == 1
    assert "Sold 100 EMC for 10 USDT" in sent[0]
    assert f"#{oid}" in sent[0] and "emc-tx-1" in sent[0]


async def test_failed_delivery_alerts_first_and_last_only(fresh_db, sent, monkeypatch):
    monkeypatch.setattr(settings, "delivery_max_retries", 3)
    await _confirmed_order()
    for _ in range(5):                       # 3 attempts, then retries are exhausted
        await watcher._deliver_confirmed(FailingAdapter())
    assert len(sent) == 2
    assert "attempt 1" in sent[0]
    assert "retries exhausted" in sent[1]


async def test_unmatched_deposit_alert(fresh_db, sent, monkeypatch):
    monkeypatch.setattr(settings, "deposit_address", "TDeposit")

    class FakeTron:
        async def usdt_transfers_to(self, address, **_):
            return [Trc20Transfer(txid="tx9", from_address="Tsender", to_address="TDeposit",
                                  amount_usdt=7.5, block_timestamp=1)]

    await watcher._scan_payments(FakeTron())
    await watcher._scan_payments(FakeTron())  # already recorded → no second alert
    assert len(sent) == 1
    assert "7.5 USDT" in sent[0] and "tx9" in sent[0]


async def test_low_reserve_alerts_once_then_recovery(fresh_db, sent, monkeypatch):
    monkeypatch.setattr(settings, "emc_reserve_buffer", 0.0)
    monkeypatch.setattr(settings, "reserve_low_watermark", 300.0)

    class Adapter:
        balance_value = 100.0

        async def balance(self):
            return {"balance": self.balance_value, "unconfirmed": 0}

    a, m = Adapter(), ReserveMonitor()
    await m.check(a)
    await m.check(a)                          # still low → no repeat
    a.balance_value = 1000.0
    await m.check(a)
    assert len(sent) == 2
    assert "Low EMC reserve" in sent[0]
    assert "recovered" in sent[1]


async def test_event_helper_never_raises(fresh_db, monkeypatch):
    async def boom(text):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(alerts, "send", boom)
    await alerts.sale({"id": 1}, "tx")       # malformed row + failing send: swallowed
    await alerts.reserve_low(1.0, 2.0)
