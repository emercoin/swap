"""EVM JSON-RPC client — the watcher's source of stablecoin deposits on EVM chains:
USDC on Base / Ethereum and USDT on Ethereum.

Plain JSON-RPC over httpx, no web3 dependency: we only need three calls.

- `eth_blockNumber` → head; a block is final enough once it is `confirmations` deep.
- `eth_getLogs` for the rail's token `Transfer(from, to, value)` with `to` = our deposit
  address, over a block window [from, to]. Public keyless endpoints cap the window
  (publicnode Ethereum treats ~10k blocks back as an archive query), so the caller
  scans in chunks from a persisted cursor.
- `eth_call` of the issuer's freeze list: Circle's `isBlacklisted(address)` on USDC,
  Tether's `isBlackListed(address)` on USDT (same check as on TRON).

A rail is one token on one chain: `ethereum` (USDC) and `ethereum_usdt` (USDT) share
the chain's RPC / confirmations but scan their own contract with their own cursor.

Verified against the live endpoints (read-only) on 2026-12-22.
"""
from __future__ import annotations

import asyncio

from dataclasses import dataclass

import httpx

from ..config import settings

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
CIRCLE_IS_BLACKLISTED = "0xfe575a87"   # keccak("isBlacklisted(address)")[:4] — USDC
TETHER_IS_BLACKLISTED = "0xe47d6060"   # keccak("isBlackListed(address)")[:4] — USDT


@dataclass(frozen=True)
class Chain:
    name: str              # rail name stored on orders: base | ethereum | ethereum_usdt
    chain_id: int
    token: str             # token contract (USDC and USDT are 6 decimals on these chains)
    label: str             # human chain name for pages / alerts
    block_seconds: int     # nominal block time (sizes the expiry grace)
    asset: str = "USDC"    # token symbol shown to the buyer
    network: str = ""      # settings prefix for rpc_url / confirmations; default = name
    blacklist_selector: str = CIRCLE_IS_BLACKLISTED
    blacklist_source: str = "circle"   # AML source recorded on a freeze-list hit

    @property
    def rpc_url(self) -> str:
        return getattr(settings, f"{self.network or self.name}_rpc_url")

    @property
    def confirmations(self) -> int:
        return getattr(settings, f"{self.network or self.name}_confirmations")


CHAINS: dict[str, Chain] = {
    "base": Chain("base", 8453, "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "Base", 2),
    "ethereum": Chain("ethereum", 1, "0xA0b86991c6218b36c1d19D4a2E9Eb0cE3606eB48",
                      "Ethereum", 12),
    "ethereum_usdt": Chain("ethereum_usdt", 1, "0xdAC17F958D2ee523a2206206994597C13D831ec7",
                           "Ethereum", 12, asset="USDT", network="ethereum",
                           blacklist_selector=TETHER_IS_BLACKLISTED, blacklist_source="tether"),
}
TOKEN_DECIMALS = 6


@dataclass
class Erc20Transfer:
    key: str               # "<chain>:<tx hash>:<log index>" — one row per transfer
    tx_hash: str
    from_address: str      # 0x…, lower-case
    amount: float          # token units (USDC / USDT)
    block: int


RETRY_STATUSES = {403, 408, 429, 500, 502, 503, 504}
RETRY_DELAYS = (1.0, 3.0)                       # seconds; a tick is 15 s


class RpcError(RuntimeError):
    pass


def _topic_address(addr: str) -> str:
    return "0x" + addr.lower().removeprefix("0x").rjust(64, "0")


def parse_logs(chain: str, logs: list[dict]) -> list[Erc20Transfer]:
    """Transfer logs → typed transfers. Pure (no I/O); skips malformed and removed
    (reorged-out) entries rather than failing the scan."""
    out = []
    for lg in logs:
        try:
            if lg.get("removed"):
                continue
            topics = lg["topics"]
            if len(topics) != 3 or topics[0].lower() != TRANSFER_TOPIC:
                continue
            raw = int(lg["data"], 16)
            tx = lg["transactionHash"].lower()
            out.append(Erc20Transfer(
                key=f"{chain}:{tx}:{int(lg['logIndex'], 16)}",
                tx_hash=tx,
                from_address="0x" + topics[1][-40:].lower(),
                amount=raw / 10 ** TOKEN_DECIMALS,
                block=int(lg["blockNumber"], 16),
            ))
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
    return out


class EvmClient:
    def __init__(self, chain: Chain, timeout: float = 20.0) -> None:
        self.chain = chain
        self._client = httpx.AsyncClient(timeout=timeout)
        self._id = 0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _call(self, method: str, params: list):
        # Free public RPCs throw the odd 403 / 429 / 5xx / reset. Retrying the same
        # provider is safe (reads only); a different provider is not used on purpose:
        # free ones cap eth_getLogs at ~100 blocks or rate-limit it, and mixing a
        # lagging node's head with another's logs could skip blocks.
        for attempt in range(len(RETRY_DELAYS) + 1):
            self._id += 1
            try:
                resp = await self._client.post(self.chain.rpc_url, json={
                    "jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
                if resp.status_code in RETRY_STATUSES and attempt < len(RETRY_DELAYS):
                    await asyncio.sleep(RETRY_DELAYS[attempt])
                    continue
                resp.raise_for_status()
                break
            except httpx.TransportError:
                if attempt == len(RETRY_DELAYS):
                    raise
                await asyncio.sleep(RETRY_DELAYS[attempt])
        body = resp.json()
        if "error" in body:
            raise RpcError(f"{self.chain.name} {method}: {body['error'].get('message')}")
        return body["result"]

    async def block_number(self) -> int:
        return int(await self._call("eth_blockNumber", []), 16)

    async def token_transfers_to(self, address: str, from_block: int,
                                 to_block: int) -> list[Erc20Transfer]:
        logs = await self._call("eth_getLogs", [{
            "address": self.chain.token,
            "fromBlock": hex(from_block),
            "toBlock": hex(to_block),
            "topics": [TRANSFER_TOPIC, None, _topic_address(address)],
        }])
        return parse_logs(self.chain.name, logs)

    async def is_blacklisted(self, address: str) -> bool:
        """The token issuer's live freeze list (Circle for USDC, Tether for USDT)."""
        data = self.chain.blacklist_selector + _topic_address(address)[2:]
        res = await self._call("eth_call", [{"to": self.chain.token, "data": data}, "latest"])
        return int(res, 16) != 0
