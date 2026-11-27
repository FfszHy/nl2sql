"""Apply published catalog intent and relationship rules."""

import hashlib
import json
import unicodedata
from collections.abc import Iterable, Iterator, Sequence

from app.core.errors import AgentError


_CJK_NAMES = ("CJK ", "HIRAGANA ", "KATAKANA ", "HANGUL ", "BOPOMOFO ")
_TYPOGRAPHY = str.maketrans({
    "\u2018": "'", "\u2019": "'",
    "-": " ", "\u2010": " ", "\u2011": " ", "\u2012": " ", "\u2013": " ", "\u2014": " ",
})
METRIC_CHOICE_QUESTION_ID = "catalog-metric-choice"
METRIC_CONFIRMATION_QUESTION_ID = "catalog-metric-confirmation"
RESTATE_METRIC_OPTION_ID = "restate-metric"


def metric_option_id(reference: tuple[str, str]) -> str:
    label = json.dumps(reference, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(label.encode()).hexdigest()[:24]


def confirmed_metric_reference(evidence: dict) -> tuple[str, str] | None:
    if confirmation := evidence.get("metric_confirmation"):
        reference = confirmation["asset_id"], confirmation["version"]
        if any(item.get("asset_type") == "METRIC" and (item["asset_id"], item["version"]) == reference
               for item in evidence["knowledge_refs"]):
            return reference
        raise AgentError("UNDISCLOSED_METRIC", "The confirmed metric version is unavailable in the evidence.", 422)
    answer = next((item["option_ids"][0] for item in evidence["clarifications"]
                   if item["id"] == METRIC_CHOICE_QUESTION_ID), None)
    if answer is None:
        return None
    for doc in evidence["knowledge_refs"]:
        if doc.get("asset_type") == "METRIC":
            reference = doc["asset_id"], doc["version"]
            if metric_option_id(reference) == answer:
                return reference
    raise AgentError("UNDISCLOSED_METRIC", "The confirmed metric version is unavailable in the evidence.", 422)


def conflicting_relationships(edges: Iterable[dict]) -> bool:
    groups = {}
    for edge in edges:
        if group := edge.get("exclusive_group"):
            key = edge["relation_key"]
            if groups.setdefault(group, key) != key:
                return True
    return False


def normalize_alias(value: str) -> str:
    """Normalize alias spelling for matching and catalog uniqueness checks."""
    canonical = unicodedata.normalize("NFKC", value).casefold().translate(_TYPOGRAPHY)
    return " ".join(canonical.split())


def _token_character(character: str) -> bool:
    if character == "_" or character.isnumeric() or unicodedata.category(character).startswith("M"):
        return True
    return character.isalpha() and not unicodedata.name(character, "").startswith(_CJK_NAMES)


def _alias_spans(text: str, name: str) -> Iterator[tuple[int, int]]:
    bounded_start = _token_character(name[0])
    bounded_end = _token_character(name[-1])
    start = text.find(name)
    while start != -1:
        end = start + len(name)
        starts_word = not bounded_start or start == 0 or not _token_character(text[start - 1])
        ends_word = not bounded_end or end == len(text) or not _token_character(text[end])
        if starts_word and ends_word:
            yield start, end
        start = text.find(name, start + 1)


def matching_aliases(question: str, aliases: Sequence[str]) -> tuple[str, ...]:
    """Return distinct matching aliases in the order published by the catalog."""
    text = normalize_alias(question)
    matches = {}
    for alias in aliases:
        name = normalize_alias(alias)
        if name and name not in matches and next(_alias_spans(text, name), None) is not None:
            matches[name] = alias
    return tuple(matches.values())


def _matching_pattern_terms(question: str, metric: dict) -> Iterator[tuple[str, ...]]:
    for pattern in metric.get("intent_patterns", ()):
        required = pattern["all_of"]
        if (required and len(matching_aliases(question, required)) == len(required)
                and not matching_aliases(question, pattern.get("none_of", ()))):
            yield tuple(sorted(normalize_alias(term) for term in required))


def matches_metric_intent(question: str, metric: dict) -> bool:
    """Apply published exact aliases and optional literal term conditions."""
    return (bool(matching_aliases(question, metric.get("intent_aliases", ())))
            or next(_matching_pattern_terms(question, metric), None) is not None)


def metric_intent_match(question: str, metric: dict) -> bool | None:
    """Return the match verdict, or None when the metric declares no intent rules."""
    if not (metric.get("intent_aliases") or metric.get("intent_patterns")):
        return None
    return matches_metric_intent(question, metric)


def can_confirm_metric(question: str, metric: dict) -> bool:
    if (not question or not metric.get("anchor_tables") or not metric.get("calculation")
            or metric_intent_match(question, metric) is not False):
        return False
    return not any(matching_aliases(question, pattern.get("none_of", ()))
                   for pattern in metric.get("intent_patterns", ()))


def knowledge_with_metric_matches(question: str, assets: Sequence[dict]) -> list[dict]:
    return [
        {**asset, "matches_original_question": metric_intent_match(question, asset)}
        if asset.get("asset_type") == "METRIC" else asset
        for asset in assets
    ]


def shared_metric_choices(question: str, assets: Sequence[dict], proposed: tuple[str, str] | None) -> list[dict]:
    """Resolve collisions in published aliases or equivalent matching required terms."""
    metrics = {(item["asset_id"], item["version"]): item
               for item in assets if item.get("asset_type") == "METRIC"}
    aliases: dict[str, set[tuple[str, str]]] = {}
    patterns: dict[tuple[str, ...], set[tuple[str, str]]] = {}
    for reference, metric in metrics.items():
        for alias in matching_aliases(question, metric.get("intent_aliases", ())):
            aliases.setdefault(normalize_alias(alias), set()).add(reference)
        for terms in _matching_pattern_terms(question, metric):
            patterns.setdefault(terms, set()).add(reference)
    collisions = [((alias,), candidates) for alias, candidates in aliases.items() if len(candidates) > 1]
    collisions.extend((terms, candidates) for terms, candidates in patterns.items() if len(candidates) > 1)
    if not collisions:
        return []
    related = [(terms, candidates) for terms, candidates in collisions if proposed in candidates]
    if proposed is not None and not related and {proposed} in aliases.values():
        return []

    text = normalize_alias(question)
    unique_spans = {}
    for alias, references in aliases.items():
        if len(references) == 1:
            [reference] = references
            unique_spans.setdefault(reference, []).extend((alias, *span) for span in _alias_spans(text, alias))
    ambiguous, qualified = set(), set()
    for terms, group in related or collisions:
        spans = tuple(span for term in terms for span in _alias_spans(text, term))
        # An exact name must cover every occurrence of the shared signal on the question.
        minimum_name_length = max(map(len, terms))
        resolved = {candidate for candidate in group if all(
            any(len(name) > minimum_name_length and begin <= start and end <= finish
                and len(matching_aliases(name, terms)) == len(terms)
                for name, begin, finish in unique_spans.get(candidate, ()))
            for start, end in spans
        )}
        if len(resolved) == 1:
            qualified.update(resolved)
        else:
            ambiguous.update(group)
    return [metrics[reference] for reference in sorted(ambiguous or qualified)]
