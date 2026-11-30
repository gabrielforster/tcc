"""Faithfulness of an answer to its retrieved passages: numbers, sentences, citations."""

import re
from dataclasses import dataclass, field

import numpy as np

from collection.rag.embeddings import TfidfEmbedder
from collection.rag.index import Retrieved

# Low on purpose: tuned to catch inventions, not certify correctness.
SUPPORT_THRESHOLD = 0.18
_NUMBER_PATTERN = re.compile(r"\d[\d.,]*")
_SENTENCE_PATTERN = re.compile(r"(?<=[.!?:])\s+|\n+")
_CITATION_LINE = re.compile(r"^\s*fontes?\s*:\s*(.+)$", re.IGNORECASE | re.MULTILINE)


def normalise_number(raw: str) -> str:
    """`1.234,56` and `1234.56` both become `1234.56`."""
    text = raw.strip().rstrip(".,")
    if not text:
        return ""
    if "," in text:
        # pt-BR: full stop groups thousands, comma is the decimal mark.
        text = text.replace(".", "").replace(",", ".")
    elif text.count(".") == 1:
        whole, _, fraction = text.partition(".")
        # Three digits after a non-zero lead is grouping, not a decimal.
        if len(fraction) == 3 and whole and whole[0] != "0":
            text = whole + fraction
    else:
        text = text.replace(".", "")
    try:
        value = float(text)
    except ValueError:
        return raw.strip()
    return f"{value:.10g}"


def numbers_in(text: str) -> list[str]:
    found = (normalise_number(match.group()) for match in _NUMBER_PATTERN.finditer(text))
    return [number for number in found if number]


def citations_in(text: str) -> list[str]:
    cited: list[str] = []
    for match in _CITATION_LINE.finditer(text):
        for part in match.group(1).split(","):
            name = part.strip().strip(".;")
            if name:
                cited.append(name)
    return list(dict.fromkeys(cited))


def without_citations(text: str) -> str:
    return _CITATION_LINE.sub("", text).strip()


def sentences_in(text: str) -> list[str]:
    # Lead-ins ending in ":" and the Fonte line are boilerplate in both arms, not claims.
    body = _CITATION_LINE.sub("", text)
    parts = (" ".join(part.split()) for part in _SENTENCE_PATTERN.split(body))
    return [part for part in parts if len(part.split()) > 2 and not part.endswith(":")]


@dataclass
class Faithfulness:
    sentence_support: float
    numeric_support: float
    unsupported_sentences: list[str] = field(default_factory=list)
    unsupported_numbers: list[str] = field(default_factory=list)
    invalid_citations: list[str] = field(default_factory=list)
    cited: list[str] = field(default_factory=list)

    @property
    def faithful(self) -> bool:
        return not (self.unsupported_numbers or self.unsupported_sentences)

    @property
    def citations_valid(self) -> bool:
        return not self.invalid_citations

    def as_row(self) -> dict[str, object]:
        return {
            "sentence_support": round(self.sentence_support, 4),
            "numeric_support": round(self.numeric_support, 4),
            "faithful": self.faithful,
            "citations_valid": self.citations_valid,
            "unsupported_numbers": len(self.unsupported_numbers),
            "unsupported_sentences": len(self.unsupported_sentences),
        }


def _units(passages: list[str]) -> list[str]:
    # Whole chunks punish short sentences on cosine; sentence pieces give a fair match.
    units = list(passages)
    for passage in passages:
        units.extend(part for part in (p.strip() for p in _SENTENCE_PATTERN.split(passage)) if part)
    return units


def _quoted(sentence: str, passages: list[str]) -> bool:
    needle = " ".join(sentence.lower().split())
    return any(needle in " ".join(passage.lower().split()) for passage in passages)


def _support_scores(sentences: list[str], passages: list[str]) -> np.ndarray:
    units = _units(passages)
    embedder = TfidfEmbedder().fit(units + sentences)
    unit_vectors = embedder.encode(units)
    sentence_vectors = embedder.encode(sentences)
    scores = (sentence_vectors @ unit_vectors.T).max(axis=1)
    for position, sentence in enumerate(sentences):
        if _quoted(sentence, passages):
            scores[position] = 1.0
    return scores


def evaluate(
    answer: str,
    passages: list[Retrieved],
    threshold: float = SUPPORT_THRESHOLD,
    prior_passages: list[Retrieved] | None = None,
) -> Faithfulness:
    # Prior passages count as evidence, so restating an earlier turn's fact is not a
    # hallucination.
    cited = citations_in(answer)
    evidence = list(passages) + list(prior_passages or [])
    sources = [hit.document_id for hit in evidence]
    invalid = [name for name in cited if name not in sources]

    sentences = sentences_in(answer)
    texts = [" ".join(hit.text.split()) for hit in evidence]

    if not sentences:
        return Faithfulness(1.0, 1.0, cited=cited, invalid_citations=invalid)
    if not texts:
        return Faithfulness(
            sentence_support=0.0,
            numeric_support=0.0 if numbers_in(answer) else 1.0,
            unsupported_sentences=sentences,
            unsupported_numbers=numbers_in(answer),
            invalid_citations=invalid,
            cited=cited,
        )

    scores = _support_scores(sentences, texts)
    unsupported_sentences = [
        sentence for sentence, score in zip(sentences, scores, strict=True) if score < threshold
    ]

    supported_numbers = set()
    for text in texts:
        supported_numbers.update(numbers_in(text))
    claimed = numbers_in(_CITATION_LINE.sub("", answer))
    unsupported_numbers = [number for number in claimed if number not in supported_numbers]

    return Faithfulness(
        sentence_support=float(scores.mean()),
        numeric_support=1.0 - (len(unsupported_numbers) / len(claimed)) if claimed else 1.0,
        unsupported_sentences=unsupported_sentences,
        unsupported_numbers=unsupported_numbers,
        invalid_citations=invalid,
        cited=cited,
    )
