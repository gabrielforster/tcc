"""Spoken replies: verbatim sentences from the one section that best matches the question.

One section, not the best sentences across passages: mixing sections produced fragments that
meant nothing out of context.
"""

import re
from dataclasses import dataclass

from collection.rag.embeddings import TfidfEmbedder
from collection.rag.index import Retrieved
from collection.voice.speak import spoken_words

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_LIST_MARKER = re.compile(r"^(?:[-*+]|\d+[.)])\s+")


@dataclass(frozen=True)
class Sentence:
    text: str
    # Scored, never spoken.
    heading: str
    document_id: str

    @property
    def words(self) -> int:
        return spoken_words(self.text)


def sentences_of(passage: Retrieved) -> list[Sentence]:
    found: list[Sentence] = []
    heading = ""
    paragraph: list[str] = []

    def flush() -> None:
        text = " ".join(paragraph)
        paragraph.clear()
        for part in _SENTENCE_END.split(text):
            part = " ".join(part.split())
            if part:
                found.append(Sentence(part, heading, passage.document_id))

    for raw in passage.text.splitlines():
        line = raw.strip()
        if not line:
            flush()
        elif line.startswith("#"):
            flush()
            heading = line.lstrip("#").strip()
        elif _LIST_MARKER.match(line):
            flush()
            paragraph.append(_LIST_MARKER.sub("", line).replace("*", ""))
            flush()
        else:
            paragraph.append(line.replace("*", ""))
    flush()
    return found


def sections_of(passages: list[Retrieved]) -> list[list[Sentence]]:
    sections: dict[tuple[str, str], list[Sentence]] = {}
    for passage in passages:
        for sentence in sentences_of(passage):
            sections.setdefault((sentence.document_id, sentence.heading), []).append(sentence)
    return list(sections.values())


def select(message: str, passages: list[Retrieved], max_words: int) -> list[Sentence]:
    # Sentences are never cut or skipped: later ones lean on earlier ones. The first is
    # spoken even if it exceeds the budget; tests/test_spoken.py keeps the corpus within it.
    sections = sections_of(passages)
    if not sections:
        return []
    units = [" ".join([section[0].heading, *(s.text for s in section)]) for section in sections]
    embedder = TfidfEmbedder().fit([*units, message])
    scores = embedder.encode(units) @ embedder.encode([message])[0]
    # `max` keeps the first of equal scores, so replies are deterministic.
    best = sections[max(range(len(sections)), key=lambda i: scores[i])]

    chosen = [best[0]]
    used = best[0].words
    for sentence in best[1:]:
        if used + sentence.words > max_words:
            break
        chosen.append(sentence)
        used += sentence.words
    return chosen
