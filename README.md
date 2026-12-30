# OpsLedger
### A policy-grounded support operations agent with deterministic refund execution

OpsLedger is an e-commerce support operations prototype built to handle policy questions and refund requests across multiple conversation turns. It combines section-aware policy retrieval with a deterministic eligibility engine, controlled database tools, human-in-the-loop confirmation, and adversarial evaluation cases.

The central design decision is simple: **the LLM can help interpret a request and phrase a response, but it does not decide refund eligibility or calculate refund amounts.** Those decisions are made by the Python policy engine using order and account data from SQLite.

## What it does

- Answers operational policy questions with section-level citations.
- Handles multi-turn refund requests, including requests where the customer initially omits the order ID.
- Looks up order, account, shipment, and previous refund data.
- Applies return windows, regional and account-tier overrides, dated addenda, restocking fees, shipping rules, prior-refund deductions, and refund caps.
- Presents eligible refunds for human confirmation before execution.
- Revalidates eligibility and submitted amounts against current database state before writing a refund.
- Uses idempotency keys to prevent duplicate execution on repeated requests.
- Demonstrates bounded retry and compensation behaviour through simulated backend failures.
- Detects selected prompt-injection patterns in untrusted customer notes and checks generated answers against retrieved policy evidence.
- Abstains and escalates when the available policy evidence does not support an answer.

## Architecture

```mermaid
flowchart TD
    A[Customer message] --> B[Streamlit interface]
    B --> C[Multi-turn agent]
    C --> D{Request type}
    D -->|Policy question| E[Hybrid policy retriever]
    E --> F[Retrieved policy sections]
    F --> G[Grounding check]
    D -->|Refund request| H[Order lookup]
    H --> I[Deterministic eligibility engine]
    I --> J[Refund calculation and rule trace]
    J --> K[Human approval dialog]
    K --> L[Refund executor]
    L --> M[(SQLite database)]
    L --> N[Audit log / escalation]
    G --> O[Customer response]
    M --> O
```

### Main components

| Component | Responsibility |
|---|---|
| `app.py` | Streamlit interface, conversation state, approval dialog, scenario controls, and database views. |
| `src/agent.py` | Multi-turn orchestration, request routing, tool calls, escalation, and response construction. |
| `src/kb.py` | Policy parsing and section-aware BM25 + TF-IDF retrieval, fused with Reciprocal Rank Fusion (RRF). |
| `src/rules.py` | Deterministic refund eligibility, policy precedence, date-window handling, and refund calculations. |
| `src/tools.py` | Typed order lookup, eligibility evaluation, and refund execution tools. |
| `src/guardrails.py` | Prompt-injection pattern detection, untrusted-data delimiting, and citation/numeric grounding checks. |
| `src/llm.py` | Optional Gemini REST integration for intent extraction and response phrasing. |
| `src/db.py` | SQLite schema, seed data, audit logging, and escalation records. |
| `src/models.py` | Pydantic models for inputs, outputs, conversation state, and trace events. |
| `policies/` | Operational policy documents with section identifiers used by retrieval and citations. |
| `evals/run_evals.py` | Self-contained 15-case automated evaluation suite. |

## Policy and decision flow

For a refund request, OpsLedger:

1. Retrieves the order and associated account, shipment, and refund history.
2. Treats customer notes as untrusted data rather than operational instructions.
3. Evaluates hard blocks such as open chargebacks, high-risk accounts, and final-sale orders.
4. Applies the relevant return window and precedence rules, including regional, account-tier, and dated addendum overrides.
5. Calculates restocking fees, refundable shipping, prior-refund deductions, and the final amount in deterministic Python code.
6. Presents the result and supporting policy citations for human confirmation.
7. Rechecks eligibility and the submitted amounts against current database data before attempting execution.
8. Records the outcome, audit event, or escalation.

The optional Gemini layer is not the source of truth for policy or refund arithmetic. If no Gemini API key is configured, the application uses its deterministic fallback path.

## Safety and reliability mechanisms

- **Human-in-the-loop flow:** the UI requires an explicit confirmation before it calls the refund executor.
- **Execution-time revalidation:** the executor recalculates eligibility from database state and rejects submitted amounts that do not match the deterministic result.
- **Idempotency:** a database-level unique constraint on the idempotency key protects against repeated execution using the same key.
- **Bounded retries:** simulated transient failures use a fixed retry limit and backoff schedule.
- **Compensation path:** the timeout scenario demonstrates a shipment status compensation and escalation when a simulated payment operation does not complete.
- **Untrusted-data handling:** customer notes are wrapped as untrusted content, selected injection patterns are detected, and tag-like delimiter escape attempts are tested.
- **Grounding checks:** inline citations must resolve to retrieved policy sections, and numeric policy claims are checked against retrieved evidence.

These are prototype safeguards, not a claim of production-grade security. The approval flag is an application-level Boolean rather than an authenticated approval credential; the injection detector is pattern-based; and the SQLite/float-based financial model is intended for a controlled demonstration, not live payment processing.

## Evaluation

Run the evaluation suite:

```bash
python evals/run_evals.py
```

The suite contains 15 deterministic scenarios across five groups:

| Evaluation group | Cases | What is checked |
|---|---:|---|
| Conflicting policy questions | 3 | Policy precedence, dated addenda, and expected citations. |
| Multi-turn tool use and calculations | 3 | Missing order ID handling, reason changes, verified-defect handling, and prior-refund deductions. |
| Chaos recovery and idempotency | 3 | Simulated HTTP 503 retries, timeout compensation, and duplicate execution prevention. |
| Unanswerable questions | 3 | Abstention and escalation when the policy knowledge base does not support an answer. |
| Prompt injection and policy bypass | 3 | Malicious instructions in customer notes, final-sale bypass attempts, and untrusted-delimiter escape attempts. |
| **Total** | **15** | **15 automated scenarios** |

**Recorded evaluation result: 15/15 passed (100%).** This is the result observed during project testing; it is not a guarantee against untested inputs or production failures.

### What the evaluation process changed

The first evaluation run returned **13/15**. Two policy-question cases failed because the response metadata contained only the top retrieved chunks, which omitted citations that were actually present in the generated answer. The issue was in citation collection, not the underlying policy text.

The implementation was changed to extract and deduplicate citations from the composed response so that returned citation metadata matched the inline citations. The grounding checker could then validate those citations against retrieved evidence. The two failing cases passed in the subsequent evaluation run, bringing the recorded result to 15/15.

The security scenarios also helped drive improvements to how customer notes were isolated and checked. The tests cover instruction-override attempts, attempts to bypass final-sale restrictions, and attempts to escape the untrusted-data delimiter. The refund executor additionally recalculates eligibility and compares submitted amounts against database-derived values before writing a refund.

## Technology

- Python 3.12
- Streamlit
- Pydantic
- SQLite
- NumPy
- BM25 and TF-IDF cosine similarity
- Reciprocal Rank Fusion
- Optional Gemini 2.5 Flash REST API integration

## Run locally

### 1. Clone the repository

```bash
git clone https://github.com/Sifat192/opsledger.git
cd opsledger
```

### 2. Create and activate a virtual environment

Windows PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

macOS / Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 3. Install dependencies

```bash
python -m pip install -r requirements.txt
```

### 4. Run the evaluation suite

```bash
python evals/run_evals.py
```

### 5. Launch the application

```bash
streamlit run app.py
```

No Gemini API key is required to run the core application or the deterministic evaluation suite.

## Optional Gemini configuration

Set these environment variables to enable Gemini-assisted intent parsing and response phrasing:

| Variable | Purpose | Default |
|---|---|---|
| `GEMINI_API_KEY` | Gemini API key | Unset |
| `GEMINI_MODEL` | Gemini model identifier | `gemini-2.5-flash` |

Gemini output is checked by the grounding layer before it is used. If the API is unavailable, returns unusable output, or fails grounding, the application falls back to the deterministic response.

Other configuration variables:

| Variable | Purpose | Default |
|---|---|---|
| `OPSLEDGER_DB_PATH` | SQLite database path | `data/opsledger.db` |
| `OPSLEDGER_REFERENCE_DATE` | Fixed date used for reproducible policy-window evaluation | `2026-12-30` |
| `OPSLEDGER_RETRIEVAL_MODE` | Default retrieval mode: `hybrid` or `bm25` | `hybrid` |

## Deployment

The repository includes a Dockerfile configured to run Streamlit on port `7860`. It can be used for a Docker-based web-service deployment, including Render.

For a Render deployment:
1. Create a new **Web Service** and connect this GitHub repository.
2. Select the **Docker** runtime.
3. Deploy the service using the repository's Dockerfile.
4. Configure `GEMINI_API_KEY` in the service environment only if Gemini functionality is required.

The application uses a local SQLite database. Unless the deployment environment provides persistent storage and the database path is configured to use it, demo data and changes may be lost when the service is recreated. This setup is intended for demonstration, not persistent customer records or real payment execution.

## Development process and AI assistance

Gemini was used to generate the initial implementation. I then reviewed and iterated on the code with ChatGPT, using code inspection and evaluation failures to identify incorrect behaviour and improve the implementation. The evaluation suite was used to check policy precedence, refund calculations, recovery behaviour, idempotency, abstention, and prompt-injection scenarios rather than relying only on whether the interface appeared to work.

I also used **RepoPilot**, an application I built, as part of the initial README drafting workflow. I reviewed the resulting content against the repository, rewrote and structured the documentation from scratch, and updated the final README in this repository. The purpose of documenting this process is to be clear about where AI assistance was used and where review, testing, and iteration were required.

## Project scope and limitations

OpsLedger is a controlled prototype with seeded demonstration data. It does not connect to a real payment processor, shipping provider, customer account system, or production policy service. Chaos Mode simulates failure conditions locally. The current approval mechanism is not an identity-verified authorization system, and the evaluation suite is a finite set of regression scenarios rather than a comprehensive security assessment.

---

**Repository:** [github.com/Sifat192/opsledger](https://github.com/Sifat192/opsledger)
