"""EMC delivery: failure → deliver_failed (+attempt count) → recovers on retry."""
import pytest

from swap import repository
from swap.clients.adapter import AdapterError
from swap.models import OrderStatus
from swap.services import delivery


class FailingAdapter:
    async def send_emc(self, address, amount, comment=None, idempotency_key=None):
        raise AdapterError(400, "insufficient funds")        # depleted EMC reserve


class OkAdapter:
    def __init__(self):
        self.sent = []
        self.keys = []

    async def send_emc(self, address, amount, comment=None, idempotency_key=None):
        self.sent.append((address, amount))
        self.keys.append(idempotency_key)
        return "emc-txid-1"


async def _confirmed_order() -> int:
    sid = await repository.create_service("svc", "k", "s")
    oid = await repository.insert_order(
        service_id=sid, ref="r", amount_usdt=5.0, emc_amount=50.0,
        destination_emc="EMCdest", callback_url="c", expires_at="2999-01-01T00:00:00Z",
    )
    await repository.update_status(oid, OrderStatus.CONFIRMED)
    return oid


async def test_failure_marks_deliver_failed_and_counts(fresh_db):
    oid = await _confirmed_order()
    with pytest.raises(AdapterError):
        await delivery.deliver(oid, FailingAdapter())
    o = await repository.get_order(oid)
    assert o["status"] == OrderStatus.DELIVER_FAILED
    assert o["delivery_attempts"] == 1
    assert o["emc_txid"] is None


async def test_recovers_after_topup(fresh_db):
    oid = await _confirmed_order()
    with pytest.raises(AdapterError):
        await delivery.deliver(oid, FailingAdapter())        # reserve empty
    txid = await delivery.deliver(oid, OkAdapter())          # topped up → retry works
    o = await repository.get_order(oid)
    assert txid == "emc-txid-1"
    assert o["status"] == OrderStatus.EMC_DELIVERED
    assert o["emc_txid"] == "emc-txid-1"


async def test_already_delivered_is_idempotent(fresh_db):
    oid = await _confirmed_order()
    await delivery.deliver(oid, OkAdapter())
    ok = OkAdapter()
    txid = await delivery.deliver(oid, ok)                   # second call: no re-send
    assert txid == "emc-txid-1" and ok.sent == []

async def test_every_send_carries_the_orders_idempotency_key(fresh_db):
    oid = await _confirmed_order()
    ok = OkAdapter()
    await delivery.deliver(oid, ok)
    assert ok.keys == [f"swap order {oid}"]


async def test_retry_after_a_lost_answer_reuses_the_same_key(fresh_db):
    """Timeout after the node already broadcast: the order goes to deliver_failed,
    the retry sends the SAME key, so the adapter returns the earlier txid."""
    import httpx

    class LostAnswer:
        def __init__(self):
            self.keys, self.calls = [], 0

        async def send_emc(self, address, amount, comment=None, idempotency_key=None):
            self.keys.append(idempotency_key)
            self.calls += 1
            if self.calls == 1:
                raise httpx.ReadTimeout("no answer")
            return "emc-txid-earlier"

    oid = await _confirmed_order()
    adapter = LostAnswer()
    with pytest.raises(httpx.ReadTimeout):
        await delivery.deliver(oid, adapter)
    assert (await repository.get_order(oid))["status"] == OrderStatus.DELIVER_FAILED
    assert await delivery.deliver(oid, adapter) == "emc-txid-earlier"
    assert adapter.keys[0] == adapter.keys[1] == f"swap order {oid}"
    assert (await repository.get_order(oid))["status"] == OrderStatus.EMC_DELIVERED
