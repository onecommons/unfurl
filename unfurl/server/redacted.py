# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Saves that include values that an export redacted."""

from collections.abc import Mapping, MutableSequence

from ..logs import sensitive
from ..util import UnfurlError


class RedactedValueError(UnfurlError):
    """A save has a redacted value and there's no saved one to use instead."""


# "<<REDACTED>>" and "<<REDACTED keys: ...>>"
_PREFIX = sensitive.redacted_str.rstrip(">")
_MISSING = object()


def has_redacted(value: object) -> bool:
    """Whether ``value`` is, or contains, text that an export wrote instead of a secret."""
    if isinstance(value, str):
        return _PREFIX in value
    if isinstance(value, Mapping):
        return any(has_redacted(v) for v in value.values())
    if isinstance(value, MutableSequence):
        return any(has_redacted(v) for v in value)
    return False


def _matches(value: object, saved: object) -> bool:
    """Whether ``value`` is what an export of ``saved`` could look like."""
    if value == sensitive.redacted_str:
        return True
    if isinstance(value, Mapping):
        return (
            isinstance(saved, Mapping)
            and value.keys() == saved.keys()
            and all(_matches(v, saved[key]) for key, v in value.items())
        )
    if isinstance(value, MutableSequence):
        return (
            isinstance(saved, MutableSequence)
            and len(value) == len(saved)
            and all(map(_matches, value, saved))
        )
    return value == saved


def restore_redacted(value: object, saved: object = _MISSING) -> object:
    """``value`` with its redacted parts replaced by the ones in ``saved``, the value it updates.

    Raise `RedactedValueError` if ``saved`` doesn't have one of them, or if it's in a changed
    list and more than one of the saved items could be the same item."""
    if not has_redacted(value):
        return value
    if value == saved:
        return saved  # it can have the encrypted text
    if value == sensitive.redacted_str and saved is not _MISSING:
        return saved
    if isinstance(value, Mapping):
        old = saved if isinstance(saved, Mapping) else {}
        return {key: restore_redacted(v, old.get(key, _MISSING)) for key, v in value.items()}
    if isinstance(value, MutableSequence) and isinstance(saved, MutableSequence):
        if _matches(value, saved):
            return saved
        return [_restore_item(item, saved) for item in value]
    raise RedactedValueError("there is no saved value to keep")


def _restore_item(item: object, saved: MutableSequence) -> object:
    if not has_redacted(item):
        return item
    found = [old for old in saved if _matches(item, old)]
    if not found or any(old != found[0] for old in found):
        raise RedactedValueError("can't tell which saved list item to keep")
    return found[0]
