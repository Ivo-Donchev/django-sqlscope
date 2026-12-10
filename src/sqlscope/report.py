"""Collected queries, their analysis and the human-readable report."""

from __future__ import annotations

import linecache
import os
import shutil
import textwrap
from collections import Counter
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Literal

from .colors import Palette
from .sql import collapse_select_list, highlight, normalize, shorten, statement_type
from .stack import Frame, TemplateLocation

SortKey = Literal["order", "count", "time"]


@dataclass
class Query:
    index: int
    alias: str
    sql: str
    params: Any
    many: bool
    duration: float  # seconds
    stack: tuple[Frame, ...]
    template: TemplateLocation | None = None
    error: str | None = None

    @cached_property
    def normalized(self) -> str:
        return normalize(self.sql)

    @property
    def statement(self) -> str:
        return statement_type(self.sql)

    @property
    def callsite(self) -> tuple[TemplateLocation | None, Frame | None]:
        return self.template, (self.stack[0] if self.stack else None)


@dataclass
class QueryGroup:
    """Queries with the same shape, triggered from the same place."""

    queries: list[Query] = field(default_factory=list)
    n_plus_one_threshold: int = 3
    slow_threshold: float = 0.1  # seconds

    @property
    def first(self) -> Query:
        return self.queries[0]

    @property
    def count(self) -> int:
        return len(self.queries)

    @property
    def total_time(self) -> float:
        return sum(q.duration for q in self.queries)

    @cached_property
    def distinct_params(self) -> int:
        return len({repr(q.params) for q in self.queries})

    @property
    def duplicates(self) -> int:
        """How many queries were exact repeats (same SQL *and* params) of an earlier one."""
        return self.count - len({(q.sql, repr(q.params)) for q in self.queries})

    @property
    def is_n_plus_one(self) -> bool:
        """The same SELECT ran repeatedly from one place with varying params: a loop over related objects."""
        return self.count >= self.n_plus_one_threshold and self.first.statement == "SELECT" and self.distinct_params > 1

    @property
    def slow_queries(self) -> list[Query]:
        return [q for q in self.queries if q.duration >= self.slow_threshold]

    @property
    def errors(self) -> list[Query]:
        return [q for q in self.queries if q.error]


class QueryReport:
    """Everything captured inside one ``log_sql_queries`` block.

    Returned by ``with log_sql_queries() as report:`` so tests and scripts can inspect it.
    """

    def __init__(self, label: str | None = None, *, n_plus_one_threshold: int = 3, slow_ms: float = 100.0) -> None:
        self.label = label
        self.n_plus_one_threshold = n_plus_one_threshold
        self.slow_threshold = slow_ms / 1000
        self.queries: list[Query] = []
        self._groups: list[QueryGroup] | None = None

    def add(self, query: Query) -> None:
        self.queries.append(query)
        self._groups = None

    # -- analysis ---------------------------------------------------------------------------

    @property
    def count(self) -> int:
        return len(self.queries)

    def __len__(self) -> int:
        return len(self.queries)

    @property
    def total_time(self) -> float:
        return sum(q.duration for q in self.queries)

    @property
    def groups(self) -> list[QueryGroup]:
        if self._groups is None:
            by_key: dict[tuple, QueryGroup] = {}
            for q in self.queries:
                key = (q.alias, q.normalized, q.callsite)
                group = by_key.get(key)
                if group is None:
                    group = by_key[key] = QueryGroup(
                        n_plus_one_threshold=self.n_plus_one_threshold, slow_threshold=self.slow_threshold
                    )
                group.queries.append(q)
            self._groups = list(by_key.values())
        return self._groups

    @property
    def n_plus_one(self) -> list[QueryGroup]:
        return [g for g in self.groups if g.is_n_plus_one]

    @property
    def duplicates(self) -> list[QueryGroup]:
        """Groups that re-ran an identical query (N+1 groups are reported separately)."""
        return [g for g in self.groups if g.duplicates and not g.is_n_plus_one]

    @property
    def slow_queries(self) -> list[Query]:
        return [q for q in self.queries if q.duration >= self.slow_threshold]

    @property
    def has_problems(self) -> bool:
        return bool(self.n_plus_one or self.duplicates or self.slow_queries)

    # -- rendering --------------------------------------------------------------------------

    def __str__(self) -> str:
        return self.render(colors=False)

    def render(
        self,
        *,
        colors: bool = False,
        sort: SortKey = "order",
        limit: int | None = None,
        max_sql_length: int | None = 600,
        collapse_select: bool = True,
        project_root: str | None = None,
        width: int | None = None,
    ) -> str:
        return _Renderer(self, Palette(colors), project_root, width).render(
            sort=sort, limit=limit, max_sql_length=max_sql_length, collapse_select=collapse_select
        )


def format_duration(seconds: float) -> str:
    if seconds >= 1:
        return f"{seconds:.2f} s"
    return f"{seconds * 1000:.2f} ms"


class _Renderer:
    INDENT = "      "

    def __init__(self, report: QueryReport, paint: Palette, project_root: str | None, width: int | None) -> None:
        self.report = report
        self.p = paint
        self.root = os.path.realpath(project_root or os.getcwd())
        self.width = max(60, width or min(shutil.get_terminal_size((110, 24)).columns, 160))

    def render(self, *, sort: SortKey, limit: int | None, max_sql_length: int | None, collapse_select: bool) -> str:
        r, p = self.report, self.p
        lines = [self._rule(f"SQL report{f' · {r.label}' if r.label else ''}", "cyan")]

        if not r.queries:
            lines.append(f"  {p('No queries executed.', 'green')}")
            lines.append(self._rule("", "cyan"))
            return "\n".join(lines)

        groups = list(r.groups)
        if sort == "count":
            groups.sort(key=lambda g: (-g.count, -g.total_time))
        elif sort == "time":
            groups.sort(key=lambda g: -g.total_time)
        shown = groups[:limit] if limit else groups
        aliases = {q.alias for q in r.queries}

        lines.append(self._summary(aliases))
        lines.append("")
        for n, group in enumerate(shown, 1):
            lines.extend(
                self._group(
                    n, group, multi_db=len(aliases) > 1, max_sql_length=max_sql_length, collapse_select=collapse_select
                )
            )
            lines.append("")
        if len(shown) < len(groups):
            hidden = groups[len(shown) :]
            lines.append(
                p(f"  … {len(hidden)} more group(s), {sum(g.count for g in hidden)} queries not shown", "gray")
            )
            lines.append("")
        lines.extend(self._footer())
        return "\n".join(lines)

    # -- pieces -----------------------------------------------------------------------------

    def _rule(self, title: str, color: str) -> str:
        head = f"━━ {title} " if title else ""
        return self.p(head + "━" * max(3, self.width - len(head)), "bold", color)

    def _summary(self, aliases: set[str]) -> str:
        r, p = self.report, self.p
        types = Counter(q.statement for q in r.queries)
        breakdown = ", ".join(f"{n} {t}" for t, n in types.most_common())
        count_color = "red" if r.n_plus_one else ("yellow" if r.count > 10 else "green")
        parts = [
            p(f"{r.count} {'query' if r.count == 1 else 'queries'}", "bold", count_color),
            f"{len(r.groups)} unique",
            p(format_duration(r.total_time), "bold"),
            p(breakdown, "gray"),
        ]
        if len(aliases) > 1 or aliases != {"default"}:
            parts.append(p("db: " + ", ".join(sorted(aliases)), "gray"))
        return "  " + p(" · ", "gray").join(parts)

    def _group(
        self, n: int, g: QueryGroup, *, multi_db: bool, max_sql_length: int | None, collapse_select: bool
    ) -> list[str]:
        p = self.p
        count = f"×{g.count}"
        count = p(f"{count:<5}", "bold", "red" if g.is_n_plus_one else ("yellow" if g.count > 1 else "gray"))
        slow = bool(g.slow_queries)
        timing = p(f"{format_duration(g.total_time):>10}", "red" if slow else "")
        if g.count > 1:
            timing += p(f"  (avg {format_duration(g.total_time / g.count)})", "gray")

        flags = []
        if g.is_n_plus_one:
            badge = f"N+1 · {g.distinct_params} different params"
            flags.append(p(f" {badge} ", "bold", "red", "reverse") if p.enabled else badge)
        if g.duplicates:
            flags.append(p(f"{g.duplicates} exact duplicate{'s' if g.duplicates > 1 else ''}", "magenta"))
        if slow:
            flags.append(p(f"slow ({len(g.slow_queries)})", "bold", "red"))
        if g.errors:
            flags.append(p(f"failed: {g.errors[0].error}", "bold", "red"))
        if g.first.many:
            flags.append(p("executemany", "gray"))
        if multi_db:
            flags.append(p(f"[{g.first.alias}]", "gray"))

        lines = [f"  {p(f'#{n:<3}', 'bold')} {count} {timing}   {'  '.join(flags)}".rstrip()]
        lines.extend(self._location(g.first))
        sql = g.first.sql
        if collapse_select:
            sql = collapse_select_list(sql)
        sql = shorten(sql, max_sql_length)
        for chunk in textwrap.wrap(sql, width=self.width - len(self.INDENT), break_on_hyphens=False) or [""]:
            lines.append(self.INDENT + highlight(chunk, p))
        return lines

    def _location(self, q: Query) -> list[str]:
        p = self.p
        lines = []
        if q.template:
            where = q.template.name + (f":{q.template.lineno}" if q.template.lineno else "")
            lines.append(f"{self.INDENT}{p('template', 'magenta')} {p(where, 'bold', 'magenta')}")
        if not q.stack:
            lines.append(f"{self.INDENT}{p('at <no project code in the stack: see exclude/include>', 'gray')}")
        for i, frame in enumerate(q.stack):
            label, style = ("at ", ("bold", "cyan")) if i == 0 else ("via", ("cyan",))
            where = f"{self._path(frame.filename)}:{frame.lineno}"
            lines.append(f"{self.INDENT}{p(label, 'gray')} {p(where, *style)} {p('in', 'gray')} {frame.function}")
            code = linecache.getline(frame.filename, frame.lineno).strip()
            if code:
                lines.append(f"{self.INDENT}    {p('│ ' + code, 'dim' if i else 'italic')}")
        return lines

    def _path(self, filename: str) -> str:
        real = os.path.realpath(filename)
        if real.startswith(self.root + os.sep):
            return os.path.relpath(real, self.root)
        return filename

    def _footer(self) -> list[str]:
        r, p = self.report, self.p
        lines = []
        if r.n_plus_one:
            total = sum(g.count for g in r.n_plus_one)
            lines.append(
                f"  {p('✗', 'bold', 'red')} {len(r.n_plus_one)} possible N+1 pattern(s), {total} queries "
                + p("→ select_related() / prefetch_related()", "gray")
            )
        if r.duplicates:
            total = sum(g.duplicates for g in r.duplicates)
            lines.append(
                f"  {p('✗', 'bold', 'magenta')} {total} exact duplicate {'query' if total == 1 else 'queries'} "
                + p("→ reuse the result instead of re-querying", "gray")
            )
        if r.slow_queries:
            lines.append(
                f"  {p('✗', 'bold', 'red')} {len(r.slow_queries)} slow queries "
                f"(≥ {format_duration(r.slow_threshold)}) " + p("→ check indexes / EXPLAIN", "gray")
            )
        if not lines:
            lines.append(f"  {p('✓ no N+1, duplicate or slow queries spotted', 'green')}")
        lines.append(self._rule("", "cyan"))
        return lines
