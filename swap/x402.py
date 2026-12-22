"""x402 rail — an agent buys EMC with USDC in one paid call, no gas, no deposit wait.

x402 (https://x402.org, protocol v2) carries a payment inside the request: the
buyer signs an EIP-3009 `transferWithAuthorization` for USDC, and a *facilitator*
puts it on-chain and pays the gas. The USDC moves straight from the buyer to our
`x402_pay_to` address; the facilitator can neither redirect nor resize it, because
the signature binds recipient and amount. Two entry points share `buy()` below:

- MCP tool `buy_emc_x402` (payment in `params._meta["x402/payment"]`), and
- HTTP `POST /x402/buy` (payment in the `PAYMENT-SIGNATURE` header).

Flow for one call:

1. No payment → return the terms (PaymentRequired: amount, asset, network, payTo).
2. Payment → check it against OUR terms (never the client's copy), screen the payer
   against OFAC, check the EMC reserve, ask the facilitator to verify.
3. Record the order (`rail='x402'`, still awaiting) and its nonce, THEN settle.
4. Settled → `confirmed` → deliver EMC inline; the watcher retries a failed send.

Ordering differs from the spec's suggested verify → execute → settle on purpose:
our "execution" sends EMC, which can't be undone, so we only deliver after the
money has settled. The spec's hard rule — never return the result when settlement
failed — holds.

Idempotency: the authorization nonce is unique per payment and stored under
UNIQUE(network, nonce). Replaying the same payment returns the order it already
paid for; replaying it while the order is still awaiting (a settle that errored
mid-flight) settles again, which the spec allows (`/settle` may be called more than
once for one payment).
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import orders, repository, web
from .clients.adapter import AdapterClient
from .config import settings
from .models import OrderStatus
from .services import alerts, aml, delivery

log = logging.getLogger("swap.x402")

X402_VERSION = 2


@dataclass(frozen=True)
class Asset:
    address: str
    name: str          # EIP-712 domain name of the token contract (read on-chain)
    version: str       # EIP-712 domain version
    decimals: int


# USDC per network. `name`/`version` must match the contract's EIP-712 domain or
# every buyer signature fails verification; both were read from the contracts
# (Base: "USD Coin"/"2", Base Sepolia: "USDC"/"2", 6 decimals).
ASSETS: dict[str, Asset] = {
    "eip155:8453": Asset("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "USD Coin", "2", 6),
    "eip155:84532": Asset("0x036CbD53842c5426634e7929541eC2318f3dCF7e", "USDC", "2", 6),
}

RESOURCE_PATH = "/x402/buy"
_SETTLE_PENDING_RETRIES = 3
_SETTLE_PENDING_DELAY = 2.0
# One settlement per order at a time (single process). Without it, two concurrent
# calls carrying the same payment could both settle: one wins on-chain, the other
# gets "nonce already used" and would expire the order the winner just paid.
_settle_locks: dict[int, asyncio.Lock] = {}   # one tiny lock per x402 order ever seen


class X402Error(Exception):
    """A refusal that is not "pay first" (bad input, sanctioned payer, out of
    service). `status` is the HTTP code for the REST entry point."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Outcome:
    """Result of one `buy()` call: either the payment terms (`required`, with an
    `error` reason when a payment was offered but rejected) or a paid `order`."""
    required: dict[str, Any] | None = None
    order: web.WebStatusResponse | None = None
    token: str | None = None
    settlement: dict[str, Any] = field(default_factory=dict)


def enabled() -> bool:
    return bool(settings.x402_enabled and settings.x402_pay_to
                and settings.x402_network in ASSETS)


def _asset() -> Asset:
    return ASSETS[settings.x402_network]


def _atomic(amount_usdc: float) -> str:
    return str(round(amount_usdc * 10 ** _asset().decimals))


def requirements(amount_usdc: float) -> dict[str, Any]:
    """Our payment terms for `amount_usdc` — the only copy we ever verify against."""
    a = _asset()
    return {
        "scheme": "exact",
        "network": settings.x402_network,
        "amount": _atomic(amount_usdc),
        "asset": a.address,
        "payTo": settings.x402_pay_to,
        "maxTimeoutSeconds": settings.x402_max_timeout_seconds,
        "extra": {"name": a.name, "version": a.version},
    }


def resource(amount_usdc: float, emc_address: str) -> dict[str, str]:
    emc = round(amount_usdc * settings.emc_per_usdt, 8)
    return {
        "url": f"{settings.public_url.rstrip('/')}{RESOURCE_PATH}",
        "description": f"Buy {emc:g} EMC for {amount_usdc:g} USDC, delivered to {emc_address}",
        "mimeType": "application/json",
    }


def payment_required(amount_usdc: float, emc_address: str,
                     error: str = "Payment required") -> dict[str, Any]:
    return {
        "x402Version": X402_VERSION,
        "error": error,
        "resource": resource(amount_usdc, emc_address),
        "accepts": [requirements(amount_usdc)],
    }


# --- facilitator -------------------------------------------------------------

class FacilitatorClient:
    """Thin client for a facilitator's `/verify` and `/settle` (x402 v2)."""

    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 timeout: float = 30.0) -> None:
        self.base_url = (base_url or settings.x402_facilitator_url).rstrip("/")
        key = settings.x402_facilitator_api_key if api_key is None else api_key
        self._headers = {"Authorization": f"Bearer {key}"} if key else {}
        self._timeout = timeout

    async def _post(self, path: str, payload: dict, reqs: dict) -> dict[str, Any]:
        body = {"x402Version": X402_VERSION, "paymentPayload": payload,
                "paymentRequirements": reqs}
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(f"{self.base_url}{path}", json=body,
                                     headers=self._headers)
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code >= 500 or not isinstance(data, dict) or not data:
            raise httpx.HTTPStatusError(
                f"facilitator {path} -> HTTP {resp.status_code}",
                request=resp.request, response=resp,
            )
        return data

    async def verify(self, payload: dict, reqs: dict) -> dict[str, Any]:
        return await self._post("/verify", payload, reqs)

    async def settle(self, payload: dict, reqs: dict) -> dict[str, Any]:
        return await self._post("/settle", payload, reqs)


# --- payload checks ----------------------------------------------------------

def _authorization(payment: dict) -> dict[str, Any]:
    try:
        auth = payment["payload"]["authorization"]
        for k in ("from", "to", "value", "validAfter", "validBefore", "nonce"):
            if not isinstance(auth[k], str) or not auth[k]:
                raise KeyError(k)
        if not isinstance(payment["payload"]["signature"], str):
            raise KeyError("signature")
    except (KeyError, TypeError):
        raise ValueError("malformed payment payload")
    return auth


def _mismatch(payment: dict, reqs: dict) -> str | None:
    """Why this payment does not pay OUR terms, or None if it does. Cheap local
    checks before the facilitator round-trip; the facilitator re-checks them."""
    if payment.get("x402Version") != X402_VERSION:
        return f"unsupported x402Version (expected {X402_VERSION})"
    accepted = payment.get("accepted") or {}
    for k in ("scheme", "network", "amount"):
        if str(accepted.get(k)) != str(reqs[k]):
            return f"accepted.{k} does not match the terms"
    for k in ("asset", "payTo"):
        if str(accepted.get(k, "")).lower() != reqs[k].lower():
            return f"accepted.{k} does not match the terms"
    auth = _authorization(payment)
    if auth["to"].lower() != reqs["payTo"].lower():
        return "authorization recipient does not match payTo"
    if auth["value"] != reqs["amount"]:
        return "authorization value does not match the amount"
    try:
        valid_before = int(auth["validBefore"])
    except ValueError:
        return "malformed validBefore"
    if valid_before <= int(time.time()) + 5:
        return "authorization expired"
    return None


# --- the paid call -----------------------------------------------------------

def _validate_input(amount_usdc: float, emc_address: str) -> str:
    if not enabled():
        raise X402Error("x402 payments are not enabled", status=503)
    if amount_usdc not in settings.x402_allowed_amounts:
        allowed = " or ".join(f"{a:g}" for a in settings.x402_allowed_amounts)
        raise X402Error(f"amount_usdc must be one of: {allowed} USDC")
    dest = (emc_address or "").strip()
    if not web._EMC_ADDR.match(dest):
        raise X402Error("invalid EMC address")
    return dest


async def buy(amount_usdc: float, emc_address: str, payment: dict | None, *,
              facilitator: FacilitatorClient | None = None,
              adapter: AdapterClient | None = None) -> Outcome:
    """One paid purchase. Returns terms (pay first / payment rejected) or the order.
    Raises X402Error for refusals that paying can't fix."""
    dest = _validate_input(amount_usdc, emc_address)
    if web._web_service is None:
        raise X402Error("service not ready", status=503)
    if payment is None:
        return Outcome(required=payment_required(amount_usdc, dest))

    reqs = requirements(amount_usdc)
    try:
        reason = _mismatch(payment, reqs)
    except ValueError as exc:
        reason = str(exc)
    if reason:
        return Outcome(required=payment_required(amount_usdc, dest, f"Payment invalid: {reason}"))
    auth = _authorization(payment)
    network, nonce, payer = settings.x402_network, auth["nonce"].lower(), auth["from"]
    fac = facilitator or FacilitatorClient()

    # Replay of a payment we already took: hand back its order (or resume settling).
    existing = await repository.find_x402_payment(network, nonce)
    if existing is not None:
        return await _resume(existing, amount_usdc, dest, payment, reqs, fac, adapter)

    hit = aml.screen_evm(payer)
    if not hit.clear:
        log.warning("x402: refused payer %s (%s)", payer, hit.source)
        raise X402Error("payment refused: payer address is on a sanctions list", status=403)

    emc_amount = round(amount_usdc * settings.emc_per_usdt, 8)
    try:
        await orders._check_reserve(emc_amount, adapter)
    except orders.ReserveError as exc:
        raise X402Error(str(exc), status=503)

    try:
        ver = await fac.verify(payment, reqs)
    except httpx.HTTPError as exc:
        log.warning("x402: facilitator verify unavailable: %s", type(exc).__name__)
        raise X402Error("payment facilitator unavailable; try again shortly", status=503)
    if not ver.get("isValid"):
        why = ver.get("invalidReason") or "rejected by facilitator"
        return Outcome(required=payment_required(amount_usdc, dest, f"Payment invalid: {why}"))

    try:
        order_id = await repository.insert_x402_order(
            service_id=web._web_service["id"], ref=f"x402:{network}:{nonce}",
            amount_usdt=amount_usdc, emc_amount=emc_amount, destination_emc=dest,
            expires_at=_expiry(auth), network=network, nonce=nonce, payer=payer,
            amount_atomic=reqs["amount"],
        )
    except sqlite3.IntegrityError:
        # Lost a race with a concurrent call carrying the same payment.
        existing = await repository.find_x402_payment(network, nonce)
        return await _resume(existing, amount_usdc, dest, payment, reqs, fac, adapter)
    await repository.record_aml_check(order_id=order_id, address=payer, result="clear",
                                      source=None)
    return await _settle_and_deliver(order_id, amount_usdc, dest, payment, reqs, fac, adapter)


def _expiry(auth: dict) -> str:
    """When an unsettled x402 order may be expired: after its authorization lapses."""
    ts = int(auth["validBefore"]) + 60
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _resume(payment_row, amount_usdc, dest, payment, reqs, fac, adapter) -> Outcome:
    order = await repository.get_order(payment_row["order_id"])
    if (order["destination_emc"] != dest
            or abs(order["amount_usdt"] - amount_usdc) > 1e-9):
        raise X402Error("this payment was already used for a different order", status=409)
    status = OrderStatus(order["status"])
    if status == OrderStatus.AWAITING_PAYMENT:
        return await _settle_and_deliver(order["id"], amount_usdc, dest, payment, reqs,
                                         fac, adapter)
    if status == OrderStatus.EXPIRED:
        # Its settlement was refused earlier; this nonce is burnt for us.
        return Outcome(required=payment_required(
            amount_usdc, dest, "Payment invalid: this authorization already failed to "
            "settle; sign a new payment"))
    return _paid_outcome(order, payment_row["tx_hash"])


async def _settle_and_deliver(order_id, amount_usdc, dest, payment, reqs, fac,
                              adapter) -> Outcome:
    async with _settle_locks.setdefault(order_id, asyncio.Lock()):
        order = await repository.get_order(order_id)
        if order["status"] != OrderStatus.AWAITING_PAYMENT:
            # Settled (or burnt) by the call we waited on: report what it did. _resume
            # only settles awaiting orders, so this never re-enters the lock.
            nonce = payment["payload"]["authorization"]["nonce"].lower()
            pay = await repository.find_x402_payment(settings.x402_network, nonce)
            return await _resume(pay, amount_usdc, dest, payment, reqs, fac, adapter)
        return await _settle_locked(order_id, amount_usdc, dest, payment, reqs, fac, adapter)


async def _settle_locked(order_id, amount_usdc, dest, payment, reqs, fac,
                         adapter) -> Outcome:
    nonce = payment["payload"]["authorization"]["nonce"].lower()
    pay = await repository.find_x402_payment(settings.x402_network, nonce)
    unfinished_before = bool(pay["settle_started"])   # an earlier settle left no result
    await repository.mark_x402_settle_started(order_id)  # committed before the call
    settle: dict[str, Any] = {}
    for attempt in range(_SETTLE_PENDING_RETRIES):
        try:
            settle = await fac.settle(payment, reqs)
        except httpx.HTTPError as exc:
            # Outcome unknown: the transfer may or may not be on-chain. Keep the order
            # awaiting so a replay of the same payment settles it again (allowed by
            # the spec), and tell the operator.
            log.error("x402: settle for order %s failed: %s", order_id, type(exc).__name__)
            await alerts.send(
                f"⚠️ x402 order #{order_id}: settlement outcome unknown "
                f"(facilitator error). Check {reqs['payTo']} on {reqs['network']}."
            )
            raise X402Error("payment settlement did not complete; retry the same "
                            "payment to finish it", status=502)
        if settle.get("errorReason") == "settlement_pending" and attempt + 1 < _SETTLE_PENDING_RETRIES:
            await asyncio.sleep(_SETTLE_PENDING_DELAY)
            continue
        break

    if not settle.get("success"):
        why = settle.get("errorReason") or "settlement failed"
        if settle.get("transaction"):
            # Broadcast but not confirmed as success: don't drop it silently.
            await repository.set_x402_tx_hash(order_id, settle["transaction"])
            await alerts.send(f"⚠️ x402 order #{order_id}: settlement {why}, "
                              f"tx {settle['transaction']}. Check before retrying.")
            raise X402Error(f"payment settlement pending ({why}); retry the same payment",
                            status=502)
        if unfinished_before:
            # An earlier settle may have gone through (its answer was lost), and then
            # this "failure" is just the spent nonce. Only the chain can tell: leave
            # the order for the operator instead of expiring a possibly paid order.
            await alerts.send(
                f"⚠️ x402 order #{order_id}: settle retry refused ({why}) after an "
                f"earlier settle with no recorded result. Check {reqs['payTo']} on {reqs['network']} "
                f"for a transfer from {pay['payer']}; if paid, deliver manually."
            )
            raise X402Error("payment state unclear; the operator has been notified "
                            f"(contact {settings.support_email})", status=502)
        await repository.update_status(order_id, OrderStatus.EXPIRED)
        return Outcome(required=payment_required(amount_usdc, dest, f"Settlement failed: {why}"))

    tx = settle.get("transaction") or ""
    await repository.set_x402_tx_hash(order_id, tx)
    await repository.update_status(order_id, OrderStatus.CONFIRMED)
    log.info("x402: order %s settled, tx %s", order_id, tx)

    own_adapter = adapter is None
    adapter = adapter or AdapterClient()
    try:
        row = await repository.get_order(order_id)
        txid = await delivery.deliver(order_id, adapter)
        await alerts.sale(row, txid)
    except delivery.DeliveryInProgress:
        pass
    except Exception:
        # Paid but not yet delivered: deliver_failed, the watcher retries it.
        log.exception("x402: inline delivery failed for order %s", order_id)
        await alerts.delivery_failed(order_id, 1, final=False)
    finally:
        if own_adapter:
            await adapter.aclose()
    return _paid_outcome(await repository.get_order(order_id), tx)


def _paid_outcome(order, tx_hash: str | None) -> Outcome:
    return Outcome(
        order=web._status_response(order),
        token=web._token_for(order["id"]),
        settlement={
            "success": True,
            "transaction": tx_hash or "",
            "network": settings.x402_network,
        },
    )


# --- HTTP transport (x402 v2) --------------------------------------------------
# Terms go out base64-JSON in PAYMENT-REQUIRED (and as the 402 body); the payment
# comes back base64-JSON in PAYMENT-SIGNATURE; the receipt rides PAYMENT-RESPONSE.

router = APIRouter()


class X402BuyRequest(BaseModel):
    amount_usdc: float = Field(..., description="USDC to pay; one of the x402 denominations")
    destination_emc_address: str = Field(..., max_length=100,
                                         description="EMC address to receive EMC")


def _b64(obj: dict) -> str:
    return base64.b64encode(json.dumps(obj, separators=(",", ":")).encode()).decode()


def _decode_payment(header: str | None) -> dict | None:
    if not header:
        return None
    try:
        data = json.loads(base64.b64decode(header, validate=True))
    except (binascii.Error, ValueError):
        raise X402Error("PAYMENT-SIGNATURE is not base64-encoded JSON")
    if not isinstance(data, dict):
        raise X402Error("PAYMENT-SIGNATURE must encode a JSON object")
    return data


@router.post(RESOURCE_PATH)
async def http_buy(body: X402BuyRequest, request: Request) -> JSONResponse:
    """Buy EMC with USDC over x402: 402 + terms without a payment, the order with it."""
    try:
        payment = _decode_payment(request.headers.get("payment-signature"))
        out = await buy(body.amount_usdc, body.destination_emc_address, payment)
    except X402Error as exc:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)
    if out.required is not None:
        return JSONResponse(out.required, status_code=402,
                            headers={"PAYMENT-REQUIRED": _b64(out.required)})
    return JSONResponse(
        {**out.order.model_dump(), "token": out.token},
        headers={"PAYMENT-RESPONSE": _b64(out.settlement)},
    )
