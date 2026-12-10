"""SQL helpers: tokenizing, normalizing (for grouping), shortening and highlighting."""

from __future__ import annotations

import re
from collections.abc import Iterator

from .colors import Palette

_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+)
  | (?P<ident>"(?:[^"]|"")*"|`[^`]*`)        # quoted identifiers
  | (?P<string>'(?:[^']|'')*')               # string literals
  | (?P<param>%s|%\([^)]+\)s|\?)             # DB-API placeholders
  | (?P<number>\b\d+(?:\.\d+)?\b)
  | (?P<word>[A-Za-z_][A-Za-z0-9_$]*)
  | (?P<other>.)
    """,
    re.VERBOSE | re.DOTALL,
)

_KEYWORDS = """
    ALL AND AS ASC BEGIN BETWEEN BY CASE CAST COMMIT CONFLICT COUNT CROSS DEFAULT DELETE DESC DISTINCT DO ELSE END
    EXCEPT EXISTS FALSE FETCH FIRST FOR FROM FULL GROUP HAVING ILIKE IN INNER INSERT INTERSECT INTO IS JOIN LEFT
    LIKE LIMIT LOCKED NOT NOTHING NOWAIT NULL OFFSET ON OR ORDER OUTER OVER PARTITION RELEASE RETURNING RIGHT
    ROLLBACK ROWS SAVEPOINT SELECT SET SKIP THEN TO TRUE UNION UPDATE USING VALUES WHEN WHERE WITH
"""
KEYWORDS = frozenset(_KEYWORDS.split())


def tokenize(sql: str) -> Iterator[tuple[str, str]]:
    for match in _TOKEN_RE.finditer(sql):
        kind = match.lastgroup
        assert kind is not None
        yield kind, match.group()


_VALUE_LIST_RE = re.compile(r"\(\s*\?(?:\s*,\s*\?)*\s*\)")
_ROW_LIST_RE = re.compile(r"\(\?…\)(?:\s*,\s*\(\?…\))+")


def normalize(sql: str) -> str:
    """Reduce a query to its "shape" so that queries differing only in values group together.

    Literals and placeholders become ``?``, value lists such as ``IN (%s, %s, %s)``
    collapse to ``IN (?…)`` (and multi-row ``VALUES`` to ``(?…)…``), and whitespace is squashed.
    """
    parts = []
    for kind, text in tokenize(sql):
        if kind == "ws":
            parts.append(" ")
        elif kind in ("string", "number", "param"):
            parts.append("?")
        elif kind == "word":
            parts.append(text.upper() if text.upper() in KEYWORDS else text)
        else:
            parts.append(text)
    return _ROW_LIST_RE.sub("(?…)…", _VALUE_LIST_RE.sub("(?…)", "".join(parts).strip()))


def statement_type(sql: str) -> str:
    for kind, text in tokenize(sql):
        if kind == "word":
            return text.upper()
        if kind not in ("ws", "other"):
            break
    return "OTHER"


def collapse_select_list(sql: str, min_length: int = 60) -> str:
    """Replace a long column list ``SELECT a, b, c, ... FROM`` with ``SELECT … FROM``.

    Django's queries list every column, which buries the interesting part (tables,
    joins, filters). Short select lists like ``COUNT(*)`` are kept because they say
    something useful.
    """
    tokens = list(tokenize(sql))
    significant = [i for i, (kind, _) in enumerate(tokens) if kind != "ws"]
    if not significant or tokens[significant[0]][1].upper() != "SELECT":
        return sql

    start = significant[0] + 1
    if len(significant) > 1 and tokens[significant[1]][1].upper() == "DISTINCT":
        start = significant[1] + 1

    depth = 0
    for i in range(start, len(tokens)):
        kind, text = tokens[i]
        if text == "(":
            depth += 1
        elif text == ")":
            depth -= 1
        elif depth == 0 and kind == "word" and text.upper() == "FROM":
            columns = "".join(t for _, t in tokens[start:i]).strip()
            if len(columns) < min_length:
                return sql
            head = "".join(t for _, t in tokens[:start]).rstrip()
            tail = "".join(t for _, t in tokens[i:])
            return f"{head} … {tail}"
    return sql


def shorten(sql: str, max_length: int | None) -> str:
    sql = " ".join(sql.split())
    if max_length and len(sql) > max_length:
        return sql[: max_length - 1].rstrip() + "…"
    return sql


def highlight(sql: str, paint: Palette) -> str:
    if not paint.enabled:
        return sql
    out = []
    for kind, text in tokenize(sql):
        if kind == "word" and text.upper() in KEYWORDS:
            out.append(paint(text, "bold", "blue"))
        elif kind == "string":
            out.append(paint(text, "green"))
        elif kind in ("param", "number"):
            out.append(paint(text, "yellow"))
        elif text == "…":
            out.append(paint(text, "gray"))
        else:
            out.append(text)
    return "".join(out)
