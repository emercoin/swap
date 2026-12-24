"""Background watcher — the order pipeline.

One periodic loop drives every awaiting order through:

    awaiting_payment → (deposit seen) → confirmations → AML screen
        → confirmed → deliver EMC → emc_delivered → signed callback → notified

plus the off-happy-path branches (underpaid / overpaid / aml_hold / expired).
Each stage is idempotent and persisted, so a crash mid-pipeline resumes safely.

The TRON-facing reads (TronGridClient) are not yet implemented, pending
validation against a test environment. Delivery, callback signing and the state
machine below are complete.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

import httpx

from .. import orders, repository
from ..clients.adapter import AdapterClient
from ..clients.evm import CHAINS, EvmClient, RpcError
from ..clients.trongrid import TronGridClient
from ..config import settings
from ..models import OrderStatus
from . import alerts, aml, callback, delivery
from .monitor import ReserveMonitor

log = logging.getLogger("swap.watcher")

POLL_INTERVAL_SECONDS = 15
# Max eth_getLogs windows per chain per tick: catches up after downtime without one
# tick hogging the loop (1000-block windows → 5000 blocks ≈ 2.8 h of Base per tick).
EVM_MAX_CHUNKS_PER_TICK = 5
EVM_STALL_ALERT_SECONDS = 600                   # alert when a chain's scan keeps failing this long
_evm_failing_since: dict[str, float] = {}       # chain -> monotonic time of first failure in a row
_evm_stall_alerted: set[str] = set()


async def run(stop: asyncio.Event) -> None:
    """Main loop; cancel by setting `stop`."""
    adapter = AdapterClient()
    tron = TronGridClient()
    evm = {name: EvmClient(chain) for name, chain in CHAINS.items()}
    monitor = ReserveMonitor()
    log.info("watcher started (poll=%ss, confirmations=%s)",
             POLL_INTERVAL_SECONDS, settings.confirmations_required)
    last_aml_refresh = 0.0
    try:
        while not stop.is_set():
            try:
                if time.monotonic() - last_aml_refresh >= settings.aml_refresh_hours * 3600:
                    await aml.load_blacklists()          # initial load + periodic refresh
                    last_aml_refresh = time.monotonic()
            except Exception:
                log.exception("AML: blacklist load failed (screening continues with current list)")
            try:
                await tick(adapter, tron, evm)
            except Exception:  # never let one bad tick kill the loop
                log.exception("watcher tick failed")
            if settings.reserve_monitor_enabled:
                try:
                    await monitor.run_if_due(adapter)   # proactive balance log + low-reserve alert
                except Exception:
                    log.exception("reserve monitor failed")
            await _sleep_or_stop(stop, POLL_INTERVAL_SECONDS)
    finally:
        await adapter.aclose()
        await tron.aclose()
        for client in evm.values():
            await client.aclose()


async def tick(adapter: AdapterClient, tron: TronGridClient,
               evm: dict[str, EvmClient] | None = None) -> None:
    await _expire_stale()
    await _scan_payments(tron)          # awaiting_payment → confirmed / underpaid / overpaid / aml_hold
    for client in (evm or {}).values():
        await _scan_evm(client)         # same, for USDC / USDT on EVM rails
    await _deliver_confirmed(adapter)   # confirmed → emc_delivered
    await _notify_delivered()           # emc_delivered → notified


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_plus(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


async def _expire_stale() -> None:
    now = _now_iso()
    for row in await repository.list_orders_by_status(OrderStatus.AWAITING_PAYMENT):
        if row["expires_at"] < now:
            if row["rail"] == "x402":
                pay = await repository.x402_payment_for_order(row["id"])
                if pay is not None and (pay["settle_started"] or pay["tx_hash"]):
                    # A settle ran with no recorded result: the USDC may have moved
                    # (the operator is alerted on failures). Leave it for a human.
                    continue
            if row["rail"] in CHAINS:
                # Give a payment sent just before the deadline time to get its
                # confirmations (Ethereum ~2.5 min) instead of turning it unmatched.
                chain = CHAINS[row["rail"]]
                grace = chain.confirmations * chain.block_seconds + 2 * POLL_INTERVAL_SECONDS
                if row["expires_at"] >= _iso_minus(grace):
                    continue
            await repository.update_status(row["id"], OrderStatus.EXPIRED)
            log.info("order %s expired", row["id"])


def _iso_minus(seconds: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


async def _scan_evm(client: EvmClient) -> None:
    """Token (USDC / USDT) transfers to the shared EVM deposit address → match by exact amount tag.

    Scans forward from a persisted per-chain cursor up to `head - confirmations`
    (deep enough to treat as final), in bounded eth_getLogs windows. The first scan
    on a chain starts at the current safe head: nothing before the rail existed can
    belong to an order. The address is shared with x402 settlements and the
    operator's own wallet: our own settlement txs are skipped; anything else that
    matches no order is recorded unmatched and alerted, like TRON.
    """
    chain = client.chain
    if not orders.evm_enabled(chain.name):
        return
    try:
        safe = await client.block_number() - chain.confirmations
        cursor = await repository.get_chain_cursor(chain.name)
        if cursor is None:
            await repository.set_chain_cursor(chain.name, safe)
            log.info("%s scan starts at block %s", chain.name, safe)
            return
        for _ in range(EVM_MAX_CHUNKS_PER_TICK):
            if cursor >= safe:
                break
            to = min(safe, cursor + settings.evm_scan_chunk_blocks)
            for t in await client.token_transfers_to(settings.evm_deposit_address, cursor + 1, to):
                await _process_evm_transfer(client, t)
            cursor = to
            await repository.set_chain_cursor(chain.name, cursor)
    except (httpx.HTTPError, RpcError) as e:      # provider trouble: one line, not a traceback
        log.warning("%s scan failed: %s (resumes from the cursor next tick)", chain.name, e)
        await _evm_scan_failed(chain.name, str(e))
        return
    except Exception as e:
        log.exception("%s scan failed (resumes from the cursor next tick)", chain.name)
        await _evm_scan_failed(chain.name, repr(e))
        return
    await _evm_scan_ok(chain.name)


async def _evm_scan_failed(chain: str, error: str) -> None:
    now = time.monotonic()
    since = _evm_failing_since.setdefault(chain, now)
    if now - since >= EVM_STALL_ALERT_SECONDS and chain not in _evm_stall_alerted:
        _evm_stall_alerted.add(chain)
        await alerts.evm_scan_stalled(chain, int((now - since) // 60), error)


async def _evm_scan_ok(chain: str) -> None:
    _evm_failing_since.pop(chain, None)
    if chain in _evm_stall_alerted:
        _evm_stall_alerted.discard(chain)
        await alerts.evm_scan_recovered(chain)


async def _process_evm_transfer(client: EvmClient, t) -> None:
    chain = client.chain
    if await repository.deposit_seen(t.key):
        return
    if await repository.is_x402_settlement(t.tx_hash):
        return                                   # our own x402 sale, already handled
    order = await repository.find_open_order_by_amount(t.amount, rail=chain.name)
    await repository.record_deposit(
        order_id=order["id"] if order else None, tron_txid=t.key,
        from_address=t.from_address, amount_usdt=t.amount,
        confirmations=chain.confirmations,
    )
    if order is None:
        log.info("unmatched %s deposit %s: %.6f %s from %s", chain.name, t.tx_hash,
                 t.amount, chain.asset, t.from_address)
        await alerts.unmatched_deposit(t.amount, t.from_address, t.tx_hash,
                                       asset=f"{chain.asset} ({chain.label})")
        return
    res = await aml.screen_evm_full(t.from_address, client)
    await repository.record_aml_check(
        order_id=order["id"], address=t.from_address,
        result="clear" if res.clear else "hit", source=res.source,
    )
    if not res.clear:
        await repository.update_status(order["id"], OrderStatus.AML_HOLD)
        log.warning("order %s AML hold: sender %s (%s)", order["id"], t.from_address, res.source)
        await alerts.aml_hold(order["id"], t.from_address, res.source)
        return
    await repository.update_status(order["id"], OrderStatus.CONFIRMED)
    log.info("order %s confirmed: %.6f %s on %s from %s",
             order["id"], t.amount, chain.asset, chain.name, t.from_address)


async def _scan_payments(tron: TronGridClient) -> None:
    """Detect final USDT on the shared deposit address → match by exact amount.

    Every transfer TronGrid returns here is already irreversible (only_confirmed).
    Each transfer is matched to an awaiting order by its **exact tagged amount**;
    a payment matching no open order is recorded unmatched and ignored (per the
    terms, imprecise amounts are not tracked/refunded). AML runs before confirm,
    so a blacklisted sender never reaches delivery even with the exact amount.
    """
    address = settings.deposit_address
    if not address:
        return
    try:
        transfers = await tron.usdt_transfers_to(address)
    except Exception:
        log.exception("trongrid scan of %s failed", address)
        return

    for t in transfers:
        if await repository.deposit_seen(t.txid):
            continue  # already processed in a previous tick
        order = await repository.find_open_order_by_amount(t.amount_usdt)
        await repository.record_deposit(
            order_id=order["id"] if order else None, tron_txid=t.txid,
            from_address=t.from_address, amount_usdt=t.amount_usdt,
            confirmations=settings.confirmations_required,
        )
        if order is None:
            log.info("unmatched deposit %s: %.6f USDT from %s (no open order)",
                     t.txid, t.amount_usdt, t.from_address)
            await alerts.unmatched_deposit(t.amount_usdt, t.from_address, t.txid)
            continue

        res = await aml.screen_full(t.from_address, tron)
        await repository.record_aml_check(
            order_id=order["id"], address=t.from_address,
            result="clear" if res.clear else "hit", source=res.source,
        )
        if not res.clear:
            await repository.update_status(order["id"], OrderStatus.AML_HOLD)
            log.warning("order %s AML hold: sender %s (%s)", order["id"], t.from_address, res.source)
            await alerts.aml_hold(order["id"], t.from_address, res.source)
            continue

        await repository.update_status(order["id"], OrderStatus.CONFIRMED)
        log.info("order %s confirmed: %.6f USDT (exact match) from %s",
                 order["id"], t.amount_usdt, t.from_address)


async def _deliver_confirmed(adapter: AdapterClient) -> None:
    """Deliver freshly confirmed orders, and retry `deliver_failed` ones (bounded)
    so topping up a depleted EMC reserve auto-recovers stranded paid orders."""
    due = list(await repository.list_orders_by_status(OrderStatus.CONFIRMED))
    for row in await repository.list_orders_by_status(OrderStatus.DELIVER_FAILED):
        if row["delivery_attempts"] < settings.delivery_max_retries:
            due.append(row)
    for row in due:
        try:
            txid = await delivery.deliver(row["id"], adapter)
        except delivery.DeliveryInProgress:
            continue                    # the request that settled it is delivering
        except Exception:
            log.exception("delivery failed for order %s", row["id"])
            # Alert on the first failure and when retries run out, not on each retry.
            attempts = row["delivery_attempts"] + 1
            final = attempts >= settings.delivery_max_retries
            if row["status"] == OrderStatus.CONFIRMED or final:
                await alerts.delivery_failed(row["id"], attempts, final)
            continue
        await alerts.sale(row, txid)


async def _notify_delivered() -> None:
    """Send the signed callback for each delivered order; retry with backoff.

    An order sits in `emc_delivered` exactly until its callback is acknowledged
    (2xx) → then `notified`. So this stage owns the whole retry lifecycle:
    enqueue once, resend when due, give up after `callback_max_retries` (the
    service then falls back to polling GET /order/{id}). EMC is already out, so
    a never-acknowledged callback never loses funds — only a notification.
    """
    now = _now_iso()
    for order in await repository.list_orders_by_status(OrderStatus.EMC_DELIVERED):
        if not order["callback_url"]:
            # Public/web order: nobody to notify — delivery is the terminal step.
            await repository.update_status(order["id"], OrderStatus.NOTIFIED)
            log.info("order %s notified (no callback — public/web order)", order["id"])
            continue
        cb = await repository.get_callback_for_order(order["id"])
        if cb is None:
            await repository.enqueue_callback(
                order_id=order["id"],
                url=order["callback_url"],
                payload={
                    "ref": order["ref"],
                    "order_id": order["id"],
                    "status": callback.PAID,
                    "emc_txid": order["emc_txid"],
                },
            )
            cb = await repository.get_callback_for_order(order["id"])

        if cb["delivered"]:
            # Edge case: callback acked but the status bump didn't land — fix it.
            await repository.update_status(order["id"], OrderStatus.NOTIFIED)
            continue
        if cb["attempts"] >= settings.callback_max_retries:
            continue  # exhausted — leave delivered; service polls for status
        if cb["next_retry_at"] and cb["next_retry_at"] > now:
            continue  # backing off; not due yet

        svc = await repository.get_service_by_id(order["service_id"])
        if svc is None:  # service deleted mid-flight; nothing to sign with
            log.error("order %s: service %s missing, cannot sign callback",
                      order["id"], order["service_id"])
            continue

        delivered, code = await callback.send_for_order(
            order_row=order, secret=svc["callback_secret"]
        )
        if delivered:
            await repository.mark_callback_delivered(cb["id"], code)
            await repository.update_status(order["id"], OrderStatus.NOTIFIED)
            log.info("order %s notified (callback %s)", order["id"], code)
        else:
            next_attempt = cb["attempts"] + 1
            next_retry_at = _now_plus(callback.backoff_seconds(next_attempt))
            await repository.record_callback_failure(
                cb["id"], last_status=code, next_retry_at=next_retry_at
            )
            log.warning("order %s callback failed (%s), retry #%s at %s",
                        order["id"], code, next_attempt, next_retry_at)


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass
