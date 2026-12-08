"""The @scenario decorator and typed params."""

import builtins
import inspect
from collections.abc import Callable, Mapping
from typing import Final, overload

from ._json import JSON


class _Missing:
    pass


MISSING: Final = _Missing()

_TYPES: Final[dict[type, str]] = {int: "int", float: "float", bool: "bool", str: "str"}
_TYPE_NAMES: Final = {"int", "float", "bool", "str", "duration"}

type ParamType = type[int] | type[float] | type[bool] | type[str] | str
type Value = bool | int | float | str


class Param:
    """A typed scenario parameter. `type` is int, float, bool, str or "duration"
    (a Go duration string like "10m", or seconds)."""

    def __init__(self, type: ParamType = "str", default: Value | None | _Missing = MISSING, choices: list[Value] | None = None,
                 doc: str = "") -> None:
        name = type
        if isinstance(type, builtins.type):
            name = _TYPES.get(type, "")
        if name not in _TYPE_NAMES:
            raise TypeError(f"param type must be one of int, float, bool, str, 'duration', not {type!r}")
        self.type: str = str(name)
        self.default = default
        self.choices: list[Value] | None = None
        if choices:
            self.choices = list(choices)
        self.doc = doc

    def describe(self) -> JSON:
        out: JSON = {"type": self.type, "has_default": self.default is not MISSING, "doc": self.doc}
        if not isinstance(self.default, _Missing):
            out["default"] = self.default
        if self.choices:
            out["choices"] = list(self.choices)
        return out


def param(type: ParamType = "str", default: Value | None | _Missing = MISSING, choices: list[Value] | None = None, doc: str = "") -> Param:
    return Param(type, default, choices, doc)


def _as_param(value: "Param | Value") -> Param:
    """A plain default is shorthand for a param of its type: {"loops": 0}."""
    if isinstance(value, Param):
        return value
    if isinstance(value, bool):
        return Param(bool, value)
    if isinstance(value, int):
        return Param(int, value)
    if isinstance(value, float):
        return Param(float, value)
    if isinstance(value, str):
        return Param(str, value)
    raise TypeError(f"param default {value!r} must be a Param or a bool/int/float/str")


class Scenario:
    def __init__(self, fn: Callable[..., object], name: str, requires: list[str], params: Mapping[str, Param | Value] | None,
                 recover: Callable[..., object] | None = None) -> None:
        self.fn = fn
        self.recover = recover
        self.name = name
        self.doc = inspect.getdoc(fn) or ""
        self.requires = list(requires)
        self.params = {key: _as_param(value) for key, value in (params or {}).items()}
        accepted = inspect.signature(fn).parameters
        for key in self.params:
            if key not in accepted:
                raise TypeError(f"scenario {name}: param {key!r} is not an argument of the scenario function")

    def describe(self) -> JSON:
        return {
            "name": self.name,
            "doc": self.doc,
            "requires": list(self.requires),
            "params": {key: p.describe() for key, p in self.params.items()},
        }


_registry: list[Scenario] = []


@overload
def scenario[F: Callable[..., object]](fn: F, /) -> F: ...
@overload
def scenario[F: Callable[..., object]](
    *, name: str | None = None, requires: list[str] | None = None, params: Mapping[str, Param | Value] | None = None,
    recover: Callable[..., object] | None = None,
) -> Callable[[F], F]: ...
def scenario[F: Callable[..., object]](
    fn: F | None = None, /, *, name: str | None = None, requires: list[str] | None = None, params: Mapping[str, Param | Value] | None = None,
    recover: Callable[..., object] | None = None,
) -> F | Callable[[F], F]:
    """Mark the function that runs the test. It is called as fn(t, **params). `recover(t)`, if given,
    runs when the test failed or errored, after the collectors and before the site's health recipes and undo:
    for what only this test knows how to put right."""

    def wrap(f: F) -> F:
        _registry.append(Scenario(f, name or getattr(f, "__name__", "scenario"), requires or [], params, recover))
        return f

    if fn is not None:
        return wrap(fn)
    return wrap
