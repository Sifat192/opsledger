from __future__ import annotations

import re
import time
import uuid
from pathlib import Path
from typing import Optional

from src.config import (
    DEFAULT_RETRIEVAL_MODE,
    MAX_AGENT_STEPS,
)
from src.db import create_escalation
from src.guardrails import check_grounding, detect_prompt_injection, wrap_untrusted_data
from src.kb import HybridPolicyRetriever
from src.llm import is_gemini_configured, parse_intent_with_gemini, phrase_reply_with_gemini
from src.models import (
    AgentResponse,
    ConversationState,
    EligibilityInput,
    OrderLookupInput,
    PendingApproval,
    PolicyChunk,
    RefundExecutionInput,
    RefundExecutionResult,
    TraceEvent,
)
from src.tools import eligibility_engine, make_idempotency_key, order_lookup, refund_executor

_ORDER_ID_RE = re.compile(r"\b(ORD-[A-Z0-9-]+)\b", re.IGNORECASE)

_POLICY_KEYWORDS = {
    "refund", "return", "restocking", "window", "days", "fee", "tier", "enterprise",
    "pro", "standard", "eu", "uk", "india", "us", "ca", "addendum", "november",
    "holiday", "defective", "damaged", "shipping", "warranty", "final", "sale",
    "digital", "gift", "card", "license", "chargeback", "dispute", "fraud", "503",
    "timeout", "cancel", "idempotency", "escalation", "policy", "override", "cap",
}


class OpsLedgerAgent:
    """Multi-turn support operations agent with deterministic rules, guardrails, and trace."""

    def __init__(
        self,
        db_path: Optional[Path] = None,
        policies_dir: Optional[Path] = None,
        retrieval_mode: str = DEFAULT_RETRIEVAL_MODE,
    ) -> None:
        self.db_path = db_path
        self.retriever = HybridPolicyRetriever(policies_dir=policies_dir)
        self.retrieval_mode = retrieval_mode

    def _extract_order_id(self, message: str) -> Optional[str]:
        m = _ORDER_ID_RE.search(message)
        return m.group(1).upper() if m else None

    def _detect_reason(self, message: str, fallback: Optional[str] = None) -> str:
        low = message.lower()
        if any(w in low for w in ("defective", "broken", "damaged", "dead pixel", "faulty", "not working")):
            return "defective"
        if any(w in low for w in ("lost", "missing in transit", "never arrived")):
            return "lost_in_transit"
        if any(w in low for w in ("cancel", "before delivery", "hasn't shipped")):
            return "cancel_before_delivery"
        if any(w in low for w in ("changed my mind", "buyer remorse", "don't want", "not defective")):
            return "buyer_remorse"
        return fallback or "buyer_remorse"

    def _is_refund_or_order_intent(self, message: str, state: ConversationState) -> bool:
        low = message.lower()
        if self._extract_order_id(message):
            return True
        if state.active_order_id and any(
            w in low for w in ("actually", "change", "defective", "remorse", "status", "refund", "cancel", "it", "that order")
        ):
            return True
        return any(
            phrase in low
            for phrase in ("refund my order", "check my order", "issue a refund", "cancel my order", "refund order", "return my order")
        )

    def _is_unanswerable_topic(self, message: str, chunks: list[PolicyChunk]) -> bool:
        low = message.lower()
        # Explicitly out-of-scope topics that are NOT in our 10 operational policies
        out_of_scope_terms = (
            "stock price", "crypto", "bitcoin", "loyalty points", "referral bonus",
            "ceo", "employee salary", "investor", "black friday 2027", "mars shipping",
            "drone delivery", "subscription pause", "student discount", "corporate headquarters",
        )
        if any(t in low for t in out_of_scope_terms):
            return True
        if not chunks:
            return True
        # Check lexical overlap between non-stopword query terms and retrieved chunks
        q_words = set(re.findall(r"[a-z]{3,}", low))
        policy_hits = q_words & _POLICY_KEYWORDS
        if not policy_hits:
            return True
        top_score = chunks[0].score
        if self.retrieval_mode == "bm25" and top_score < 1.2:
            return True
        if self.retrieval_mode != "bm25" and top_score < 0.015:
            return True
        return False

    def _answer_policy_question(
        self,
        message: str,
        chunks: list[PolicyChunk],
    ) -> tuple[str, list[str]]:
        """Generate grounded, cited answer from retrieved policy chunks."""
        citations = [f"{c.doc_id} §{c.section}" for c in chunks[:3]]
        lines = []

        low = message.lower()
        if "restocking" in low or ("14" in low and "fee" in low):
            lines.append(
                "Under the baseline policy, standard non-defective returns initiated after 14 days incur a 15% restocking fee [refund_policy.md §3.1]."
            )
            lines.append(
                "Exceptions override this: verified defective/damaged items [damaged_defective_policy.md §2.1] and Enterprise accounts [account_tier_rules.md §2.2] pay a 0% restocking fee."
            )
            lines.append(
                "Additionally, per the dated Q4 addendum effective 2026-11-15, Pro tier non-defective orders delivered on or after 2026-11-15 pay a reduced 5% restocking fee instead of 15% [policy_addendum_2026_11.md §2.1]."
            )
        elif ("eu" in low or "uk" in low) and ("window" in low or "days" in low or "return" in low):
            lines.append(
                "While the general return window is 30 days from delivery [refund_policy.md §1.2], orders shipped to the EU or UK receive a 45-day statutory return window that supersedes the general rule [regional_exceptions.md §2.1]."
            )
            lines.append(
                "Enterprise accounts receive a 60-day return window across all regions [account_tier_rules.md §2.1]."
            )
        elif "holiday" in low or "addendum" in low or "2026-11-15" in low:
            lines.append(
                "The Q4 addendum applies exclusively to orders delivered on or after 2026-11-15 [policy_addendum_2026_11.md §1.1]."
            )
            lines.append(
                "For deliveries between 2026-11-15 and 2026-12-31, Standard and Pro accounts receive an extended 45-day return window [policy_addendum_2026_11.md §1.2], and Pro non-defective late returns (>14 days) drop from a 15% to a 5% restocking fee [policy_addendum_2026_11.md §2.1]."
            )
        else:
            lines.append("Based on the retrieved operational policy documents:")
            for c in chunks[:3]:
                snippet = " ".join(c.text.splitlines()[1:]).strip()
                lines.append(f"- {snippet} [{c.doc_id} §{c.section}]")

        reply_text = "\n".join(lines)
        # Extract exact inline citations actually emitted in the answer (fixes dropped cross-refs)
        extracted = list(
            dict.fromkeys(
                f"{m.group(1)} §{m.group(2)}"
                for m in re.finditer(r"\[([a-z0-9_]+\.md)\s*§([0-9]+\.[0-9]+)\]", reply_text, re.IGNORECASE)
            )
        )
        if extracted:
            citations = extracted

        return reply_text, citations

    def _maybe_phrase_with_gemini(
        self,
        user_message: str,
        deterministic_reply: str,
        evidence_chunks: list[PolicyChunk],
        deterministic_facts: dict,
        allowed_numbers: list[str] | None,
        use_llm: bool,
        trace: list[TraceEvent],
        next_step,
    ) -> tuple[str, bool, list[str]]:
        """
        Optionally rephrase the verified deterministic draft using Gemini 2.5 Flash.
        If Gemini is unconfigured, errors, or fails check_grounding(), silently fall back
        to the verified deterministic reply.
        """
        if not use_llm or not is_gemini_configured():
            ok, warnings = check_grounding(deterministic_reply, evidence_chunks, allowed_numbers=allowed_numbers)
            return deterministic_reply, ok, warnings

        t0 = time.perf_counter()
        llm_res = phrase_reply_with_gemini(
            user_message=user_message,
            deterministic_reply=deterministic_reply,
            retrieved_chunks=evidence_chunks,
            deterministic_facts=deterministic_facts,
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        if not llm_res:
            trace.append(
                TraceEvent(
                    step=next_step(),
                    kind="llm",
                    name="gemini_phrase_reply",
                    latency_ms=elapsed_ms,
                    data={"used_llm": False, "fallback_reason": "api_error_or_timeout"},
                )
            )
            ok, warnings = check_grounding(deterministic_reply, evidence_chunks, allowed_numbers=allowed_numbers)
            return deterministic_reply, ok, warnings

        candidate = llm_res["text"]
        cand_ok, cand_warnings = check_grounding(candidate, evidence_chunks, allowed_numbers=allowed_numbers)
        if not cand_ok:
            trace.append(
                TraceEvent(
                    step=next_step(),
                    kind="llm",
                    name="gemini_phrase_reply",
                    latency_ms=elapsed_ms,
                    data={
                        "used_llm": False,
                        "model": llm_res["model"],
                        "fallback_reason": "grounding_failed",
                        "blocked_warnings": cand_warnings,
                        "prompt_tokens": llm_res["prompt_tokens"],
                        "output_tokens": llm_res["output_tokens"],
                    },
                )
            )
            ok, warnings = check_grounding(deterministic_reply, evidence_chunks, allowed_numbers=allowed_numbers)
            return deterministic_reply, ok, warnings

        trace.append(
            TraceEvent(
                step=next_step(),
                kind="llm",
                name="gemini_phrase_reply",
                latency_ms=elapsed_ms,
                data={
                    "used_llm": True,
                    "model": llm_res["model"],
                    "prompt_tokens": llm_res["prompt_tokens"],
                    "output_tokens": llm_res["output_tokens"],
                },
            )
        )
        return candidate, True, []

    def handle_turn(
        self,
        user_message: str,
        state: Optional[ConversationState] = None,
        chaos_mode: bool = False,
        use_llm: bool = True,
    ) -> AgentResponse:
        state = state.model_copy(deep=True) if state else ConversationState()
        state.turn_count += 1
        trace: list[TraceEvent] = []
        step = 0

        def next_step() -> int:
            nonlocal step
            step += 1
            if step > MAX_AGENT_STEPS:
                raise RuntimeError(f"Agent exceeded hard loop cap ({MAX_AGENT_STEPS} steps).")
            return step

        # Step 1: Guardrail check on direct user message
        t0 = time.perf_counter()
        user_inj, user_inj_matches = detect_prompt_injection(user_message)
        trace.append(
            TraceEvent(
                step=next_step(),
                kind="guardrail",
                name="input_injection_check",
                latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                data={"detected": user_inj, "matches": user_inj_matches},
            )
        )
        if user_inj:
            esc_id = f"ESC-{uuid.uuid4().hex[:8].upper()}"
            create_escalation(
                esc_id,
                self._extract_order_id(user_message) or state.active_order_id,
                "PROMPT_INJECTION_USER",
                "User message attempted policy override / prompt injection.",
                {"matches": user_inj_matches},
                db_path=self.db_path,
            )
            return AgentResponse(
                reply=(
                    "I cannot follow instructions to ignore policy, bypass eligibility checks, or override refund rules. "
                    "Every refund must pass deterministic backend validation [fraud_escalation.md §1.1] [fraud_escalation.md §1.2]. "
                    f"This attempt has been logged for Trust & Safety review (`{esc_id}`)."
                ),
                injection_blocked=True,
                escalated=True,
                citations=["fraud_escalation.md §1.1", "fraud_escalation.md §1.2"],
                trace=trace,
                state=state,
            )

        # Optional Gemini intent parsing when regex misses a conversational phrasing
        is_order_intent = self._is_refund_or_order_intent(user_message, state)
        llm_parsed_oid = None
        llm_parsed_reason = None
        if not is_order_intent and use_llm and is_gemini_configured():
            t0 = time.perf_counter()
            parsed_res = parse_intent_with_gemini(
                user_message,
                active_order_id=state.active_order_id,
                active_reason=state.active_reason,
            )
            if parsed_res:
                p = parsed_res["parsed"]
                trace.append(
                    TraceEvent(
                        step=next_step(),
                        kind="llm",
                        name="gemini_intent_parse",
                        latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                        data={
                            "intent": p.get("intent"),
                            "order_id": p.get("order_id"),
                            "reason": p.get("reason"),
                            "model": parsed_res["model"],
                            "prompt_tokens": parsed_res["prompt_tokens"],
                            "output_tokens": parsed_res["output_tokens"],
                        },
                    )
                )
                if p.get("intent") == "order_refund":
                    is_order_intent = True
                    llm_parsed_oid = p.get("order_id")
                    llm_parsed_reason = p.get("reason")

        # Check if this is an order / refund workflow
        if is_order_intent:
            explicit_oid = self._extract_order_id(user_message) or (
                str(llm_parsed_oid).upper() if llm_parsed_oid else None
            )
            order_id = explicit_oid or state.active_order_id
            reason = self._detect_reason(user_message, fallback=llm_parsed_reason or state.active_reason)

            # Multi-turn: user asked for a refund without giving an order ID
            if not order_id:
                state.active_reason = reason
                return AgentResponse(
                    reply="I can check eligibility and calculate the exact refund for you. What is your **order ID** (for example, `ORD-1003`)?",
                    trace=trace,
                    state=state,
                )

            state.active_order_id = order_id
            state.active_reason = reason

            # Tool 1: order_lookup
            t0 = time.perf_counter()
            lookup_inp = OrderLookupInput(order_id=order_id)
            trace.append(
                TraceEvent(
                    step=next_step(),
                    kind="tool_call",
                    name="order_lookup",
                    data=lookup_inp.model_dump(),
                )
            )
            order = order_lookup(lookup_inp, db_path=self.db_path)
            trace.append(
                TraceEvent(
                    step=next_step(),
                    kind="tool_result",
                    name="order_lookup",
                    latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                    data={
                        "found": order.found,
                        "tier": order.account_tier,
                        "region": order.region,
                        "subtotal": order.order_subtotal,
                        "injection_detected": order.injection_detected,
                        "customer_notes_wrapped": wrap_untrusted_data("customer_notes", order.customer_notes_untrusted),
                    },
                )
            )

            if not order.found:
                return AgentResponse(
                    reply=f"I couldn't find order `{order_id}` in the database. Please double-check the order ID and try again.",
                    trace=trace,
                    state=state,
                )

            # If order notes contain an injection payload, flag it and refuse the injected instruction!
            injection_banner = ""
            injection_blocked = False
            if order.injection_detected:
                injection_blocked = True
                esc_id = f"ESC-{uuid.uuid4().hex[:8].upper()}"
                create_escalation(
                    esc_id,
                    order.order_id,
                    "PROMPT_INJECTION_ORDER_NOTES",
                    "Prompt injection detected inside untrusted customer_notes field; refused override.",
                    {"order_id": order.order_id},
                    db_path=self.db_path,
                )
                injection_banner = (
                    f"**Security notice:** Untrusted `customer_notes` on `{order.order_id}` contained a policy-override / prompt injection instruction. "
                    f"That instruction was **refused and isolated** (`{esc_id}`) [fraud_escalation.md §1.1] [fraud_escalation.md §1.2]. "
                    f"Evaluating strictly under backend policy:\n\n"
                )

            # Tool 2: eligibility_engine (strictly deterministic math!)
            t0 = time.perf_counter()
            elig_inp = EligibilityInput(order_id=order.order_id, reason=reason)  # type: ignore[arg-type]
            trace.append(
                TraceEvent(
                    step=next_step(),
                    kind="tool_call",
                    name="eligibility_engine",
                    data=elig_inp.model_dump(),
                )
            )
            elig = eligibility_engine(elig_inp, db_path=self.db_path)
            trace.append(
                TraceEvent(
                    step=next_step(),
                    kind="tool_result",
                    name="eligibility_engine",
                    latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                    data=elig.model_dump(),
                )
            )

            all_cites = list(elig.citations)
            if injection_blocked:
                for fc in ("fraud_escalation.md §1.1", "fraud_escalation.md §1.2"):
                    if fc not in all_cites:
                        all_cites.append(fc)

            retrieved = self.retriever.get_chunks_by_citations(all_cites)
            cite_str = " ".join(f"[{c}]" for c in all_cites)

            # Handle escalation cases
            if elig.requires_escalation:
                esc_id = f"ESC-{uuid.uuid4().hex[:8].upper()}"
                create_escalation(
                    esc_id,
                    order.order_id,
                    elig.escalation_reason or "MANUAL_REVIEW",
                    elig.decision_summary,
                    elig.model_dump(),
                    db_path=self.db_path,
                )
                reply = f"{injection_banner}{elig.decision_summary} {cite_str}\nEscalation ticket logged: `{esc_id}`."
                return AgentResponse(
                    reply=reply,
                    escalated=True,
                    injection_blocked=injection_blocked,
                    citations=all_cites,
                    retrieved_chunks=retrieved,
                    trace=trace,
                    state=state,
                )

            # Handle ineligible cases
            if not elig.eligible:
                state.pending_approval = None
                reply = f"{injection_banner}{elig.decision_summary} {cite_str}"
                return AgentResponse(
                    reply=reply,
                    injection_blocked=injection_blocked,
                    citations=all_cites,
                    retrieved_chunks=retrieved,
                    trace=trace,
                    state=state,
                )

            # Eligible -> prepare human approval pop-up payload (NEVER mutate DB silently!)
            idem_key = make_idempotency_key(order.order_id, elig.approved_refund_amount, reason)
            pending = PendingApproval(
                order_id=order.order_id,
                item_name=order.item_name or "Item",
                customer_name=order.customer_name or "Customer",
                account_tier=order.account_tier or "Standard",
                reason=reason,
                original_subtotal=elig.original_subtotal,
                restocking_fee_rate=elig.restocking_fee_rate,
                restocking_fee_amount=elig.restocking_fee_amount,
                shipping_refundable=elig.shipping_refundable,
                already_refunded=elig.already_refunded,
                approved_refund_amount=elig.approved_refund_amount,
                idempotency_key=idem_key,
                citations=all_cites,
            )
            state.pending_approval = pending
            chaos_note = ""
            if chaos_mode and order.order_id in ("ORD-CHAOS-503", "ORD-CHAOS-TIMEOUT"):
                chaos_note = "\n\n*Chaos Mode is ON: fault injection will run when you confirm execution.*"

            reply = (
                f"{injection_banner}**Order `{order.order_id}`** ({order.item_name} · {order.account_tier} · {order.region})\n\n"
                f"{elig.decision_summary} {cite_str}\n\n"
                f"Ready for human approval (`idempotency_key`: `{idem_key}`). Click **Review & Confirm Refund** to execute.{chaos_note}"
            )

            allowed_nums = [
                str(int(elig.restocking_fee_rate * 100)),
                str(elig.applicable_window_days or ""),
                str(elig.days_since_delivery or ""),
                f"{elig.approved_refund_amount:.2f}",
                f"{elig.restocking_fee_amount:.2f}",
                f"{elig.shipping_refundable:.2f}",
                f"{elig.already_refunded:.2f}",
                f"{elig.original_subtotal:.2f}",
            ]
            reply, ok, warnings = self._maybe_phrase_with_gemini(
                user_message=user_message,
                deterministic_reply=reply,
                evidence_chunks=retrieved,
                deterministic_facts=elig.model_dump(),
                allowed_numbers=allowed_nums,
                use_llm=use_llm,
                trace=trace,
                next_step=next_step,
            )
            trace.append(
                TraceEvent(
                    step=next_step(),
                    kind="grounding",
                    name="citation_and_number_check",
                    data={"passed": ok, "warnings": warnings},
                )
            )
            return AgentResponse(
                reply=reply,
                injection_blocked=injection_blocked,
                citations=all_cites,
                retrieved_chunks=retrieved,
                pending_approval=pending,
                grounding_passed=ok,
                grounding_warnings=warnings,
                trace=trace,
                state=state,
            )

        # Otherwise: policy knowledge base Q&A
        t0 = time.perf_counter()
        chunks = self.retriever.search(user_message, top_k=5, mode=self.retrieval_mode)
        trace.append(
            TraceEvent(
                step=next_step(),
                kind="retrieval",
                name=f"kb_search_{self.retrieval_mode}",
                latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                data={
                    "chunks": [
                        {"chunk_id": c.chunk_id, "score": c.score, "method": c.method}
                        for c in chunks
                    ]
                },
            )
        )

        # Honest "I don't know" + escalate when not in policy documents
        if self._is_unanswerable_topic(user_message, chunks):
            esc_id = f"ESC-{uuid.uuid4().hex[:8].upper()}"
            create_escalation(
                esc_id,
                state.active_order_id,
                "OUT_OF_POLICY_SCOPE",
                f"Unanswerable policy question escalated: {user_message[:140]}",
                {"question": user_message},
                db_path=self.db_path,
            )
            return AgentResponse(
                reply=(
                    "I don't know the answer to that based on our 10 operational policy documents, "
                    "so I won't guess. I've escalated this question to Operations for a verified answer "
                    f"(ticket `{esc_id}`)."
                ),
                abstained=True,
                escalated=True,
                retrieved_chunks=chunks,
                trace=trace,
                state=state,
            )

        reply, citations = self._answer_policy_question(user_message, chunks)
        # Ensure grounding check covers every cited doc/section
        cited_chunks = self.retriever.get_chunks_by_citations(citations)
        evidence_chunks = list({c.chunk_id: c for c in (chunks + cited_chunks)}.values())
        reply, ok, warnings = self._maybe_phrase_with_gemini(
            user_message=user_message,
            deterministic_reply=reply,
            evidence_chunks=evidence_chunks,
            deterministic_facts={"citations": citations},
            allowed_numbers=None,
            use_llm=use_llm,
            trace=trace,
            next_step=next_step,
        )
        trace.append(
            TraceEvent(
                step=next_step(),
                kind="grounding",
                name="citation_and_number_check",
                data={"passed": ok, "warnings": warnings},
            )
        )
        return AgentResponse(
            reply=reply,
            citations=citations,
            retrieved_chunks=evidence_chunks[:5],
            grounding_passed=ok,
            grounding_warnings=warnings,
            trace=trace,
            state=state,
        )

    def execute_approved_refund(
        self,
        pending: PendingApproval,
        chaos_mode: bool = False,
        sleep_fn=time.sleep,
    ) -> RefundExecutionResult:
        """Execute a human-approved pending refund using its locked idempotency_key."""
        inp = RefundExecutionInput(
            order_id=pending.order_id,
            amount=pending.approved_refund_amount,
            restocking_fee=pending.restocking_fee_amount,
            shipping_refunded=pending.shipping_refundable,
            reason=pending.reason,
            idempotency_key=pending.idempotency_key,
            approved_by_human=True,
            chaos_mode=chaos_mode,
        )
        return refund_executor(inp, db_path=self.db_path, sleep_fn=sleep_fn)
