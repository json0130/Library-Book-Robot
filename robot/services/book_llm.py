"""The LLM's part in the book flow: explain a book and recommend similar ones, grounded in the catalogue.

The model is only ever shown real catalogue records, and told to use nothing else:

    explain    the book's own record (title, author, genre, topics, summary)
    recommend  the book plus up to three similar catalogue books to choose from, each with the reasons the
               book graph found it similar ("both about astronomy; same author: Carl Sagan")
    answer     the book's own record and the visitor's free question about it
    chat       no book yet: small talk, who the robot is, what it can do (never names books)

and its answer is checked: a recommendation must name at least one of the candidates, or it is
thrown away. Anything that goes wrong (server down, timeout, odd answer) returns None, and the
dialogue falls back to the plain catalogue text. Returning a book (shelf and storage slot) never
goes through the model, because those are facts, not language.

Books that are not in the catalogue are never sent to the model: it would answer from memory,
and that is where invented titles and plots come from.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional

from robot.services.llm import LIBRARY_SYSTEM_PROMPT, LLMError, split_sentences

log = logging.getLogger("robot.book_llm")

HISTORY_EXCHANGES = 10          # past visitor/robot pairs kept for the model (twice as many messages)
MAX_SENTENCES = 3               # replies are spoken, so they are short

GROUNDING = (
    "\n\nRight now you are talking about books from the library catalogue. Use only the facts given "
    "in the catalogue entries below. Do not add plot details, awards, dates or other facts that are not "
    "listed there, and do not mention any book that is not listed."
)


NOT_RECORDED = ("The catalogue does not record page counts, publishers, editions, prices, awards, sales or reviews, "
                "so you do not know them.")
HONEST = "I'm sorry, the catalogue doesn't tell me that about {title}."
OFFER_QUESTION = re.compile(
    r"^(would you like|do you want|want me to|shall i|should i|can i|could i|may i|is there anything|anything else|"
    r"what else|how about|would you be interested|are you interested|let me know)\b", re.I)


def record_text(book, where: bool = False) -> str:
    """The catalogue entry as the model sees it: every fact the catalogue holds about the book (where=True: also
    its shelf, for the judge)."""
    lines = [f"Title: {book.title}", f"Author: {book.author or 'unknown'}"]
    if book.genre:
        lines.append(f"Genre: {book.genre}")
    if getattr(book, "year", None):
        lines.append(f"First published: {book.year}")
    if getattr(book, "series", ""):
        index = getattr(book, "series_index", None)
        lines.append(f"Series: {book.series}" + (f", book {index}" if index else ""))
    if book.subjects:
        lines.append("Topics: " + ", ".join(book.subjects))
    if book.summary:
        lines.append(f"Summary: {book.summary}")
    if where and getattr(book, "shelf", None):
        lines.append(f"Shelf: {book.shelf}" + (f", {book.section} section" if getattr(book, "section", "") else "")
                     + (f", level {book.floor}" if getattr(book, "floor", None) is not None else ""))
    return "\n".join(lines)


def drop_offer(reply: str) -> str:
    """The reply without a closing "Would you like ...?" of its own: the robot asks what next itself, with the
    answers it understands (core/dialogue.py follow_up), and two questions in a row confuse a visitor. A reply
    that is only a question (asking what they mean) is kept."""
    sentences = split_sentences(reply)
    while len(sentences) > 1 and sentences[-1].rstrip().endswith("?") and OFFER_QUESTION.match(sentences[-1].strip()):
        sentences.pop()
    return " ".join(sentences)


def explain_request(book) -> str:
    return (f"Catalogue entry:\n{record_text(book)}\n\n"
            "The visitor asked what this book is about. Tell them in two or three short spoken sentences.")


def why_text(candidate) -> str:
    """ALL the graph's reasons for one candidate (a book_graph.Recommendation), strongest first. The model
    gets the full list; the sentence the robot speaks without it is the single Recommendation.because."""
    return "; ".join(candidate.reasons) or "similar subjects"


def recommend_request(book, candidates: list) -> str:
    """candidates: book_graph.Recommendation objects, best first."""
    listed = "\n\n".join(f"Candidate {i}:\n{record_text(c.book)}\nWhy it fits: {why_text(c)}\n"
                          f"Best single reason to give: {c.because or 'it is similar'}"
                          for i, c in enumerate(candidates, 1))
    return (f"The visitor has this book:\n{record_text(book)}\n\n"
            f"Books you may recommend (choose only from these, and say each title exactly as written):\n\n{listed}\n\n"
            "The visitor asked for something similar. In two or three short spoken sentences, recommend one or "
            "more of the candidates. Give ONE reason for each, in your own words, taken from its \"Best single "
            "reason to give\" line (the \"Why it fits\" notes are only background). Do not list several topics, "
            "and do not mention descriptions, shared words, shelves, call numbers or scores.")


CHAT_RULES = (
    "\n\nNo book is on your pad right now and you have no catalogue in front of you, so do not name or "
    "describe specific books and do not say what the library holds. Chat naturally, and answer what they "
    "actually asked first (asked how you are, say how you are). You are indoors with no window, news or "
    "internet: you do not know the weather, the news or sports results, so never say what they are. Mention "
    "that you can return, explain and recommend books once they place one on your pad only when it fits, "
    "not in every reply; if they ask for a recommendation or an explanation, ask them to place a book on your pad."
)


def question_request(book, question: str, related: list = ()) -> str:
    """related: other catalogue books the question points at (retrieval.CatalogueIndex), best first."""
    others = "".join(f"\n\nOther catalogue entry {i} (use it only if the question is about it):\n{record_text(b)}"
                     for i, b in enumerate(related, 1))
    return (f"Catalogue entry:\n{record_text(book)}{others}\n\n{NOT_RECORDED}\n\n"
            f"The visitor said: \"{question}\"\n"
            "If this is about the book, answer in at most three short spoken sentences, using only the "
            "catalogue entries and what was said earlier in this conversation. If the entries do not say, "
            "tell them plainly that the catalogue doesn't say; do not guess. If it is a general question for "
            "you (who you are, what you can do), answer that briefly and do not bring up the book unless "
            "they ask. Do not end with a question: the robot asks what they want next itself.")


def clean(reply: str) -> str:
    """One plain spoken paragraph of at most MAX_SENTENCES sentences: no markdown, labels or newlines."""
    text = re.sub(r"^\s*(assistant|robot)\s*:\s*", "", str(reply), flags=re.I)
    text = re.sub(r"[*_`#>]+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return " ".join(split_sentences(text)[:MAX_SENTENCES])


def words_of(text: str) -> str:
    """Lower-case words separated by single spaces, punctuation and hyphens gone: "Nineteen Eighty-Four" and
    "nineteen eighty four" read the same."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(text).lower()).split())


def mentions_any(text: str, books: list) -> bool:
    """True if the reply names one of the books by title, ignoring case and punctuation, as whole words. This is
    the check that discards a recommendation naming none of the candidates; it only forgives how a title is
    spelled, not which book is named."""
    spoken = f" {words_of(text)} "
    return any(f" {words_of(b.title)} " in spoken for b in books if words_of(b.title))


class BookAssistant:
    """Asks the AI server's LLM about catalogue books. client: services.llm.LLMClient (or any object
    with chat(messages) -> str that raises LLMError)."""

    def __init__(self, client, system: str = LIBRARY_SYSTEM_PROMPT, catalog=None):
        """catalog: services.books.Catalog. With it a question also gets the catalogue entries it points at
        (retrieval.py), and every answer is checked against what the model was shown (grounding.py)."""
        self.client = client
        self.system = system + GROUNDING
        self.chat_system = system + CHAT_RULES
        self.history: list[dict] = []
        self.catalog = catalog
        self._index = None
        self.last_rejected: list = []       # what the last answer stated without support ([] if it was fine)

    @property
    def index(self):
        if self._index is None and self.catalog is not None and getattr(self.catalog, "books", None):
            from robot.services.retrieval import CatalogueIndex
            self._index = CatalogueIndex(self.catalog.books)
        return self._index

    def related(self, question: str, book=None, k: int = 2) -> list:
        """The catalogue books (besides the one on the pad) that the question is about."""
        index = self.index
        if index is None:
            return []
        return [b for _, b in index.search(question, k=k, exclude={book.isbn13} if book is not None else ())]

    def grounded(self, reply: str, facts: list) -> Optional[str]:
        """The reply if everything it states is in `facts` or the conversation so far; else None (last_rejected says
        why). Without a catalogue only the numbers are checked."""
        from robot.services.grounding import unsupported
        if not reply:
            return reply
        titles = [b.title for b in getattr(self.catalog, "books", [])] if self.catalog is not None else []
        problems = unsupported(reply, list(facts) + [m["content"] for m in self.history], titles)
        if problems:
            self.last_rejected = problems
            log.warning("LLM answer not supported by the catalogue (%s); not used: %r", ", ".join(problems), reply)
            return None
        return reply

    def reset(self) -> None:
        """Forget the conversation (the visitor left, or a new book started)."""
        self.history.clear()

    def hear(self, text: str) -> None:
        """The visitor said this. Every visitor utterance goes here, whoever ends up answering it."""
        self._remember("user", text)

    def said(self, text: str) -> None:
        """The robot said this, whether the LLM worded it or not (hello, announcements, catalogue text), so
        the model sees the conversation as it really went and doesn't greet or introduce itself again."""
        self._remember("assistant", text)

    def _remember(self, role: str, text: str) -> None:
        self.history.append({"role": role, "content": text})
        del self.history[:-2 * HISTORY_EXCHANGES]

    async def explain(self, book) -> Optional[str]:
        """A spoken explanation of a catalogue book, or None if the model is unavailable or states something the
        entry does not (the dialogue then reads the catalogue summary)."""
        self.last_rejected = []
        reply = await self._ask(explain_request(book))
        return self.grounded(drop_offer(reply or ""), [record_text(book)]) or None

    async def recommend(self, book, candidates: list) -> Optional[str]:
        """A spoken recommendation naming at least one of the candidates (Recommendation objects), or None."""
        self.last_rejected = []
        if not candidates:
            return None
        reply = await self._ask(recommend_request(book, candidates))
        if reply and not mentions_any(reply, [c.book for c in candidates]):
            log.warning("recommendation names none of the candidates; discarded: %r", reply)
            self.last_rejected = ["names none of the candidates"]
            return None
        facts = [record_text(book)] + [f"{record_text(c.book)}\n{why_text(c)}\n{c.because or ''}" for c in candidates]
        return self.grounded(drop_offer(reply or ""), facts) or None

    async def answer(self, book, question: str) -> Optional[str]:
        """A spoken answer to a free question about a catalogue book, from its entry and the entries the question
        points at (retrieval); None if the model is unavailable. Earlier questions and answers are part of the
        prompt, so "and who wrote it?" makes sense. An answer stating what no entry says (a page count, a date) is
        replaced by an honest "the catalogue doesn't tell me that"."""
        self.last_rejected = []
        related = self.related(question, book)
        reply = await self._ask(question_request(book, question, related))
        if not reply:
            return None
        checked = self.grounded(drop_offer(reply), [record_text(b) for b in (book, *related)] + [question])
        return checked if checked is not None else HONEST.format(title=book.title)

    async def chat(self, said: str) -> Optional[str]:
        """A spoken reply to small talk or a question before any book is on the pad, or None if the model
        is unavailable. Names no books and no numbers it was not told: the model has no catalogue to draw on."""
        self.last_rejected = []
        reply = await self._ask(said, system=self.chat_system)
        return self.grounded(reply or "", [said]) or None

    async def _ask(self, prompt: str, system: Optional[str] = None) -> Optional[str]:
        """Send the conversation so far with `prompt` as the visitor's latest turn: for a question that is
        the words they said, for explain/recommend the catalogue request. The visitor's real words are
        already the last item of the history (hear), so the prompt replaces them instead of repeating them."""
        earlier = self.history[:-1] if self.history and self.history[-1]["role"] == "user" else self.history
        messages = ([{"role": "system", "content": system or self.system}] + earlier
                    + [{"role": "user", "content": prompt}])
        try:
            reply = await asyncio.get_running_loop().run_in_executor(None, self.client.chat, messages)
        except LLMError as exc:
            log.warning("LLM unavailable, using the catalogue text instead: %s", exc)
            return None
        reply = clean(reply)
        if not reply:
            log.warning("LLM returned an empty answer, using the catalogue text instead")
        return reply
