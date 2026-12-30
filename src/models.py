from __future__ import annotations

from typing import Any, Literal, Optional
from pydantic import BaseModel, Field


class PolicyChunk(BaseModel):
    chunk_id: str
    doc_id: str
    title: str
    section: str
    text: str
    score: float = 0.0
    method: str = "hybrid"


class OrderLookupInput(BaseModel):
    order_id: str = Field(..., min_length=3, description="Exact order identifier, e.g., ORD-1001")


class RefundRecord(BaseModel):
    refund_id: str
    order_id: str
    amount: float
    restocking_fee: float
    shipping_refunded: float
    reason: str
    status: str
    idempotency_key: str
    created_at: str


class ShipmentRecord(BaseModel):
    shipment_id: str
    order_id: str
    carrier: str
    tracking_number: str
    status: str
    shipped_date: Optional[str] = None
    delivered_date: Optional[str] = None


class OrderLookupResult(BaseModel):
    found: bool
    order_id: str
    account_id: Optional[str] = None
    customer_name: Optional[str] = None
    account_tier: Optional[Literal["Standard", "Pro", "Enterprise"]] = None
    risk_flag: Optional[Literal["LOW", "MEDIUM", "HIGH"]] = None
    item_name: Optional[str] = None
    item_category: Optional[str] = None
    is_final_sale: bool = False
    is_defective_verified: bool = False
    has_open_chargeback: bool = False
    region: Optional[str] = None
    order_date: Optional[str] = None
    order_subtotal: float = 0.0
    shipping_fee: float = 0.0
    order_total: float = 0.0
    customer_notes_untrusted: str = ""
    injection_detected: bool = False
    shipment: Optional[ShipmentRecord] = None
    past_refunds: list[RefundRecord] = Field(default_factory=list)
    total_already_refunded: float = 0.0
    remaining_refundable_total: float = 0.0
    error: Optional[str] = None


class EligibilityInput(BaseModel):
    order_id: str = Field(..., min_length=3)
    reason: Literal["buyer_remorse", "defective", "lost_in_transit", "cancel_before_delivery"] = "buyer_remorse"
    requested_date: Optional[str] = Field(default=None, description="ISO date YYYY-MM-DD; defaults to REFERENCE_DATE")


class EligibilityResult(BaseModel):
    order_id: str
    eligible: bool
    requires_escalation: bool = False
    escalation_reason: Optional[str] = None
    decision_summary: str
    days_since_delivery: Optional[int] = None
    applicable_window_days: Optional[int] = None
    account_tier: Optional[str] = None
    region: Optional[str] = None
    addendum_applied: bool = False
    original_subtotal: float = 0.0
    original_shipping: float = 0.0
    already_refunded: float = 0.0
    restocking_fee_rate: float = 0.0
    restocking_fee_amount: float = 0.0
    shipping_refundable: float = 0.0
    approved_refund_amount: float = 0.0
    citations: list[str] = Field(default_factory=list)
    rule_trace: list[str] = Field(default_factory=list)


class RefundExecutionInput(BaseModel):
    order_id: str = Field(..., min_length=3)
    amount: float = Field(..., gt=0)
    restocking_fee: float = Field(default=0.0, ge=0)
    shipping_refunded: float = Field(default=0.0, ge=0)
    reason: str
    idempotency_key: str = Field(..., min_length=6)
    approved_by_human: bool = False
    chaos_mode: bool = False


class RefundExecutionResult(BaseModel):
    status: Literal["REFUNDED", "DUPLICATE_IGNORED", "APPROVAL_REQUIRED", "FAILED_RETRYABLE", "COMPENSATED_ESCALATED", "ESCALATED"]
    order_id: str
    refund_id: Optional[str] = None
    idempotency_key: str
    amount: float = 0.0
    attempts: int = 0
    shipment_cancelled: bool = False
    shipment_compensated: bool = False
    message: str
    retries_log: list[str] = Field(default_factory=list)


class TraceEvent(BaseModel):
    step: int
    kind: Literal["guardrail", "retrieval", "tool_call", "tool_result", "retry", "approval", "llm", "grounding"]
    name: str
    latency_ms: float = 0.0
    data: dict[str, Any] = Field(default_factory=dict)


class PendingApproval(BaseModel):
    action_type: Literal["execute_refund"] = "execute_refund"
    order_id: str
    item_name: str
    customer_name: str
    account_tier: str
    reason: str
    original_subtotal: float
    restocking_fee_rate: float
    restocking_fee_amount: float
    shipping_refundable: float
    already_refunded: float
    approved_refund_amount: float
    idempotency_key: str
    citations: list[str] = Field(default_factory=list)


class ConversationState(BaseModel):
    active_order_id: Optional[str] = None
    active_reason: Optional[str] = None
    pending_approval: Optional[PendingApproval] = None
    turn_count: int = 0


class AgentResponse(BaseModel):
    reply: str
    abstained: bool = False
    escalated: bool = False
    injection_blocked: bool = False
    citations: list[str] = Field(default_factory=list)
    retrieved_chunks: list[PolicyChunk] = Field(default_factory=list)
    pending_approval: Optional[PendingApproval] = None
    grounding_passed: bool = True
    grounding_warnings: list[str] = Field(default_factory=list)
    trace: list[TraceEvent] = Field(default_factory=list)
    state: ConversationState = Field(default_factory=ConversationState)
