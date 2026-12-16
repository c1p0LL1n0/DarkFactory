"""Ecosystems and their version orders (stage-2 spec, "Versions").

Every ecosystem has its own version text and its own order. Two versions are the SAME
version when neither is older than the other, even when written differently: the order
of two equal versions is the very same tuple. A number is a non-negative integer of at
most 9 digits with no leading zero (0 allowed). Version text is at most 64 characters.
"""

from __future__ import annotations

import functools
import re

ECOSYSTEMS = ("plain", "wren", "heron", "crane")
LONGEST = 64

_N = r"(?:0|[1-9][0-9]{0,8})"                       # a number
_PLAIN = re.compile(rf"({_N})\.({_N})\.({_N})")
_PLAIN_NUMBER = re.compile(_N)
_WREN = re.compile(rf"({_N})\.({_N})\.({_N})(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
                   r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?")
_HERON = re.compile(rf"(?:({_N})!)?({_N}(?:\.{_N}){{0,4}})(?:(a|b|rc)({_N})|\.(post|dev)({_N}))?")
_CRANE = re.compile(rf"(?:({_N}):)?([0-9][0-9A-Za-z.+~]*)(?:-([0-9A-Za-z.+~]+))?")

_RANK = {"dev": 0, "a": 1, "b": 2, "rc": 3, None: 4, "post": 5}
_END = ((0,), 0)                                    # the end of a crane part


class NotAVersion(Exception):
    """The text is not a version of the ecosystem."""


def _plain(text: str) -> tuple:
    found = _PLAIN.fullmatch(text)
    if found is None:
        raise NotAVersion(text)
    return tuple(int(n) for n in found.groups())


def _wren(text: str) -> tuple:
    found = _WREN.fullmatch(text)
    if found is None:
        raise NotAVersion(text)
    core = tuple(int(n) for n in found.groups()[:3])
    if found[4] is None:
        return core, 1, ()                          # no pre-release is newer than one
    identifiers = []
    for identifier in found[4].split("."):
        if identifier.isdigit():
            if _PLAIN_NUMBER.fullmatch(identifier) is None:
                raise NotAVersion(text)             # a numeric identifier must be a number
            identifiers.append((1, int(identifier)))
        else:
            identifiers.append((0, identifier))
    return core, 0, tuple(identifiers)


def _heron(text: str) -> tuple:
    found = _HERON.fullmatch(text)
    if found is None:
        raise NotAVersion(text)
    epoch, release, pre, pre_n, other, other_n = found.groups()
    numbers = [int(n) for n in release.split(".")]
    while numbers and numbers[-1] == 0:             # 1.2.0 is 1.2
        numbers.pop()
    kind, n = (pre, pre_n) if pre else (other, other_n)
    return int(epoch or 0), tuple(numbers), _RANK[kind], int(n or 0)


def _weight(char: str) -> int:
    """`~` < end of a run < letters < `.` < `+`."""
    return {"~": -1, ".": 300, "+": 301}.get(char, ord(char))


def _part(text: str) -> tuple:
    """A crane part as alternating runs: non-digit weights then a digit-run value."""
    runs = [((*map(_weight, letters), 0), int(digits or 0))
            for letters, digits in re.findall(r"([^0-9]*)([0-9]*)", text) if letters or digits]
    return (*runs, _END)


def _crane(text: str) -> tuple:
    found = _CRANE.fullmatch(text)
    if found is None or re.search(r"[0-9]{10}", text) is not None:
        raise NotAVersion(text)                     # a digit run is at most 9 digits
    epoch, upstream, revision = found.groups()
    return int(epoch or 0), _part(upstream), _part(revision or "0")


_ORDERS = {"plain": _plain, "wren": _wren, "heron": _heron, "crane": _crane}


@functools.lru_cache(maxsize=262144)
def order(ecosystem: str, text: str) -> tuple:
    """What a version of `ecosystem` sorts by. Raises NotAVersion otherwise."""
    if ecosystem not in _ORDERS or not isinstance(text, str) \
            or not text.isascii() or len(text) > LONGEST:
        raise NotAVersion(repr(text))
    return _ORDERS[ecosystem](text)


def is_version(ecosystem: str, text) -> bool:
    if not isinstance(text, str) or ecosystem not in _ORDERS:
        return False
    try:
        order(ecosystem, text)
    except NotAVersion:
        return False
    return True


def version_of(ecosystem: str, text) -> tuple:
    """The order of a validated version (the caller validated with is_version)."""
    return order(ecosystem, text)


def same(ecosystem: str, a: str, b: str) -> bool:
    """Whether `a` and `b` are the same version, however they are written."""
    return order(ecosystem, a) == order(ecosystem, b)


def inside_order(at: tuple, parsed_ranges) -> bool:
    """Whether an order tuple lies inside any parsed (tuple) range."""
    for introduced, fixed in parsed_ranges:
        if (introduced is None or at >= introduced) and (fixed is None or at < fixed):
            return True
    return False


def inside(ecosystem: str, v: str, parsed_ranges) -> bool:
    """Whether version `v` lies inside any parsed (tuple) range, in the ecosystem's order."""
    return inside_order(order(ecosystem, v), parsed_ranges)


def parse_ranges(ecosystem: str, ranges: list) -> list:
    """Parsed (introduced, fixed) tuples for a validated range list."""
    parsed = []
    for item in ranges:
        introduced, fixed = item["introduced"], item["fixed"]
        parsed.append((None if introduced is None else order(ecosystem, introduced),
                       None if fixed is None else order(ecosystem, fixed)))
    return parsed