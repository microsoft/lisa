# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import re
from typing import Any, Dict, List, NamedTuple, Optional, Pattern, Set, Tuple, Union

PATTERN_GUID = (
    re.compile(r"^([0-9a-f]{8})-(?:[0-9a-f]{4}-){3}[0-9a-f]{8}([0-9a-f]{4})$"),
    r"\1-****-****-****-********\2",
)
PATTERN_HEADTAIL = (
    re.compile(r"^([\w])[\W\w]+([\w])$"),
    r"\1****\2",
)
PATTERN_FILENAME = (
    re.compile(r"^[^.]*?[\\/]?(.)[^\\/]*?(.[.]?[^.]*)$"),
    r"\1***\2",
)
# https://xx.core.windows.net/vhds/CentOS.vhd?sp=r&st=xx%2012:10:45&5;CA%aEMpls3D
# replace as https://xx.core.windows.net/vhds/CentOS.vhd***
PATTERN_URL = (
    re.compile(r"(https?://([-\w]+\.)+[-\w]+(/[-./\w]*)?\??)([\w]+=[%&-:;=\w]*)?$"),
    r"\1***",
)

patterns: Dict[str, Tuple[Pattern[str], str]] = {
    "guid": PATTERN_GUID,
    "headtail": PATTERN_HEADTAIL,
    "url": PATTERN_URL,
}


def replace(
    origin: Any,
    mask: Optional[Union[Pattern[str], Tuple[Pattern[str], str]]] = None,
    sub: str = "******",
) -> str:
    if mask:
        if isinstance(mask, tuple):
            configured_sub = mask[1]
            mask = mask[0]
        else:
            configured_sub = sub
        result = mask.sub(configured_sub, origin)
        if result == origin:
            # failed and fallback
            result = sub
        return result
    else:
        return sub


class _Secret(NamedTuple):
    pattern: Pattern[str]
    repr_pattern: Pattern[str]
    replacement: str


_secret_list: List[_Secret] = []
_secret_set: Set[str] = set()


def _compile_repr_pattern(origin: str) -> Pattern[str]:
    rendered = str.__repr__(origin)
    escaped = rendered[1:-1]
    variants = {origin, escaped}
    if rendered.startswith('"'):
        # repr chooses single quotes if the full string contains both quote types.
        variants.add(escaped.replace("'", r"\'"))
    return re.compile(
        "|".join(re.escape(v) for v in sorted(variants, key=len, reverse=True))
    )


def reset() -> None:
    _secret_set.clear()
    _secret_list.clear()


def add_secret(
    origin: Any,
    mask: Optional[Union[Pattern[str], Tuple[Pattern[str], str]]] = None,
    sub: str = "******",
) -> None:
    global _secret_list
    if origin:
        if not isinstance(origin, str):
            origin = str(origin)
        escaped_pattern = re.escape(origin)
        entry = _Secret(
            re.compile(escaped_pattern),
            _compile_repr_pattern(origin),
            replace(origin, sub=sub, mask=mask),
        )
        if origin in _secret_set:
            for index, secret in enumerate(_secret_list):
                if escaped_pattern == secret.pattern.pattern:
                    _secret_list[index] = entry
                    break
        else:
            _secret_set.add(origin)
            _secret_list.append(entry)
            # deal with longer first, in case it's broken by shorter
            _secret_list = sorted(
                _secret_list, reverse=True, key=lambda x: len(x.pattern.pattern)
            )


def mask(text: str) -> str:
    for secret in _secret_list:
        if secret.pattern.search(text):
            text = secret.pattern.sub(secret.replacement, text)
    return text


def mask_repr(text: str) -> str:
    """Mask registered secrets in text containing Python string representations."""
    for secret in _secret_list:
        replacement = secret.replacement.replace("\\", r"\\")
        text = secret.repr_pattern.sub(replacement, text)
    return text
