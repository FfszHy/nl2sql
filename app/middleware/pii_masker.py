"""Limit values exposed by probe and execution observations."""

import math
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID


OBSERVATION_BYTE_LIMIT = 256
_EMAIL = re.compile(r"[\w.!#$%&'*+/=?^_`{|}~-]+[@＠][\w.。．-]+[.。．][^\W\d_]{2,}")
_PHONE = re.compile(r"(?<![a-zA-Z0-9_])(?:\+?\d[\d\s().-]{6,}\d)(?![a-zA-Z0-9_])")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_ISO_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}(?::?\d{2})?)?")
_PHONE_ONLY = re.compile(r"(?:\+?\d[\d\s().-]{6,}\d)\Z")
_CHINA_MOBILE = re.compile(r"1[3-9][0-9]{9}")


def mask_pii(value):
    if value is None:
        return None
    text = str(value).strip()
    if _PHONE_ONLY.fullmatch(text):
        digits = "".join(character for character in text if character.isdigit())
        national = digits[2:] if text.startswith("+86") else digits
        if _CHINA_MOBILE.fullmatch(national):
            return f"{national[:3]}****{national[-4:]}"
    return "[redacted]"


def encode_value(value):
    """Convert PostgreSQL values to JSON while preserving decimal precision."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return str(value) if value.is_finite() else None
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, (UUID, timedelta)):
        return str(value)
    if isinstance(value, dict):
        return {str(key): encode_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [encode_value(item) for item in value]
    return None


def observation_value(value):
    """Expose only bounded scalar summaries in discretionary model-facing cells."""
    encoded = encode_value(value)
    if isinstance(encoded, str):
        if len(encoded.encode()) > OBSERVATION_BYTE_LIMIT:
            return "[value exceeds preview limit]"
        if _ISO_TIMESTAMP.fullmatch(encoded):
            return encoded
        return _PHONE.sub(
            lambda match: match[0] if _ISO_DATE.fullmatch(match[0]) else "[redacted]",
            _EMAIL.sub("[redacted]", encoded),
        )
    if type(encoded) is int or (type(encoded) is float and encoded.is_integer()):
        digits = str(int(encoded))
        national = digits[2:] if len(digits) == 13 and digits.startswith("86") else digits
        if _CHINA_MOBILE.fullmatch(national):
            return "[redacted]"
    if isinstance(encoded, (dict, list)):
        return "[structured value]"
    return encoded


def observed_scalars(values):
    """A transformed probe value is unsuitable as a filter literal."""
    return [value for value in values if observation_value(value) == value]


def observation_rows(rows):
    return [[observation_value(value) for value in row] for row in rows]


def model_result_summary(result, *, strict=True):
    """Produce a bounded observation without SQL or unmasked business rows."""
    if "matched" in result:
        return {"matched": result["matched"]}
    summary = {
        "columns": result["columns"],
        "row_count": result["row_count"],
        "is_truncated": result["is_truncated"],
    }
    if "column_types" in result:
        summary["column_types"] = result["column_types"]
    if not strict:
        summary["preview"] = observation_rows(result["rows"][:5])
    return summary
