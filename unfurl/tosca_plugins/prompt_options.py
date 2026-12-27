# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The values of PromptArtifact's options. It's here because safe mode can load this package."""

from typing import Literal, Tuple

AccessLevel = Literal["none", "read", "write", "full"]
ACCESS_LEVELS: Tuple[AccessLevel, ...] = ("none", "read", "write", "full")

Effort = Literal["low", "medium", "high", "xhigh", "max"]
EFFORTS: Tuple[Effort, ...] = ("low", "medium", "high", "xhigh", "max")

DEFAULT_MAX_TOKENS = 16000
