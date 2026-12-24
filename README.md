# swap — EMC cashier (USDT / USDC → EMC)

A minimal cashier exposing one primitive. All business logic stays in the
calling services; swap knows nothing about NVS/DNS/subscriptions.

```
buy_emc(amount, destination_emc_address, network, ...)
  → collect an exact tagged amount on a shared deposit address
    (USDC on Base / Ethereum, or USDT on Ethereum / TRON)
  → on confirmation, deliver EMC (fixed rate ×10) to destination
  → notify the caller (SIGNED callback for keyed services; others poll)

buy_emc_x402(amount, destination_emc_address [, payment])     # x402 v2
  → no payment: return terms (USDC on Base, exact scheme)
  → with a signed EIP-3009 authorization: verify → settle → deliver EMC, same call
```

`destination` is opaque to swap: it can be a **service's** address (the service
then renders its own product on that EMC — the user only ever pays USDT and
never touches a wallet) or the **user's own** address (raw on-ramp).

## Use via MCP

An AI agent with USDC or USDT can buy EMC directly — **no account, no API key, no
callback**. swap exposes a keyless MCP exchanger over **Streamable HTTP** at:

```
https://swap.emercoin.com/mcp
```

Add it to a client:

```bash
# Claude Code
claude mcp add --transport http swap https://swap.emercoin.com/mcp
```

- **Claude Desktop** — Settings → Connectors → *Add custom connector* → the URL above.
- **MCP Inspector** — `npx @modelcontextprotocol/inspector` → Streamable HTTP → the URL.

Protocol: both the 2026-07-28 revision (stateless, no handshake) and the 2025-era
revisions (initialize handshake) are served on the same URL, so older clients keep working.

Tools:

| Tool | What it does |
|------|--------------|
| `get_swap_config` | enabled networks (token, deposit address, denominations), x402 terms, the fixed rate |
| `buy_emc_x402` | pay with **x402**: returns payment terms; retry with `_meta["x402/payment"]` → EMC delivered in the same call |
| `buy_emc` | open a plain-transfer order (`network`: tron / base / ethereum) → a deposit address + the **exact** amount to send (+ optional `idempotency_key`) |
| `get_order_status` | poll an order by its token until delivered |
| `cancel_order` | drop an unpaid order early |

Flows:

- **x402** (agents that can sign EVM): `buy_emc_x402(amount, your_emc_address)` → sign
  the returned USDC-on-Base authorization → call again with it in
  `_meta["x402/payment"]` → the facilitator settles (no gas for you), EMC is sent, the
  receipt comes back in `_meta["x402/payment-response"]`. 1, 5 or 10 USDC. The same
  over plain HTTP: `POST /x402/buy` (402 + `PAYMENT-REQUIRED` → `PAYMENT-SIGNATURE`).
- **Plain transfer**: `get_swap_config` → `buy_emc(amount, your_emc_address, network)`
  → send the **exact** returned amount on that network to the deposit address → poll
  `get_order_status` by token until `notified`. One-way, exact-amount, **no refunds**.
 The same primitive is also
available as keyed **REST** (for services, with a signed callback) and a keyless
**web** page at [swap.emercoin.com](https://swap.emercoin.com).

> **This server is not self-contained — use the hosted endpoint above.** Running an
> order needs deployed infrastructure: an Emercoin node + [adapter](#layout) (the EMC
> payout rail, `/wallet/send`), a TronGrid USDT watcher, a funded EMC reserve, and a
> configured TRON deposit address. An image built from this repo *in isolation* — e.g.
> by a registry/sandbox like **Glama** — is therefore an **introspection target only**:
> `tools/list` (for tool-definition quality scoring) works with zero config, but
> **execution tools like `buy_emc` cannot complete** without that backing infra (no
> deposit address → "deposit address not configured"; no adapter → reserve pre-flight
> fails). That's correct isolation, not a defect. To actually buy EMC, call the hosted
> `https://swap.emercoin.com/mcp`. The repo never ships the adapter key or any wallet
> secret — those live only on the deployed host.

## Locked decisions

| Topic | Decision |
|-------|----------|
| Rate | static **1 USDT = 1 USDC = 10 EMC** |
| Amounts | **fixed denominations per network**: TRON 5/10 USDT (below 5 TRON gas dominates), Base 1/5/10 USDC, Ethereum 1/5/10 USDC or USDT, x402 1/5/10 USDC. Validated against the exact set |
| Rails | **USDC on Base / Ethereum** and **USDT on Ethereum (ERC20)** by plain transfer; **USDT TRC20 (TRON)**; **x402** (USDC on Base, facilitator-settled) |
| Payment match | plain transfer: **one shared deposit address per chain family + unique per-order amount tag** (EVM tags never round — the address also receives x402). x402: the signed authorization's nonce |
| EMC delivery | via **emercoin adapter** `POST /wallet/send` (`X-Internal-Key`) |
| Callback signature | **HMAC-SHA256** over canonical body, per-service secret |
| KYC | none (amounts far below threshold) |
| AML | minimal but mandatory — OFAC SDN (TRON + EVM) + issuer freeze lists (Tether, Circle) |
| Terms | exact amount, single transfer, **one-way (no refunds)** — state in the offer |

## Layout

```
swap/
  config.py        env-driven settings (pydantic-settings)
  models.py        OrderStatus enum + request/response schemas
  states.py        order state machine (allowed transitions)
  schema.sql       DDL: services/orders/deposits/aml_checks/sweeps/callbacks
  db.py            SQLite connection + init
  repository.py    DB access layer
  auth.py          caller auth by API key
  orders.py        buy_emc business logic (shared by REST + MCP)
  main.py          FastAPI app (REST: POST /buy_emc, GET /order/{id})
  mcp_app.py       keyless MCP exchanger at /mcp (agent tools, mirrors /web)
  web.py           public keyless /web/* channel (raw on-ramp for humans)
  x402.py          x402 v2 rail: terms, verify → settle → deliver (MCP + POST /x402/buy)
  site/            static exchanger page + offer (index.html, oferta.html)
  clients/
    adapter.py     EMC delivery + balance via emercoin adapter
    trongrid.py    TRC20 deposit watcher source (TronGrid)
    evm.py         USDC (Base / Ethereum) + USDT (Ethereum) deposit source (JSON-RPC eth_getLogs)
  tron/
    hd.py          HD derivation of deposit addresses (BIP44, coin 195)
  services/
    aml.py         OFAC + Tether / Circle blacklist screening
    alerts.py      operator Telegram alerts (sales, stuck orders, low reserve)
    delivery.py    deliver EMC from reserve (idempotent)
    callback.py    signed callback notifier + retries
    watcher.py     background loop: deposits → confirm → AML → deliver → notify
    sweep.py       USDT consolidation from deposit addresses
```

## State machine

```
created → awaiting_payment → confirmed → emc_delivered → notified (done)
                                ↘ underpaid    (top-up or partial refund)
                                ↘ overpaid     (refund excess)
                                ↘ aml_hold     (sender blacklisted → manual)
                                ↘ deliver_failed (retry; else refund USDT)
expired — no payment before TTL
```

## Dev

```bash
uv sync --extra dev
cp .env.example .env          # fill secrets
uv run uvicorn swap.main:app --reload --port 8002
```

EMC delivery and the TRON watcher need the emercoin adapter and TronGrid creds;
for local end-to-end you can bring up the node+adapter from `emercoin_docker`
(`docker compose --profile dev up`). TRON parts are verified in a test
environment before they are wired into the watcher.

> **Schema changes:** `db.py` applies `schema.sql` with `CREATE ... IF NOT EXISTS`,
> which does not alter an existing table, so in-place upgrades live in
> `db._migrate` (runs first; each step checks before acting — e.g. the `orders.rail`
> column and the per-rail amount-tag index). Add a step there whenever a deployed
> table changes; for throwaway dev data, `rm swap.db` is still the quickest reset.

> Payment rails (2026-12-22): **x402** — verified end-to-end on Base Sepolia (real
> EIP-3009 signature, settled by the x402.org facilitator, replay → same order),
> live on Base mainnet via the PayAI facilitator. **USDC plain transfer** on Base /
> Ethereum (USDT on Ethereum added 2026-12-24, same scanner) — scanner verified against live public RPC; tags never round because the
> EVM deposit address is shared with x402. Operator Telegram alerts cover sales,
> stuck/held orders, unmatched payments and a low EMC reserve.

> Status: **full happy path verified live end-to-end** (+ 41 unit tests). On
> 2026-06-14 a real run took a TRC20 USDT deposit on TRON **Nile testnet** →
> `confirmed` → delivered real **EMC on Emercoin mainnet** (via the adapter
> `/wallet/send`) → **signed callback** verified by the receiver against the
> service's HMAC secret:
> `awaiting_payment → confirmed → emc_delivered → notified`.
> See `docs/TESTNET.md` for the runbook (`scripts/testnet/`).
>
> AML is live: OFAC SDN addresses (TRON) loaded into memory + refreshed, and a
> per-deposit live Tether `isBlackListed` check; a hit → `aml_hold` (no delivery).
>
> Payment matching: pivoted from a unique HD address per order to **one shared
> deposit address + a unique per-order amount tag** (matched by exact amount).
> This removes per-order sweeping and the fresh-address gas penalty; the trade-off
> is exact-amount, single-transfer payments (no auto under/overpaid). Collected
> USDT is moved to treasury / off-ramp manually at low volume.
> MCP exchanger: the keyless web on-ramp is also exposed as MCP tools (`buy_emc`,
> `get_order_status`, `cancel_order`, `get_swap_config`) over Streamable HTTP at `/mcp`, so
> an AI agent buys EMC with USDT directly — no key, no callback, same anti-spam as
> the web channel. No auth by design: it's a public "pay for a service" on-ramp,
> not an account. Tool definitions pass a pre-publication TDQS review (all tier A);
> see `docs/TDQS.md`.
>
> Deferred: USDT sweep / TRON tx signing (`services/sweep.py`, kept off the hot
> path).

## License

MIT — see [LICENSE](LICENSE).
