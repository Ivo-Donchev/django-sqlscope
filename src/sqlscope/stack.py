"""Find the frames in the *user's* code that triggered a query.

Frames from the standard library, installed packages (Django, DRF, ...) and sqlscope
itself are skipped, so what is left points at the project's own code.
"""

from __future__ import annotations

import contextlib
import os
import site
import sys
import sysconfig
from dataclasses import dataclass
from types import FrameType


@dataclass(frozen=True)
class Frame:
    filename: str
    lineno: int
    function: str


@dataclass(frozen=True)
class TemplateLocation:
    name: str
    lineno: int | None


def _library_dirs() -> tuple[str, ...]:
    dirs: set[str] = set()
    paths = sysconfig.get_paths()
    for key in ("stdlib", "platstdlib", "purelib", "platlib"):
        if paths.get(key):
            dirs.add(paths[key])
    with contextlib.suppress(AttributeError):  # some virtualenv flavors lack it
        dirs.update(site.getsitepackages())
    user_site = getattr(site, "getusersitepackages", lambda: None)()
    if user_site:
        dirs.add(user_site)

    import django

    dirs.add(os.path.dirname(django.__file__))
    dirs.add(os.path.dirname(__file__))  # sqlscope itself
    return tuple(os.path.normcase(os.path.realpath(d)) + os.sep for d in dirs)


class FrameFilter:
    def __init__(self, exclude: tuple[str, ...] = (), include: tuple[str, ...] = ()) -> None:
        self._skip = _library_dirs() + tuple(_norm_dir(p) for p in exclude)
        self._keep = tuple(_norm_dir(p) for p in include)
        self._cache: dict[str, bool] = {}

    def is_app_file(self, filename: str) -> bool:
        cached = self._cache.get(filename)
        if cached is None:
            cached = self._cache[filename] = self._check(filename)
        return cached

    def _check(self, filename: str) -> bool:
        if filename.startswith("<"):  # <frozen ...>, <string>, <template> ...
            return False
        path = os.path.normcase(os.path.realpath(filename))
        if self._keep and path.startswith(self._keep):
            return True
        if os.sep + "site-packages" + os.sep in path or os.sep + "dist-packages" + os.sep in path:
            return False
        return not path.startswith(self._skip)


def _norm_dir(path: str) -> str:
    return os.path.normcase(os.path.realpath(path)).rstrip(os.sep) + os.sep


def capture(
    frame_filter: FrameFilter,
    depth: int,
    stop_at: FrameType | None = None,
) -> tuple[tuple[Frame, ...], TemplateLocation | None]:
    """Walk the current stack outwards and collect up to ``depth`` app frames.

    The walk stops at ``stop_at`` (the frame that opened the ``with`` block) so frames
    outside the inspected block don't add noise. If a Django template node is being
    rendered between the query and the first app frame, its template name and line
    are returned too: that's usually the real culprit (``{{ book.author.name }}``).
    """
    frames: list[Frame] = []
    template: TemplateLocation | None = None
    frame: FrameType | None = sys._getframe(1)
    while frame is not None and len(frames) < depth:
        code = frame.f_code
        if frame_filter.is_app_file(code.co_filename):
            frames.append(Frame(code.co_filename, frame.f_lineno, code.co_name))
        elif template is None and not frames and code.co_name == "render_annotated":
            template = _template_location(frame)
        if frame is stop_at:
            break
        frame = frame.f_back
    return tuple(frames), template


def _template_location(frame: FrameType) -> TemplateLocation | None:
    node = frame.f_locals.get("self")
    origin = getattr(node, "origin", None)
    if origin is None:
        return None
    name = getattr(origin, "template_name", None) or getattr(origin, "name", None) or "?"
    token = getattr(node, "token", None)
    return TemplateLocation(str(name), getattr(token, "lineno", None))
