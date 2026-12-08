"""RAG for the book answers: retrieval of the entries a question points at (services/retrieval.py), the check that an
answer states nothing the model was not shown (services/grounding.py), and how BookAssistant uses both."""

import asyncio
import unittest

from robot.config import ROOT
from robot.services.book_llm import HONEST, BookAssistant, drop_offer, question_request, record_text
from robot.services.books import Catalog
from robot.services.grounding import numbers_in, unsupported
from robot.services.retrieval import CatalogueIndex, tokens
from tests.test_book_llm import FakeClient

CATALOG = Catalog.load(ROOT / "data" / "catalog.csv")
GATSBY = CATALOG.lookup("9780743273565")
FOUNDATION = CATALOG.lookup("9780553293357")
TITLES = [b.title for b in CATALOG.books]


def run(coro):
    return asyncio.run(coro)


class RetrievalTest(unittest.TestCase):
    def setUp(self):
        self.index = CatalogueIndex(CATALOG.books)

    def titles(self, text, **kw):
        return [b.title for _, b in self.index.search(text, **kw)]

    def test_an_author_finds_their_books(self):
        self.assertEqual(sorted(self.titles("has Isaac Asimov written anything else?")), ["Foundation", "I Robot"])

    def test_the_book_on_the_pad_is_left_out(self):
        self.assertEqual(self.titles("anything else by Isaac Asimov?", exclude={FOUNDATION.isbn13}), ["I Robot"])

    def test_a_title_and_a_topic(self):
        self.assertEqual(self.titles("is it like Dune?", k=1), ["Dune"])
        self.assertIn("Cosmos", self.titles("any other books about space and astronomy?"))

    def test_common_words_match_nothing(self):
        self.assertEqual(self.titles("how many pages does it have?"), [])
        self.assertEqual(self.titles(""), [])

    def test_tokens_fold_plurals_and_drop_stopwords(self):
        self.assertEqual(tokens("Tell me about the aliens in this book"), ["alien"])


class GroundingTest(unittest.TestCase):
    def test_a_made_up_page_count_is_caught(self):
        self.assertEqual(unsupported("The Great Gatsby has 218 pages.", [record_text(GATSBY)]), ["number 218"])

    def test_numbers_from_the_entry_or_the_question_are_fine(self):
        self.assertEqual(unsupported("It was first published in 1925.", [record_text(GATSBY)]), [])
        self.assertEqual(unsupported("Yes, chapter 3 is the party.", ["what happens in chapter 3?"]), [])

    def test_number_words_count_but_one_does_not(self):
        self.assertEqual(numbers_in("one of three hundred"), {"three", "hundred"})
        self.assertEqual(unsupported("It spans three generations.", ["Summary: a family saga"]), ["number three"])
        self.assertEqual(numbers_in("1,000 copies"), {"1000"})

    def test_a_book_it_was_not_handed_is_caught(self):
        self.assertEqual(unsupported("If you like it, try Foundation.", [record_text(GATSBY)], TITLES), ["book 'Foundation'"])
        self.assertEqual(unsupported("Try Foundation.", [record_text(FOUNDATION)], TITLES), [])

    def test_a_one_word_title_only_counts_as_written(self):
        self.assertEqual(unsupported("It is about the cosmos and dune grass.", ["x"], TITLES), [])


class DropOfferTest(unittest.TestCase):
    def test_a_closing_offer_is_dropped(self):
        self.assertEqual(drop_offer("F. Scott Fitzgerald wrote it. Would you like a recommendation or something else?"),
                         "F. Scott Fitzgerald wrote it.")
        self.assertEqual(drop_offer("It is a classic. Is there anything else I can help with?"), "It is a classic.")

    def test_a_real_question_or_a_lone_question_stays(self):
        self.assertEqual(drop_offer("Which part do you mean?"), "Which part do you mean?")
        self.assertEqual(drop_offer("It is set in 1922. Why do you ask?"), "It is set in 1922. Why do you ask?")


class AssistantRagTest(unittest.TestCase):
    def assistant(self, *replies):
        client = FakeClient(list(replies))
        return BookAssistant(client, catalog=CATALOG), client

    def test_the_entry_has_the_year_and_series_and_says_what_it_does_not_hold(self):
        text = question_request(FOUNDATION, "when was it written?")
        self.assertIn("First published: 1951", text)
        self.assertIn("Series:", text)
        self.assertIn("page counts", text)

    def test_a_question_gets_the_entries_it_points_at(self):
        helper, client = self.assistant("Yes, Isaac Asimov also wrote I Robot.")
        reply = run(helper.answer(FOUNDATION, "has Isaac Asimov written anything else?"))
        prompt = client.sent[0][-1]["content"]
        self.assertIn("Other catalogue entry 1", prompt)
        self.assertIn("Title: I Robot", prompt)
        self.assertEqual(reply, "Yes, Isaac Asimov also wrote I Robot.")

    def test_a_made_up_fact_becomes_an_honest_answer(self):
        helper, _ = self.assistant("The Great Gatsby has 218 pages. Would you like a recommendation?")
        reply = run(helper.answer(GATSBY, "how many pages does it have?"))
        self.assertEqual(reply, HONEST.format(title="The Great Gatsby"))
        self.assertEqual(helper.last_rejected, ["number 218"])

    def test_a_made_up_explanation_falls_back_to_the_catalogue(self):
        helper, _ = self.assistant("It won the 1926 Pulitzer Prize.")
        self.assertIsNone(run(helper.explain(GATSBY)))

    def test_a_good_answer_loses_its_closing_offer(self):
        helper, _ = self.assistant("F. Scott Fitzgerald wrote it. Would you like a recommendation?")
        self.assertEqual(run(helper.answer(GATSBY, "who wrote it?")), "F. Scott Fitzgerald wrote it.")

    def test_without_a_catalogue_only_numbers_are_checked(self):
        helper = BookAssistant(FakeClient(["Try Foundation, it has 255 pages."]))
        self.assertEqual(run(helper.answer(GATSBY, "anything similar?")), HONEST.format(title="The Great Gatsby"))


if __name__ == "__main__":
    unittest.main()
