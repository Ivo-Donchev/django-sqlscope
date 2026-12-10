# django-sqlscope

Wrap a piece of Django code in a context manager and get a colored report of the SQL it ran:
**where each query came from** (file, line, the code itself, and the Django template), how often it ran
and how long it took, with **N+1 queries**, **duplicate queries** and **slow queries** called out.

```python
from sqlscope import log_sql_queries


class SchoolListApi(APIView):
    def get(self, request):
        with log_sql_queries():
            result = school_list(user=request.user)

        return Response(self.OutputSerializer(result, many=True).data)
```

![Demo](https://raw.githubusercontent.com/Ivo-Donchev/django-sqlscope/master/image.png)


In a terminal it's colored: keywords, placeholders and literals are highlighted in the SQL, and problems are shown in red.

## Installation

```
pip install django-sqlscope
```

No `INSTALLED_APPS` entry and no settings are needed. Requires Python 3.10+ and Django 4.2+.

## What you get

- **Exact origin of every query.** Frames from the standard library, Django, DRF and other installed packages
  are skipped, so `at` points at *your* line, followed by up to `stack_depth` callers (`via`).
- **Template locations.** Queries fired while rendering a template show the template and line
  (`{{ order.customer.name }}`), not just the `render()` call.
- **Aggregation.** Queries with the same shape (values, `IN (...)` lists and `VALUES` rows ignored)
  from the same place are grouped, with a count, total time and average time.
- **Problem detection:**
  - **N+1**: the same `SELECT` ran at least `n_plus_one_threshold` times from one line, with different params.
  - **Duplicates**: the exact same SQL *and* params ran more than once.
  - **Slow queries**: queries that took at least `slow_ms`.
  - **Failed queries**: they're recorded with their error.
- **Readable SQL.** Django's long `SELECT "t"."a", "t"."b", … FROM` column lists are collapsed to `SELECT … FROM`.
  Set `collapse_select=False` to see them in full.
- **Works with `DEBUG = False`.** Queries are captured with
  [`connection.execute_wrapper()`](https://docs.djangoproject.com/en/stable/topics/db/instrumentation/),
  not the `django.db.backends` logger. It watches every database alias, but only in the current thread.

## Usage

```python
# As a context manager. The report object is returned for programmatic use.
with log_sql_queries("checkout") as report:
    checkout(cart)

assert report.count <= 5
assert not report.n_plus_one


# As a decorator. The label defaults to the function's dotted path.
@log_sql_queries(only_problems=True)
def get(self, request): ...


# Through the logging system instead of stderr:
with log_sql_queries(logger="sqlscope", level=logging.DEBUG):
    ...

# Leave it in the code but switch it off outside development:
with log_sql_queries(enabled=settings.DEBUG):
    ...
```

### Options

| Option | Default | |
|---|---|---|
| `label` | `with` location / function name | Title of the report |
| `using` | all aliases | Database alias or aliases to watch |
| `stack_depth` | `3` | Project frames recorded per query |
| `n_plus_one_threshold` | `3` | Repeats from one line before a query is flagged as N+1 |
| `slow_ms` | `100` | Slow query threshold, in milliseconds |
| `sort` | `"order"` | Order of groups: `"order"` (first run), `"count"` or `"time"` |
| `limit` | `None` | Show only the first N groups |
| `max_sql_length` | `600` | Truncate long SQL (`None` = never) |
| `collapse_select` | `True` | Collapse long `SELECT` column lists |
| `only_problems` | `False` | Print only when something was flagged |
| `colors` | auto | `True`/`False`. Auto uses color on a TTY and honors `NO_COLOR` / `FORCE_COLOR` |
| `stream` | `sys.stderr` | Where to write the report |
| `logger`, `level` | `None`, `INFO` | Emit the report as one log record instead |
| `enabled` | `True` | `False` makes the block a no-op |
| `exclude` / `include` | `()` | Extra directories to treat as library code / as project code |
| `project_root` | cwd | Paths are shown relative to this |

### The report object

`QueryReport` has `queries` (each with `sql`, `params`, `duration`, `alias`, `stack`, `template`, `error`),
`groups`, `count`, `total_time`, `n_plus_one`, `duplicates`, `slow_queries` and `has_problems`.
`str(report)` renders the plain-text report, and `report.render(colors=True, ...)` renders it with colors.

## Limitations

- Only queries made in the thread that entered the block are captured. Work done in other threads
  isn't seen, and that includes `sync_to_async` with `thread_sensitive=False`.
- N+1 detection is a heuristic: a legitimate loop that queries the same table on purpose is flagged too.

## Development

```
pip install -e ".[test]" ruff
pytest
ruff check . && ruff format --check .
```
