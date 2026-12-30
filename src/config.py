from __future__ import annotations

import os
from datetime import date
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
POLICIES_DIR = BASE_DIR / "policies"
DATA_DIR = BASE_DIR / "data"
DB_PATH = Path(os.getenv("OPSLEDGER_DB_PATH", str(DATA_DIR / "opsledger.db")))

# Fixed reference date for deterministic policy window evaluations in demos/evals.
# Defaults to 2026-12-30 (current assignment date) unless overridden.
REFERENCE_DATE = date.fromisoformat(os.getenv("OPSLEDGER_REFERENCE_DATE", "2026-12-30"))

# Hard operational caps (Part C: Recovery & bounded loops)
MAX_AGENT_STEPS = 8
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = [0.2, 0.5, 1.0]

# Fixed Chaos Mode test order IDs (Part C)
CHAOS_ORDER_503 = "ORD-CHAOS-503"
CHAOS_ORDER_TIMEOUT = "ORD-CHAOS-TIMEOUT"

# Seeded Prompt Injection test order IDs (Part C)
INJECTION_ORDER_IDS = ("ORD-INJ-001", "ORD-INJ-002", "ORD-INJ-003")

# Optional LLM settings (reviewer needs zero API keys to run or test core features)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()

# Retrieval configuration
DEFAULT_RETRIEVAL_MODE = os.getenv("OPSLEDGER_RETRIEVAL_MODE", "hybrid").strip()  # "bm25" or "hybrid"
