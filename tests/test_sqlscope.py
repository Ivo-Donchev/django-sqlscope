import io
import logging
import re

import pytest
from django.db import connections
from django.template.loader import render_to_string

from sqlscope import log_sql_queries
from sqlscope.sql import collapse_select_list, normalize
from tests.testapp.models import Author, Book

pytestmark = pytest.mark.django_db(databases=["default", "other"])

ANSI = re.compile(r"\033\[[0-9;]*m")


@pytest.fixture
def books():
    authors = Author.objects.bulk_create([Author(name=f"Author {i}") for i in range(4)])
    Book.objects.bulk_create([Book(title=f"Book {i}", author=authors[i % 4]) for i in range(8)])


def run(**kwargs):
    stream = io.StringIO()
    return log_sql_queries(stream=stream, colors=False, **kwargs), stream


def test_counts_queries_and_returns_report(books):
    cm, stream = run()
    with cm as report:
        list(Author.objects.all())
        Book.objects.count()

    assert report.count == 2
    assert report.n_plus_one == []
    output = stream.getvalue()
    assert "2 queries" in output
    assert "test_sqlscope.py" in output
    assert "no N+1, duplicate or slow queries" in output


def test_detects_n_plus_one_and_points_at_the_line(books):
    cm, stream = run()
    with cm as report:
        for book in Book.objects.all():
            _ = book.author.name  # the N+1 line

    assert report.count == 9
    [group] = report.n_plus_one
    assert group.count == 8
    assert group.first.stack[0].function == "test_detects_n_plus_one_and_points_at_the_line"
    output = stream.getvalue()
    assert "N+1" in output
    assert "_ = book.author.name  # the N+1 line" in output
    assert "select_related() / prefetch_related()" in output


def test_select_related_fixes_it(books):
    cm, _ = run()
    with cm as report:
        for book in Book.objects.select_related("author"):
            _ = book.author.name
    assert report.count == 1
    assert not report.has_problems


def test_detects_exact_duplicates(books):
    cm, stream = run()
    with cm as report:
        for _ in range(3):
            Author.objects.filter(name="Author 1").first()

    [group] = report.duplicates
    assert group.duplicates == 2
    assert report.n_plus_one == []  # same params every time: duplicate, not N+1
    assert "2 exact duplicates" in stream.getvalue()


def test_same_sql_from_different_lines_is_not_grouped(books):
    cm, _ = run()
    with cm as report:
        Author.objects.filter(pk=1).first()
        Author.objects.filter(pk=2).first()
    assert len(report.groups) == 2


def test_stack_shows_outer_project_frames(books):
    def selector():
        return list(Author.objects.all())

    cm, stream = run()
    with cm as report:
        selector()

    [query] = report.queries
    assert [f.function for f in query.stack] == ["selector", "test_stack_shows_outer_project_frames"]
    assert "via" in stream.getvalue()


def test_template_location(books):
    cm, stream = run()
    with cm as report:
        render_to_string("testapp/books.html", {"books": Book.objects.all()})

    [group] = report.n_plus_one
    assert group.first.template.name == "testapp/books.html"
    assert group.first.template.lineno == 3
    assert "template testapp/books.html:3" in stream.getvalue()


def test_decorator_usage(books):
    stream = io.StringIO()

    @log_sql_queries(stream=stream, colors=False)
    def view():
        return Author.objects.count()

    assert view() == 4
    assert view() == 4
    output = stream.getvalue()
    assert output.count("SQL report · tests.test_sqlscope.test_decorator_usage.<locals>.view") == 2
    assert output.count("1 query") == 2


def test_disabled_is_a_noop(books):
    cm, stream = run(enabled=False)
    with cm as report:
        Author.objects.count()
    assert report.count == 0
    assert stream.getvalue() == ""


def test_only_problems(books):
    cm, stream = run(only_problems=True)
    with cm:
        Author.objects.count()
    assert stream.getvalue() == ""


def test_report_is_printed_even_if_block_raises(books):
    cm, stream = run()
    with pytest.raises(ZeroDivisionError), cm:
        Author.objects.count()
        1 / 0  # noqa: B018
    assert "1 query" in stream.getvalue()


def test_failed_query_is_recorded(books):
    cm, stream = run()
    with pytest.raises(Exception), cm as report, connections["default"].cursor() as cursor:  # noqa: B017
        cursor.execute("SELECT * FROM no_such_table")
    assert report.queries[0].error.startswith("OperationalError")
    assert "failed: OperationalError" in stream.getvalue()


def test_multiple_databases(books):
    cm, stream = run()
    with cm as report:
        Author.objects.count()
        Author.objects.using("other").exists()
    assert {q.alias for q in report.queries} == {"default", "other"}
    assert "[other]" in stream.getvalue()


def test_using_limits_aliases(books):
    cm, _ = run(using="other")
    with cm as report:
        Author.objects.count()
        Author.objects.using("other").exists()
    assert [q.alias for q in report.queries] == ["other"]


def test_slow_queries(books):
    cm, stream = run(slow_ms=0)
    with cm as report:
        Author.objects.count()
    assert len(report.slow_queries) == 1
    assert "slow queries" in stream.getvalue()


def test_colors(books):
    stream = io.StringIO()
    with log_sql_queries(stream=stream, colors=True):
        Author.objects.count()
    assert "\033[" in stream.getvalue()
    assert "1 query" in ANSI.sub("", stream.getvalue())


def test_no_color_env(books, monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("NO_COLOR", "1")
    stream = io.StringIO()
    with log_sql_queries(stream=stream):
        Author.objects.count()
    assert "\033[" not in stream.getvalue()


def test_logger_output(books, caplog):
    with caplog.at_level(logging.INFO, logger="sqlscope"), log_sql_queries(logger="sqlscope", colors=False):
        Author.objects.count()
    [record] = caplog.records
    assert record.name == "sqlscope"
    assert "1 query" in record.getMessage()


def test_limit_and_sort(books):
    cm, stream = run(limit=1, sort="count")
    with cm:
        Author.objects.count()
        for book in Book.objects.all():
            _ = book.author.name
    output = stream.getvalue()
    assert "more group(s)" in output
    assert output.index("×8") < output.index("more group(s)")


# -- SQL helpers ------------------------------------------------------------------------


def test_normalize_collapses_values_and_in_lists():
    many = normalize('SELECT "a"."id" FROM "a" WHERE "a"."id" IN (%s, %s, %s) LIMIT 21')
    assert many == 'SELECT "a"."id" FROM "a" WHERE "a"."id" IN (?…) LIMIT ?'
    assert normalize('select "a"."id"  FROM "a" WHERE "a"."id" IN (%s) LIMIT 1') == many
    assert normalize("INSERT INTO t (a, b) VALUES (%s, %s), (%s, %s)") == "INSERT INTO t (a, b) VALUES (?…)…"
    assert normalize("SELECT 'x', 1 FROM t WHERE id = %s") == "SELECT ?, ? FROM t WHERE id = ?"
    assert normalize('SELECT "col2" FROM "table_1"') == 'SELECT "col2" FROM "table_1"'


def test_collapse_select_list():
    long_cols = ", ".join(f'"app_model"."column_{i}"' for i in range(10))
    sql = f'SELECT {long_cols} FROM "app_model" WHERE "app_model"."id" = %s'
    assert collapse_select_list(sql) == 'SELECT … FROM "app_model" WHERE "app_model"."id" = %s'
    short = 'SELECT COUNT(*) AS "__count" FROM "app_model"'
    assert collapse_select_list(short) == short
    # FROM inside a subquery in the select list must not be mistaken for the outer FROM
    sub = f'SELECT {long_cols}, (SELECT COUNT(*) FROM "x") AS "n" FROM "app_model"'
    assert collapse_select_list(sub) == 'SELECT … FROM "app_model"'
