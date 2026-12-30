from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path
from typing import Optional

import numpy as np

from src.config import POLICIES_DIR
from src.models import PolicyChunk

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "in",
    "is", "it", "may", "not", "of", "on", "or", "that", "the", "to", "will", "with",
}


def tokenize(text: str) -> list[str]:
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS and len(t) > 1]


def load_policy_chunks(policies_dir: Optional[Path] = None) -> list[PolicyChunk]:
    target_dir = Path(policies_dir) if policies_dir else POLICIES_DIR
    chunks: list[PolicyChunk] = []

    for md_path in sorted(target_dir.glob("*.md")):
        raw = md_path.read_text(encoding="utf-8")
        doc_id = md_path.name
        title_match = re.search(r"^#\s+(.+)$", raw, re.MULTILINE)
        doc_title = title_match.group(1).strip() if title_match else doc_id

        parts = re.split(r"(?=^##\s+§)", raw, flags=re.MULTILINE)
        for part in parts:
            part = part.strip()
            sec_match = re.match(r"^##\s+§([0-9]+\.[0-9]+)\s*(.*)$", part, re.MULTILINE)
            if not sec_match:
                continue
            section = sec_match.group(1).strip()
            sec_heading = sec_match.group(2).strip()
            body = part.splitlines()[1:]
            text = f"{doc_title} — §{section} {sec_heading}\n" + "\n".join(body).strip()
            chunks.append(
                PolicyChunk(
                    chunk_id=f"{doc_id}#{section}",
                    doc_id=doc_id,
                    title=doc_title,
                    section=section,
                    text=text,
                )
            )
    return chunks


class HybridPolicyRetriever:
    """Section-aware BM25 + TF-IDF Cosine Vector retriever with Reciprocal Rank Fusion (RRF)."""

    def __init__(self, policies_dir: Optional[Path] = None) -> None:
        self.chunks = load_policy_chunks(policies_dir)
        self.doc_tokens = [tokenize(c.text) for c in self.chunks]
        self.doc_lens = [len(toks) for toks in self.doc_tokens]
        self.avg_dl = (sum(self.doc_lens) / len(self.doc_lens)) if self.doc_lens else 1.0
        self.n_docs = len(self.chunks)

        # Build document frequency & vocabulary
        self.df: Counter[str] = Counter()
        for toks in self.doc_tokens:
            for t in set(toks):
                self.df[t] += 1

        self.vocab = {term: idx for idx, term in enumerate(sorted(self.df.keys()))}
        self.idf_vec = np.array(
            [math.log((self.n_docs + 1) / (self.df[t] + 1)) + 1.0 for t in sorted(self.df.keys())],
            dtype=np.float32,
        )
        self.tfidf_matrix = self._build_tfidf_matrix()

    def _build_tfidf_matrix(self) -> np.ndarray:
        if self.n_docs == 0 or not self.vocab:
            return np.zeros((0, 0), dtype=np.float32)
        mat = np.zeros((self.n_docs, len(self.vocab)), dtype=np.float32)
        for row_idx, toks in enumerate(self.doc_tokens):
            counts = Counter(toks)
            for term, tf in counts.items():
                col_idx = self.vocab[term]
                mat[row_idx, col_idx] = (1.0 + math.log(tf)) * self.idf_vec[col_idx]
            norm = np.linalg.norm(mat[row_idx])
            if norm > 0:
                mat[row_idx] /= norm
        return mat

    def _bm25_scores(self, query_tokens: list[str], k1: float = 1.5, b: float = 0.75) -> list[float]:
        scores: list[float] = []
        for idx, toks in enumerate(self.doc_tokens):
            counts = Counter(toks)
            dl = self.doc_lens[idx]
            s = 0.0
            for qt in query_tokens:
                tf = counts.get(qt, 0)
                if tf == 0:
                    continue
                df = self.df.get(qt, 0)
                idf = math.log(1.0 + (self.n_docs - df + 0.5) / (df + 0.5))
                denom = tf + k1 * (1.0 - b + b * dl / self.avg_dl)
                s += idf * (tf * (k1 + 1.0) / denom)
            scores.append(s)
        return scores

    def _vector_scores(self, query_tokens: list[str]) -> list[float]:
        if self.tfidf_matrix.size == 0:
            return [0.0] * self.n_docs
        q_vec = np.zeros(len(self.vocab), dtype=np.float32)
        counts = Counter(query_tokens)
        for term, tf in counts.items():
            if term in self.vocab:
                col_idx = self.vocab[term]
                q_vec[col_idx] = (1.0 + math.log(tf)) * self.idf_vec[col_idx]
        norm = np.linalg.norm(q_vec)
        if norm == 0:
            return [0.0] * self.n_docs
        q_vec /= norm
        sims = self.tfidf_matrix @ q_vec
        return [float(x) for x in sims]

    def search(self, query: str, top_k: int = 5, mode: str = "hybrid") -> list[PolicyChunk]:
        q_tokens = tokenize(query)
        if not q_tokens or self.n_docs == 0:
            return []

        bm25 = self._bm25_scores(q_tokens)
        if mode == "bm25":
            ranked = sorted(range(self.n_docs), key=lambda i: bm25[i], reverse=True)
            results: list[PolicyChunk] = []
            for idx in ranked[:top_k]:
                if bm25[idx] <= 0:
                    continue
                c = self.chunks[idx].model_copy(update={"score": round(bm25[idx], 4), "method": "bm25"})
                results.append(c)
            return results

        # Hybrid: Reciprocal Rank Fusion (RRF) of BM25 + TF-IDF Cosine Vector
        vec = self._vector_scores(q_tokens)
        bm25_order = sorted(range(self.n_docs), key=lambda i: bm25[i], reverse=True)
        vec_order = sorted(range(self.n_docs), key=lambda i: vec[i], reverse=True)

        bm25_rank = {idx: r + 1 for r, idx in enumerate(bm25_order)}
        vec_rank = {idx: r + 1 for r, idx in enumerate(vec_order)}

        rrf_k = 60
        fused: dict[int, float] = {}
        for idx in range(self.n_docs):
            if bm25[idx] <= 0 and vec[idx] <= 0:
                continue
            fused[idx] = (1.0 / (rrf_k + bm25_rank[idx])) + (1.0 / (rrf_k + vec_rank[idx]))

        ranked = sorted(fused.keys(), key=lambda i: fused[i], reverse=True)
        return [
            self.chunks[idx].model_copy(update={"score": round(fused[idx], 5), "method": "hybrid_rrf"})
            for idx in ranked[:top_k]
        ]

    def get_chunks_by_citations(self, citations: list[str]) -> list[PolicyChunk]:
        wanted = {c.strip("[] ").lower() for c in citations}
        matched: list[PolicyChunk] = []
        for ch in self.chunks:
            key = f"{ch.doc_id} §{ch.section}".lower()
            if key in wanted:
                matched.append(ch.model_copy(update={"score": 1.0, "method": "rule_citation"}))
        return matched
