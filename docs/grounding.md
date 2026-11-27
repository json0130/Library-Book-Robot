# Keeping the LLM to the catalogue (RAG)

The robot's LLM (Qwen3-1.7B on the Jetson, or the AI server) words the answers, but every fact about a book must
come from the library's catalogue (`data/catalog.csv`). A small model asked "how many pages does The Great Gatsby
have?" answers "218 pages" from memory, and that is worse than "I don't know". So the robot retrieves what the
model may use, and then checks what it said against it.

## 1. Retrieve (`robot/services/retrieval.py`)

- **The book on the pad.** Its whole catalogue entry goes into the prompt: title, author, genre, first published,
  series, topics and summary (`book_llm.record_text`). The year and the series used to be left out, so the model
  guessed them.
- **The books a question points at.** For a free question about the book ("has he written anything else?", "is it
  like Dune?", "any other space books?"), a BM25 search over the catalogue adds up to two more entries. Title,
  author, series and topic words count most. It's pure Python with no new dependencies, and takes a few
  milliseconds for thousands of books.
- **What the catalogue does not hold.** The prompt says it outright: no page counts, publishers, editions, prices,
  awards, sales or reviews. It also says to tell the visitor plainly when the entries don't answer the question.
- **Recommendations** already use retrieval: the book graph picks the candidates, and the model may only choose
  among them.

## 2. Check (`robot/services/grounding.py`)

Every LLM answer is checked before it is spoken, against exactly what the model was shown: the entries, the
visitor's words and the conversation so far. The instructions are not part of that, so "two or three sentences"
doesn't license a "three".

- **Numbers.** Every number in the answer, in digits or words ("218", "1925", "three hundred"), must appear there.
  "One" is not counted ("one of the best").
- **Books.** Every catalogue title the answer names must have been handed to the model. A one-word title only
  counts as written: "the cosmos" is not the book Cosmos.

When an answer fails the check, it is not spoken:

| request | instead |
|---|---|
| a question about the book | "I'm sorry, the catalogue doesn't tell me that about \<title\>." |
| explain | the catalogue summary |
| recommend | the deterministic recommendation sentence |
| small talk | the usual nudge ("Place a book on the pad ...") |

The scenario transcripts show `llm answer: reply REJECTED, not in the catalogue (number 218)`.

## 3. Things the robot says itself

- **The weather and the news.** The robot is indoors with no window, so it can't know them and doesn't ask the LLM:
  "I can't see outside from in here ...". With a book on the pad, this only happens when the question is about
  now or outside, because "does it rain a lot in Dune?" is about the book.
- **What next.** A closing "Would you like ...?" / "Is there anything else ...?" is cut from LLM answers
  (`book_llm.drop_offer`). The robot asks what next itself, with answers it understands, so the visitor no longer
  gets two questions in a row. An answer that is only a question ("Which part do you mean?") is kept.

## Limits

The check catches made-up numbers and books, which are the errors that do the most harm. It does not catch a
made-up plot detail in words ("Gatsby dies at the end" when the summary doesn't say). The prompt and the
catalogue fallbacks are the defence there, and the scenario judge (`python -m robot scenarios judge`, docs/testing.md)
flags such answers as `grounded=no`. Tests: tests/test_grounding.py.
