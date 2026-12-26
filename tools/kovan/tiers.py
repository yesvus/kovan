"""Map an executor model name to its roster tier.

Names are normalised before matching: an ``opencode-go/`` vendor prefix and an
effort suffix such as ``-high`` are removed, so
``opencode-go/claude-haiku-5-5-high`` is mechanical. An unknown model has no
tier.
"""
from __future__ import annotations

import re

VENDOR_PREFIX = "opencode-go/"
SEGMENT_SEPARATORS = re.compile(r"[-/_.:]")
EFFORT_SUFFIXES = ("-high", "-medium", "-low", "-minimal")

MECHANICAL = "mechanical"
ENTRY = "entry"
MID = "mid"
TOP = "top"

MECHANICAL_MODELS = ("gpt-6-luna",)
ENTRY_MODELS = ("deepseek-v4.1-flash", "mimo-v2.6-flash")
MID_MODELS = ("gpt-6.2-sol",)
ENTRY_FAMILIES = ("gemini-helium", "gemini-4-hydrogen")
MID_FAMILIES = ("gemini-4-neon",)
TOP_FAMILIES: tuple[str, ...] = ()


def _base_name(model: str) -> str:
    name = model.strip().casefold()
    if name.startswith(VENDOR_PREFIX):
        name = name[len(VENDOR_PREFIX):]
    # Strip every trailing effort suffix so "-high" and "-low-high" normalise alike.
    changed = True
    while changed:
        changed = False
        for suffix in EFFORT_SUFFIXES:
            if name.endswith(suffix) and len(name) > len(suffix):
                name = name[: -len(suffix)]
                changed = True
    return name


def _matches_family(name: str, families: tuple[str, ...]) -> bool:
    """Match a family word only as the whole name or its leading segment."""
    return any(
        name == family or name.startswith(family + "-") for family in families
    )


def tier_for(model: object) -> str | None:
    """Return the tier of a model name, or None when it is not routed."""
    if not isinstance(model, str):
        return None
    name = _base_name(model)
    if not name:
        return None
    # Family words are segments, not substrings: "octopus" is not "opus".
    segments = SEGMENT_SEPARATORS.split(name)
    if name in MECHANICAL_MODELS or "haiku" in segments:
        return MECHANICAL
    if name in ENTRY_MODELS or _matches_family(name, ENTRY_FAMILIES):
        return ENTRY
    if name in MID_MODELS or "sonnet" in segments or _matches_family(name, MID_FAMILIES):
        return MID
    if "opus" in segments or _matches_family(name, TOP_FAMILIES):
        return TOP
    return None
