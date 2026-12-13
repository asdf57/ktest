"""Explain a failed check: the expression that the caller gave as `ok`, and the values of its names.

    t.check("the version is correct", version == WANTED)

fails with:

    version == WANTED
    version = 'v1.9.1'
    WANTED  = 'v1.9.2'

The code runs only after a check fails. It reads the source of the call, finds the `ok` argument, and
reads the value of each variable, attribute (res.rc) and subscript with a constant (counts["a"]) in
it. It never calls a function again: for len(pods) == 3 it shows pods.
"""

import ast
import functools
import linecache
import types

MAX_VALUE = 200  # characters of each value
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def explain(frame: types.FrameType) -> tuple[str, dict[str, str]] | None:
    """The `ok` expression of the call that frame runs now, and the values of its names (as repr).
    Returns None if the source or the call is not available."""
    call = _call(frame)
    if call is None:
        return None
    expr = call.args[1] if len(call.args) > 1 else next((k.value for k in call.keywords if k.arg == "ok"), None)
    if expr is None:
        return None
    values: dict[str, str] = {}
    for node in _names(expr):
        text = ast.unparse(node)
        if text in values or node is expr:
            continue
        found = _value(node, frame)
        if found is not None:
            values[text] = found
    return ast.unparse(expr), values


def _call(frame: types.FrameType) -> ast.Call | None:
    """The call that frame runs now, from the positions of its code (Python 3.11 and later)."""
    positions = list(frame.f_code.co_positions())
    index = frame.f_lasti // 2
    if index >= len(positions):
        return None
    line, end_line, col, end_col = positions[index]
    tree = _tree(frame.f_code.co_filename, frame.f_globals.get("__name__", ""))
    if tree is None or line is None:
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and (node.lineno, node.end_lineno, node.col_offset, node.end_col_offset) == (
            line,
            end_line,
            col,
            end_col,
        ):
            return node
    return None


@functools.cache
def _tree(filename: str, module: str) -> ast.Module | None:
    source = "".join(linecache.getlines(filename, {"__name__": module}))
    if not source:
        return None
    try:
        return ast.parse(source, filename)
    except SyntaxError:
        return None


def _names(expr: ast.expr) -> list[ast.expr]:
    """The largest parts of expr that ktest can read without a call: names, attributes and subscripts
    with a constant. For a call, only the arguments."""
    if isinstance(expr, ast.Name):
        return [expr]
    if isinstance(expr, ast.Attribute | ast.Subscript) and _readable(expr):
        return [expr]
    if isinstance(expr, ast.Lambda):
        return []
    if isinstance(expr, _COMPREHENSIONS):  # its names are local, except in the first iterable
        parts = [expr.generators[0].iter]
    elif isinstance(expr, ast.Call):
        parts = [*expr.args, *(k.value for k in expr.keywords)]
    else:
        parts = [child for child in ast.iter_child_nodes(expr) if isinstance(child, ast.expr)]
    return [found for part in parts for found in _names(part)]


def _readable(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Name):
        return True
    if isinstance(expr, ast.Attribute):
        return _readable(expr.value)
    if isinstance(expr, ast.Subscript):
        return _readable(expr.value) and isinstance(expr.slice, ast.Constant | ast.Name)
    return False


def _value(node: ast.expr, frame: types.FrameType) -> str | None:
    """The repr of the value, cut to MAX_VALUE characters. Returns None for a module, a function or a
    class, and for a name that has no value."""
    try:
        value = eval(  # pylint: disable=eval-used  # only names, attributes and subscripts: no calls
            compile(ast.Expression(node), "<check>", "eval"), frame.f_globals, frame.f_locals
        )
    except Exception:  # an attribute that raises an exception: show the other values
        return None
    if isinstance(value, types.ModuleType | types.FunctionType | types.BuiltinFunctionType | type):
        return None
    text = repr(value)
    return text if len(text) <= MAX_VALUE else text[: MAX_VALUE - 3] + "..."
