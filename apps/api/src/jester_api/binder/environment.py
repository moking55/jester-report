"""Sandboxed Jinja environment and render-with-problems (SPEC-binder.md)."""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping
from decimal import Decimal
from types import TracebackType
from typing import Any

from jinja2 import (
    FunctionLoader,
    StrictUndefined,
    TemplateNotFound,
    TemplateSyntaxError,
    Undefined,
    UndefinedError,
)
from jinja2.sandbox import SandboxedEnvironment, SecurityError

from ..data_prep import formatters
from ..report_definition.problems import Problem, error, warning

_QUOTED = re.compile(r"'([^']*)'")
MAX_OUTPUT_BYTES = (
    20 * 1024 * 1024
)  # default; v1.19: JESTER_ENGINE_MAX_BYTES sets it with the engine's request size


class TooLarge(Exception):
    pass


def too_large(limit: int, file: str) -> Problem:
    return error("OUTPUT_TOO_LARGE", f"rendered documents are larger than {limit / 2**20:g} MB", file=file)


class BindEnvironment(SandboxedEnvironment):
    """One per bind: templates are the draft's .html files; warnings collect while rendering."""

    def __init__(self, templates: Mapping[str, str]) -> None:
        # filename = template name, so traceback frames tell us which draft file failed
        loader = FunctionLoader(
            lambda name: (templates[name], name, lambda: True) if name in templates else None
        )
        super().__init__(loader=loader, autoescape=True, undefined=StrictUndefined, finalize=self._finalize)
        self.globals.pop("lipsum", None)
        self.templates = dict(templates)
        self.template_names = frozenset(templates)
        self.warnings: list[Problem] = []

    def getattr(self, obj: Any, attribute: str) -> Any:
        # data keys win over dict methods: `lists.items` / `data.items` is the "items" key, not dict.items
        if isinstance(obj, Mapping) and attribute in obj:
            return obj[attribute]
        return super().getattr(obj, attribute)

    def _finalize(self, value: Any) -> Any:
        # allow-list: anything else (dict, list, Group, a function like `fmt.money` without parens)
        # would print its repr - possibly with data - so it prints blank and warns instead
        if value is None:
            return ""
        if isinstance(value, str | int | Decimal | Undefined):  # bool is an int; Markup is a str
            return value  # StrictUndefined raises when printed: typos and sandbox blocks stay errors
        where = _caller_location(self.template_names)
        if not any(w.file == where[0] and w.line == where[1] for w in self.warnings):
            self.warnings.append(
                warning(
                    "TEMPLATE_PRINTS_OBJECT",
                    "prints a whole object, list or function; pick a field such as data.customer.name",
                    file=where[0],
                    line=where[1],
                )
            )
        return ""


def _caller_location(names: frozenset[str]) -> tuple[str | None, int | None]:
    frame = sys._getframe(2)
    while frame is not None:
        template = frame.f_globals.get("__jinja_template__")
        if template is not None and template.name in names:
            return template.name, template.get_corresponding_lineno(frame.f_lineno)
        frame = frame.f_back
    return None, None


def _location(exc: BaseException, names: frozenset[str], fallback: str) -> tuple[str, int | None]:
    """Innermost traceback frame in a draft file (Jinja rewrites template frames to template lines)."""
    found: tuple[str, int | None] = (fallback, None)
    tb: TracebackType | None = exc.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_filename in names:
            found = (tb.tb_frame.f_code.co_filename, tb.tb_lineno)
        tb = tb.tb_next
    return found


def _undefined_message(exc: UndefinedError, source: str) -> str:
    """Jinja names the missing key; a key looked up from data (data.prices[item.code]) would leak a value."""
    message = exc.message or "undefined value"
    quoted = _QUOTED.findall(message)
    if quoted and quoted[-1] not in source:
        return "a value looked up by a key that comes from data is missing"
    return message


def _problem(exc: Exception, name: str, env: BindEnvironment) -> Problem:
    names = env.template_names
    if isinstance(exc, TemplateSyntaxError):
        return error(
            "TEMPLATE_SYNTAX", exc.message or "template syntax error", file=exc.name or name, line=exc.lineno
        )
    file, line = _location(exc, names, name)
    if isinstance(exc, UndefinedError):
        message = _undefined_message(exc, env.templates.get(file, ""))
        return error("TEMPLATE_UNDEFINED", message, file=file, line=line)
    if isinstance(exc, SecurityError):
        return error("TEMPLATE_UNSAFE", str(exc), file=file, line=line)
    if isinstance(exc, TemplateNotFound):
        return error("TEMPLATE_ERROR", f"template {exc.name!r} is not in the draft", file=file, line=line)
    if isinstance(exc, ValueError) and _raised_in(exc, formatters.__file__):
        return error("TEMPLATE_ERROR", f"formatter: {exc}", file=file, line=line)
    return error("TEMPLATE_ERROR", f"{type(exc).__name__} while rendering", file=file, line=line)


def _raised_in(exc: BaseException, path: str) -> bool:
    tb = exc.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    return tb is not None and tb.tb_frame.f_code.co_filename == path


def render(
    env: BindEnvironment, name: str, context: Mapping[str, Any], budget: int, limit: int = MAX_OUTPUT_BYTES
) -> tuple[str | None, list[Problem]]:
    """Render one draft file, streaming, stopping once output passes `budget` bytes."""
    out: list[str] = []
    size = 0
    try:
        for chunk in env.get_template(name).generate(context):
            size += len(chunk.encode("utf-8"))
            if size > budget:
                raise TooLarge
            out.append(chunk)
    except TooLarge:
        return None, [too_large(limit, name)]
    except Exception as exc:  # every template failure becomes a problem; nothing reaches the caller raw
        return None, [_problem(exc, name, env)]
    return "".join(out), []
