"""Env-driven settings. Prefix `SWAP_`; load from a gitignored `.env`.

All secrets (adapter internal key, TRON mnemonic, TronGrid key) live here and
must come from the environment — never hard-code or commit them.
"""
from __future__ import annotations

import math
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SWAP_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # storage
    db_path: str = "./swap.db"

    # emercoin adapter (EMC delivery via POST /wallet/send)
    adapter_url: str = "http://localhost:8001"
    adapter_internal_key: str = ""

    # TRON watcher source
    trongrid_url: str = "https://api.trongrid.io"
    trongrid_api_key: str = ""
    usdt_contract: str = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"  # mainnet USDT TRC20
    usdt_decimals: int = 6           # TRON USDT = 6 decimals (raw unit ÷ 10^6 = USDT)

    # Single shared deposit address shown to all buyers; payments are matched by
    # a unique per-order amount tag (not by address). Keep its key (e.g. mnemonic
    # index 0) so collected USDT can later be moved to treasury / off-ramp.
    deposit_address: str = ""
    tron_mnemonic: str = ""          # controls deposit_address / cold ops
    sweep_address: str = ""          # treasury target (manual, low-volume)

    # Payment-amount tagging: smallest unit is 1e-6 USDT (TRON USDT = 6 decimals).
    tag_step_units: int = 1          # micro-USDT increment per uniqueness bump
    tag_max_tries: int = 100000      # how many tags to probe before giving up

    # economics
    emc_per_usdt: float = 10.0
    min_usdt: float = 5.0     # below this the TRON gas eats the trade; see docs
    max_usdt: float = 10.0
    # Fixed denominations the buyer may choose (USDT). The web page renders these as
    # buttons; REST/MCP validate the input against this exact set (not a free range)
    # — the single source of allowed amounts across all surfaces. Keep within
    # [min_usdt, max_usdt]. Override e.g. SWAP_ALLOWED_AMOUNTS='[5,10]'.
    allowed_amounts: list[float] = [5.0, 10.0]

    # settlement
    confirmations_required: int = 19
    order_ttl_minutes: int = 30

    # Back-pressure: cap orders awaiting payment so order-creation spam can't
    # exhaust the amount-tag space / DB / expiry sweep (0 disables). Paid orders
    # aren't awaiting, so this never blocks a buyer who actually pays.
    max_awaiting_orders: int = 500

    # EMC reserve: refuse new orders we can't deliver (out-of-service when low).
    emc_reserve_check: bool = True
    emc_reserve_buffer: float = 0.0   # extra EMC kept above outstanding obligations
    delivery_max_retries: int = 5     # deliver_failed retries before manual handling

    # Reserve monitor: proactive balance log + low-reserve alert. The pre-flight
    # above is reactive (a buyer hits a 503 once the wallet is short); this logs the
    # hot-wallet EMC balance and outstanding obligations on a cadence and WARNs while
    # the available headroom is below the watermark, so the operator tops up before
    # going out of service. Default watermark ≈ 3 max-size orders of runway.
    reserve_monitor_enabled: bool = True
    reserve_monitor_interval_minutes: int = 15
    reserve_low_watermark: float = 300.0   # EMC; warn while available drops below this

    # Operator alerts (services/alerts.py): sales, stuck orders, unmatched payments,
    # low reserve → one Telegram chat. Off unless both token and chat id are set.
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_api_base: str = "https://api.telegram.org"

    # x402 rail (swap/x402.py): an agent pays USDC on an EVM chain by signing an
    # EIP-3009 authorization; a facilitator settles it on-chain (and pays the gas),
    # funds go straight to `x402_pay_to`. Off unless enabled AND pay_to is set.
    x402_enabled: bool = False
    x402_pay_to: str = ""                          # our EVM address (treasury)
    x402_network: str = "eip155:8453"              # CAIP-2; Base mainnet (84532 = Sepolia)
    x402_facilitator_url: str = "https://facilitator.payai.network"
    x402_facilitator_api_key: str = ""             # sent as Bearer when set (e.g. CDP)
    # USDC needs no gas from the buyer here, so 1 is viable (unlike TRON's floor of 5).
    x402_allowed_amounts: list[float] = [1.0, 5.0, 10.0]
    x402_max_timeout_seconds: int = 300            # how long a signed authorization may wait
    public_url: str = "https://swap.emercoin.com"  # names the paid resource in 402 terms

    # Plain EVM transfer rails (clients/evm.py + watcher): a human sends USDC / USDT on an EVM
    # chain to the shared `evm_deposit_address`; payments are matched by amount tag like
    # TRON. Tags are NEVER the round figure (always +1 micro-USDC or more), so a round
    # x402 settlement or a round transfer to the same address can't match an order.
    # Off unless enabled AND the address is set.
    evm_enabled: bool = False
    evm_deposit_address: str = ""                  # may equal x402_pay_to (shared treasury)
    # Rails, not chains: `ethereum` = USDC on Ethereum, `ethereum_usdt` = USDT on
    # Ethereum (same chain, RPC and deposit address; its own token and amount tags).
    evm_networks: list[str] = ["base", "ethereum", "ethereum_usdt"]
    # The buyer pays gas in ETH: fractions of a cent on Base; on Ethereum ~1 cent at
    # 0.1 gwei (Dec 2026) but it can spike — drop 1 here if L1 gas makes it absurd.
    evm_allowed_amounts: dict[str, list[float]] = {
        "base": [1.0, 5.0, 10.0],
        "ethereum": [1.0, 5.0, 10.0],
        "ethereum_usdt": [1.0, 5.0, 10.0],
    }
    # mainnet.base.org rate-limits eth_getLogs; publicnode serves recent ranges keyless.
    base_rpc_url: str = "https://base-rpc.publicnode.com"
    base_confirmations: int = 30                   # 2 s blocks → ~1 min
    ethereum_rpc_url: str = "https://ethereum-rpc.publicnode.com"
    ethereum_confirmations: int = 12               # 12 s blocks → ~2.5 min
    evm_scan_chunk_blocks: int = 1000              # eth_getLogs window per request

    # callbacks
    callback_max_retries: int = 6

    # public web channel (raw on-ramp for humans): a first-party "web" service
    # the browser drives without holding any key. The service-to-service API
    # (X-API-Key + callback) stays the primary interface; this only adds a public
    # surface. Orders created here carry no callback_url (the page polls instead).
    web_channel_enabled: bool = True
    web_service_name: str = "web"          # first-party service row driving /web
    web_rate_per_min: int = 6              # max order creations per client IP / min
    web_max_concurrent_per_ip: int = 5     # max orders one IP can hold open at once
    #                                        (approximated over the order-TTL window)
    # Proof-of-work on public order creation — defense-in-depth vs distributed
    # floods that beat IP limits (a botnet). The browser must solve a hashcash
    # challenge from GET /web/challenge before POST /web/order is accepted, so each
    # order costs ~2^bits hashes. Tune bits down if mobile clients are too slow.
    web_pow_enabled: bool = True
    web_pow_bits: int = 20                 # required leading zero bits (~2^bits hashes)
    web_pow_ttl_seconds: int = 300         # how long an issued challenge stays valid
    serve_static: bool = False             # serve swap/site/ from the app (local dev;
    #                                        in prod Caddy serves the static corpus)

    # Operator contact surfaced to humans (page footer + problem-status prompts) and
    # to agents (get_swap_config). The only feedback channel for manual cases —
    # aml_hold / expired / a late or mismatched payment — so keep it monitored.
    support_email: str = "swap.support@emercoin.com"

    # Public stats digest (/stats.html + GET /web/stats): proof-of-reserves style
    # transparency page. The endpoint is keyless and public, so a short TTL cache
    # shields the adapter + TronGrid from being hammered on every page hit.
    stats_cache_ttl_seconds: int = 60

    # MCP exchanger surface: the keyless web on-ramp re-exposed as agent tools
    # (buy_emc / order_status / cancel_order / swap_config), mounted at /mcp over
    # Streamable HTTP. Shares the web channel's anti-spam (global cap + per-IP).
    mcp_enabled: bool = True
    # DNS-rebinding protection is for browser-driven localhost servers; here the
    # edge (Caddy/CF) validates Host and callers are server-side agents, so off.
    mcp_dns_rebinding_protection: bool = False

    # AML
    # OFAC sanctioned TRON addresses (per-chain list auto-built from the OFAC SDN).
    aml_ofac_url: str = (
        "https://raw.githubusercontent.com/0xB10C/"
        "ofac-sanctioned-digital-currency-addresses/lists/sanctioned_addresses_TRX.txt"
    )
    # Same OFAC source, EVM list: screens x402 payers (an Ethereum address is the
    # same address on Base and every other EVM chain).
    aml_ofac_evm_url: str = (
        "https://raw.githubusercontent.com/0xB10C/"
        "ofac-sanctioned-digital-currency-addresses/lists/sanctioned_addresses_ETH.txt"
    )
    aml_tether_check: bool = True        # live USDT.isBlackListed() per deposit
    aml_refresh_hours: int = 6           # how often to reload the OFAC list


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()


def validate_amount_usdt(amount: float) -> float:
    """Boundary guard for the buy amount, shared by REST/MCP/web (wired as a pydantic
    `AfterValidator` on each input) and re-checked in `orders.buy_emc`. Rejects
    non-finite values (NaN/inf) and anything that isn't one of the configured fixed
    denominations, raising `ValueError` with a human message — surfaced to the caller
    as the error text. Returns the value unchanged so it can sit in an `Annotated`
    type. Keeps malformed input out of the order algorithm instead of silently
    coercing it (e.g. an over-precise figure rounded behind the caller's back)."""
    if not math.isfinite(amount):
        raise ValueError("amount_usdt must be a finite number")
    every = set(settings.allowed_amounts)
    if settings.evm_enabled:
        for net in settings.evm_networks:
            every.update(settings.evm_allowed_amounts.get(net, []))
    if amount not in every:
        allowed = " or ".join(f"{a:g}" for a in sorted(every))
        raise ValueError(f"amount_usdt must be one of: {allowed}")
    return amount


def amounts_for(network: str) -> list[float]:
    """The denominations a given payment network accepts ('tron' or an EVM rail)."""
    if network == "tron":
        return list(settings.allowed_amounts)
    return list(settings.evm_allowed_amounts.get(network, []))


def validate_amount_for(network: str, amount: float) -> float:
    """Exact per-network check behind the boundary guard above (which only knows the
    union of all networks' denominations)."""
    validate_amount_usdt(amount)
    allowed = amounts_for(network)
    if amount not in allowed:
        nice = " or ".join(f"{a:g}" for a in allowed)
        raise ValueError(f"on {network} amount must be one of: {nice}")
    return amount
