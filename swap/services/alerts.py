"""Operator alerts over Telegram — best-effort, never in the way of the pipeline.

Without this, nothing tells the operator a sale happened or that an order is stuck:
the watcher only writes log lines inside the container. This sends one plain-text
message per noteworthy event to a single operator chat:

- a sale (EMC delivered),
- an order that needs a human (AML hold, delivery failing),
- a payment that matched no open order (it sits on the deposit address untracked),
- the EMC reserve dropping below the watermark, and its recovery.

Disabled unless both `SWAP_TELEGRAM_BOT_TOKEN` and `SWAP_TELEGRAM_CHAT_ID` are set.
A failed send is logged and dropped: an alert must never break or delay a delivery.
The bot token is part of the request URL, so errors are logged without the URL
(and `main` keeps httpx's own per-request INFO log, which prints URLs, silenced).
"""
from __future__ import annotations

import functools
import logging

import httpx

from ..clients.evm import CHAINS
from ..config import settings

log = logging.getLogger("swap.alerts")

_TIMEOUT = httpx.Timeout(10.0)


def enabled() -> bool:
    return bool(settings.telegram_bot_token and settings.telegram_chat_id)


async def send(text: str) -> bool:
    """Post `text` to the operator chat. Returns True if Telegram accepted it."""
    if not enabled():
        return False
    url = f"{settings.telegram_api_base.rstrip('/')}/bot{settings.telegram_bot_token}/sendMessage"
    body = {
        "chat_id": settings.telegram_chat_id,
        "text": f"[swap] {text}",
        "disable_web_page_preview": True,
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.post(url, json=body)
    except httpx.HTTPError as exc:
        log.warning("telegram alert not sent: %s", type(exc).__name__)
        return False
    if resp.status_code != 200:
        log.warning("telegram alert rejected: HTTP %s", resp.status_code)
        return False
    return True


def _safe(fn):
    """Event helpers run inside the watcher loop: nothing they do may raise into it."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs) -> None:
        try:
            await fn(*args, **kwargs)
        except Exception:
            log.exception("telegram alert %s failed", fn.__name__)
    return wrapper


def _usdt(amount: float) -> str:
    return f"{amount:.6f}".rstrip("0").rstrip(".")


def _asset(order) -> str:
    try:
        rail = order["rail"]
    except (KeyError, IndexError):
        return "USDT"
    if rail == "tron":
        return "USDT"
    chain = CHAINS.get(rail)
    return f"{chain.asset} ({chain.label})" if chain else f"USDC ({rail})"


@_safe
async def sale(order, txid: str) -> None:
    await send(
        f"Sold {order['emc_amount']:g} EMC for {_usdt(order['amount_usdt'])} {_asset(order)}\n"
        f"order #{order['id']} → {order['destination_emc']}\n"
        f"emc tx {txid}"
    )


@_safe
async def aml_hold(order_id: int, sender: str, source: str | None) -> None:
    await send(
        f"⚠️ Order #{order_id} on AML hold: sender {sender} flagged ({source or 'list'}). "
        f"Paid, EMC NOT delivered — needs a manual decision."
    )


@_safe
async def delivery_failed(order_id: int, attempts: int, final: bool) -> None:
    if final:
        await send(
            f"❌ Order #{order_id}: EMC delivery failed {attempts} times, retries exhausted. "
            f"Paid order is stranded — deliver manually."
        )
    else:
        await send(
            f"⚠️ Order #{order_id}: EMC delivery failed (attempt {attempts}), will retry. "
            f"Check the adapter / hot wallet."
        )


@_safe
async def unmatched_deposit(amount: float, sender: str, txid: str, asset: str = "USDT") -> None:
    await send(
        f"❓ Unmatched payment: {_usdt(amount)} {asset} from {sender} matched no open order "
        f"(late or wrong amount). tx {txid}"
    )


@_safe
async def reserve_low(available: float, watermark: float) -> None:
    await send(
        f"⚠️ Low EMC reserve: available {available:.2f} < watermark {watermark:.2f}. "
        f"Top up the hot wallet or new orders will be refused."
    )


@_safe
async def reserve_recovered(available: float) -> None:
    await send(f"✅ EMC reserve recovered: available {available:.2f}")


@_safe
async def evm_scan_stalled(chain: str, minutes: int, error: str) -> None:
    c = CHAINS.get(chain)
    rpc = f"{(c.network or c.name) if c else chain}_rpc_url"
    await send(
        f"⚠️ {chain} deposit scan failing for {minutes} min: {error[:200]}\n"
        f"Payments are not lost (scan resumes from its cursor), but {chain} orders are "
        f"not being matched. Check the RPC ({rpc})."
    )


@_safe
async def evm_scan_recovered(chain: str) -> None:
    await send(f"✅ {chain} scan recovered")
