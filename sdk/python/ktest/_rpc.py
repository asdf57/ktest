"""SDK calls to the engine. The engine runs in the same process: ktest calls its handlers directly,
with JSON values for the params and the result."""

from collections.abc import Callable, Mapping

from ._json import Json, JSONInput, JSONValue, get_dict, get_int, get_str

CODE_GUARD = 2
CODE_CANCELLED = 3


class KtestError(Exception):
    """An engine call failed."""

    def __init__(self, code: int, message: str, data: JSONValue = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class GuardRefused(KtestError):
    """A guard refused the call (another node still disrupted, or a reboot not confirmed)."""


class Cancelled(BaseException):
    """The run is being stopped. Derives from BaseException so `except Exception`
    in a scenario does not swallow it."""


def answer(response: JSONValue) -> JSONValue:
    """The result of an engine response, or its error raised."""
    error = get_dict(response, "error", default=None)
    if error is None:
        return get_dict(response).get("result")
    code = get_int(error, "code", default=0)
    message = get_str(error, "message", default="")
    if code == CODE_CANCELLED:
        raise Cancelled(message)
    if code == CODE_GUARD:
        raise GuardRefused(code, message, error.get("data"))
    raise KtestError(code, message, error.get("data"))


# The engine of this process (a `ktest run`, or a KtestClient): method, params -> response.
direct: Callable[[str, Mapping[str, JSONInput]], JSONValue] | None = None


def call(method: str, **params: JSONInput) -> JSONValue:
    """Call an engine method. ktest does not send params that are None (the engine uses its defaults)."""
    params = {k: v for k, v in params.items() if v is not None}
    if direct is None:
        raise RuntimeError("no engine: run scenarios with `ktest run`, or open a ktest.KtestClient")
    return answer(direct(method, params))


def call_obj(method: str, **params: JSONInput) -> Json:
    """call() for the methods that answer with an object."""
    return Json(get_dict(call(method, **params)))
