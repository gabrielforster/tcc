"""Embedders; TF-IDF is corpus-fitted, so only the sentence-transformer is tenant-stable."""

from abc import ABC, abstractmethod
from functools import cache

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.pipeline import FeatureUnion

from collection.config import settings


class Embedder(ABC):
    name: str

    @abstractmethod
    def fit(self, texts: list[str]) -> "Embedder": ...

    @abstractmethod
    def encode(self, texts: list[str]) -> np.ndarray:
        """Rows of unit-normalised vectors, so cosine similarity is a dot product."""


def _normalise(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    return matrix / np.where(norms == 0, 1.0, norms)


class TfidfEmbedder(Embedder):
    name = "tfidf"

    def __init__(self, max_features: int = 50_000) -> None:
        self.vectoriser = FeatureUnion(
            [
                (
                    "word",
                    TfidfVectorizer(
                        ngram_range=(1, 2), sublinear_tf=True, max_features=max_features
                    ),
                ),
                # Character n-grams cover Portuguese inflection without a stemmer.
                (
                    "char",
                    TfidfVectorizer(
                        analyzer="char_wb",
                        ngram_range=(3, 5),
                        sublinear_tf=True,
                        max_features=max_features,
                    ),
                ),
            ]
        )
        self._fitted = False

    def fit(self, texts: list[str]) -> "TfidfEmbedder":
        self.vectoriser.fit(texts)
        self._fitted = True
        return self

    def encode(self, texts: list[str]) -> np.ndarray:
        if not self._fitted:
            raise RuntimeError("Call fit() before encode(): TF-IDF is corpus-dependent.")
        return _normalise(np.asarray(self.vectoriser.transform(texts).todense(), dtype=float))


@cache
def _load_model(name: str):
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(name)


class SentenceTransformerEmbedder(Embedder):
    name = "sentence-transformer"

    def __init__(self, model: str | None = None):
        self.model_name = model or settings.embedding_model

    def _load(self):
        return _load_model(self.model_name)

    def fit(self, texts: list[str]) -> "SentenceTransformerEmbedder":
        self._load()
        return self

    def encode(self, texts: list[str]) -> np.ndarray:
        vectors = self._load().encode(texts, convert_to_numpy=True, show_progress_bar=False)
        return _normalise(np.asarray(vectors, dtype=float))


EMBEDDERS: dict[str, type[Embedder]] = {
    "tfidf": TfidfEmbedder,
    "sentence-transformer": SentenceTransformerEmbedder,
}


def get_embedder(name: str = "sentence-transformer") -> Embedder:
    if name not in EMBEDDERS:
        raise ValueError(f"Unknown embedder: {name!r}. Available: {', '.join(EMBEDDERS)}")
    return EMBEDDERS[name]()
