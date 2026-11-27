"""After the LLM: does its answer state anything it was not given? (The check half of RAG.)

The prompt says "use only the catalogue entries", and a small model still answers "The Great Gatsby has 218 pages"
from memory. Two kinds of claim are easy to check exactly, and they are the ones that do harm when wrong:

    numbers   every number in the answer (218, 1925, "three hundred") must appear in what the model was shown:
              the catalogue entries, the visitor's question, the conversation so far
    books     every catalogue title the answer names must appear there too (it may not bring in a book it was
              not handed: that one was not retrieved, so nothing about it was checked)

An answer that fails is not spoken; the caller uses its catalogue fallback or an honest "the catalogue doesn't say".
Words that merely sound like numbers inside a phrase ("one of the best", "a second chance") are not counted.
"""

from __future__ import annotations

import re
from typing import Iterable

NUMBER_WORDS = {
    "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
    "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
    "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100, "thousand": 1000, "million": 10 ** 6,
}
DIGITS = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).split())


def numbers_in(text: str) -> set:
    """The numbers stated in a text, as strings: digits with thousands commas removed ("1,000" -> "1000"), and
    number words ("three hundred" counts as its words: "three", "hundred")."""
    found = {m.group(0).replace(",", "").rstrip(".") for m in DIGITS.finditer(str(text or ""))}
    found |= {w for w in _plain(text).split() if w in NUMBER_WORDS}
    return found


def unsupported(reply: str, sources: Iterable[str], titles: Iterable[str] = ()) -> list:
    """What the reply states that the sources do not: ["number 218", "book 'Dune'"]; [] if it is all supported.
    sources: every text the model was shown. titles: the catalogue's titles (to see which books it names)."""
    source = "\n".join(str(s) for s in sources)
    have = numbers_in(source)
    plain_source = f" {_plain(source)} "
    problems = [f"number {n}" for n in sorted(numbers_in(reply) - have)]
    spoken = f" {_plain(reply)} "
    for title in titles:
        key = _plain(title)
        if not key or f" {key} " not in spoken or f" {key} " in plain_source:
            continue
        if " " not in key and not re.search(rf"\b{re.escape(title)}\b", str(reply)):
            continue                                       # "the cosmos is vast" is not the book Cosmos
        problems.append(f"book {title!r}")
    return problems
