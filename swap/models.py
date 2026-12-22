"""Order status enum + API request/response schemas.

The status set is small thanks to the fixed rate: no requote / quote_expired,
and no fulfill_failed (service-level fulfillment is not swap's concern).
"""
from __future__ import annotations

from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field

from .config import validate_amount_usdt

# USDT amount accepted on order creation: a positive float that must be one of the
# fixed denominations (validated against settings.allowed_amounts). Shared by the
# REST + web request models and the MCP tool param so all three reject the same way.
AmountUsdt = Annotated[
    float,
    Field(gt=0, description="amount to pay (USDT on tron, USDC on EVM networks); must be "
          "one of the denominations get_swap_config lists for the chosen network"),
    AfterValidator(validate_amount_usdt),
]


class OrderStatus(StrEnum):
    CREATED = "created"
    AWAITING_PAYMENT = "awaiting_payment"
    CONFIRMED = "confirmed"            # USDT seen + enough confirmations + AML clear
    EMC_DELIVERED = "emc_delivered"    # EMC sent to destination (emc_txid known)
    NOTIFIED = "notified"              # signed callback acknowledged (terminal/done)
    UNDERPAID = "underpaid"            # paid < amount → top-up or partial refund
    OVERPAID = "overpaid"             # paid > amount → refund excess
    AML_HOLD = "aml_hold"             # sender on blacklist → manual review
    DELIVER_FAILED = "deliver_failed"  # EMC send failed → retry, else refund USDT
    EXPIRED = "expired"               # no payment before TTL


# --- API contract (REST + MCP share these) ---------------------------------

class BuyEmcRequest(BaseModel):
    amount_usdt: AmountUsdt
    destination_emc_address: str = Field(..., description="where EMC is delivered")
    callback_url: str = Field(..., description="signed POST lands here when paid")
    ref: str = Field(..., description="caller's invoice id — idempotency key")


class BuyEmcResponse(BaseModel):
    order_id: int
    deposit_address: str = Field(..., description="shared address to send the payment to")
    network: str = Field("tron", description="payment network: tron | base | ethereum")
    asset: str = Field("USDT", description="token to send: USDT on tron, USDC on EVM")
    amount_usdt: float
    emc_amount: float
    status: OrderStatus
    expires_at: str


class OrderResponse(BaseModel):
    order_id: int
    ref: str
    status: OrderStatus
    amount_usdt: float
    emc_amount: float
    destination_emc_address: str
    deposit_address: str
    emc_txid: str | None = None
    expires_at: str
    created_at: str
    updated_at: str
