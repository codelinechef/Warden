"""Shared helpers for the unit tests."""

from types import SimpleNamespace

import pytest


class WordTokenizer:
    """Stand-in for Bge3Tokenizer in chunking tests: one token per whitespace-separated word.

    The chunker only calls count() and reads pin.sha256 (for the cache key), so its rules can
    be tested without the 17 MB BGE-M3 file. tests/test_tokenizer.py tests the real class.
    """

    pin = SimpleNamespace(repo="test/words", revision="0" * 40, sha256="a" * 64)

    def count(self, text: str) -> int:
        return len(text.split())

    def count_many(self, texts: list[str]) -> list[int]:
        return [self.count(t) for t in texts]


@pytest.fixture
def word_tok() -> WordTokenizer:
    return WordTokenizer()
