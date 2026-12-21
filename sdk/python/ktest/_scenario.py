"""The @scenario decorator and typed params."""

import builtins
import inspect
from collections.abc import Callable, Mapping
from typing import Any, Final, TypeAlias, TypeVar, overload

F = TypeVar("F", bound=Callable[..., object])


class _Missing:
    pass


MISSING: Final = _Missing()

_TYPES: Final[dict[type, str]] = {int: "int", float: "float", bool: "bool", str: "str"}
_TYPE_NAMES: Final = {"int", "float", "bool", "str", "duration"}

ParamType: TypeAlias = type[int] | type[float] | type[bool] | type[str] | str
Value: TypeAlias = bool | int | float | str


class Param:
    """A typed param of a test. `type` is int, float, bool, str or "duration".
    A duration is a text such as "10m" or "1h30m", or a number of seconds."""

    def __init__(
        self,
        type: ParamType = "str",
        default: Value | None | _Missing = MISSING,
        choices: list[Value] | None = None,
        doc: str = "",
    ) -> None:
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

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type, "has_default": self.default is not MISSING, "doc": self.doc}
        if not isinstance(self.default, _Missing):
            out["default"] = self.default
        if self.choices:
            out["choices"] = list(self.choices)
        return out


def param(
    type: ParamType = "str",
    default: Value | None | _Missing = MISSING,
    choices: list[Value] | None = None,
    doc: str = "",
) -> Param:
    """A param of a test. `--set name=value` gives its value.

    type: int, float, bool, str or "duration" (a text such as "10m", or a number of seconds).
    default: the value without --set. A param without a default is required.
    choices: the permitted values.
    doc: the help text. `ktest describe` shows it.

    A bool accepts true, yes, on, 1, false, no, off and 0. A plain default is also a param:
    {"loops": 0} is param(int, 0).

    Raises TypeError if the type is not one of these types."""
    return Param(type, default, choices, doc)


def _as_param(value: "Param | Value") -> Param:
    """A plain default gives a param of the type of the default: {"loops": 0}."""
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
    def __init__(
        self, fn: Callable[..., object], name: str, params: Mapping[str, Param | Value] | None, parallel: bool = False
    ) -> None:
        self.fn = fn
        self.name = name
        self.parallel = parallel
        self.doc = inspect.getdoc(fn) or ""
        self.params = {key: _as_param(value) for key, value in (params or {}).items()}
        accepted = inspect.signature(fn).parameters
        for key in self.params:
            if key not in accepted:
                raise TypeError(f"scenario {name}: param {key!r} is not an argument of the scenario function")

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "doc": self.doc,
            "parallel": self.parallel,
            "params": {key: p.describe() for key, p in self.params.items()},
        }


registry: list[Scenario] = []


@overload
def scenario(fn: F, /) -> F: ...


@overload
def scenario(
    *,
    name: str | None = None,
    params: Mapping[str, Param | Value] | None = None,
    parallel: bool = False,
) -> Callable[[F], F]: ...


def scenario(
    fn: F | None = None,
    /,
    *,
    name: str | None = None,
    params: Mapping[str, Param | Value] | None = None,
    parallel: bool = False,
) -> F | Callable[[F], F]:
    """Mark the function that runs the test. It is called as fn(t, **params).

    parallel=True: the test does not change state that another test can see. Thus a sweep can run it
    at the same time as other parallel tests. The default is False: the test runs alone."""

    def wrap(f: F) -> F:
        registry.append(Scenario(f, name or getattr(f, "__name__", "scenario"), params, parallel))
        return f

    if fn is not None:
        return wrap(fn)
    return wrap
