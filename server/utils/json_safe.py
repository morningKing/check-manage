"""JSON serialization helpers for PostgreSQL jsonb columns.

PostgreSQL jsonb rejects the `\\u0000` escape ("unsupported Unicode escape
sequence"), while model/tool output can contain raw NUL bytes (binary file
snippets, malformed tool results, ...). Strip NUL recursively before
json.dumps so one bad character does not abort the whole persistence write.
"""
import json


def strip_nul(value):
    """Recursively remove U+0000 from strings (dict keys included)."""
    if isinstance(value, str):
        return value.replace('\x00', '') if '\x00' in value else value
    if isinstance(value, dict):
        return {strip_nul(k): strip_nul(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [strip_nul(v) for v in value]
    return value


def dumps_jsonb(value, **kwargs) -> str:
    """json.dumps for values bound to PostgreSQL jsonb parameters."""
    return json.dumps(strip_nul(value), **kwargs)
