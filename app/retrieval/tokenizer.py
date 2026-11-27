"""Shared text processing for catalog indexing and requests."""

import re
import unicodedata

import jieba
from nltk.stem.snowball import SnowballStemmer


_CHINESE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]+")
_IDENTIFIER_BOUNDARY = re.compile(
    r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|(?<=[A-Za-z])(?=[0-9])"
)
_LATIN_WORDS = re.compile(r"[^\W_]+", re.UNICODE)
_STEMMER = SnowballStemmer("english")
_STOPWORDS = frozenset(
    "a an and are as at be by for from how in is it of on or show the to what which with"
    " 的 了 在 和 与 请 帮 我 查询 显示".split()
)
_SEGMENTER = jieba.Tokenizer()


def _latin_terms(text: str):
    for word in _LATIN_WORDS.findall(_IDENTIFIER_BOUNDARY.sub(" ", text)):
        lowered = word.lower()
        if len(lowered) <= 128 and lowered not in _STOPWORDS:
            yield _STEMMER.stem(lowered) if lowered.isascii() else lowered


def bilingual_tokenize(text: str) -> str:
    """Generate safe, space-separated lexemes for the PostgreSQL simple config."""
    normalized = unicodedata.normalize("NFKC", text)
    parts = []
    fallback = []
    start = 0
    for match in _CHINESE.finditer(normalized):
        parts.extend(_latin_terms(normalized[start : match.start()]))
        han = match.group()
        parts.extend(word for word in _SEGMENTER.cut_for_search(han) if word not in _STOPWORDS)
        fallback.extend(han[index:index + width] for width in (2, 3) for index in range(len(han) - width + 1))
        start = match.end()
    parts.extend(_latin_terms(normalized[start:]))
    known = set(parts) | _STOPWORDS
    return " ".join([*parts, *(word for word in dict.fromkeys(fallback) if word not in known)])


def disjunctive_tsquery(text: str, *, max_terms: int = 48) -> str:
    tokens = list(dict.fromkeys(bilingual_tokenize(text).split()))[:max_terms]
    return " | ".join(tokens)
