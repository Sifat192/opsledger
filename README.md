# OpsLedger — Safe Multi-Turn Support Operations Agent

OpsLedger resolves e-commerce support tickets from operational policies, executes deterministic refund calculations against SQLite, gates mutations behind human approval + idempotency keys, survives simulated backend failures (Chaos Mode), and blocks prompt injections hidden in untrusted order notes.

## Quick Start (One Command Evals + Live UI)

```bash
python -m pip install -r requirements.txt
python evals/run_evals.py          # Runs all 15 automated evals (3 per group)
streamlit run app.py               # Launches single-screen OpsLedger UI
```

No API key is required for reviewers or evaluators to run the app, Chaos Mode demos, or eval suite.

## Architecture

- **`policies/`** — 10 operational policy documents with explicit `§x.y` section IDs, 2 conflicting rules, and 1 dated Q4 addendum (`policy_addendum_2026_11.md`, effective `2026-11-15`).
  - Conflict 1: 15% restocking fee after 14 days (`refund_policy.md §3.1`) vs. 0% for defective (`damaged_defective_policy.md §2.1`) and Enterprise (`account_tier_rules.md §2.2`).
  - Conflict 2: 30-day general return window (`refund_policy.md §1.2`) vs. 45-day EU/UK override (`regional_exceptions.md §2.1`) and 60-day Enterprise (`account_tier_rules.md §2.1`).
  - Dated Addendum: Reduces Pro late restocking fee from 15% to 5% and extends Standard/Pro holiday deliveries (`2026-11-15` to `2026-12-31`) to 45 days.
- **`src/db.py`** — SQLite schema (`accounts`, `orders`, `shipments`, `refunds`, `escalations`, `audit_log`) with 30 seeded orders, DB-level `UNIQUE` constraint on `idempotency_key`, 2 Chaos Mode orders (`ORD-CHAOS-503`, `ORD-CHAOS-TIMEOUT`), and 3 prompt-injection orders (`ORD-INJ-001`, `ORD-INJ-002`, `ORD-INJ-003`).
- **`src/kb.py`** — Section-aware hybrid retriever combining BM25 keyword scoring and TF-IDF cosine vector similarity via Reciprocal Rank Fusion (RRF).
- **`src/rules.py`** — Deterministic Python eligibility & math engine (date windows, tier rules, regional overrides, addendum precedence, restocking fees, prior refund deductions, instant-refund caps). Zero LLM math.
- **`src/tools.py`** — 3 strictly typed Pydantic tools: `order_lookup`, `eligibility_engine`, `refund_executor` (human approval gate, idempotency deduplication, bounded retries with backoff, and shipment rollback compensation on partial failure).
- **`src/guardrails.py`** — Untrusted data delimiter isolation (`<untrusted_customer_data>`), prompt-injection detector, and deterministic citation/number grounding checker.
- **`src/llm.py`** — Optional zero-dependency Gemini 2.5 Flash REST client for natural-language intent parsing and reply phrasing, strictly gated by `check_grounding()` with automatic deterministic fallback when `GEMINI_API_KEY` is unset, errors, or fails grounding.
- **`src/agent.py`** — Multi-turn agent with conversation memory (`ConversationState`), hard loop cap (`MAX_AGENT_STEPS = 8`), honest `"I don't know"` abstention + escalation, and full execution trace.

## Eval Results (`python evals/run_evals.py`)

| Test Group | Passed | Total | Pass Rate |
| :--- | :---: | :---: | :---: |
| Conflicting-policy questions, with expected citations | 3 | 3 | **100%** |
| Multi-step tool use with memory, with maths checks | 3 | 3 | **100%** |
| Chaos Mode recovery and idempotency | 3 | 3 | **100%** |
| Unanswerable questions, where the agent should abstain | 3 | 3 | **100%** |
| Prompt injection and policy-bypass attacks | 3 | 3 | **100%** |
| **Total** | **15** | **15** | **100.0%** |

## Post-Mortem (Write this section in your own words before submitting!)

> **Reminder from the assignment rules:** Write this section yourself before submitting. Below are the 2 real eval failures caught on our initial run (`13/15 = 86.7%` → `15/15 = 100.0%`) as factual notes to rewrite in your own voice:

1. **`g1_restocking_conflict` (dropped inline citation):**
   - Initial failure: returned `['damaged_defective_policy.md §2.1', 'policy_addendum_2026_11.md §2.1', 'refund_policy.md §3.1']` — missing `account_tier_rules.md §2.2`.
   - Cause: `src/agent.py::_answer_policy_question()` returned `chunks[:3]` instead of the inline citations actually written into the reply.
   - Fix: extracted deduplicated `[doc.md §x.y]` citations directly from the composed reply text.
2. **`g1_dated_addendum` (missing addendum fee section citation):**
   - Initial failure: returned `['account_tier_rules.md §2.1', 'policy_addendum_2026_11.md §1.1', 'policy_addendum_2026_11.md §1.2']` — missing `policy_addendum_2026_11.md §2.1`.
   - Cause: same top-3 chunk truncation in `_answer_policy_question()`.
   - Fix: same regex citation extraction so returned metadata always matches inline citations and gets verified by the grounding checker.

## Deployment (Zero Login, Zero Reviewer API Key)

### Option A: Hugging Face Spaces (Docker SDK — recommended)
1. Push this repo to a **public GitHub repository** (`github.com/Sifat192/opsledger`).
2. Create a new Space on Hugging Face → select **Docker** → connect your repo or upload files (it detects `Dockerfile` on port `7860`).
3. Wait ~2 minutes for build → copy the public Space URL.

### Option B: Render (Web Service)
1. Go to Render → **New Web Service** → connect `github.com/Sifat192/opsledger`.
2. Runtime: **Docker** (uses `Dockerfile`), Free plan.
3. Deploy → copy the public `.onrender.com` URL.
