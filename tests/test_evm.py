"""Plain EVM transfer rails (USDC on base / ethereum, USDT on ethereum): log parsing,
per-network denominations and never-round tags, the cursor-driven scanner (match, unmatched, x402 skip, AML,
chunking, RPC failure), the expiry grace, and the web / MCP surfaces."""
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from swap import db, mcp_app, orders, repository, web
import httpx

from swap.clients import evm as evm_mod
from swap.clients.evm import CHAINS, TRANSFER_TOPIC, Erc20Transfer, EvmClient, parse_logs
from swap.config import settings
from swap.models import OrderStatus
from swap.services import alerts, aml, watcher

EVM_ADDR = "0x00000000000000000000000000000000000Ab1e1"
SENDER = "0x4b5c71082d027d16d2a146465d66f9eec11634f6"
EMC = "em1qamp64pg6ye8j6h2gszs6k0y7u3p9hkstcy65s6"


@pytest.fixture
def evm_env(monkeypatch):
    monkeypatch.setattr(settings, "deposit_address", "TSharedDepositAddr")
    monkeypatch.setattr(settings, "evm_enabled", True)
    monkeypatch.setattr(settings, "evm_deposit_address", EVM_ADDR)
    monkeypatch.setattr(settings, "evm_networks", ["base", "ethereum", "ethereum_usdt"])
    monkeypatch.setattr(settings, "emc_reserve_check", False)
    monkeypatch.setattr(settings, "web_pow_enabled", False)
    monkeypatch.setattr(settings, "evm_scan_chunk_blocks", 100)
    web._hits.clear()
    web._recent.clear()
    web._web_service = None
    watcher._evm_failing_since.clear()
    watcher._evm_stall_alerted.clear()
    sent = []

    async def fake_send(text):
        sent.append(text)
        return True

    monkeypatch.setattr(alerts, "send", fake_send)
    return sent


def _req(ip="1.2.3.4"):
    return SimpleNamespace(headers={}, client=SimpleNamespace(host=ip))


async def _order(amount, network, ref):
    sid = (await web.ensure_web_service())["id"]
    return await orders.buy_emc(service_id=sid, amount_usdt=amount, destination_emc_address=EMC,
                                callback_url="", ref=ref, network=network)


class FakeEvm:
    def __init__(self, chain="base", head=1_000, transfers=(), blacklisted=()):
        self.chain = CHAINS[chain]
        self.head = head
        self.transfers = list(transfers)
        self.blacklisted = {a.lower() for a in blacklisted}
        self.windows = []
        self.fail = False

    async def block_number(self):
        if self.fail:
            raise RuntimeError("rpc down")
        return self.head

    async def token_transfers_to(self, address, frm, to):
        assert address == EVM_ADDR
        self.windows.append((frm, to))
        return [t for t in self.transfers if frm <= t.block <= to]

    async def is_blacklisted(self, address):
        return address.lower() in self.blacklisted


def _t(amount, block, tx="0xaa", idx=0, frm=SENDER, chain="base"):
    return Erc20Transfer(key=f"{chain}:{tx}:{idx}", tx_hash=tx, from_address=frm,
                         amount=amount, block=block)


# --- parsing -----------------------------------------------------------------

def test_parse_logs():
    to = "0x" + EVM_ADDR.lower()[2:].rjust(64, "0")
    good = {"topics": [TRANSFER_TOPIC, "0x" + SENDER[2:].rjust(64, "0"), to],
            "data": hex(5_000_001), "transactionHash": "0xABC", "logIndex": "0x3",
            "blockNumber": "0x10"}
    out = parse_logs("base", [good, {**good, "removed": True}, {"topics": []},
                              {**good, "data": "zz"}])
    assert len(out) == 1
    t = out[0]
    assert (t.key, t.tx_hash, t.from_address, t.amount, t.block) == (
        "base:0xabc:3", "0xabc", SENDER, 5.000001, 16)


# --- orders ------------------------------------------------------------------

async def test_evm_tags_are_never_round_and_per_network(fresh_db, evm_env):
    tron = await _order(5.0, "tron", "t1")
    b1 = await _order(5.0, "base", "b1")
    b2 = await _order(5.0, "base", "b2")
    e1 = await _order(5.0, "ethereum", "e1")
    one = await _order(1.0, "base", "b3")
    assert tron.amount_usdt == 5.0 and tron.asset == "USDT"
    assert (b1.amount_usdt, b2.amount_usdt, e1.amount_usdt) == (5.000001, 5.000002, 5.000001)
    assert one.amount_usdt == 1.000001 and one.emc_amount == 10.00001
    assert b1.deposit_address == EVM_ADDR and b1.network == "base" and b1.asset == "USDC"
    assert (await repository.get_order(b1.order_id))["rail"] == "base"


def test_default_denominations():
    from swap.config import Settings
    amounts = Settings().evm_allowed_amounts
    assert amounts["base"] == amounts["ethereum"] == amounts["ethereum_usdt"] == [1.0, 5.0, 10.0]


async def test_network_denominations_and_switches(fresh_db, evm_env, monkeypatch):
    monkeypatch.setattr(settings, "evm_allowed_amounts",
                        {"base": [1.0, 5.0, 10.0], "ethereum": [5.0, 10.0],
                         "ethereum_usdt": [1.0, 5.0, 10.0]})
    with pytest.raises(orders.OrderError, match="on ethereum"):
        await _order(1.0, "ethereum", "x1")             # a network can drop a denomination
    with pytest.raises(orders.OrderError, match="on tron"):
        await _order(1.0, "tron", "x2")
    monkeypatch.setattr(settings, "evm_networks", ["base"])
    with pytest.raises(orders.OrderError, match="not available"):
        await _order(5.0, "ethereum", "x3")
    monkeypatch.setattr(settings, "evm_enabled", False)
    with pytest.raises(orders.OrderError, match="not available"):
        await _order(5.0, "base", "x4")
    from swap.config import validate_amount_usdt
    with pytest.raises(ValueError):          # EVM off → 1 leaves the union guard too
        validate_amount_usdt(1.0)


# --- scanner -----------------------------------------------------------------

async def test_first_scan_only_sets_the_cursor(fresh_db, evm_env):
    fake = FakeEvm(head=1_000, transfers=[_t(5.000001, 900)])
    await watcher._scan_evm(fake)
    assert await repository.get_chain_cursor("base") == 1_000 - CHAINS["base"].confirmations
    assert fake.windows == []


async def test_scan_matches_confirms_and_alerts(fresh_db, evm_env):
    o = await _order(5.0, "base", "b1")
    await repository.set_chain_cursor("base", 500)
    safe = 1_000 - CHAINS["base"].confirmations
    fake = FakeEvm(head=1_000, transfers=[
        _t(5.000001, 510, tx="0x01"),                     # our order
        _t(5.0, 520, tx="0x02"),                          # round: operator / stray
        _t(7.0, safe + 1, tx="0x03"),                     # not deep enough yet
    ])
    await watcher._scan_evm(fake)
    assert (await repository.get_order(o.order_id))["status"] == OrderStatus.CONFIRMED
    # bounded windows up to the safe head (970), cursor persisted at the end
    assert fake.windows == [(501, 600), (601, 700), (701, 800), (801, 900), (901, safe)]
    assert await repository.get_chain_cursor("base") == safe
    assert any("Unmatched payment: 5 USDC (Base)" in t and "0x02" in t for t in evm_env)
    assert not any("7 USDC" in t for t in evm_env)
    await watcher._scan_evm(fake)                         # rescans nothing twice
    assert sum("0x02" in t for t in evm_env) == 1


async def test_x402_settlement_on_shared_address_is_skipped(fresh_db, evm_env):
    sid = (await web.ensure_web_service())["id"]
    oid = await repository.insert_x402_order(
        service_id=sid, ref="x402:a", amount_usdt=5.0, emc_amount=50.0, destination_emc=EMC,
        expires_at="2999-01-01T00:00:00Z", network="eip155:8453", nonce="0x1",
        payer=SENDER, amount_atomic="5000000")
    await repository.set_x402_tx_hash(oid, "0xSETTLED")
    await repository.set_chain_cursor("base", 0)
    await watcher._scan_evm(FakeEvm(head=200, transfers=[_t(5.0, 10, tx="0xsettled")]))
    assert evm_env == []
    assert not await repository.deposit_seen("base:0xsettled:0")


async def test_sanctioned_sender_goes_to_aml_hold(fresh_db, evm_env, monkeypatch):
    o1 = await _order(5.0, "base", "b1")
    o2 = await _order(5.0, "base", "b2")
    bad_ofac, bad_circle = "0x" + "1" * 40, "0x" + "2" * 40
    monkeypatch.setitem(aml._blacklist, bad_ofac, "ofac")
    await repository.set_chain_cursor("base", 0)
    await watcher._scan_evm(FakeEvm(head=200, blacklisted=[bad_circle], transfers=[
        _t(5.000001, 10, tx="0x01", frm=bad_ofac), _t(5.000002, 11, tx="0x02", frm=bad_circle)]))
    for o, src in ((o1, "ofac"), (o2, "circle")):
        assert (await repository.get_order(o.order_id))["status"] == OrderStatus.AML_HOLD
        assert any(f"#{o.order_id} on AML hold" in t and src in t for t in evm_env)


async def test_rpc_failure_keeps_cursor(fresh_db, evm_env):
    await repository.set_chain_cursor("base", 42)
    fake = FakeEvm()
    fake.fail = True
    await watcher._scan_evm(fake)                         # logged, not raised
    assert await repository.get_chain_cursor("base") == 42


def _client_with(monkeypatch, statuses):
    """EvmClient over a mock transport that answers with the given HTTP statuses in turn."""
    monkeypatch.setattr(evm_mod, "RETRY_DELAYS", (0, 0))
    calls = []

    def handler(request):
        code = statuses[min(len(calls), len(statuses) - 1)]
        calls.append(code)
        return httpx.Response(code, json={"jsonrpc": "2.0", "id": 1, "result": "0x2a"})

    c = EvmClient(CHAINS["base"])
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return c, calls


async def test_rpc_retries_transient_errors(monkeypatch):
    c, calls = _client_with(monkeypatch, [403, 429, 200])
    assert await c.block_number() == 42
    assert calls == [403, 429, 200]


async def test_rpc_gives_up_after_retries(monkeypatch):
    c, calls = _client_with(monkeypatch, [403])
    with pytest.raises(httpx.HTTPStatusError):
        await c.block_number()
    assert len(calls) == 3                                  # 1 try + 2 retries


async def test_rpc_does_not_retry_client_errors(monkeypatch):
    c, calls = _client_with(monkeypatch, [400])
    with pytest.raises(httpx.HTTPStatusError):
        await c.block_number()
    assert calls == [400]


async def test_stalled_scan_alerts_once_then_recovers(fresh_db, evm_env, monkeypatch):
    await repository.set_chain_cursor("base", 1_000 - CHAINS["base"].confirmations)
    now = [0.0]
    monkeypatch.setattr(watcher.time, "monotonic", lambda: now[0])
    fake = FakeEvm()
    fake.fail = True
    for t in (0, 300, 601, 900):                            # alert at 10 min, only once
        now[0] = t
        await watcher._scan_evm(fake)
    stalled = [m for m in evm_env if "scan failing" in m]
    assert len(stalled) == 1 and "base" in stalled[0] and "10 min" in stalled[0]
    fake.fail = False
    await watcher._scan_evm(fake)
    assert any("base scan recovered" in m for m in evm_env)
    fake.fail = True                                        # a new outage starts a new clock
    now[0] = 1_000
    await watcher._scan_evm(fake)
    assert len([m for m in evm_env if "scan failing" in m]) == 1


async def test_short_outage_does_not_alert(fresh_db, evm_env, monkeypatch):
    await repository.set_chain_cursor("base", 1_000 - CHAINS["base"].confirmations)
    now = [0.0]
    monkeypatch.setattr(watcher.time, "monotonic", lambda: now[0])
    fake = FakeEvm()
    fake.fail = True
    await watcher._scan_evm(fake)
    fake.fail = False
    now[0] = 30
    await watcher._scan_evm(fake)
    assert not [m for m in evm_env if "scan" in m]


async def test_scanner_idle_when_rail_disabled(fresh_db, evm_env, monkeypatch):
    monkeypatch.setattr(settings, "evm_enabled", False)
    fake = FakeEvm()
    await watcher._scan_evm(fake)
    assert await repository.get_chain_cursor("base") is None


async def test_expiry_grace_for_confirmation_lag(fresh_db, evm_env):
    o_eth = await _order(5.0, "ethereum", "e1")
    o_tron = await _order(5.0, "tron", "t1")
    just_now = watcher._iso_minus(10)
    long_ago = watcher._iso_minus(3600)
    conn = await db.get_conn()
    await conn.execute("UPDATE orders SET expires_at = ?", (just_now,))
    await conn.commit()
    await watcher._expire_stale()
    assert (await repository.get_order(o_eth.order_id))["status"] == OrderStatus.AWAITING_PAYMENT
    assert (await repository.get_order(o_tron.order_id))["status"] == OrderStatus.EXPIRED
    await conn.execute("UPDATE orders SET expires_at = ? WHERE id = ?", (long_ago, o_eth.order_id))
    await conn.commit()
    await watcher._expire_stale()
    assert (await repository.get_order(o_eth.order_id))["status"] == OrderStatus.EXPIRED


async def test_paid_evm_order_is_delivered_with_usdc_sale_alert(fresh_db, evm_env):
    o = await _order(5.0, "base", "b1")
    await repository.set_chain_cursor("base", 0)
    await watcher._scan_evm(FakeEvm(head=200, transfers=[_t(5.000001, 10)]))

    class Adapter:
        async def send_emc(self, address, amount, comment=None, idempotency_key=None):
            return "emc-tx"

    await watcher._deliver_confirmed(Adapter())
    assert (await repository.get_order(o.order_id))["status"] == OrderStatus.EMC_DELIVERED
    assert any("for 5.000001 USDC (Base)" in t for t in evm_env)


# --- surfaces ----------------------------------------------------------------

async def test_web_order_status_cancel_and_config(fresh_db, evm_env, monkeypatch):
    monkeypatch.setattr(settings, "evm_allowed_amounts",
                        {"base": [1.0, 5.0, 10.0], "ethereum": [5.0, 10.0],
                         "ethereum_usdt": [1.0, 5.0, 10.0]})
    await web.ensure_web_service()
    resp = await web.web_create_order(web.WebOrderRequest(
        amount_usdt=1.0, destination_emc_address=EMC, network="base"), _req())
    assert (resp.network, resp.asset, resp.deposit_address, resp.amount_usdt) == (
        "base", "USDC", EVM_ADDR, 1.000001)
    st = await web.web_order_status(resp.token)
    assert (st.rail, st.asset, st.deposit_address) == ("base", "USDC", EVM_ADDR)
    st = await web.web_cancel_order(resp.token)
    assert st.status == OrderStatus.EXPIRED

    with pytest.raises(HTTPException) as e:
        await web.web_create_order(web.WebOrderRequest(
            amount_usdt=1.0, destination_emc_address=EMC, network="ethereum"), _req())
    assert e.value.status_code == 400

    cfg = await web.web_config()
    nets = {n.network: n for n in cfg.networks}
    # display order: USDC Base, USDC Ethereum, USDT Ethereum, USDT TRON
    assert [(n.network, n.asset) for n in cfg.networks] == [
        ("base", "USDC"), ("ethereum", "USDC"), ("ethereum_usdt", "USDT"), ("tron", "USDT")]
    assert nets["base"].allowed_amounts == [1.0, 5.0, 10.0]
    assert nets["base"].token_contract == CHAINS["base"].token
    assert nets["ethereum_usdt"].token_contract == "0xdAC17F958D2ee523a2206206994597C13D831ec7"
    assert nets["ethereum_usdt"].confirmations == CHAINS["ethereum"].confirmations
    assert nets["tron"].asset == "USDT" and nets["ethereum"].deposit_address == EVM_ADDR


async def test_idempotency_key_is_bound_to_network(fresh_db, evm_env):
    await web.ensure_web_service()
    a = await web.create_public_order(5.0, EMC, _req(), enforce_pow=False,
                                      idempotency_key="k", network="base")
    b = await web.create_public_order(5.0, EMC, _req(), enforce_pow=False,
                                      idempotency_key="k", network="base")
    c = await web.create_public_order(5.0, EMC, _req(), enforce_pow=False,
                                      idempotency_key="k", network="ethereum")
    assert a.order_id == b.order_id != c.order_id
    assert c.network == "ethereum"


async def test_mcp_buy_emc_with_network(fresh_db, evm_env):
    await web.ensure_web_service()
    ctx = SimpleNamespace(request_context=SimpleNamespace(request=_req()))
    out = await mcp_app.buy_emc(ctx, 5.0, EMC, network="ethereum")
    assert out.network == "ethereum" and out.amount_usdt == 5.000001
    cfg = await mcp_app.get_swap_config()
    assert "ethereum" in {n.network for n in cfg.networks}


# --- USDT on Ethereum --------------------------------------------------------

async def test_usdt_ethereum_rail_is_separate_from_usdc(fresh_db, evm_env):
    """Same chain and deposit address as USDC on Ethereum, but its own token, tags,
    cursor, AML issuer (Tether) and labels."""
    usdc = await _order(5.0, "ethereum", "e1")
    usdt = await _order(5.0, "ethereum_usdt", "u1")
    assert usdc.amount_usdt == usdt.amount_usdt == 5.000001      # tags are per rail
    assert (usdt.asset, usdt.network, usdt.deposit_address) == ("USDT", "ethereum_usdt", EVM_ADDR)
    await repository.set_chain_cursor("ethereum_usdt", 0)
    await watcher._scan_evm(FakeEvm(chain="ethereum_usdt", head=200,
                                    transfers=[_t(5.000001, 10, chain="ethereum_usdt")]))
    assert (await repository.get_order(usdt.order_id))["status"] == OrderStatus.CONFIRMED
    assert (await repository.get_order(usdc.order_id))["status"] == OrderStatus.AWAITING_PAYMENT
    assert await repository.get_chain_cursor("ethereum") is None
    await watcher._scan_evm(FakeEvm(chain="ethereum_usdt", head=300,
                                    transfers=[_t(9.0, 250, tx="0x09", chain="ethereum_usdt")]))
    assert any("Unmatched payment: 9 USDT (Ethereum)" in t for t in evm_env)


async def test_usdt_ethereum_tether_freeze_goes_to_aml_hold(fresh_db, evm_env):
    o = await _order(5.0, "ethereum_usdt", "u1")
    frozen = "0x" + "3" * 40
    await repository.set_chain_cursor("ethereum_usdt", 0)
    await watcher._scan_evm(FakeEvm(chain="ethereum_usdt", head=200, blacklisted=[frozen],
                                    transfers=[_t(5.000001, 10, frm=frozen, chain="ethereum_usdt")]))
    assert (await repository.get_order(o.order_id))["status"] == OrderStatus.AML_HOLD
    assert any(f"#{o.order_id} on AML hold" in t and "tether" in t for t in evm_env)


async def test_usdt_ethereum_client_uses_tether_contract_and_rpc(monkeypatch):
    seen = []

    def handler(request):
        seen.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x" + "0" * 63 + "1"})

    c = EvmClient(CHAINS["ethereum_usdt"])
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await c.is_blacklisted(SENDER)
    url, body = seen[0]
    assert url.rstrip("/") == settings.ethereum_rpc_url.rstrip("/")
    call = body["params"][0]
    assert call["to"] == "0xdAC17F958D2ee523a2206206994597C13D831ec7"
    assert call["data"].startswith("0xe47d6060")                 # Tether isBlackListed


async def test_order_status_and_alert_label_for_usdt_ethereum(fresh_db, evm_env):
    await web.ensure_web_service()
    resp = await web.web_create_order(web.WebOrderRequest(
        amount_usdt=5.0, destination_emc_address=EMC, network="ethereum_usdt"), _req())
    st = await web.web_order_status(resp.token)
    assert (st.rail, st.asset, st.deposit_address) == ("ethereum_usdt", "USDT", EVM_ADDR)
    assert alerts._asset({"rail": "ethereum_usdt"}) == "USDT (Ethereum)"
    assert alerts._asset({"rail": "base"}) == "USDC (Base)"
