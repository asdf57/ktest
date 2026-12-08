"""Typed JSON without Any. Json (a dict with typed, chainable reads along a path) is what ktest
hands back; JSONInput is what it takes (any JSON-shaped data). The get_* functions underneath walk a
path of keys and list indexes and return the declared type, or raise JSONError naming the path; with
a default, a missing key gives the default instead (a value of the wrong type still raises).

    pod.raw.str("metadata", "name")
    pod.raw.objs("status", "containerStatuses")
    node.hostvars.int("ansible_port", default=22)
"""

import builtins
import json
from collections.abc import Mapping, Sequence
from typing import TypeAlias, TypeVar, overload

D = TypeVar("D")

# What ktest gives back: plain JSON. What it takes: anything JSON-shaped (Mapping/Sequence are
# covariant, so a dict[str, dict[str, str]] is accepted where JSON is expected).
JSONValue: TypeAlias = None | bool | int | float | str | list["JSONValue"] | dict[str, "JSONValue"]
JSON: TypeAlias = dict[str, JSONValue]
JSONInput: TypeAlias = None | bool | int | float | str | Sequence["JSONInput"] | Mapping[str, "JSONInput"]
Key: TypeAlias = str | int


class JSONError(LookupError):
    """A JSON path is missing or holds another type than asked for."""


class _Missing:
    pass


_MISSING = _Missing()


def loads(text: str) -> JSONValue:
    """json.loads, typed: the parsed value checked into JSONValue (no Any escapes)."""
    return _checked(json.loads(text))


def _checked(value: object) -> JSONValue:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, list):
        return [_checked(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _checked(v) for k, v in value.items()}
    raise TypeError(f"not JSON: {type(value).__name__}")


def plain(value: JSONInput) -> JSONValue:
    """JSON-shaped input as plain JSON: mappings as dicts, sequences (not strings) as lists."""
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if value is None or isinstance(value, (str, bytes, bool, int, float)):
        return value if not isinstance(value, bytes) else value.decode()
    return [plain(v) for v in value]


def _where(path: tuple[Key, ...]) -> str:
    return "".join(f"[{k!r}]" for k in path) or "the value"


def _walk(value: JSONValue, path: tuple[Key, ...]) -> JSONValue | _Missing:
    for i, key in enumerate(path):
        if isinstance(key, str) and isinstance(value, dict):
            if key not in value:
                return _MISSING
            value = value[key]
        elif isinstance(key, int) and isinstance(value, list):
            if not -len(value) <= key < len(value):
                return _MISSING
            value = value[key]
        else:
            kind = "an object" if isinstance(key, str) else "a list"
            raise JSONError(f"{_where(path[:i])} is not {kind}: {_kind(value)}")
    return value


def _kind(value: JSONValue) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a bool"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a string"
    return "a list" if isinstance(value, list) else "an object"


def get(value: JSONValue, *path: Key) -> JSONValue:
    """The value at path; JSONError if it is missing."""
    found = _walk(value, path)
    if isinstance(found, _Missing):
        raise JSONError(f"{_where(path)} is missing")
    return found


def has(value: JSONValue, *path: Key) -> bool:
    """Whether path exists (an existing null counts)."""
    try:
        return not isinstance(_walk(value, path), _Missing)
    except JSONError:
        return False


def _found(value: JSONValue, path: tuple[Key, ...], default: object) -> JSONValue | _Missing:
    found = _walk(value, path)
    if isinstance(found, _Missing) and isinstance(default, _Missing):
        raise JSONError(f"{_where(path)} is missing")
    return found


def _wrong(path: tuple[Key, ...], want: str, found: JSONValue) -> JSONError:
    return JSONError(f"{_where(path)} is {_kind(found)}, not {want}")


@overload
def get_str(value: JSONValue, *path: Key) -> str:
    ...


@overload
def get_str(value: JSONValue, *path: Key, default: D) -> str | D:
    ...


def get_str(value: JSONValue, *path: Key, default: object = _MISSING) -> object:
    found = _found(value, path, default)
    if isinstance(found, _Missing):
        return default
    if not isinstance(found, str):
        raise _wrong(path, "a string", found)
    return found


@overload
def get_int(value: JSONValue, *path: Key) -> int:
    ...


@overload
def get_int(value: JSONValue, *path: Key, default: D) -> int | D:
    ...


def get_int(value: JSONValue, *path: Key, default: object = _MISSING) -> object:
    """An integer (a float with an integral value counts, as JSON does not tell them apart)."""
    found = _found(value, path, default)
    if isinstance(found, _Missing):
        return default
    if isinstance(found, float) and found.is_integer():
        return int(found)
    if not isinstance(found, int) or isinstance(found, bool):
        raise _wrong(path, "an integer", found)
    return found


@overload
def get_float(value: JSONValue, *path: Key) -> float:
    ...


@overload
def get_float(value: JSONValue, *path: Key, default: D) -> float | D:
    ...


def get_float(value: JSONValue, *path: Key, default: object = _MISSING) -> object:
    found = _found(value, path, default)
    if isinstance(found, _Missing):
        return default
    if not isinstance(found, (int, float)) or isinstance(found, bool):
        raise _wrong(path, "a number", found)
    return float(found)


@overload
def get_bool(value: JSONValue, *path: Key) -> bool:
    ...


@overload
def get_bool(value: JSONValue, *path: Key, default: D) -> bool | D:
    ...


def get_bool(value: JSONValue, *path: Key, default: object = _MISSING) -> object:
    found = _found(value, path, default)
    if isinstance(found, _Missing):
        return default
    if not isinstance(found, bool):
        raise _wrong(path, "a bool", found)
    return found


@overload
def get_list(value: JSONValue, *path: Key) -> list[JSONValue]:
    ...


@overload
def get_list(value: JSONValue, *path: Key, default: D) -> list[JSONValue] | D:
    ...


def get_list(value: JSONValue, *path: Key, default: object = _MISSING) -> object:
    """A list; null counts as missing (Kubernetes omits empty lists either way)."""
    found = _found(value, path, default)
    if isinstance(found, _Missing) or found is None and not isinstance(default, _Missing):
        return default
    if not isinstance(found, list):
        raise _wrong(path, "a list", found)
    return found


@overload
def get_dict(value: JSONValue, *path: Key) -> JSON:
    ...


@overload
def get_dict(value: JSONValue, *path: Key, default: D) -> JSON | D:
    ...


def get_dict(value: JSONValue, *path: Key, default: object = _MISSING) -> object:
    """An object; null counts as missing."""
    found = _found(value, path, default)
    if isinstance(found, _Missing) or found is None and not isinstance(default, _Missing):
        return default
    if not isinstance(found, dict):
        raise _wrong(path, "an object", found)
    return found


class Json(dict[str, JSONValue]):
    """A JSON object that ktest hands back (a Kubernetes object, a command's JSON output, inventory
    vars, a sampler summary), with typed reads along a path of keys and list indexes that chain:

        pod.raw.str("spec", "nodeName", default=None)
        node.run("crictl pods -o json").json().objs("items")[0].str("metadata", "name")

    It is a dict too (.get, in, iteration, JSON-encoding all work). A missing path raises JSONError
    naming it unless a default is given; a value of another type always raises."""

    @overload
    def str(self, *path: Key) -> builtins.str:
        ...

    @overload
    def str(self, *path: Key, default: D) -> builtins.str | D:
        ...

    def str(self, *path: Key, default: object = _MISSING) -> object:
        return get_str(self, *path, default=default)

    @overload
    def int(self, *path: Key) -> builtins.int:
        ...

    @overload
    def int(self, *path: Key, default: D) -> builtins.int | D:
        ...

    def int(self, *path: Key, default: object = _MISSING) -> object:
        return get_int(self, *path, default=default)

    @overload
    def float(self, *path: Key) -> builtins.float:
        ...

    @overload
    def float(self, *path: Key, default: D) -> builtins.float | D:
        ...

    def float(self, *path: Key, default: object = _MISSING) -> object:
        return get_float(self, *path, default=default)

    @overload
    def bool(self, *path: Key) -> builtins.bool:
        ...

    @overload
    def bool(self, *path: Key, default: D) -> builtins.bool | D:
        ...

    def bool(self, *path: Key, default: object = _MISSING) -> object:
        return get_bool(self, *path, default=default)

    @overload
    def list(self, *path: Key) -> builtins.list[JSONValue]:
        ...

    @overload
    def list(self, *path: Key, default: D) -> builtins.list[JSONValue] | D:
        ...

    def list(self, *path: Key, default: object = _MISSING) -> object:
        """A list of any JSON values (for a list of objects, objs())."""
        return get_list(self, *path, default=default)

    def strs(self, *path: Key) -> "builtins.list[builtins.str]":
        """A list of strings; missing or null gives an empty list."""
        return [get_str(item) for item in get_list(self, *path, default=[])]

    def obj(self, *path: Key) -> "Json":
        """An object; missing or null gives an empty one."""
        return Json(get_dict(self, *path, default={}))

    def objs(self, *path: Key) -> "builtins.list[Json]":
        """A list of objects; missing or null gives an empty list."""
        return [Json(get_dict(item)) for item in get_list(self, *path, default=[])]

    def has(self, *path: Key) -> builtins.bool:
        """Whether the path exists (an existing null counts)."""
        return has(self, *path)

    def at(self, *path: Key) -> JSONValue:
        """The raw value at the path, whatever its type; JSONError if it is missing."""
        return get(self, *path)
