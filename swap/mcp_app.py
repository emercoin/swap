"""MCP exchanger surface — so an AI agent holding USDT buys EMC programmatically.

This mirrors the keyless public **web** channel (`swap/web.py`), not the keyed
service-to-service API: an agent wanting EMC at its own address needs no account,
no API key and no callback — exactly like a human on the web page. The agent calls
`buy_emc` (amount + its EMC address), gets a shared deposit address and an EXACT
amount to pay, then polls `get_order_status` by an opaque token until EMC arrives.

Backed by the same first-party "web" service row and `orders.buy_emc`, so it
inherits the global awaiting cap and reserve pre-flight; per-IP rate/concurrency
caps are reused from the web channel via the request's client IP. There is no
browser-style proof-of-work here (the caller is a program, not a page) — the
global cap and per-IP limits carry the anti-spam load.

Tool definitions follow TDQS (verb_noun names, when/when-not + named siblings in
each description, behavior hints in annotations, Pydantic return types for output
schemas), so the surface scores well for agent tool-selection.

Auth: none, by design — this is a public on-ramp ("pay for a service"), same as
the web page; we don't make a buyer register to hand us USDT.

Transport: mounted into the FastAPI app as Streamable HTTP at `/mcp` (see
`swap/main.py`); also runnable standalone over stdio: `python -m swap.mcp_app`.
"""
from __future__ import annotations

import inspect
import json
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError, version as _pkg_version
from typing import Annotated, Iterator

from fastapi import HTTPException
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent
from pydantic import Field
from starlette.routing import Route

from . import db, web, x402
from .config import settings
from .models import AmountUsdt
from .web import WebConfigResponse, WebOrderResponse, WebStatusResponse

# DNS-rebinding protection guards browser-driven localhost servers; here the edge
# (Caddy/Cloudflare) terminates and validates Host, and the audience is server-side
# agents, so it is off by default (toggle via SWAP_MCP_DNS_REBINDING_PROTECTION).
_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=settings.mcp_dns_rebinding_protection
)

try:
    _VERSION = _pkg_version("emercoin-swap")
except PackageNotFoundError:                       # running from a bare checkout
    _VERSION = ""

mcp = MCPServer(
    "swap",
    version=_VERSION,       # SDK 2.x no longer fills serverInfo.version on its own
    instructions=(
        "Buy EMC, no account needed. Two ways to pay: (1) USDC via x402 — call "
        "buy_emc_x402, pay the returned terms, retry with the payment; EMC is sent in "
        "the same call, no gas needed. (2) a plain transfer — buy_emc (network tron = "
        "USDT TRC20, base / ethereum = USDC, ethereum_usdt = USDT on Ethereum) returns a deposit address and an EXACT "
        "amount to send (one-way, no refunds), then poll "
        "get_order_status by token until 'notified'; cancel_order drops an unpaid order. "
        "get_swap_config lists rates, denominations and which ways are enabled."
    ),
)


def build_session_manager() -> None:
    """(Re)create `mcp.session_manager` with our transport settings. SDK 2.x takes the
    transport settings here rather than in the constructor, and a session manager can
    be `run()` only once — so a fresh app lifespan (e.g. each test client) needs a
    fresh one; the routes below look it up per request."""
    mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=_security,
    )


class _CurrentSessionManagerASGI:
    """ASGI endpoint that forwards to whatever `mcp.session_manager` is current."""

    async def __call__(self, scope, receive, send) -> None:
        await mcp.session_manager.handle_request(scope, receive, send)


def streamable_routes() -> list[Route]:
    """Routes serving the MCP Streamable HTTP endpoint at exactly `/mcp` and `/mcp/`.

    Registered directly on the main app's router (not `app.mount("/mcp", …)`): a
    prefix mount makes the canonical no-trailing-slash URL `/mcp` 307-redirect to
    `/mcp/` (and, with the Starlette wrapper, 405) — and several MCP clients (incl.
    MCP Inspector) POST to `/mcp` without the slash and don't follow the redirect, so
    they fail to connect. Two explicit routes pointing at the same bare ASGI handler
    make both forms return 200. The session manager is driven from the app lifespan."""
    build_session_manager()
    asgi = _CurrentSessionManagerASGI()
    return [Route(path, endpoint=asgi) for path in ("/mcp", "/mcp/")]


def tool(**kwargs):
    """Like `mcp.tool`, but derive the tool description from the function's docstring
    run through `inspect.cleandoc` — so the published description has no leading
    docstring indentation (cleaner for clients / TDQS) while the docstring stays the
    single source of truth in the source."""
    def decorate(fn):
        if "description" not in kwargs and fn.__doc__:
            kwargs["description"] = inspect.cleandoc(fn.__doc__)
        return mcp.tool(**kwargs)(fn)
    return decorate


# Param descriptions reused across tools (the token is the only handle to an order).
_TOKEN = Annotated[
    str,
    Field(description="opaque order handle returned by buy_emc; pass it back unchanged"),
]


@contextmanager
def _as_tool_error() -> Iterator[None]:
    """Translate the web layer's HTTPExceptions into MCP tool errors the agent can read.

    SDK 2.x shows the model only the text of a `ToolError`; any other exception is
    treated as a crash and reduced to a generic "Error executing tool …", which would
    hide the reason (bad token, per-IP cap, out of service) the agent needs to act."""
    try:
        yield
    except HTTPException as exc:
        raise ToolError(str(exc.detail)) from None


async def _ready() -> None:
    """Make sure the DB and the first-party web service exist (idempotent). The HTTP
    app does this at startup; this also covers the standalone stdio entrypoint."""
    await db.connect()
    if web._web_service is None:
        await web.ensure_web_service()


def _request(ctx: Context):
    """The underlying Starlette request (for the client IP), or None over stdio."""
    try:
        return ctx.request_context.request
    except (ValueError, AttributeError):
        return None


class _NoRequest:
    """Stand-in when there is no HTTP request (stdio): no IP, so per-IP caps no-op."""
    headers: dict = {}
    client = None


@tool(
    title="Get EMC swap limits and rate",
    annotations={"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False},
)
async def get_swap_config() -> WebConfigResponse:
    """Return the payment networks, denominations and fixed rate for buying EMC.
    `networks` lists every network buy_emc accepts (tron = USDT TRC20; base / ethereum
    = USDC; ethereum_usdt = USDT ERC20), each with its deposit address and the exact amounts it takes;
    `allowed_amounts` is the TRON set (fixed denominations, not a free range); `min_usdt`/`max_usdt` are its
    bounds and emc_per_usdt is the rate (EMC you receive = amount_usdt × emc_per_usdt).
    Call this first to choose a valid amount for buy_emc. Read-only — it neither creates
    nor changes an order. `support_email` is the operator contact for manual cases
    (e.g. an order on aml_hold or a late/mismatched payment)."""
    return WebConfigResponse(
        min_usdt=settings.min_usdt,
        max_usdt=settings.max_usdt,
        allowed_amounts=settings.allowed_amounts,
        emc_per_usdt=settings.emc_per_usdt,
        support_email=settings.support_email,
        x402=web.x402_config(),
        networks=web.networks_config(),
    )


@tool(
    title="Buy EMC with USDT (open an order)",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def buy_emc(
    ctx: Context,
    amount_usdt: AmountUsdt,
    destination_emc_address: Annotated[
        str, Field(description="your EMC address to receive EMC (legacy 'E…' or bech32 'em1…')")
    ],
    idempotency_key: Annotated[
        str,
        Field(default="", description="optional: a stable string you choose; retrying buy_emc "
              "with the same key + address + amount returns the SAME order instead of opening a "
              "new one (use it so a retry after a timeout doesn't create a duplicate)"),
    ] = "",
    network: web.Network = "tron",
) -> WebOrderResponse:
    """Open an order to buy EMC with USDT on TRON (default), USDC on Base / Ethereum or
    USDT on Ethereum (`network`) and get back the shared `deposit_address` plus the EXACT `amount_usdt`
    to send (in the returned `asset`). This does NOT move funds:
    you then transfer that exact figure (it is your order's matching tag) to the
    deposit address; on confirmed payment, EMC (amount_usdt × rate) is delivered to
    your address automatically. Keep the returned `token` and poll get_order_status
    until 'notified'; to abandon before paying, call cancel_order. One-way — a wrong
    amount cannot be matched and is NOT refunded. By default each call opens a NEW
    order; pass a stable `idempotency_key` to make retries return the same order. Use
    get_swap_config first to pick a valid amount."""
    await _ready()
    with _as_tool_error():
        return await web.create_public_order(
            amount_usdt,
            destination_emc_address,
            _request(ctx) or _NoRequest(),
            enforce_pow=False,
            idempotency_key=idempotency_key,
            network=network,
        )


@tool(
    title="Get EMC order status",
    annotations={"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False},
)
async def get_order_status(token: _TOKEN) -> WebStatusResponse:
    """Return the current status of a buy_emc order by its `token`: the status, the
    exact amount, the EMC amount and destination address, and the `emc_txid` once
    delivered. Use this to poll after buy_emc — status progresses awaiting_payment →
    confirmed → emc_delivered → notified (done). Read-only; to cancel an unpaid order
    use cancel_order instead."""
    await _ready()
    with _as_tool_error():
        return await web.web_order_status(token)


@tool(
    title="Cancel an unpaid EMC order",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
async def cancel_order(token: _TOKEN) -> WebStatusResponse:
    """Cancel a still-unpaid buy_emc order by its `token`, expiring it now and freeing
    its slot ahead of the TTL. Use this only before you pay; once a payment is in
    flight or confirmed it is too late and this errors. A payment sent after
    cancellation matches nothing and is NOT refunded. To only inspect an order without
    changing it, use get_order_status."""
    await _ready()
    with _as_tool_error():
        return await web.web_cancel_order(token)


@tool(
    title="Buy EMC with USDC via x402 (pay in the call)",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def buy_emc_x402(
    ctx: Context,
    amount_usdc: Annotated[
        float, Field(description="USDC to pay; one of get_swap_config.x402.allowed_amounts")
    ],
    destination_emc_address: Annotated[
        str, Field(description="your EMC address to receive EMC (legacy 'E…' or bech32 'em1…')")
    ],
) -> CallToolResult:
    """Buy EMC with USDC using the x402 payment protocol: payment travels inside the
    call, so EMC is delivered in the same call and you pay no gas. First call it
    without a payment: it returns isError with x402 PaymentRequired terms (network,
    USDC asset, amount in base units, payTo). Sign that payment (EIP-3009) with an
    x402 client and call again with the same arguments and the payment in
    _meta["x402/payment"]. On success you get the order (status, emc_amount,
    emc_txid once sent) and a `token` for get_order_status, with the settlement
    receipt in _meta["x402/payment-response"]. Retrying with the same payment returns
    the same order, never a second charge. One-way, no refunds. Use buy_emc instead to
    pay USDT on TRON; check get_swap_config first for amounts and availability."""
    await _ready()
    meta = ctx.request_context.meta or {}
    payment = meta.get("x402/payment") if isinstance(meta, dict) else None
    try:
        out = await x402.buy(amount_usdc, destination_emc_address, payment)
    except x402.X402Error as exc:
        raise ToolError(str(exc)) from None
    if out.required is not None:
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(out.required))],
            structured_content=out.required,
            is_error=True,
        )
    body = {**out.order.model_dump(), "token": out.token}
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(body))],
        structured_content=body,
        _meta={"x402/payment-response": out.settlement},
    )


if __name__ == "__main__":
    mcp.run()
