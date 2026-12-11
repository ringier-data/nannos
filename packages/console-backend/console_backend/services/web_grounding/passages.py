"""Question-focused passage selection: return only the parts of a page that answer the
agent's question, within a character budget.

The default is lexical (BM25 over paragraph chunks), which costs nothing and runs in
microseconds. German compounds and inflection defeat exact-token matching ("Versicherungen",
"Versicherungsprämien"), so every token also contributes a 5-character prefix, the classic
truncation stemmer that does well on German and French without a language model.

An optional semantic re-rank (``WEB_FETCH_RERANK=embeddings``) re-scores the lexical top
chunks with the gateway's embedding model. It helps when the question and the page share
meaning but not words; it costs one embeddings call per fetch call (all pages batched).

The selected chunks are returned in document order, so a passage reads as the page reads.
The lead chunk (headline + first paragraph, where news carries who/what/when) is kept when
the budget allows, because it is the part most often needed and least often matched.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

_TOKEN = re.compile(r"\w+", re.UNICODE)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_PREFIX = 5

# Function words that match everywhere and say nothing (en/de/fr). Kept short on purpose:
# BM25's IDF already discounts the rest.
_STOPWORDS = frozenset(
    """
    a an and are as at be by for from has have in is it its of on or that the this to was were will with what
    which who when how why about after der die das den dem des ein eine einer eines einem und oder ist sind war
    waren wird werden mit von zu zum zur im in am an auf aus bei fur für nach uber über um wie was wer wann
    warum gibt es sich nicht auch als noch nur le la les un une des du de et ou est sont dans pour par sur avec
    au aux qui que quoi
    """.split()
)


def _fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))


def tokens(text: str) -> list[str]:
    out = []
    for tok in _TOKEN.findall(_fold(text)):
        if tok in _STOPWORDS or (len(tok) < 2 and not tok.isdigit()):
            continue
        out.append(tok)
        if len(tok) > _PREFIX:
            out.append(tok[:_PREFIX] + "~")
    return out


def chunk_text(text: str, target_chars: int = 900, short_chars: int = 240) -> list[str]:
    """Paragraph chunks: a paragraph is a chunk; runs of SHORT paragraphs (headlines, one-line
    leads, list items) are merged up to ``target_chars``; a paragraph longer than 1.5×
    ``target_chars`` is split on sentence ends. A short paragraph is never merged into a long
    one, so a two-line fact next to a wall of unrelated text keeps its own score."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]
    pieces: list[str] = []
    for para in paragraphs:
        if len(para) <= target_chars * 1.5:
            pieces.append(para)
            continue
        cur = ""
        for sent in _SENTENCE_END.split(para):
            if cur and len(cur) + len(sent) + 1 > target_chars:
                pieces.append(cur)
                cur = sent
            else:
                cur = f"{cur} {sent}".strip()
        if cur:
            pieces.append(cur)
    chunks: list[str] = []
    buf = ""
    for piece in pieces:
        mergeable = buf and len(buf) < short_chars and len(piece) < short_chars
        if mergeable and len(buf) + len(piece) + 1 <= target_chars:
            buf = f"{buf}\n{piece}"
        else:
            if buf:
                chunks.append(buf)
            buf = piece
    if buf:
        chunks.append(buf)
    return chunks


def bm25_scores(query: str, chunks: Sequence[str], k1: float = 1.2, b: float = 0.75) -> list[float]:
    q = tokens(query)
    docs = [tokens(c) for c in chunks]
    if not q or not docs:
        return [0.0] * len(chunks)
    n = len(docs)
    avgdl = sum(len(d) for d in docs) / n or 1.0
    df = Counter(t for d in docs for t in set(d))
    scores = []
    for d in docs:
        tf = Counter(d)
        s = 0.0
        for t in set(q):
            if t not in tf:
                continue
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            s += idf * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * len(d) / avgdl))
        scores.append(s)
    return scores


Embed = Callable[[list[str]], Awaitable[list[list[float]]]]


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


@dataclass
class Selection:
    passages: list[str]
    total_chunks: int
    matched: bool  # False: nothing matched the question; the lead of the page was returned


def select_by_scores(chunks: list[str], scores: list[float], max_chars: int) -> Selection:
    if not chunks:
        return Selection([], 0, False)
    matched = any(s > 0 for s in scores)
    if not matched:
        picked, used = [], 0
        for i, c in enumerate(chunks):
            if used + len(c) > max_chars and picked:
                break
            picked.append(i)
            used += len(c)
        return Selection([_trim(chunks[i], max_chars) for i in picked], len(chunks), False)
    ranked = sorted(range(len(chunks)), key=lambda i: (-scores[i], i))
    picked, used = [], 0
    # The lead joins first when it fits in a third of the budget: it dates and frames the page.
    if len(chunks[0]) <= max_chars // 3:
        picked.append(0)
        used += len(chunks[0])
    best_taken = False
    for i in ranked:
        if i in picked or scores[i] <= 0:
            continue
        if used + len(chunks[i]) > max_chars:
            if not best_taken:
                # The best match is longer than what is left: take it anyway, trimmed below.
                picked.append(i)
                used = max_chars
                best_taken = True
            continue
        picked.append(i)
        used += len(chunks[i])
        best_taken = True
    picked.sort()
    remaining = max_chars
    out = []
    for i in picked:
        text = _trim(chunks[i], remaining)
        if not text:
            break
        out.append(text)
        remaining -= len(text)
    return Selection(out, len(chunks), True)


def _trim(text: str, budget: int) -> str:
    if budget <= 0:
        return ""
    if len(text) <= budget:
        return text
    cut = text[: max(0, budget - 1)]
    space = cut.rfind(" ")
    return (cut[:space] if space > budget * 0.6 else cut).rstrip() + "…"


def select_passages(question: str, text: str, max_chars: int) -> Selection:
    chunks = chunk_text(text)
    return select_by_scores(chunks, bm25_scores(question, chunks), max_chars)


async def rerank_with_embeddings(
    question: str, pages: list[list[str]], lexical: list[list[float]], embed: Embed, top_k: int = 6
) -> list[list[float]]:
    """Blend lexical scores with cosine similarity for each page's lexical top-``top_k``
    chunks, in ONE embeddings call for all pages. Chunks outside a page's top-k keep score 0
    so the budget goes to the re-ranked ones. Returns new score lists, aligned with ``pages``."""
    candidates: list[tuple[int, int]] = []
    for p, scores in enumerate(lexical):
        order = sorted(range(len(scores)), key=lambda i: -scores[i])[:top_k]
        candidates += [(p, i) for i in order]
    if not candidates:
        return lexical
    vectors = await embed([question] + [pages[p][i] for p, i in candidates])
    qv, cvs = vectors[0], vectors[1:]
    out = [[0.0] * len(s) for s in lexical]
    for (p, i), v in zip(candidates, cvs, strict=True):
        lex = lexical[p][i]
        top = max(lexical[p]) or 1.0
        # Cosine dominates; lexical breaks ties and rewards exact names and numbers.
        out[p][i] = _cosine(qv, v) + 0.25 * (lex / top)
    return out
