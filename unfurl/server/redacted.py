# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Saves that include values that an export redacted, or replace encrypted ones."""

import json
from collections.abc import Mapping, MutableSequence
from typing import Callable, List, Optional, Tuple

from ansible.errors import AnsibleError
from ansible.parsing.vault import VaultLib, VaultSecret

from ..eval import Ref
from ..logs import sensitive
from ..merge import mergeStrategyKey
from ..util import UnfurlError, wrap_sensitive_value
from ..yamlloader import UndecryptedStr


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


_REFERENCES = ("get_env", "get_input", "get_property", "get_attribute")


def _is_reference(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    if "eval" in value or "ref" in value:
        return Ref.is_ref(value)
    return len(value) == 1 and next(iter(value)) in _REFERENCES


class Encrypter:
    """Encrypts the new values of encrypted properties.

    Args:
        load_vault: returns the vault with the ensemble's passwords, or None if there are none.
    """

    def __init__(self, load_vault: Callable[[], Optional[VaultLib]]) -> None:
        self._load_vault = load_vault
        self._secrets: Optional[List[Tuple[str, VaultSecret]]] = None

    def encrypt(self, value: object, saved: UndecryptedStr) -> UndecryptedStr:
        """``value``, encrypted with the password of ``saved``, the value it replaces."""
        if self._secrets is None:
            vault = self._load_vault()
            self._secrets = list(vault.secrets or []) if vault else []
        # older versions used the merge directive as a password
        usable = [secret for secret in self._secrets if secret[0] != mergeStrategyKey]
        for secret in self._secrets if usable else []:
            try:
                VaultLib(secrets=[secret]).decrypt(saved.encrypted)
            except AnsibleError:
                continue
            if secret not in usable:
                secret = usable[0]
            is_text = isinstance(value, str)
            text = value if is_text else json.dumps(value, sort_keys=True)
            encrypted = VaultLib(secrets=[secret]).encrypt(text).decode()
            return UndecryptedStr("!vault" if is_text else "!vault-json", encrypted)
        raise RedactedValueError("this server doesn't have the password to encrypt it")

    def encrypt_changed(self, value: object, saved: object) -> object:
        """``value`` with what replaces an encrypted value in ``saved`` encrypted too."""
        if isinstance(value, UndecryptedStr) or value == saved:
            return value
        if isinstance(saved, (UndecryptedStr, sensitive)):
            if value is None or value == "" or _is_reference(value):
                return value
            if isinstance(saved, UndecryptedStr):
                return self.encrypt(value, saved)
            return wrap_sensitive_value(value)  # encrypted when it's written
        if isinstance(value, Mapping) and isinstance(saved, Mapping):
            return {
                key: self.encrypt_changed(v, saved[key]) if key in saved else v
                for key, v in value.items()
            }
        if isinstance(value, MutableSequence) and isinstance(saved, MutableSequence):
            return [self._encrypt_item(item, saved) for item in value]
        return value

    def _encrypt_item(self, item: object, saved: MutableSequence) -> object:
        if item in saved:
            return item
        for old in saved:  # any of them can be the one it replaces
            item = self.encrypt_changed(item, old)
        return item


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
