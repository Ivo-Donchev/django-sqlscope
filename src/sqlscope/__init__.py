"""See which SQL queries a block of Django code runs, where they come from, and what looks wrong."""

from .core import log_sql_queries
from .report import Query, QueryGroup, QueryReport

__version__ = "0.1.0"

__all__ = ["Query", "QueryGroup", "QueryReport", "__version__", "log_sql_queries"]
