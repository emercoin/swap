"""Deliver EMC from the reserve to the order's destination — idempotent.

Called once an order is `confirmed`. Idempotency is critical: one order = one
EMC delivery, never double-pay. We guard on the order's current status (only
`confirmed`/`deliver_failed` may deliver) and record the emc_txid before moving
to `emc_delivered`.

A timeout does not mean "not sent": the node may have broadcast before we lost
the answer. Retrying is safe only because the send carries an idempotency key
and the adapter checks its wallet (mempool and mined blocks) for that key first.
"""
from __future__ import annotations

import logging

import httpx

from .. import repository
from ..clients.adapter import AdapterClient, AdapterError
from ..models import OrderStatus

log = logging.getLogger("swap.delivery")

# Orders with a send in progress in this process. An x402 order is delivered inline
# by the request that settled it while the watcher may pick the same `confirmed`
# order on its next tick; without this both could reach the adapter at once.
_in_flight: set[int] = set()


class DeliveryInProgress(RuntimeError):
    """Another coroutine is already delivering this order — not a failure."""


async def deliver(order_id: int, adapter: AdapterClient) -> str:
    """Send EMC to the order's destination. Returns the emc_txid.

    Safe to retry: if the order already carries an emc_txid we return it without
    sending again.
    """
    if order_id in _in_flight:
        raise DeliveryInProgress(f"order {order_id} delivery already in progress")
    _in_flight.add(order_id)
    try:
        return await _deliver(order_id, adapter)
    finally:
        _in_flight.discard(order_id)


async def _deliver(order_id: int, adapter: AdapterClient) -> str:
    order = await repository.get_order(order_id)
    if order is None:
        raise LookupError(f"order {order_id} not found")

    if order["emc_txid"]:
        return order["emc_txid"]  # already delivered — idempotent no-op

    status = OrderStatus(order["status"])
    if status not in (OrderStatus.CONFIRMED, OrderStatus.DELIVER_FAILED):
        raise RuntimeError(f"order {order_id} not deliverable in status {status}")

    try:
        txid = await adapter.send_emc(
            address=order["destination_emc"],
            amount=order["emc_amount"],
            comment=f"swap order {order_id}",
            # One order, one payment: the adapter looks the key up in the wallet
            # before sending, so a retry after a timeout cannot pay twice.
            idempotency_key=f"swap order {order_id}",
        )
    except (AdapterError, httpx.HTTPError) as exc:
        # Covers both adapter-level rejections (4xx/5xx, e.g. insufficient funds)
        # and the adapter being unreachable — either way delivery did not happen.
        log.error("EMC delivery failed for order %s: %s", order_id, exc)
        await repository.increment_delivery_attempts(order_id)
        if status == OrderStatus.CONFIRMED:
            await repository.update_status(order_id, OrderStatus.DELIVER_FAILED)
        raise

    await repository.set_emc_txid(order_id, txid)
    await repository.update_status(order_id, OrderStatus.EMC_DELIVERED)
    log.info("order %s delivered %s EMC, txid=%s", order_id, order["emc_amount"], txid)
    return txid
