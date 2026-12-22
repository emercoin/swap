"""x402 rail: terms, verify → record → settle → deliver, replays, refusals, both
transports (MCP _meta and HTTP headers), and coexistence with the TRON rail."""
import base64
import json
import sqlite3
import time

import httpx
import pytest
import pytest_asyncio

from swap import db, repository, web, x402
from swap.config import settings
from swap.models import OrderStatus
from swap.services import alerts, aml, delivery, watcher

PAY_TO = "0x00000000000000000000000000000000000Ab1e1"
PAYER = "0x857b06519E91e3A54538791bDbb0E22373e36b66"
EMC_ADDR = "em1qamp64pg6ye8j6h2gszs6k0y7u3p9hkstcy65s6"
OTHER_EMC = "Eeyqx7K8Yk9mWcCq4zZ6vUe2gJ3hNpRtAa"


class FakeFacilitator:
    def __init__(self):
        self.verify_calls = 0
        self.settle_calls = 0
        self.verify_result = {"isValid": True, "payer": PAYER}
        self.settle_results = [{"success": True, "transaction": "0xsettled",
                                "network": "eip155:8453", "payer": PAYER}]
        self.settle_raises = False

    async def verify(self, payload, reqs):
        self.verify_calls += 1
        return self.verify_result

    async def settle(self, payload, reqs):
        self.settle_calls += 1
        if self.settle_raises:
            raise httpx.ConnectError("facilitator down")
        if len(self.settle_results) > 1:
            return self.settle_results.pop(0)
        return self.settle_results[0]


class FakeAdapter:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    async def send_emc(self, address, amount, comment=None, idempotency_key=None):
        if self.fail:
            raise httpx.ConnectError("adapter down")
        self.sent.append((address, amount, idempotency_key))
        return f"emc-tx-{len(self.sent)}"

    async def aclose(self):
        pass


@pytest_asyncio.fixture
async def x402_env(fresh_db, monkeypatch):
    monkeypatch.setattr(settings, "x402_enabled", True)
    monkeypatch.setattr(settings, "x402_pay_to", PAY_TO)
    monkeypatch.setattr(settings, "x402_network", "eip155:8453")
    monkeypatch.setattr(settings, "emc_reserve_check", False)
    monkeypatch.setattr(settings, "deposit_address", "TSharedDepositAddr")
    monkeypatch.setattr(x402, "_SETTLE_PENDING_DELAY", 0)
    web._web_service = None
    await web.ensure_web_service()
    sent = []

    async def fake_send(text):
        sent.append(text)
        return True

    monkeypatch.setattr(alerts, "send", fake_send)
    yield sent
    web._web_service = None


def payment(amount_usdc=5.0, nonce="0xabc1", pay_to=PAY_TO, valid_for=120, frm=PAYER):
    reqs = x402.requirements(amount_usdc)
    return {
        "x402Version": 2,
        "resource": x402.resource(amount_usdc, EMC_ADDR),
        "accepted": {**reqs, "payTo": pay_to},
        "payload": {
            "signature": "0xsig",
            "authorization": {
                "from": frm, "to": pay_to, "value": reqs["amount"],
                "validAfter": "0", "validBefore": str(int(time.time()) + valid_for),
                "nonce": nonce,
            },
        },
    }


async def test_terms_without_payment(x402_env):
    out = await x402.buy(5.0, EMC_ADDR, None, facilitator=FakeFacilitator())
    terms = out.required
    assert terms["x402Version"] == 2 and out.order is None
    (acc,) = terms["accepts"]
    assert acc["amount"] == "5000000"                       # USDC has 6 decimals
    assert acc["payTo"] == PAY_TO and acc["network"] == "eip155:8453"
    assert acc["asset"] == "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
    assert acc["extra"] == {"name": "USD Coin", "version": "2"}


async def test_disabled_or_bad_input(x402_env, monkeypatch):
    with pytest.raises(x402.X402Error) as e:
        await x402.buy(3.0, EMC_ADDR, None)
    assert e.value.status == 400
    with pytest.raises(x402.X402Error):
        await x402.buy(5.0, "nope", None)
    monkeypatch.setattr(settings, "x402_pay_to", "")
    with pytest.raises(x402.X402Error) as e:
        await x402.buy(5.0, EMC_ADDR, None)
    assert e.value.status == 503


async def test_paid_call_settles_then_delivers(x402_env):
    fac, adapter = FakeFacilitator(), FakeAdapter()
    out = await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=adapter)
    assert out.required is None
    assert (fac.verify_calls, fac.settle_calls) == (1, 1)
    assert adapter.sent == [(EMC_ADDR, 50.0, f"swap order {out.order.order_id}")]
    assert out.order.status == OrderStatus.EMC_DELIVERED
    assert out.order.emc_txid == "emc-tx-1"
    assert out.order.rail == "x402" and out.order.deposit_address == PAY_TO
    assert out.settlement["transaction"] == "0xsettled"
    assert web._order_id_from_token(out.token) == out.order.order_id
    pay = await repository.find_x402_payment("eip155:8453", "0xabc1")
    assert pay["tx_hash"] == "0xsettled" and pay["payer"] == PAYER
    assert any("Sold 50 EMC for 5 USDC (x402)" in t for t in x402_env)


async def test_replay_returns_same_order_without_second_charge(x402_env):
    fac, adapter = FakeFacilitator(), FakeAdapter()
    first = await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=adapter)
    again = await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=adapter)
    assert again.order.order_id == first.order.order_id
    assert fac.settle_calls == 1 and len(adapter.sent) == 1
    with pytest.raises(x402.X402Error) as e:             # same payment, other order
        await x402.buy(5.0, OTHER_EMC, payment(), facilitator=fac, adapter=adapter)
    assert e.value.status == 409


async def test_payment_not_matching_our_terms_is_rejected_locally(x402_env):
    fac = FakeFacilitator()
    other = "0x0000000000000000000000000000000000000001"
    out = await x402.buy(5.0, EMC_ADDR, payment(pay_to=other), facilitator=fac)
    assert "Payment invalid" in out.required["error"]
    out = await x402.buy(5.0, EMC_ADDR, payment(amount_usdc=1.0), facilitator=fac)
    assert "Payment invalid" in out.required["error"]           # pays 1, asks for 5
    out = await x402.buy(5.0, EMC_ADDR, payment(valid_for=-10), facilitator=fac)
    assert "expired" in out.required["error"]
    out = await x402.buy(5.0, EMC_ADDR, {"x402Version": 2}, facilitator=fac)
    assert "Payment invalid" in out.required["error"]
    assert fac.verify_calls == 0


async def test_facilitator_rejects(x402_env):
    fac = FakeFacilitator()
    fac.verify_result = {"isValid": False, "invalidReason": "insufficient_funds"}
    out = await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac)
    assert "insufficient_funds" in out.required["error"]
    assert fac.settle_calls == 0
    assert await repository.find_x402_payment("eip155:8453", "0xabc1") is None


async def test_settlement_failure_expires_order_and_burns_nonce(x402_env):
    fac, adapter = FakeFacilitator(), FakeAdapter()
    fac.settle_results = [{"success": False, "errorReason": "invalid_signature",
                           "transaction": "", "network": "eip155:8453"}]
    out = await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=adapter)
    assert out.required["error"].startswith("Settlement failed")
    pay = await repository.find_x402_payment("eip155:8453", "0xabc1")
    assert (await repository.get_order(pay["order_id"]))["status"] == OrderStatus.EXPIRED
    assert adapter.sent == []
    again = await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=adapter)
    assert "already failed to settle" in again.required["error"]


async def test_settle_outage_keeps_order_and_replay_finishes_it(x402_env):
    fac, adapter = FakeFacilitator(), FakeAdapter()
    fac.settle_raises = True
    with pytest.raises(x402.X402Error) as e:
        await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=adapter)
    assert e.value.status == 502
    pay = await repository.find_x402_payment("eip155:8453", "0xabc1")
    assert (await repository.get_order(pay["order_id"]))["status"] == OrderStatus.AWAITING_PAYMENT
    assert any("settlement outcome unknown" in t for t in x402_env)
    fac.settle_raises = False
    out = await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=adapter)
    assert out.order.order_id == pay["order_id"]
    assert out.order.status == OrderStatus.EMC_DELIVERED and len(adapter.sent) == 1


async def test_settlement_pending_is_retried(x402_env):
    fac, adapter = FakeFacilitator(), FakeAdapter()
    fac.settle_results = [
        {"success": False, "errorReason": "settlement_pending", "transaction": "0xpend",
         "network": "eip155:8453"},
        {"success": True, "transaction": "0xpend", "network": "eip155:8453"},
    ]
    out = await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=adapter)
    assert fac.settle_calls == 2 and out.settlement["transaction"] == "0xpend"


async def test_sanctioned_payer_is_refused_before_any_charge(x402_env, monkeypatch):
    monkeypatch.setitem(aml._blacklist, PAYER.lower(), "ofac")
    fac = FakeFacilitator()
    with pytest.raises(x402.X402Error) as e:
        await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac)
    assert e.value.status == 403
    assert (fac.verify_calls, fac.settle_calls) == (0, 0)


async def test_inline_delivery_failure_leaves_order_for_the_watcher(x402_env):
    fac = FakeFacilitator()
    out = await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=FakeAdapter(fail=True))
    assert out.order.status == OrderStatus.DELIVER_FAILED          # paid, retried later
    ok = FakeAdapter()
    await watcher._deliver_confirmed(ok)
    assert len(ok.sent) == 1


async def test_x402_and_tron_rails_coexist(x402_env):
    # A TRON order holding the 5.000000 tag and an x402 order for 5 can both be open.
    sid = web._web_service["id"]
    tron_id = await repository.insert_order(
        service_id=sid, ref="tron-1", amount_usdt=5.0, emc_amount=50.0,
        destination_emc=EMC_ADDR, callback_url="", expires_at="2999-01-01T00:00:00Z")
    fac = FakeFacilitator()
    fac.settle_raises = True                       # leave the x402 order awaiting
    with pytest.raises(x402.X402Error):
        await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=FakeAdapter())
    # A TRON deposit of exactly 5 matches the TRON order, never the x402 one.
    match = await repository.find_open_order_by_amount(5.0)
    assert match["id"] == tron_id
    assert await repository.count_awaiting() == 1


async def test_delivery_in_flight_guard(x402_env):
    delivery._in_flight.add(12345)
    try:
        with pytest.raises(delivery.DeliveryInProgress):
            await delivery.deliver(12345, FakeAdapter())
    finally:
        delivery._in_flight.discard(12345)


# --- transports ----------------------------------------------------------------

@pytest.fixture
def client(x402_env, monkeypatch):
    from fastapi.testclient import TestClient

    from swap import main, mcp_app
    monkeypatch.setattr(main, "RUN_WATCHER", False)
    fac = FakeFacilitator()
    monkeypatch.setattr(x402, "FacilitatorClient", lambda: fac)
    monkeypatch.setattr(x402, "AdapterClient", FakeAdapter)
    mcp_app.build_session_manager()
    with TestClient(main.app) as c:
        yield c, fac


def test_http_402_then_paid(client):
    c, fac = client
    body = {"amount_usdc": 5.0, "destination_emc_address": EMC_ADDR}
    r = c.post("/x402/buy", json=body)
    assert r.status_code == 402
    terms = json.loads(base64.b64decode(r.headers["payment-required"]))
    assert terms["accepts"][0]["payTo"] == PAY_TO and r.json() == terms

    sig = base64.b64encode(json.dumps(payment()).encode()).decode()
    r = c.post("/x402/buy", json=body, headers={"PAYMENT-SIGNATURE": sig})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "emc_delivered" and r.json()["rail"] == "x402"
    receipt = json.loads(base64.b64decode(r.headers["payment-response"]))
    assert receipt["success"] is True and receipt["transaction"] == "0xsettled"

    r = c.post("/x402/buy", json=body, headers={"PAYMENT-SIGNATURE": "%%%"})
    assert r.status_code == 400


def _mcp(c, params):
    r = c.post("/mcp", headers={"Accept": "application/json, text/event-stream"},
               json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def test_mcp_terms_then_paid(client):
    c, fac = client
    args = {"amount_usdc": 5.0, "destination_emc_address": EMC_ADDR}
    res = _mcp(c, {"name": "buy_emc_x402", "arguments": args})
    assert res["isError"] is True
    assert res["structuredContent"]["x402Version"] == 2
    assert json.loads(res["content"][0]["text"]) == res["structuredContent"]

    res = _mcp(c, {"name": "buy_emc_x402", "arguments": args,
                   "_meta": {"x402/payment": payment()}})
    assert res.get("isError") is False, res
    assert res["structuredContent"]["status"] == "emc_delivered"
    assert res["_meta"]["x402/payment-response"]["transaction"] == "0xsettled"
    # the token works with the shared status tool
    status = _mcp(c, {"name": "get_order_status",
                      "arguments": {"token": res["structuredContent"]["token"]}})
    assert json.loads(status["content"][0]["text"])["rail"] == "x402"


def test_config_advertises_x402(client):
    c, _ = client
    cfg = c.get("/web/config").json()
    assert cfg["x402"]["pay_to"] == PAY_TO and cfg["x402"]["allowed_amounts"] == [1.0, 5.0, 10.0]


# --- migration -------------------------------------------------------------------

async def test_migrates_pre_rail_database(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE services (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            api_key TEXT NOT NULL UNIQUE, callback_secret TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1, created_at TEXT);
        CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, service_id INTEGER NOT NULL,
            ref TEXT NOT NULL, amount_usdt REAL NOT NULL, emc_amount REAL NOT NULL,
            destination_emc TEXT NOT NULL, callback_url TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'awaiting_payment', emc_txid TEXT,
            delivery_attempts INTEGER NOT NULL DEFAULT 0, expires_at TEXT NOT NULL,
            created_at TEXT, updated_at TEXT, UNIQUE (service_id, ref));
        CREATE UNIQUE INDEX idx_orders_active_amount ON orders(amount_usdt)
            WHERE status IN ('awaiting_payment','confirmed','deliver_failed','aml_hold','emc_delivered');
        INSERT INTO services (name, api_key, callback_secret) VALUES ('web', 'k', 's');
        INSERT INTO orders (service_id, ref, amount_usdt, emc_amount, destination_emc,
            callback_url, status, expires_at) VALUES (1, 'r', 5.0, 50.0, 'E', '', 'notified', 'x');
    """)
    con.commit()
    con.close()
    monkeypatch.setattr(db.settings, "db_path", str(path))
    await db.close()
    conn = await db.connect()
    try:
        row = await (await conn.execute("SELECT rail FROM orders WHERE id = 1")).fetchone()
        assert row["rail"] == "tron"
        idx = {r["name"] for r in await (await conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")).fetchall()}
        assert "idx_orders_active_amount" not in idx
        assert "idx_orders_active_tagged_amount" in idx
        assert "idx_orders_active_tron_amount" not in idx
    finally:
        await db.close()


async def test_concurrent_same_payment_settles_once(x402_env):
    """The loser of a settle race must not expire the order the winner paid."""
    import asyncio

    fac, adapter = FakeFacilitator(), FakeAdapter()
    fac.settle_raises = True                       # first call: order left awaiting
    with pytest.raises(x402.X402Error):
        await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=adapter)
    fac.settle_raises = False
    gate = asyncio.Event()
    real_settle = fac.settle

    async def slow_settle(p, r):
        await gate.wait()
        res = await real_settle(p, r)
        fac.settle_results = [{"success": False, "errorReason": "nonce_already_used",
                               "transaction": ""}]   # what a second on-chain try gets
        return res

    fac.settle = slow_settle
    a = asyncio.create_task(x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=adapter))
    b = asyncio.create_task(x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=adapter))
    await asyncio.sleep(0.05)
    gate.set()
    ra, rb = await asyncio.gather(a, b)
    assert ra.order.status == rb.order.status == OrderStatus.EMC_DELIVERED
    assert len(adapter.sent) == 1


async def test_failed_retry_after_lost_settle_answer_is_not_expired(x402_env):
    """Settle #1 times out (maybe paid), settle #2 says 'nonce used': hold, don't expire."""
    fac, adapter = FakeFacilitator(), FakeAdapter()
    fac.settle_raises = True
    with pytest.raises(x402.X402Error):
        await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=adapter)
    fac.settle_raises = False
    fac.settle_results = [{"success": False, "errorReason": "nonce_already_used",
                           "transaction": ""}]
    with pytest.raises(x402.X402Error) as e:
        await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=adapter)
    assert e.value.status == 502
    pay = await repository.find_x402_payment("eip155:8453", "0xabc1")
    assert (await repository.get_order(pay["order_id"]))["status"] == OrderStatus.AWAITING_PAYMENT
    assert any("deliver manually" in t for t in x402_env)
    assert adapter.sent == []


async def test_watcher_does_not_expire_possibly_paid_x402_order(x402_env):
    fac = FakeFacilitator()
    fac.settle_raises = True
    with pytest.raises(x402.X402Error):
        await x402.buy(5.0, EMC_ADDR, payment(nonce="0xa"), facilitator=fac)
    fac.verify_result = {"isValid": True, "payer": PAYER}
    # a second x402 order that was never settled at all (verify ok, then process died)
    sid = web._web_service["id"]
    clean = await repository.insert_x402_order(
        service_id=sid, ref="x402:t:0xb", amount_usdt=5.0, emc_amount=50.0,
        destination_emc=EMC_ADDR, expires_at="2000-01-01T00:00:00Z",
        network="eip155:8453", nonce="0xb", payer=PAYER, amount_atomic="5000000")
    conn = await db.get_conn()
    await conn.execute("UPDATE orders SET expires_at = '2000-01-01T00:00:00Z'")
    await conn.commit()
    await watcher._expire_stale()
    unclear = await repository.find_x402_payment("eip155:8453", "0xa")
    assert (await repository.get_order(unclear["order_id"]))["status"] == OrderStatus.AWAITING_PAYMENT
    assert (await repository.get_order(clean))["status"] == OrderStatus.EXPIRED


async def test_crash_after_settle_before_commit_is_never_auto_expired(x402_env, monkeypatch):
    """USDC moved on-chain, then the process died before CONFIRMED was recorded."""
    fac = FakeFacilitator()

    async def crash(*a, **k):
        raise RuntimeError("process died")

    with monkeypatch.context() as m, pytest.raises(RuntimeError):
        m.setattr(repository, "set_x402_tx_hash", crash)
        await x402.buy(5.0, EMC_ADDR, payment(), facilitator=fac, adapter=FakeAdapter())
    conn = await db.get_conn()
    await conn.execute("UPDATE orders SET expires_at = '2000-01-01T00:00:00Z'")
    await conn.commit()
    await watcher._expire_stale()
    pay = await repository.find_x402_payment("eip155:8453", "0xabc1")
    assert pay["settle_started"] == 1
    assert (await repository.get_order(pay["order_id"]))["status"] == OrderStatus.AWAITING_PAYMENT
