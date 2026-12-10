"""The ``log_sql_queries`` context manager / decorator."""

from __future__ import annotations

import copy
import logging
import os
import sys
import time
from collections.abc import Callable, Iterable
from contextlib import ContextDecorator, ExitStack
from types import FrameType
from typing import Any, TextIO

from django.db import connections

from .colors import should_use_color
from .report import Query, QueryReport, SortKey
from .stack import FrameFilter, capture


class log_sql_queries(ContextDecorator):  # lowercase on purpose: reads like contextlib.suppress
    """Capture every SQL query run inside a block and print a report when it exits.

    Usage::

        with log_sql_queries():
            result = selector(...)

        with log_sql_queries("orders list") as report:
            ...
        assert report.count <= 3

        @log_sql_queries()
        def get(self, request): ...

    Queries are captured through ``connection.execute_wrapper()``, so this works with
    ``DEBUG = False`` and doesn't depend on the ``django.db.backends`` logger. Only the
    current thread's connections are observed.
    """

    def __init__(
        self,
        label: str | None = None,
        *,
        using: str | Iterable[str] | None = None,
        stack_depth: int = 3,
        n_plus_one_threshold: int = 3,
        slow_ms: float = 100.0,
        sort: SortKey = "order",
        limit: int | None = None,
        max_sql_length: int | None = 600,
        collapse_select: bool = True,
        colors: bool | None = None,
        stream: TextIO | None = None,
        logger: logging.Logger | str | None = None,
        level: int = logging.INFO,
        only_problems: bool = False,
        enabled: bool = True,
        exclude: Iterable[str] = (),
        include: Iterable[str] = (),
        project_root: str | None = None,
    ) -> None:
        """
        :param label: Title for the report. Defaults to the ``with`` location or decorated function.
        :param using: Database alias(es) to watch. Defaults to every alias in ``DATABASES``.
        :param stack_depth: How many frames of project code to record per query.
        :param n_plus_one_threshold: Same SELECT from the same line this many times => flagged as N+1.
        :param slow_ms: Queries at least this slow are flagged.
        :param sort: Group order: ``"order"`` (first execution), ``"count"`` or ``"time"``.
        :param limit: Show at most this many query groups.
        :param max_sql_length: Truncate SQL longer than this (``None`` = never).
        :param collapse_select: Replace long ``SELECT col1, col2, ... FROM`` column lists with ``…``.
        :param colors: Force colors on/off. Default: auto (TTY, ``NO_COLOR``, ``FORCE_COLOR``).
        :param stream: Where to write the report. Default: ``sys.stderr``.
        :param logger: Send the report through this logger (name or instance) instead of a stream.
        :param level: Log level used with ``logger``.
        :param only_problems: Only output a report when N+1, duplicate or slow queries were found.
        :param enabled: Turn the whole thing into a no-op, e.g. ``enabled=settings.DEBUG``.
        :param exclude: Extra directories whose frames are not "project code".
        :param include: Directories that always count as project code (wins over the defaults).
        :param project_root: Paths are shown relative to this. Default: current working directory.
        """
        self.label = label
        self.using = [using] if isinstance(using, str) else (list(using) if using is not None else None)
        self.stack_depth = max(1, stack_depth)
        self.n_plus_one_threshold = n_plus_one_threshold
        self.slow_ms = slow_ms
        self.sort = sort
        self.limit = limit
        self.max_sql_length = max_sql_length
        self.collapse_select = collapse_select
        self.colors = colors
        self.stream = stream
        self.logger = logging.getLogger(logger) if isinstance(logger, str) else logger
        self.level = level
        self.only_problems = only_problems
        self.enabled = enabled
        self.exclude = tuple(exclude)
        self.include = tuple(include)
        self.project_root = project_root

        self.report: QueryReport | None = None
        self._exit_stack: ExitStack | None = None
        self._stop_frame: FrameType | None = None
        self._frame_filter: FrameFilter | None = None

    # ContextDecorator reuses one instance for every call of the decorated function;
    # hand out a fresh copy each time so recursive / concurrent calls don't share state.
    def _recreate_cm(self) -> log_sql_queries:
        return copy.copy(self)

    def __call__(self, func: Callable[..., Any]) -> Callable[..., Any]:
        if self.label is None:
            self.label = f"{func.__module__}.{func.__qualname__}"
        return super().__call__(func)

    def __enter__(self) -> QueryReport:
        caller = sys._getframe(1)
        self._frame_filter = FrameFilter(exclude=self.exclude, include=self.include)
        label = self.label or self._describe(caller)
        self.report = QueryReport(label, n_plus_one_threshold=self.n_plus_one_threshold, slow_ms=self.slow_ms)
        if not self.enabled:
            return self.report

        self._stop_frame = caller
        self._exit_stack = ExitStack()
        aliases = self.using if self.using is not None else list(connections)
        for alias in aliases:
            self._exit_stack.enter_context(connections[alias].execute_wrapper(self._execute))
        return self.report

    def __exit__(self, *exc_info: object) -> None:
        if self._exit_stack is not None:
            self._exit_stack.close()
            self._exit_stack = None
        self._stop_frame = None  # don't keep the frame (and its locals) alive
        if self.enabled and self.report is not None:
            self._emit(self.report)

    # -- capturing --------------------------------------------------------------------------

    def _execute(self, execute: Callable, sql: str, params: Any, many: bool, context: dict[str, Any]) -> Any:
        error = None
        start = time.perf_counter()
        try:
            return execute(sql, params, many, context)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            duration = time.perf_counter() - start
            assert self.report is not None and self._frame_filter is not None
            stack, template = capture(self._frame_filter, self.stack_depth, stop_at=self._stop_frame)
            self.report.add(
                Query(
                    index=len(self.report.queries),
                    alias=context["connection"].alias,
                    sql=sql,
                    params=params,
                    many=many,
                    duration=duration,
                    stack=stack,
                    template=template,
                    error=error,
                )
            )

    # -- output -----------------------------------------------------------------------------

    def _emit(self, report: QueryReport) -> None:
        if self.only_problems and not report.has_problems:
            return
        stream = self.stream or sys.stderr
        colors = should_use_color(stream if self.logger is None else sys.stderr, self.colors)
        text = report.render(
            colors=colors,
            sort=self.sort,
            limit=self.limit,
            max_sql_length=self.max_sql_length,
            collapse_select=self.collapse_select,
            project_root=self.project_root,
        )
        if self.logger is not None:
            self.logger.log(self.level, "\n%s", text)
        else:
            stream.write(text + "\n")
            stream.flush()

    def _describe(self, frame: FrameType) -> str:
        code = frame.f_code
        root = os.path.realpath(self.project_root or os.getcwd())
        path = os.path.realpath(code.co_filename)
        if path.startswith(root + os.sep):
            path = os.path.relpath(path, root)
        return f"{path}:{frame.f_lineno} in {code.co_name}"
