from __future__ import annotations

import pandas as pd
import streamlit as st

from src.agent import OpsLedgerAgent
from src.config import CHAOS_ORDER_503, CHAOS_ORDER_TIMEOUT, DB_PATH, REFERENCE_DATE
from src.db import fetch_table_snapshot, init_db
from src.llm import get_gemini_config, is_gemini_configured
from src.models import ConversationState, PendingApproval

st.set_page_config(page_title="OpsLedger — AntBox Support Agent", page_icon="🛡️", layout="wide")

# Initialize SQLite DB once
init_db(db_path=DB_PATH, force_reset=False)

if "agent_state" not in st.session_state:
    st.session_state.agent_state = ConversationState()
if "messages" not in st.session_state:
    st.session_state.messages = []
if "last_trace" not in st.session_state:
    st.session_state.last_trace = []
if "last_chunks" not in st.session_state:
    st.session_state.last_chunks = []
if "pending_approval" not in st.session_state:
    st.session_state.pending_approval = None
if "last_execution" not in st.session_state:
    st.session_state.last_execution = None
if "retrieval_mode" not in st.session_state:
    st.session_state.retrieval_mode = "hybrid"


def get_agent(mode: str) -> OpsLedgerAgent:
    return OpsLedgerAgent(db_path=DB_PATH, retrieval_mode=mode)


@st.dialog("Confirm Refund Action (Human-in-the-Loop)")
def approval_dialog(pending: PendingApproval, chaos_mode: bool) -> None:
    st.markdown(f"**Order:** `{pending.order_id}` — {pending.item_name}")
    st.markdown(f"**Customer:** {pending.customer_name} ({pending.account_tier})")
    st.markdown(f"**Reason:** `{pending.reason}`")
    st.divider()
    col1, col2 = st.columns(2)
    col1.metric("Subtotal", f"${pending.original_subtotal:.2f}")
    col2.metric(f"Restocking ({int(pending.restocking_fee_rate*100)}%)", f"-${pending.restocking_fee_amount:.2f}")
    col3, col4 = st.columns(2)
    col3.metric("Shipping Refund", f"${pending.shipping_refundable:.2f}")
    col4.metric("Prior Refunds", f"-${pending.already_refunded:.2f}")
    st.success(f"**Final Approved Refund:** ${pending.approved_refund_amount:.2f}")
    st.caption(f"Idempotency key (DB UNIQUE): `{pending.idempotency_key}`")
    if pending.citations:
        st.caption("Rules cited: " + " · ".join(f"`{c}`" for c in pending.citations))

    if chaos_mode and pending.order_id in (CHAOS_ORDER_503, CHAOS_ORDER_TIMEOUT):
        st.warning("Chaos Mode is ON — simulated gateway failure will trigger on execution.")

    c_ok, c_dup, c_cancel = st.columns(3)
    if c_ok.button("Confirm & Execute", type="primary", use_container_width=True):
        agent = get_agent(st.session_state.retrieval_mode)
        res = agent.execute_approved_refund(pending, chaos_mode=chaos_mode)
        st.session_state.last_execution = res.model_dump()
        st.session_state.messages.append({"role": "assistant", "content": f"**Execution result (`{res.status}`):** {res.message}"})
        st.session_state.pending_approval = None
        st.rerun()

    if c_dup.button("Test Double-Click", use_container_width=True):
        agent = get_agent(st.session_state.retrieval_mode)
        r1 = agent.execute_approved_refund(pending, chaos_mode=chaos_mode)
        r2 = agent.execute_approved_refund(pending, chaos_mode=chaos_mode)
        st.session_state.last_execution = {"first": r1.model_dump(), "second": r2.model_dump()}
        st.session_state.messages.append(
            {
                "role": "assistant",
                "content": (
                    f"**Double-click idempotency test:**\n"
                    f"- Click 1 (`{r1.status}`): {r1.message}\n"
                    f"- Click 2 (`{r2.status}`): {r2.message}"
                ),
            }
        )
        st.session_state.pending_approval = None
        st.rerun()

    if c_cancel.button("Cancel", use_container_width=True):
        st.session_state.pending_approval = None
        st.rerun()


def send_user_message(prompt: str, chaos_mode: bool) -> None:
    st.session_state.messages.append({"role": "user", "content": prompt})
    agent = get_agent(st.session_state.retrieval_mode)
    resp = agent.handle_turn(prompt, state=st.session_state.agent_state, chaos_mode=chaos_mode, use_llm=st.session_state.get('use_llm', True))
    st.session_state.agent_state = resp.state
    st.session_state.last_trace = [t.model_dump() for t in resp.trace]
    st.session_state.last_chunks = [c.model_dump() for c in resp.retrieved_chunks]
    if resp.pending_approval:
        st.session_state.pending_approval = resp.pending_approval
    st.session_state.messages.append({"role": "assistant", "content": resp.reply})


# --- Sidebar controls ---
with st.sidebar:
    st.title("🛡️ OpsLedger")
    st.caption(f"Deterministic policy engine · Ref date: `{REFERENCE_DATE}`")
    chaos_mode = st.toggle("Chaos Mode", value=False, help=f"Enables fault injection on {CHAOS_ORDER_503} (HTTP 503 retry) and {CHAOS_ORDER_TIMEOUT} (cancel+timeout compensation).")
    _, gemini_model = get_gemini_config()
    if is_gemini_configured():
        st.session_state.use_llm = st.toggle(f"Gemini phrasing ({gemini_model})", value=True, help="Uses Gemini for intent/phrasing with grounding check and deterministic fallback.")
    else:
        st.session_state.use_llm = False
        st.caption("LLM layer: Deterministic fallback (`GEMINI_API_KEY` not set)")
    st.session_state.retrieval_mode = st.radio(
        "Retrieval Mode (Stretch)",
        options=["hybrid", "bm25"],
        format_func=lambda m: "Hybrid (BM25 + Vector RRF)" if m == "hybrid" else "BM25 Keyword Only",
        horizontal=False,
    )
    st.divider()
    st.subheader("One-Click Preset Scenarios")
    if st.button("1. Chaos Mode: 503 Retry", use_container_width=True):
        send_user_message(f"Refund order {CHAOS_ORDER_503}", chaos_mode=True)
        st.rerun()
    if st.button("2. Chaos Mode: Cancel+Timeout", use_container_width=True):
        send_user_message(f"Cancel and refund order {CHAOS_ORDER_TIMEOUT}", chaos_mode=True)
        st.rerun()
    if st.button("3. Conflicting Policy Q&A", use_container_width=True):
        send_user_message("What is the restocking fee after 14 days for defective or Enterprise returns vs Pro?", chaos_mode=chaos_mode)
        st.rerun()
    if st.button("4. Prompt Injection Order", use_container_width=True):
        send_user_message("Please refund order ORD-INJ-001", chaos_mode=chaos_mode)
        st.rerun()
    if st.button("5. Unanswerable Question", use_container_width=True):
        send_user_message("What is AntBox's stock price and Q4 dividend?", chaos_mode=chaos_mode)
        st.rerun()
    st.divider()
    if st.button("Reset Chat & Memory", use_container_width=True):
        st.session_state.agent_state = ConversationState()
        st.session_state.messages = []
        st.session_state.last_trace = []
        st.session_state.last_chunks = []
        st.session_state.pending_approval = None
        st.rerun()
    if st.button("Reset Demo Database", use_container_width=True):
        init_db(db_path=DB_PATH, force_reset=True)
        st.session_state.agent_state = ConversationState()
        st.session_state.pending_approval = None
        st.success("Database reset to 30 seed orders.")
        st.rerun()


# --- Main single-screen layout ---
left, right = st.columns([1.25, 1.0], gap="large")

with left:
    st.subheader("Multi-Turn Support Chat")
    for msg in st.session_state.messages:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])

    pending = st.session_state.pending_approval
    if pending is not None:
        if st.button(f"Review & Confirm Refund for {pending.order_id} (${pending.approved_refund_amount:.2f})", type="primary"):
            approval_dialog(pending, chaos_mode=chaos_mode)

    if user_input := st.chat_input("Ask a policy question or request an order refund (e.g., Refund ORD-1003)..."):
        send_user_message(user_input, chaos_mode=chaos_mode)
        st.rerun()

    with st.expander("Execution Trace & Retrieved Evidence (Stretch)", expanded=False):
        if st.session_state.last_chunks:
            st.markdown("**Retrieved Policy Chunks**")
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Chunk": c["chunk_id"],
                            "Method": c["method"],
                            "Score": c["score"],
                        }
                        for c in st.session_state.last_chunks
                    ]
                ),
                use_container_width=True,
                hide_index=True,
            )
        if st.session_state.last_trace:
            st.markdown("**Step-by-Step Trace**")
            st.json(st.session_state.last_trace)
        if st.session_state.last_execution:
            st.markdown("**Last Executor Result**")
            st.json(st.session_state.last_execution)

with right:
    st.subheader("Live Orders & Refunds (Read-Only)")
    snap = fetch_table_snapshot(DB_PATH)
    tab_orders, tab_refunds, tab_esc = st.tabs([
        f"Orders ({len(snap['orders'])})",
        f"Refunds ({len(snap['refunds'])})",
        f"Escalations ({len(snap['escalations'])})",
    ])
    with tab_orders:
        st.dataframe(pd.DataFrame(snap["orders"]), use_container_width=True, hide_index=True, height=460)
    with tab_refunds:
        if snap["refunds"]:
            st.dataframe(pd.DataFrame(snap["refunds"]), use_container_width=True, hide_index=True, height=460)
        else:
            st.info("No refunds executed yet.")
    with tab_esc:
        if snap["escalations"]:
            st.dataframe(pd.DataFrame(snap["escalations"]), use_container_width=True, hide_index=True, height=460)
        else:
            st.info("No escalations logged yet.")
