from datetime import date
import re
import unicodedata


SNAPSHOT_QUESTION_ID = "snapshot-date"
_YEAR = re.compile(r"(?<![0-9])[1-9][0-9]{3}(?![0-9])")
_ISO_DATE = re.compile(r"(?<![0-9-])(?P<year>[1-9][0-9]{3})-(?P<month>[0-9]{1,2})-(?P<day>[0-9]{1,2})(?![0-9-]|[Tt][0-9])")
_CHINESE_DATE = re.compile(r"(?<![0-9])(?:(?P<year>[1-9][0-9]{3})\s*年\s*)?"
                           r"(?P<month>[0-9]{1,2})\s*月\s*(?P<day>[0-9]{1,2})\s*[日号]")
_MONTH_NAMES = (
    "january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december",
)
_MONTHS = {variant: number for number, name in enumerate(_MONTH_NAMES, 1) for variant in (name, name[:3])}
_MONTHS["sept"] = 9
_MONTH = rf"(?P<month>{'|'.join(_MONTHS)})\.?"
_DAY = r"(?P<day>[0-9]{1,2})(?:st|nd|rd|th)?(?![0-9])"
_OPTIONAL_YEAR = r"(?:(?:\s*,\s*|\s+)(?P<year>[1-9][0-9]{3})(?![0-9]))?"
_MONTH_FIRST = re.compile(rf"\b{_MONTH}\s+{_DAY}{_OPTIONAL_YEAR}(?![a-z])")
_DAY_FIRST = re.compile(rf"\b{_DAY}\s+{_MONTH}{_OPTIONAL_YEAR}(?![a-z])")
_CANONICAL_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_SNAPSHOT_BEFORE = re.compile(
    r"(?:\bas\s+of(?:\s+the)?|\bsnapshot(?:\s+date)?(?:\s+(?:of|on|at|is))?|"
    r"(?:快照(?:日期|日)?|时点)\s*(?:为|是|定在|取)?|锚定在|统一取|截至|截止到)\s*[:：]?\s*$"
)
_SNAPSHOT_AFTER = re.compile(r"^\s*(?:snapshot\b|(?:(?:当天|当日|作为|的)\s*)?(?:统一\s*)?(?:快照|时点))")


def parse_snapshot_date(value: str) -> date | None:
    if not _CANONICAL_DATE.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _date_mentions(question: str) -> tuple[set[date], set[date]]:
    text = unicodedata.normalize("NFKC", question).casefold()
    years = set(_YEAR.findall(text))
    inferred_year = next(iter(years), None) if len(years) == 1 else None
    candidates, snapshots = set(), set()
    for pattern in (_ISO_DATE, _CHINESE_DATE, _MONTH_FIRST, _DAY_FIRST):
        for match in pattern.finditer(text):
            year = match["year"] or inferred_year
            if year is None:
                continue
            month = match["month"]
            try:
                value = date(int(year), _MONTHS[month] if month in _MONTHS else int(month), int(match["day"]))
            except ValueError:
                continue
            candidates.add(value)
            if _SNAPSHOT_BEFORE.search(text[:match.start()]) or _SNAPSHOT_AFTER.match(text[match.end():]):
                snapshots.add(value)
    return candidates, snapshots


def snapshot_date_candidates(question: str) -> tuple[date, ...]:
    """Read dates, inheriting an omitted year only from one unambiguous year in the question."""
    candidates, _ = _date_mentions(question)
    return tuple(sorted(candidates))


def grounded_snapshot_dates(question: str, clarifications: list[dict]) -> frozenset[date]:
    for answer in clarifications:
        if answer["id"] == SNAPSHOT_QUESTION_ID:
            confirmed = parse_snapshot_date(answer["option_ids"][0])
            return frozenset((confirmed,)) if confirmed else frozenset()
    _, snapshots = _date_mentions(question)
    return frozenset(snapshots) if len(snapshots) == 1 else frozenset()
