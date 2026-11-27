"""Retrieval for the LLM (the R of RAG): which catalogue entries a visitor's words are about.

The LLM may only state what the catalogue says (services/book_llm.py), so it is handed the entries that matter:
the book on the pad, and for a free question also the entries the question points at ("is it like Dune?", "has
he written anything else?", "any other space books?"). This is a small BM25 index over the catalogue's own
fields, weighted (a title or author word counts more than a summary word); no model, no network, a few
milliseconds for a few thousand books.

    index = CatalogueIndex(catalog.books)
    index.search("anything else by Carl Sagan?", k=2, exclude={pad_isbn})   # [(score, Book), ...] best first
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Iterable

FIELD_WEIGHTS = {"title": 3.0, "author": 3.0, "series": 2.0, "subjects": 2.0, "genre": 1.5, "summary": 1.0}
STOPWORDS = frozenset(
    "a an and are as at be book books but by can could did do does for from get got have has he her him his how i "
    "if in into is it its just like me more my no not of on one or other our read reading she so some something "
    "tell than that the their them then there these they this those to too us want was we what when where which "
    "who whom why will with would wrote written write writes you your about any anything else also many much "
    "very really well good great lot lots".split())
K1, B = 1.2, 0.75
MIN_SCORE = 1.0                 # below this a match is a coincidence of common words, not what they asked about


def tokens(text: str) -> list:
    """Lower-case content words, a plural -s folded ("aliens" = "alien"), stopwords gone."""
    out = []
    for w in re.findall(r"[a-z0-9]+", str(text or "").lower()):
        if w in STOPWORDS or len(w) < 2:
            continue
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return out


def _fields(book) -> dict:
    return {"title": book.title, "author": (book.author or "").replace(";", " "), "series": book.series or "",
            "subjects": " ".join(book.subjects or ()), "genre": book.genre or "", "summary": book.summary or ""}


class CatalogueIndex:
    def __init__(self, books: Iterable):
        self.books = list(books)
        self.docs = []                                     # per book: Counter of weighted term frequencies
        for book in self.books:
            tf: Counter = Counter()
            for name, text in _fields(book).items():
                for t in tokens(text):
                    tf[t] += FIELD_WEIGHTS[name]
            self.docs.append(tf)
        self.avg_len = (sum(sum(d.values()) for d in self.docs) / len(self.docs)) if self.docs else 1.0
        df: Counter = Counter(t for d in self.docs for t in d)
        n = len(self.docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def search(self, text: str, k: int = 3, exclude: Iterable[str] = (), min_score: float = MIN_SCORE) -> list:
        """[(score, Book)] for the entries the words are about, best first, at most k, none below min_score."""
        query = set(tokens(text))
        skip = set(exclude)
        scored = []
        for book, tf in zip(self.books, self.docs):
            if book.isbn13 in skip:
                continue
            length = sum(tf.values()) or 1.0
            score = sum(self.idf[t] * tf[t] * (K1 + 1) / (tf[t] + K1 * (1 - B + B * length / self.avg_len))
                        for t in query if t in tf)
            if score >= min_score:
                scored.append((round(score, 3), book))
        scored.sort(key=lambda sb: (-sb[0], sb[1].title))
        return scored[:k]
