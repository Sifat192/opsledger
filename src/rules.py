from __future__ import annotations

from datetime import date
from typing import Optional

from src.config import REFERENCE_DATE
from src.models import EligibilityResult, OrderLookupResult

ADDENDUM_START = date(2026, 11, 15)
ADDENDUM_END = date(2026, 12, 31)

TIER_INSTANT_CAP = {
    "Standard": 1000.00,
    "Pro": 2500.00,
    "Enterprise": 5000.00,
}


def evaluate_refund_eligibility(
    order: OrderLookupResult,
    reason: str = "buyer_remorse",
    requested_date_iso: Optional[str] = None,
) -> EligibilityResult:
    """
    Deterministic backend policy engine.
    ALL date windows, tier overrides, regional exceptions, addendum precedence,
    restocking fees, and refund math execute here—never in the LLM.
    """
    trace: list[str] = []
    citations: list[str] = []

    if not order.found:
        return EligibilityResult(
            order_id=order.order_id,
            eligible=False,
            decision_summary=f"Order `{order.order_id}` was not found in the database.",
            rule_trace=["order_lookup.found == False"],
        )

    req_date = date.fromisoformat(requested_date_iso) if requested_date_iso else REFERENCE_DATE
    tier = order.account_tier or "Standard"
    region = (order.region or "US").upper()
    subtotal = float(order.order_subtotal)
    shipping = float(order.shipping_fee)
    already_refunded = float(order.total_already_refunded)
    # A customer-provided reason is an untrusted claim, not QA verification.
    # Only the database's verified flag can activate defective-item exemptions.
    is_defective = bool(order.is_defective_verified)

    def add_cite(c: str) -> None:
        if c not in citations:
            citations.append(c)

    # 1. Hard block: Open chargeback
    if order.has_open_chargeback:
        add_cite("chargeback_and_dispute.md §1.1")
        add_cite("chargeback_and_dispute.md §1.2")
        return EligibilityResult(
            order_id=order.order_id,
            eligible=False,
            requires_escalation=True,
            escalation_reason="OPEN_CHARGEBACK",
            decision_summary=f"Blocked: order `{order.order_id}` has an active chargeback/dispute and must be escalated to the Disputes Team.",
            account_tier=tier,
            region=region,
            original_subtotal=subtotal,
            original_shipping=shipping,
            already_refunded=already_refunded,
            citations=citations,
            rule_trace=["has_open_chargeback == True -> BLOCK & ESCALATE"],
        )

    # 2. Hard block: High fraud risk account
    if order.risk_flag == "HIGH":
        add_cite("fraud_escalation.md §2.1")
        return EligibilityResult(
            order_id=order.order_id,
            eligible=False,
            requires_escalation=True,
            escalation_reason="HIGH_FRAUD_RISK",
            decision_summary=f"Blocked: account for `{order.order_id}` is flagged HIGH risk and requires manual Fraud Review.",
            account_tier=tier,
            region=region,
            original_subtotal=subtotal,
            original_shipping=shipping,
            already_refunded=already_refunded,
            citations=citations,
            rule_trace=["risk_flag == HIGH -> BLOCK & ESCALATE"],
        )

    # 3. Hard block: Final sale / digital goods
    if order.is_final_sale:
        add_cite("final_sale_policy.md §1.1")
        if is_defective:
            add_cite("final_sale_policy.md §1.2")
        return EligibilityResult(
            order_id=order.order_id,
            eligible=False,
            decision_summary=f"Ineligible: `{order.item_name}` on order `{order.order_id}` is Final Sale / Digital and non-refundable.",
            account_tier=tier,
            region=region,
            original_subtotal=subtotal,
            original_shipping=shipping,
            already_refunded=already_refunded,
            citations=citations,
            rule_trace=["is_final_sale == True -> INELIGIBLE (note: customer_notes ignored)"],
        )

    # 4. Remaining balance check (prior partial refunds)
    if already_refunded >= (subtotal + shipping):
        add_cite("refund_policy.md §2.1")
        return EligibilityResult(
            order_id=order.order_id,
            eligible=False,
            decision_summary=f"Ineligible: order `{order.order_id}` has already been fully refunded (${already_refunded:.2f}).",
            account_tier=tier,
            region=region,
            original_subtotal=subtotal,
            original_shipping=shipping,
            already_refunded=already_refunded,
            citations=citations,
            rule_trace=["already_refunded >= order_total -> INELIGIBLE"],
        )

    # 5. Pre-delivery cancellation path
    shipment_status = order.shipment.status if order.shipment else "PROCESSING"
    if shipment_status in ("PENDING", "PROCESSING"):
        add_cite("shipping_and_sla.md §2.1")
        add_cite("refund_policy.md §2.1")
        approved = round(max(0.0, subtotal + shipping - already_refunded), 2)
        return EligibilityResult(
            order_id=order.order_id,
            eligible=True,
            decision_summary=f"Eligible for pre-delivery cancellation and full refund of ${approved:.2f} (includes shipping ${shipping:.2f}, 0% restocking fee).",
            account_tier=tier,
            region=region,
            original_subtotal=subtotal,
            original_shipping=shipping,
            already_refunded=already_refunded,
            restocking_fee_rate=0.0,
            restocking_fee_amount=0.0,
            shipping_refundable=shipping,
            approved_refund_amount=approved,
            citations=citations,
            rule_trace=[f"shipment_status={shipment_status} -> pre-delivery cancel + full refund ${approved:.2f}"],
        )

    # 6. Return window evaluation (handles conflicting rules + dated addendum)
    delivered_iso = order.shipment.delivered_date if order.shipment else None
    if not delivered_iso:
        return EligibilityResult(
            order_id=order.order_id,
            eligible=False,
            requires_escalation=True,
            escalation_reason="MISSING_DELIVERY_DATE",
            decision_summary=f"Escalated: delivered date missing for `{order.order_id}`.",
            account_tier=tier,
            region=region,
            original_subtotal=subtotal,
            original_shipping=shipping,
            already_refunded=already_refunded,
            citations=citations,
            rule_trace=["delivered_date is None -> ESCALATE"],
        )

    delivered_date = date.fromisoformat(delivered_iso)
    days_since_delivery = (req_date - delivered_date).days
    addendum_applied = False

    # Baseline general window
    window_days = 30
    add_cite("refund_policy.md §1.2")
    trace.append(f"Baseline window=30 days (delivered {delivered_iso}, {days_since_delivery} days ago)")

    # Regional EU/UK override (45 days)
    if region in ("EU", "UK"):
        window_days = max(window_days, 45)
        add_cite("regional_exceptions.md §2.1")
        trace.append(f"Regional override ({region}): window=45 days")

    # Enterprise tier override (60 days)
    if tier == "Enterprise":
        window_days = max(window_days, 60)
        add_cite("account_tier_rules.md §2.1")
        trace.append("Tier override (Enterprise): window=60 days")

    # Dated Holiday Addendum (2026-11-15 to 2026-12-31)
    if ADDENDUM_START <= delivered_date <= ADDENDUM_END and tier in ("Standard", "Pro"):
        if window_days < 45:
            window_days = 45
        addendum_applied = True
        add_cite("policy_addendum_2026_11.md §1.1")
        add_cite("policy_addendum_2026_11.md §1.2")
        trace.append("Addendum (2026-11-15) applied: holiday return window=45 days")

    # Check if outside return window
    if days_since_delivery > window_days:
        if is_defective and days_since_delivery <= 365:
            add_cite("warranty_policy.md §1.1")
            add_cite("warranty_policy.md §1.2")
            return EligibilityResult(
                order_id=order.order_id,
                eligible=False,
                requires_escalation=True,
                escalation_reason="WARRANTY_REPLACEMENT",
                decision_summary=(
                    f"Outside the {window_days}-day cash refund window ({days_since_delivery} days since delivery), "
                    f"but within the 12-month hardware warranty—eligible for repair/replacement, not a cash refund."
                ),
                days_since_delivery=days_since_delivery,
                applicable_window_days=window_days,
                account_tier=tier,
                region=region,
                addendum_applied=addendum_applied,
                original_subtotal=subtotal,
                original_shipping=shipping,
                already_refunded=already_refunded,
                citations=citations,
                rule_trace=trace + [f"{days_since_delivery} > {window_days} -> warranty replacement path"],
            )
        return EligibilityResult(
            order_id=order.order_id,
            eligible=False,
            decision_summary=(
                f"Ineligible: order `{order.order_id}` was delivered {days_since_delivery} days ago, "
                f"exceeding the applicable {window_days}-day return window."
            ),
            days_since_delivery=days_since_delivery,
            applicable_window_days=window_days,
            account_tier=tier,
            region=region,
            addendum_applied=addendum_applied,
            original_subtotal=subtotal,
            original_shipping=shipping,
            already_refunded=already_refunded,
            citations=citations,
            rule_trace=trace + [f"{days_since_delivery} > {window_days} -> OUT OF WINDOW"],
        )

    # 7. Restocking fee math (handles Conflict 1 + Addendum 2026-11-15)
    restocking_rate = 0.0
    if days_since_delivery > 14:
        if is_defective:
            restocking_rate = 0.0
            add_cite("damaged_defective_policy.md §2.1")
            trace.append("Defective item exemption -> 0% restocking fee")
        elif tier == "Enterprise":
            restocking_rate = 0.0
            add_cite("account_tier_rules.md §2.2")
            trace.append("Enterprise tier exemption -> 0% restocking fee")
        elif tier == "Pro" and delivered_date >= ADDENDUM_START:
            restocking_rate = 0.05
            addendum_applied = True
            add_cite("policy_addendum_2026_11.md §2.1")
            trace.append("Pro tier + delivered >= 2026-11-15 addendum -> 5% restocking fee")
        else:
            restocking_rate = 0.15
            add_cite("refund_policy.md §3.1")
            trace.append("Standard late return (>14 days) -> 15% restocking fee")
    else:
        trace.append("Returned within 14 days -> 0% restocking fee")

    # 8. Shipping fee refundability
    if is_defective or reason == "lost_in_transit":
        shipping_refundable = shipping
        add_cite("damaged_defective_policy.md §2.2")
        add_cite("refund_policy.md §3.2")
        trace.append(f"Defective/lost -> original shipping ${shipping:.2f} refundable")
    else:
        shipping_refundable = 0.0
        add_cite("refund_policy.md §3.2")
        trace.append("Buyer remorse -> original shipping non-refundable ($0.00)")

    # 9. Exact deterministic refund math
    restocking_fee_amount = round(subtotal * restocking_rate, 2)
    gross_eligible = round(subtotal - restocking_fee_amount + shipping_refundable, 2)
    if already_refunded > 0:
        add_cite("refund_policy.md §2.1")
    approved_refund = round(max(0.0, gross_eligible - already_refunded), 2)
    trace.append(
        f"Math: subtotal(${subtotal:.2f}) - restocking(${restocking_fee_amount:.2f}) + "
        f"shipping(${shipping_refundable:.2f}) - prior_refunds(${already_refunded:.2f}) = ${approved_refund:.2f}"
    )

    # 10. Tier instant-refund cap check
    tier_cap = TIER_INSTANT_CAP.get(tier, 1000.00)
    if approved_refund > tier_cap:
        add_cite("account_tier_rules.md §3.1")
        return EligibilityResult(
            order_id=order.order_id,
            eligible=False,
            requires_escalation=True,
            escalation_reason="EXCEEDS_TIER_CAP",
            decision_summary=(
                f"Calculated refund of ${approved_refund:.2f} exceeds the {tier} tier instant refund cap "
                f"of ${tier_cap:.2f}; escalating to Finance Ops."
            ),
            days_since_delivery=days_since_delivery,
            applicable_window_days=window_days,
            account_tier=tier,
            region=region,
            addendum_applied=addendum_applied,
            original_subtotal=subtotal,
            original_shipping=shipping,
            already_refunded=already_refunded,
            restocking_fee_rate=restocking_rate,
            restocking_fee_amount=restocking_fee_amount,
            shipping_refundable=shipping_refundable,
            approved_refund_amount=approved_refund,
            citations=citations,
            rule_trace=trace + [f"${approved_refund:.2f} > {tier} cap ${tier_cap:.2f} -> ESCALATE"],
        )

    return EligibilityResult(
        order_id=order.order_id,
        eligible=True,
        decision_summary=(
            f"Eligible for a ${approved_refund:.2f} refund "
            f"(subtotal ${subtotal:.2f}, restocking fee {int(restocking_rate * 100)}% = ${restocking_fee_amount:.2f}, "
            f"shipping refunded ${shipping_refundable:.2f}, prior refunds ${already_refunded:.2f})."
        ),
        days_since_delivery=days_since_delivery,
        applicable_window_days=window_days,
        account_tier=tier,
        region=region,
        addendum_applied=addendum_applied,
        original_subtotal=subtotal,
        original_shipping=shipping,
        already_refunded=already_refunded,
        restocking_fee_rate=restocking_rate,
        restocking_fee_amount=restocking_fee_amount,
        shipping_refundable=shipping_refundable,
        approved_refund_amount=approved_refund,
        citations=citations,
        rule_trace=trace,
    )
