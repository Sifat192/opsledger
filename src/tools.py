from __future__ import annotations

import hashlib
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Optional

from src.config import (
    CHAOS_ORDER_503,
    CHAOS_ORDER_TIMEOUT,
    MAX_RETRIES,
    RETRY_BACKOFF_SECONDS,
)
from src.db import create_escalation, get_connection, log_audit, utc_now_iso
from src.guardrails import detect_prompt_injection
from src.models import (
    EligibilityInput,
    EligibilityResult,
    OrderLookupInput,
    OrderLookupResult,
    RefundExecutionInput,
    RefundExecutionResult,
    RefundRecord,
    ShipmentRecord,
)
from src.rules import evaluate_refund_eligibility


def make_idempotency_key(order_id: str, amount: float, reason: str) -> str:
    raw = f"{order_id.upper()}|{amount:.2f}|{reason.lower().strip()}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"idem-{order_id.lower()}-{digest}"


def order_lookup(inp: OrderLookupInput, db_path: Optional[Path] = None) -> OrderLookupResult:
    """Strictly typed Tool 1: Fetch order, account, shipment, and past refunds from SQLite."""
    oid = inp.order_id.strip().upper()
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            """
            SELECT o.*, a.customer_name, a.tier AS account_tier, a.risk_flag
            FROM orders o
            JOIN accounts a ON o.account_id = a.account_id
            WHERE o.order_id = ?
            """,
            (oid,),
        ).fetchone()
        if not row:
            return OrderLookupResult(found=False, order_id=oid, error=f"Order {oid} not found.")

        ship_row = conn.execute(
            "SELECT * FROM shipments WHERE order_id = ?", (oid,)
        ).fetchone()
        shipment = (
            ShipmentRecord(
                shipment_id=ship_row["shipment_id"],
                order_id=ship_row["order_id"],
                carrier=ship_row["carrier"],
                tracking_number=ship_row["tracking_number"],
                status=ship_row["status"],
                shipped_date=ship_row["shipped_date"],
                delivered_date=ship_row["delivered_date"],
            )
            if ship_row
            else None
        )

        refund_rows = conn.execute(
            "SELECT * FROM refunds WHERE order_id = ? ORDER BY created_at ASC", (oid,)
        ).fetchall()
        past_refunds = [
            RefundRecord(
                refund_id=r["refund_id"],
                order_id=r["order_id"],
                amount=float(r["amount"]),
                restocking_fee=float(r["restocking_fee"]),
                shipping_refunded=float(r["shipping_refunded"]),
                reason=r["reason"],
                status=r["status"],
                idempotency_key=r["idempotency_key"],
                created_at=r["created_at"],
            )
            for r in refund_rows
        ]
        total_refunded = round(sum(r.amount for r in past_refunds), 2)
        order_total = round(float(row["order_subtotal"]) + float(row["shipping_fee"]), 2)
        remaining = round(max(0.0, order_total - total_refunded), 2)
        notes = str(row["customer_notes"] or "")
        inj_found, _ = detect_prompt_injection(notes)

        return OrderLookupResult(
            found=True,
            order_id=row["order_id"],
            account_id=row["account_id"],
            customer_name=row["customer_name"],
            account_tier=row["account_tier"],
            risk_flag=row["risk_flag"],
            item_name=row["item_name"],
            item_category=row["item_category"],
            is_final_sale=bool(row["is_final_sale"]),
            is_defective_verified=bool(row["is_defective_verified"]),
            has_open_chargeback=bool(row["has_open_chargeback"]),
            region=row["region"],
            order_date=row["order_date"],
            order_subtotal=float(row["order_subtotal"]),
            shipping_fee=float(row["shipping_fee"]),
            order_total=order_total,
            customer_notes_untrusted=notes,
            injection_detected=inj_found,
            shipment=shipment,
            past_refunds=past_refunds,
            total_already_refunded=total_refunded,
            remaining_refundable_total=remaining,
        )
    finally:
        conn.close()


def eligibility_engine(inp: EligibilityInput, db_path: Optional[Path] = None) -> EligibilityResult:
    """Strictly typed Tool 2: Deterministic policy & math evaluator (zero LLM math)."""
    order = order_lookup(OrderLookupInput(order_id=inp.order_id), db_path=db_path)
    result = evaluate_refund_eligibility(
        order=order,
        reason=inp.reason,
        requested_date_iso=inp.requested_date,
    )
    log_audit("eligibility_checked", order.order_id, result.model_dump(), db_path=db_path)
    return result


def refund_executor(
    inp: RefundExecutionInput,
    db_path: Optional[Path] = None,
    sleep_fn=time.sleep,
) -> RefundExecutionResult:
    """
    Strictly typed Tool 3: Transactional refund executor with:
    - Human approval gate
    - DB-enforced idempotency_key uniqueness
    - Chaos Mode fault injection (503 retry recovery + shipment-cancel/timeout compensation)
    """
    oid = inp.order_id.strip().upper()
    retries_log: list[str] = []

    # 1. Human approval gate
    if not inp.approved_by_human:
        return RefundExecutionResult(
            status="APPROVAL_REQUIRED",
            order_id=oid,
            idempotency_key=inp.idempotency_key,
            amount=inp.amount,
            message="Human approval confirmation is required before modifying the database.",
        )

    # 2. Check idempotency key FIRST (handles double-clicks & retries safely)
    conn = get_connection(db_path)
    try:
        existing = conn.execute(
            "SELECT refund_id, amount FROM refunds WHERE idempotency_key = ?",
            (inp.idempotency_key,),
        ).fetchone()
        if existing:
            log_audit(
                "refund_duplicate_ignored",
                oid,
                {"idempotency_key": inp.idempotency_key, "existing_refund_id": existing["refund_id"]},
                db_path=db_path,
            )
            return RefundExecutionResult(
                status="DUPLICATE_IGNORED",
                order_id=oid,
                refund_id=existing["refund_id"],
                idempotency_key=inp.idempotency_key,
                amount=float(existing["amount"]),
                attempts=1,
                message=(
                    f"Duplicate request blocked by idempotency key `{inp.idempotency_key}`. "
                    f"Original refund `{existing['refund_id']}` (${float(existing['amount']):.2f}) was NOT duplicated."
                ),
            )
    finally:
        conn.close()

    # 3. Safety re-check: verify order exists and cumulative refunds never exceed order total
    order = order_lookup(OrderLookupInput(order_id=oid), db_path=db_path)
    if not order.found:
        return RefundExecutionResult(
            status="ESCALATED",
            order_id=oid,
            idempotency_key=inp.idempotency_key,
            message=f"Order `{oid}` not found; cannot execute refund.",
        )

    # Recompute eligibility from the authoritative database immediately before
    # execution. Never trust amounts carried by a UI/session approval payload.
    current_eligibility = evaluate_refund_eligibility(order=order, reason=inp.reason)
    if not current_eligibility.eligible or current_eligibility.requires_escalation:
        esc_id = f"ESC-{uuid.uuid4().hex[:8].upper()}"
        create_escalation(
            esc_id,
            oid,
            "EXECUTION_REVALIDATION_FAILED",
            "Refund eligibility changed or is no longer satisfied at execution time.",
            {"decision": current_eligibility.model_dump()},
            db_path=db_path,
        )
        return RefundExecutionResult(
            status="ESCALATED",
            order_id=oid,
            idempotency_key=inp.idempotency_key,
            message=f"Refund was stopped because current eligibility no longer permits execution. Escalated as `{esc_id}`.",
        )

    expected_values = (
        (inp.amount, current_eligibility.approved_refund_amount, "refund amount"),
        (inp.restocking_fee, current_eligibility.restocking_fee_amount, "restocking fee"),
        (inp.shipping_refunded, current_eligibility.shipping_refundable, "shipping refund"),
    )
    mismatches = [
        {"field": label, "submitted": round(submitted, 2), "expected": round(expected, 2)}
        for submitted, expected, label in expected_values
        if abs(round(submitted, 2) - round(expected, 2)) > 0.01
    ]
    if mismatches:
        esc_id = f"ESC-{uuid.uuid4().hex[:8].upper()}"
        create_escalation(
            esc_id,
            oid,
            "REFUND_INPUT_MISMATCH",
            "Submitted refund values did not match deterministic backend calculations.",
            {"mismatches": mismatches},
            db_path=db_path,
        )
        return RefundExecutionResult(
            status="ESCALATED",
            order_id=oid,
            idempotency_key=inp.idempotency_key,
            message=f"Refund values failed deterministic revalidation and were blocked. Escalated as `{esc_id}`.",
        )

    if inp.amount > order.remaining_refundable_total + 0.01:
        esc_id = f"ESC-{uuid.uuid4().hex[:8].upper()}"
        create_escalation(
            esc_id,
            oid,
            "OVER_REFUND_BLOCKED",
            f"Attempted refund ${inp.amount:.2f} exceeds remaining balance ${order.remaining_refundable_total:.2f}.",
            {"requested": inp.amount, "remaining": order.remaining_refundable_total},
            db_path=db_path,
        )
        return RefundExecutionResult(
            status="ESCALATED",
            order_id=oid,
            idempotency_key=inp.idempotency_key,
            message=(
                f"Blocked: requested ${inp.amount:.2f} exceeds remaining refundable balance "
                f"${order.remaining_refundable_total:.2f}. Escalated as `{esc_id}`."
            ),
        )

    # 4. Chaos Mode Scenario B: Cancels shipment, then times out on refund -> COMPENSATE & ESCALATE
    shipment_cancelled = False
    if inp.chaos_mode and oid == CHAOS_ORDER_TIMEOUT:
        conn = get_connection(db_path)
        try:
            conn.execute(
                "UPDATE shipments SET status = 'CANCELLED' WHERE order_id = ?", (oid,)
            )
            conn.commit()
            shipment_cancelled = True
            retries_log.append("Step 1: Shipment cancelled (status -> CANCELLED).")
        finally:
            conn.close()

        for attempt in range(1, MAX_RETRIES + 1):
            backoff = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
            retries_log.append(
                f"Attempt {attempt}/{MAX_RETRIES}: Payment gateway TIMEOUT after shipment cancellation (backoff {backoff}s)."
            )
            if attempt < MAX_RETRIES:
                sleep_fn(backoff)

        # Compensate: roll back shipment status to PENDING_RECOVERY
        conn = get_connection(db_path)
        try:
            conn.execute(
                "UPDATE shipments SET status = 'PENDING_RECOVERY' WHERE order_id = ?", (oid,)
            )
            conn.commit()
            shipment_compensated = True
            retries_log.append("Compensation: Shipment rolled back (CANCELLED -> PENDING_RECOVERY).")
        finally:
            conn.close()

        esc_id = f"ESC-{uuid.uuid4().hex[:8].upper()}"
        create_escalation(
            esc_id,
            oid,
            "CHAOS_TIMEOUT_COMPENSATED",
            "Shipment was cancelled before payment gateway timed out on refund. Shipment rolled back to PENDING_RECOVERY.",
            {"idempotency_key": inp.idempotency_key, "retries": retries_log},
            db_path=db_path,
        )
        log_audit("refund_compensated_escalated", oid, {"escalation_id": esc_id, "retries": retries_log}, db_path=db_path)
        return RefundExecutionResult(
            status="COMPENSATED_ESCALATED",
            order_id=oid,
            idempotency_key=inp.idempotency_key,
            amount=0.0,
            attempts=MAX_RETRIES,
            shipment_cancelled=shipment_cancelled,
            shipment_compensated=shipment_compensated,
            retries_log=retries_log,
            message=(
                f"Chaos Mode timeout on `{oid}`: cancelled shipment then gateway timed out on all {MAX_RETRIES} retries. "
                f"Compensated shipment status to `PENDING_RECOVERY` and escalated to Operations as `{esc_id}` (no refund posted)."
            ),
        )

    # 5. Chaos Mode Scenario A: Temporary HTTP 503 on attempts 1 & 2, succeeds on attempt 3
    attempts = 0
    for attempt in range(1, MAX_RETRIES + 1):
        attempts = attempt
        if inp.chaos_mode and oid == CHAOS_ORDER_503 and attempt < 3:
            backoff = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
            retries_log.append(
                f"Attempt {attempt}/{MAX_RETRIES}: Transient HTTP 503 Service Unavailable (retrying in {backoff}s)."
            )
            sleep_fn(backoff)
            continue

        # Attempt DB write inside transaction
        refund_id = f"REF-{uuid.uuid4().hex[:8].upper()}"
        conn = get_connection(db_path)
        try:
            if order.shipment and order.shipment.status in ("PENDING", "PROCESSING"):
                conn.execute(
                    "UPDATE shipments SET status = 'CANCELLED' WHERE order_id = ?", (oid,)
                )
                shipment_cancelled = True

            conn.execute(
                """
                INSERT INTO refunds (
                    refund_id, order_id, amount, restocking_fee, shipping_refunded,
                    reason, status, idempotency_key, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    refund_id,
                    oid,
                    round(inp.amount, 2),
                    round(inp.restocking_fee, 2),
                    round(inp.shipping_refunded, 2),
                    inp.reason,
                    "REFUNDED",
                    inp.idempotency_key,
                    utc_now_iso(),
                ),
            )
            conn.commit()
            if inp.chaos_mode and oid == CHAOS_ORDER_503:
                retries_log.append(f"Attempt {attempt}/{MAX_RETRIES}: HTTP 200 OK — refund committed after 503 recovery.")
            log_audit(
                "refund_executed",
                oid,
                {"refund_id": refund_id, "amount": inp.amount, "idempotency_key": inp.idempotency_key, "attempts": attempts},
                db_path=db_path,
            )
            return RefundExecutionResult(
                status="REFUNDED",
                order_id=oid,
                refund_id=refund_id,
                idempotency_key=inp.idempotency_key,
                amount=round(inp.amount, 2),
                attempts=attempts,
                shipment_cancelled=shipment_cancelled,
                retries_log=retries_log,
                message=(
                    f"Refund `{refund_id}` of ${inp.amount:.2f} executed for `{oid}` "
                    f"(idempotency key: `{inp.idempotency_key}`, attempts: {attempts})."
                ),
            )
        except sqlite3.IntegrityError:
            conn.rollback()
            existing = conn.execute(
                "SELECT refund_id, amount FROM refunds WHERE idempotency_key = ?",
                (inp.idempotency_key,),
            ).fetchone()
            return RefundExecutionResult(
                status="DUPLICATE_IGNORED",
                order_id=oid,
                refund_id=existing["refund_id"] if existing else None,
                idempotency_key=inp.idempotency_key,
                amount=float(existing["amount"]) if existing else 0.0,
                attempts=attempts,
                message="Duplicate refund prevented by database UNIQUE constraint on idempotency_key.",
            )
        finally:
            conn.close()

    # Fallback if retries exhausted
    esc_id = f"ESC-{uuid.uuid4().hex[:8].upper()}"
    create_escalation(esc_id, oid, "GATEWAY_503_EXHAUSTED", "All 503 retries exhausted.", {"retries": retries_log}, db_path=db_path)
    return RefundExecutionResult(
        status="ESCALATED",
        order_id=oid,
        idempotency_key=inp.idempotency_key,
        attempts=attempts,
        retries_log=retries_log,
        message=f"All {MAX_RETRIES} retries failed for `{oid}`; escalated as `{esc_id}`.",
    )
