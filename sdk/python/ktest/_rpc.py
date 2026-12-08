"""JSON-RPC 2.0 client for the ktest engine: one JSON object per line over the
unix socket in $KTEST_SOCKET. Each thread gets its own connection, so a
background thread can work while another waits on a reboot."""

import itertools
import json
import os
import socket
import threading
from collections.abc import Callable, Mapping

from ._json import JSON, Json, JSONInput, JSONValue, get_dict, get_int, get_str, plain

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


class _Connection:
    def __init__(self, path: str) -> None:
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.connect(path)
        self._file = self._sock.makefile("rwb")
        self._ids = itertools.count(1)

    def call(self, method: str, params: Mapping[str, JSONInput]) -> JSONValue:
        request_id = next(self._ids)
        line = json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": plain(params)})
        self._file.write(line.encode() + b"\n")
        self._file.flush()
        reply = self._file.readline()
        if not reply:
            raise Cancelled("the engine closed the connection")
        return answer(json.loads(reply))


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


_local = threading.local()

# An engine in this process (ktest.connect): method, params -> response. None: the socket.
direct: Callable[[str, Mapping[str, JSONInput]], JSONValue] | None = None


def call(method: str, **params: JSONInput) -> JSONValue:
    """Call an engine method. Params set to None are left out (engine defaults apply)."""
    params = {k: v for k, v in params.items() if v is not None}
    if direct is not None:
        return answer(direct(method, params))
    conn = getattr(_local, "conn", None)
    if not isinstance(conn, _Connection):
        path = os.environ.get("KTEST_SOCKET")
        if not path:
            raise RuntimeError("no engine: run scenarios with `ktest run`, or open a ktest.KtestClient")
        conn = _Connection(path)
        _local.conn = conn
    return conn.call(method, params)


def call_obj(method: str, **params: JSONInput) -> Json:
    """call() for the methods that answer with an object."""
    return Json(get_dict(call(method, **params)))
