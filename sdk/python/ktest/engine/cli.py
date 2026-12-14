"""`ktest` on the command line: the built-in commands (run, plan, ls, compare, describe, doctor, init)
and one command for each Python file in the cmd/ directory of ktest."""

import ast
import importlib.util
import functools
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TextIO, override

import click

from ktest_api import KtestError, connect
from ktest_api.engine.ansible import AnsibleError, Runner
from ktest_api.engine.engine import Env
from ktest_api.engine.proc import Context, background

from .._paths import sdk_path, shipped
from ..cli import fail, site_option
from .core import (
    Options,
    ParamError,
    describe,
    interrupted,
    is_terminal,
    load_env,
    paint,
    resolve_params,
    run,
    run_scenario,
    stamp,
)
from .results import ERROR, FAILED, PASSED, STOPPED, first_line, write_json
from .schedule import Item, groups, plan_text
from .site import InitOptions, load, render


class Commands(click.Group):
    """The built-in commands, and the commands in cmd/. cmd/drain_and_reboot.py gives the command
    `ktest drain-and-reboot`. ktest imports a file only when it needs the command."""

    @override
    def list_commands(self, ctx: click.Context) -> list[str]:
        return sorted([*super().list_commands(ctx), *_cmd_files()])

    @override
    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        found = super().get_command(ctx, cmd_name)
        if found is None and cmd_name in _cmd_files():
            found = _load_cmd(cmd_name)
        return found

    @override
    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        """Show the built-in commands, then the commands in cmd/ in the section "Custom"."""
        extra = set(_cmd_files())
        builtin = [n for n in super().list_commands(ctx) if n not in extra]
        for title, names in (("Commands", builtin), ("Custom", sorted(extra))):
            found = [(n, c) for n in names if (c := self.get_command(ctx, n)) is not None and not c.hidden]
            if found:
                limit = formatter.width - 6 - max(len(n) for n, _ in found)
                with formatter.section(title):
                    formatter.write_dl([(n, c.get_short_help_str(limit)) for n, c in found])


def _cmd_files() -> list[str]:
    d = shipped("cmd")
    if not os.path.isdir(d):
        return []
    return [f[:-3].replace("_", "-") for f in sorted(os.listdir(d)) if f.endswith(".py") and not f.startswith("_")]


def _load_cmd(name: str) -> click.Command:
    """Import cmd/<name>.py. The file must define a command with the name of the file."""
    stem = name.replace("-", "_")
    path = os.path.join(shipped("cmd"), stem + ".py")
    spec = importlib.util.spec_from_file_location(f"ktest_cmd_{stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    found = getattr(module, stem, None)
    if not isinstance(found, click.Command):
        raise click.ClickException(f"{path}: no command named {stem} (use @ktest.cli.command)")
    found.name = name
    return found


@click.group(cls=Commands, context_settings={"help_option_names": ["-h", "--help"]})
def main() -> None:
    """ktest: tests for Kubernetes nodes."""


def _finish(fn: Callable[[Context], int | None]) -> None:
    """Run a built-in command and exit with its code. An error gives `ktest: <error>` and code 2."""
    try:
        code = fn(background()) or 0
    except Exception as e:
        fail(e)
    sys.exit(code)


@main.command("run", context_settings={"help_option_names": []})
@click.argument("paths", nargs=-1)
@click.option("-h", "--help", "show_help", is_flag=True, help="Show the help of the tests, or of this command.")
@click.option(
    "--set",
    "sets",
    multiple=True,
    metavar="KEY=VALUE",
    help="A param of a test (repeatable). With more than one test, ktest gives it to each test that has the param.",
)
@click.option("--repeat", default=1, help="Run each test this number of times.")
@click.option("--resume", default="", metavar="DIR", help="Continue the sweep in this directory.")
@click.option(
    "--jobs",
    default=4,
    show_default=True,
    help="At most this number of runs at the same time. Only tests with parallel=True run together.",
)
@click.option("--full", is_flag=True, help="Show the full output of each parallel run, one run after the other.")
@site_option
def run_cmd(
    paths: tuple[str, ...],
    show_help: bool,
    sets: tuple[str, ...],
    repeat: int,
    resume: str,
    jobs: int,
    full: bool,
    site: str,
) -> None:
    """Run tests. A path is a test file or a directory. A directory gives each test file in it and in
    its subdirectories (not lib/), sorted by name.

    One test file gives one run. A directory, more than one file, or --repeat gives a sweep. ktest
    runs the tests in alternating order (a b a b) and records the runs in runs/sweep-<id>. At the
    end, it shows the status of each run. If a test needs a param that --set does not give, no test
    runs.

    In a sweep, the tests with parallel=True run together, at most --jobs at the same time. Each
    other test runs alone. `ktest plan` shows the schedule.

    `ktest run <test> --help` shows the help of the test: its docstring and its params."""
    if show_help and not paths:
        click.echo(click.get_current_context().get_help())
        return
    if not paths:
        raise click.UsageError("Missing argument 'PATHS...'.")
    found = tuple(scenario_path(p) for p in paths)
    if show_help:
        _finish(lambda _: _show_description(found, False))
    _finish(lambda ctx: _run_paths(ctx, site, found, list(sets), Sweep(repeat, resume, jobs, full)))


def _run_paths(ctx: Context, site: str, paths: tuple[str, ...], sets: list[str], opts: "Sweep") -> int:
    """One run for one test file, or a sweep for more."""
    if len(paths) == 1 and not os.path.isdir(paths[0]) and opts.repeat == 1 and not opts.resume:
        return run(ctx, Options(site, paths[0], sets, sys.stdout))
    return sweep(ctx, site, scenario_files(paths), sets, opts, sys.stdout)


@main.command("plan")
@click.argument("paths", nargs=-1, required=True)
@click.option("--set", "sets", multiple=True, metavar="KEY=VALUE", help="A param of a test, as in `ktest run`.")
@click.option("--repeat", default=1, help="The number of rounds, as in `ktest run`.")
@click.option("--jobs", default=4, show_default=True, help="At most this number of runs at the same time.")
def plan_cmd(paths: tuple[str, ...], sets: tuple[str, ...], repeat: int, jobs: int) -> None:
    """Show the schedule of `ktest run PATHS`, and run nothing. The schedule shows the order of the
    tests, the tests that run alone, and the tests that run together."""
    _finish(lambda _: _show_plan(paths, list(sets), repeat, jobs))


def _show_plan(paths: tuple[str, ...], sets: list[str], repeat: int, jobs: int) -> int:
    items = collect(scenario_files(tuple(scenario_path(p) for p in paths)), sets)
    click.echo(plan_text(items, jobs, repeat), nl=False)
    return 0


@main.command("_run-one", hidden=True)
@click.argument("path")
@click.option("--params", default="{}", help="The resolved params, as JSON.")
@click.option("--report", required=True, help="Write {code, run_dir} to this file at the end.")
@site_option
def run_one_cmd(path: str, params: str, report: str, site: str) -> None:
    """Do one run of a group of parallel runs. The sweep starts this command."""
    _finish(lambda ctx: _run_one(ctx, path, params, report, site))


def _run_one(ctx: Context, path: str, params: str, report: str, site: str) -> int:
    env = load_env(ctx, site, sys.stdout)
    code, run_dir = run_scenario(
        ctx, env, path, describe(path), json.loads(params), Options(site, path, [], sys.stdout)
    )
    write_json(report, {"code": code, "run_dir": run_dir})
    return code


def scenario_path(path: str) -> str:
    """The path of a test. A path that does not exist in the current directory is a path in the
    scenarios/ directory of ktest. Thus `scenarios/portmap` and `portmap` work in any directory, also
    with an installed package. If that path does not exist too, `path` is the name of a test in the
    scenarios/ directory of ktest, for example `cordon`.

    Raises ParamError if no file and no test has that name, or if two tests have that name."""
    if os.path.exists(path):
        return path
    parts = os.path.normpath(path).split(os.sep)
    if parts[0] == "scenarios":
        parts = parts[1:]
    found = os.path.join(shipped("scenarios"), *parts)
    if os.path.exists(found):
        return found
    files = [f for f in scenario_files((shipped("scenarios"),)) if path in scenario_names(f)]
    if len(files) > 1:
        raise ParamError(f"two or more tests have the name {path!r}: {', '.join(files)}")
    if not files:
        raise ParamError(f"{path}: no file has this path, and no test has this name (ktest ls shows the tests)")
    return files[0]


@main.command("ls")
@click.argument("path", default="")
@click.option("--full", is_flag=True, help="Show the name and the full path of each test, one test on each line.")
def ls_cmd(path: str, full: bool) -> None:
    """List the tests of ktest (or the tests in PATH): the name, the file and the first line of the
    docstring. Each directory has its own line, and its tests are indented below it. `ktest run`
    accepts the name of a test, or the directory and the file name joined."""
    _finish(lambda _: _show_list(path, full))


def _show_list(path: str, full: bool) -> int:
    root = shipped("scenarios")
    files = scenario_files((scenario_path(path) if path else root,))
    if full:
        rows_full = [(", ".join(scenario_names(f)), os.path.abspath(f)) for f in files]
        width_full = max(len(names) for names, _ in rows_full) + 2
        for names, full_path in rows_full:
            click.echo(f"{names:<{width_full}}{full_path}")
        return 0
    rows: list[tuple[str, str, str]] = []
    for f in files:
        inside = os.path.commonpath([os.path.abspath(f), root]) == root
        name = os.path.join("scenarios", os.path.relpath(f, root)) if inside else f
        with open(f, encoding="utf-8") as text:
            doc = ast.get_docstring(ast.parse(text.read(), f)) or ""
        rows.append((name, ", ".join(scenario_names(f)), doc.partition("\n")[0]))
    width = max(len(os.path.basename(name)) for name, _, _ in rows) + 2
    names_width = max(len(names) for _, names, _ in rows) + 2
    directory = None
    for name, names, doc in rows:
        if os.path.dirname(name) != directory:
            directory = os.path.dirname(name)
            click.echo(f"{directory or '.'}/")
        click.echo(f"  {names:<{names_width}}{os.path.basename(name):<{width}}{doc}".rstrip())
    return 0


def scenario_files(paths: tuple[str, ...]) -> list[str]:
    """The test files in the order of the paths. In a directory, its files come first, then each
    subdirectory, sorted by name. A file in a directory is a test if it has a @scenario function."""
    files: list[str] = []
    for path in paths:
        if not os.path.isdir(path):
            files.append(path)
            continue
        found = []
        for directory, subdirs, names in os.walk(path):
            subdirs[:] = sorted(d for d in subdirs if not d.startswith((".", "__")))
            found += [
                os.path.join(directory, n)
                for n in sorted(names)
                if n.endswith(".py") and has_scenario(os.path.join(directory, n))
            ]
        if not found:
            raise ParamError(f"{path}: no test files (a test file has a @scenario function)")
        files += found
    return files


def has_scenario(path: str) -> bool:
    """True if the file has a top-level function with @scenario or @ktest.scenario."""
    return bool(scenario_names(path))


def scenario_names(path: str) -> list[str]:
    """The names of the tests in the file: the name= of @scenario, or else the function name.
    ktest reads the file with ast and does not import it."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    names = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            for decorator in node.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                if (
                    isinstance(target, ast.Name)
                    and target.id == "scenario"
                    or isinstance(target, ast.Attribute)
                    and target.attr == "scenario"
                ):
                    names.append(_given_name(decorator) or node.name)
    return names


def _given_name(decorator: ast.expr) -> str:
    """The text of name= in @scenario(name="..."), or "" if the decorator does not give one."""
    if isinstance(decorator, ast.Call):
        for kw in decorator.keywords:
            if kw.arg == "name" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                return kw.value.value
    return ""


@main.command("compare")
@click.argument("dirs", nargs=-1, required=True)
def compare_cmd(dirs: tuple[str, ...]) -> None:
    """Show the metrics of each test over the runs of a sweep (or of run directories)."""
    _finish(lambda _: compare(list(dirs), sys.stdout))


@main.command("describe")
@click.argument("paths", nargs=-1, required=True)
@click.option("--json", "as_json", is_flag=True, help="Show JSON: one object for one file, else a list.")
def describe_cmd(paths: tuple[str, ...], as_json: bool) -> None:
    """Show the help of tests: the docstring and the params. A path is a test name, a test file or a
    directory, as in `ktest run`."""
    _finish(lambda _: _show_description(tuple(scenario_path(p) for p in paths), as_json))


def _show_description(found: tuple[str, ...], as_json: bool) -> int:
    if as_json and len(found) == 1 and not os.path.isdir(found[0]):
        click.echo(json.dumps(describe(found[0]).describe(), indent=2))
    elif as_json:
        click.echo(json.dumps([{"path": p, **describe(p).describe()} for p in scenario_files(found)], indent=2))
    else:
        click.echo("\n\n".join(_help_text(p, describe(p).describe()) for p in scenario_files(found)))
    return 0


def _help_text(path: str, info: dict[str, Any]) -> str:
    """The help of one test, for a person."""
    lines = [click.style(f"━━ {info['name']}  ({path})", bold=True), ""]  # the line that starts each test
    lines += [info["doc"] or "(no docstring)", "", "Params:" if info["params"] else "Params: none"]
    width = max((len(k) for k in info["params"]), default=0)
    for key, p in info["params"].items():
        need = f"default {json.dumps(p['default'])}" if p["has_default"] else "REQUIRED"
        choices = f", one of {', '.join(map(str, p['choices']))}" if p.get("choices") else ""
        lines.append(f"  {key:<{width}}  {p['type']}, {need}{choices}  {p['doc']}".rstrip())
    return "\n".join(lines)


@main.command("ls-inv")
@site_option
def ls_inv_cmd(site: str) -> None:
    """List the nodes. A node is selected by each of its names: the Kubernetes name, the name in the
    inventory, and the SSH address (for example `--set nodes=<any of them>`)."""
    _finish(lambda _: _show_nodes(site))


def _show_nodes(site: str) -> int:
    rows = [("NAME", "INVENTORY", "ADDRESS", "CLUSTER", "GROUPS")]
    with connect(site=load(site)[0]) as api:
        for n in api.nodes:
            rows.append((n.name, n.inventory_name, n.address, "yes" if n.in_cluster else "no", ",".join(n.groups)))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]) - 1)]
    for r in rows:
        click.echo("  ".join(f"{v:<{w}}" for v, w in zip(r, widths)) + "  " + r[-1])
    return 0


@main.command("doctor")
@site_option
def doctor_cmd(site: str) -> None:
    """Check the site: the API, SSH, sudo, the clocks, and the tools on each node."""
    _finish(lambda ctx: doctor(ctx, site, sys.stdout))


@main.command("init")
@site_option
@click.option("--kubeconfig", default=lambda: os.environ.get("KUBECONFIG", ""), help="The kubeconfig (required).")
@click.option("--ssh-user", "user", default="", help="The SSH user.")
@click.option("--identity", default="", help="The SSH private key.")
@click.option("--certificate", default="", help="The SSH certificate.")
@click.option("--proxy-jump", default="", help="The SSH jump host.")
@click.option("--become", default="sudo", type=click.Choice(["sudo", "none"]))
@click.option(
    "--from-ansible-inventory",
    "inventory",
    required=True,
    metavar="INVENTORY",
    help="The Ansible inventory (required). ktest reads the node addresses, users, groups and vars from it.",
)
@click.option("--group", default="", help="The inventory group to read (default: all).")
@click.option("--ansible-project-dir", "project_dir", default="", help="The base directory for ansible.play paths.")
@click.option("--force", is_flag=True, help="Replace a site file that exists.")
def init_cmd(site: str, force: bool, **fields: str) -> None:
    """Write a site file (nodes, SSH, kubeconfig)."""
    _finish(lambda _: init_site(site, force, InitOptions(**fields), sys.stdout))


def init_site(site: str, force: bool, opts: InitOptions, out: TextIO) -> int:
    if not opts.kubeconfig:
        raise ParamError("init: --kubeconfig is required (or set KUBECONFIG)")
    if not opts.inventory:
        raise ParamError("init: --from-ansible-inventory is required")
    if opts.inventory and not opts.project_dir:
        opts.project_dir = "."
    # The site file reads its paths relative to its own directory. Absolute paths work in each directory.
    for name in ("kubeconfig", "identity", "certificate", "inventory", "project_dir"):
        if path := getattr(opts, name):
            setattr(opts, name, os.path.abspath(os.path.expanduser(path)))
    if os.path.exists(site) and not force:
        raise ParamError(f"init: {site} exists (use --force to replace it)")
    data = render(opts)
    with open(site, "w", encoding="utf-8") as f:
        f.write(data)
    out.write(f"wrote {site}. Check it with: ktest doctor --site {site}\n")
    return 0


# --- sweeps and compare ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Sweep:
    """The options of a sweep."""

    repeat: int = 1
    resume: str = ""
    jobs: int = 1
    full: bool = False  # parallel runs: the full output of each run, in order (also without a terminal)


def collect(scenarios: list[str], sets: list[str]) -> list[Item]:
    """The tests with their resolved params. Raises ParamError for all tests if one test cannot run."""
    items: list[Item] = []
    problems: list[str] = []
    for sc in scenarios:
        path = os.path.abspath(sc)
        found = describe(path)
        mine = [kv for kv in sets if kv.partition("=")[0] in found.params]
        try:
            items.append(Item(path, found, resolve_params(found, mine)))
        except ParamError as e:
            problems.append(f"  {os.path.relpath(path)}: {e}")
    if problems:
        raise ParamError(
            f"{len(problems)} of {len(scenarios)} tests cannot run. Thus no test runs:\n" + "\n".join(problems)
        )
    return items


class _SweepState:
    """The state of a sweep: the statuses of the runs, the worst exit code, and why it stopped."""

    def __init__(self, items: list[Item], repeat: int, directory: str, out: TextIO) -> None:
        self.items, self.repeat, self.directory, self.out = items, repeat, directory, out
        self.total = len(items) * repeat
        self.ledger = os.path.join(directory, "trials.jsonl")
        self.done = {
            int(e.get("index", 0)): e for e in read_ledger(self.ledger) or [] if e.get("status") in (PASSED, FAILED)
        }
        self.statuses = {i: str(e.get("status")) for i, e in self.done.items()}
        self.worst, self.stopped = 0, ""

    def say(self, text: str) -> None:
        self.out.write(paint(text) if is_terminal(self.out) else text)
        self.out.flush()

    def label(self, index: int) -> str:
        r = index // len(self.items) + 1
        path = os.path.relpath(self.items[index % len(self.items)].path)
        return f"[{index + 1}/{self.total}] {path}" + (f" (repeat {r})" if self.repeat > 1 else "")

    def finish(self, index: int, code: int, run_dir: str) -> None:
        """Record a finished run. Stop the sweep if the system has a problem."""
        item = self.items[index % len(self.items)]
        self.statuses[index] = {0: PASSED, 1: FAILED, 2: ERROR, 3: STOPPED}.get(code, ERROR)
        append_ledger(
            self.ledger,
            {
                "index": index,
                "scenario": item.path,
                "repeat": index // len(self.items) + 1,
                "run_dir": run_dir,
                "status": self.statuses[index],
                "exit": code,
                "finished": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )
        self.worst = max(self.worst, code)
        if self.stopped:
            return
        if interrupted.is_set():
            self.worst = max(self.worst, 3)
            self.stopped = f"sweep interrupted. To continue: ktest run ... --resume {self.directory}"
        elif code == 3:
            self.stopped = (
                f"sweep stopped: {item.scenario.name} stopped before its end, and the site can have its "
                f"leftovers. See {run_dir}. Its next run removes them. To continue: --resume {self.directory}"
            )

    def summary(self) -> str:
        lines = ["", "summary:"]
        for index in range(self.total):
            path = self.items[index % len(self.items)].path
            name = os.path.relpath(path) + (f" (repeat {index // len(self.items) + 1})" if self.repeat > 1 else "")
            lines.append(f"  {self.statuses.get(index, 'not run'):<10} {name}")
        lines.append("")
        lines.append(self.stopped or f"sweep done: {self.directory} (compare: ktest compare {self.directory})")
        return "\n".join(lines) + "\n"


def sweep(ctx: Context, site_path: str, scenarios: list[str], sets: list[str], opts: Sweep, out: TextIO) -> int:
    """Run each test `repeat` times in alternating order (all one time, then all again). Thus a slow
    change in the system has the same effect on each test. In a round, the tests with parallel=True
    run together (schedule.groups). Before the first run, check the params of all tests. A resumed
    sweep skips the finished runs and runs the other runs again. A sweep stops after a run that
    stopped before its end (exit code 3: the site can have leftovers), or after an interrupt. At the
    end, show the status of each run."""
    repeat = max(opts.repeat, 1)
    items = collect(scenarios, sets)
    items = [items[i] for group in groups(items, opts.jobs) for i in group]  # the run order: [n/N] counts up
    env = load_env(ctx, site_path, out)
    directory = opts.resume or os.path.join(env.settings.results.dir, "sweep-" + stamp())
    os.makedirs(directory, exist_ok=True)
    state = _SweepState(items, repeat, directory, out)
    state.say(
        f"sweep {directory}: {len(items)} tests x {repeat} = {state.total} runs ({len(state.done)} already done)\n"
    )
    state.say("the order of the runs ([a, b]: together):\n" + _indent(plan_text(items, opts.jobs, repeat)))
    for r in range(repeat):
        for group in groups(items, opts.jobs):
            todo = [r * len(items) + i for i in group if r * len(items) + i not in state.done]
            if state.stopped or not todo:
                continue
            if len(todo) == 1:
                index = todo[0]
                item = items[index % len(items)]
                state.say(f"\n━━ {state.label(index)}\n")
                code, run_dir = run_scenario(
                    ctx, env, item.path, item.scenario, item.params, Options(site_path, item.path, [], out)
                )
                state.finish(index, code, run_dir)
                continue
            live = is_terminal(state.out) and not opts.full
            state.say("\n" if live else f"\n━━ together: {len(todo)} runs, at most {opts.jobs} at the same time\n")
            _together(site_path, directory, [(i, items[i % len(items)]) for i in todo], opts, state, live)
    state.say(state.summary())
    return state.worst


@dataclass
class _Child:
    index: int
    item: Item
    proc: subprocess.Popen[bytes]
    report: str
    output: str
    started: float
    ended: float = 0.0
    code: int | None = None  # None: the run did not end


WINDOW = 5  # the lines of each running test in the live view


def _together(
    site_path: str, directory: str, runs: list[tuple[int, Item]], opts: Sweep, state: "_SweepState", live: bool
) -> None:
    """Run a group of parallel runs, each in its own `ktest _run-one` process, at most opts.jobs at the
    same time. It shows the runs in one of two views, always in the order of the runs:
    - live (a terminal, without --full): a block for each run. A running run shows its last WINDOW
      lines, and the view changes in place. At the end, each run shows its results.
    - in order (--full, or no terminal): the full output of each run. ktest shows the output of a run
      only after the previous run ended. The other runs continue in the background."""
    pending = list(runs)
    started: list[_Child] = []
    running: list[_Child] = []
    shown, offset = 0, -1  # in order: the run that ktest shows, and the bytes of its output written
    drawn = 0  # live: the lines of the view on the screen
    previous = {
        s: signal.signal(s, functools.partial(_forward_signal, running)) for s in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        while True:
            while pending and len(running) < opts.jobs and not interrupted.is_set():
                index, item = pending.pop(0)
                running.append(_start_child(site_path, directory, index, item))
                started.append(running[-1])
            for c in [c for c in running if c.proc.poll() is not None]:
                running.remove(c)
                c.code, run_dir = _child_result(c)
                c.ended = time.monotonic()
                state.finish(c.index, c.code, run_dir)
            if live:
                state.out.write(f"\x1b[{drawn}F\x1b[J" if drawn else "")  # erase the view
                drawn = _draw(state, started, pending, opts.jobs, done=not running)
            else:
                shown, offset = _follow(state, started, shown, offset)
            if not running:
                break  # all runs ended, or an interrupt stops the start of the others
            time.sleep(0.2)
    finally:
        for s, h in previous.items():
            signal.signal(s, h)


def _follow(state: "_SweepState", started: list[_Child], shown: int, offset: int) -> tuple[int, int]:
    """In order: write the new output of the run that ktest shows. When it ended, go to the next run.
    Return the new shown run and offset (-1: its header is not written)."""
    while shown < len(started):
        c = started[shown]
        if offset < 0:
            state.say(f"\n━━ {state.label(c.index)}\n")
            offset = 0
        with open(c.output, "rb") as f:
            f.seek(offset)
            data = f.read()
        if c.code is None:
            data = data[: data.rfind(b"\n") + 1]  # whole lines only, until the run ends
        state.say(data.decode(errors="replace"))
        offset += len(data)
        if c.code is None:
            break
        shown, offset = shown + 1, -1
    return shown, offset


ICONS = {0: "✔", 1: "✘", 2: "✘", 3: "■"}


def _draw(state: "_SweepState", started: list[_Child], pending: list[tuple[int, Item]], jobs: int, done: bool) -> int:
    """Live: write the view of the group and return its line count. Each line is cut to the width of
    the terminal and the view fits its height, so that it never scrolls (a terminal cannot erase
    scrolled lines). When the group is done, the view shows the results of each run, and stays."""
    size = shutil.get_terminal_size()
    running = [c for c in started if c.code is None]
    ended = len(started) - len(running)
    room = (size.lines - 2 - len(started) - len(pending)) // max(len(running), 1)
    window = max(0, min(WINDOW, room))
    lines = [f"[+] {ended}/{len(started) + len(pending)} ended, at most {jobs} at the same time"]
    for c in started:
        seconds = f"{(c.ended or time.monotonic()) - c.started:.0f}s"
        if c.code is None:
            lines.append(f" ⠿ {state.label(c.index)}  running  {seconds}")
            text = [line for line in _read(c.output, tail=4 * window).splitlines() if line.strip()]
            lines += ["     " + line for line in text[-window:]] if window else []
            continue
        status = {0: PASSED, 1: FAILED, 2: ERROR, 3: STOPPED}.get(c.code, ERROR)
        lines.append(f" {ICONS.get(c.code, '✘')} {state.label(c.index)}  {status}  {seconds}")
        if done:  # the results of the run: its text from [results] to the end
            text = _read(c.output)
            lines += ["     " + line for line in text[text.rfind("[results]") :].strip().splitlines()]
    lines += [f" · {state.label(i)}  waiting" for i, _ in pending]
    if done:
        state.say("\n".join(lines) + "\n")
        return 0
    state.say("\n".join(line[: size.columns - 1] for line in lines) + "\n")
    return len(lines)


def _indent(text: str) -> str:
    return "".join("  " + line + "\n" for line in text.splitlines())


def _read(path: str, tail: int = 0) -> str:
    """The text of an output file. With tail, only its last lines (from its last 16 kB)."""
    try:
        with open(path, "rb") as f:
            if tail:
                f.seek(max(0, os.path.getsize(path) - 16384))
            text = f.read().decode(errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-tail:]) + "\n" if tail else text


def _forward_signal(running: list[_Child], signum: int, _frame: Any) -> None:
    """The signal handler of a group of parallel runs: start no more runs, and give the signal to
    each child. Each child stops its test."""
    interrupted.set()
    for c in running:
        c.proc.send_signal(signum)


def _start_child(site_path: str, directory: str, index: int, item: Item) -> _Child:
    """Start `ktest _run-one` for the item. Its output goes to <sweep>/<index>-<name>.out. The child
    has its own session. Thus a signal gets to the child only through the sweep (one signal for each
    signal)."""
    base = os.path.join(directory, f"{index + 1}-{item.scenario.name}")
    args = [
        sys.executable,
        "-m",
        "ktest.engine",
        "_run-one",
        item.path,
        "--site",
        site_path,
        "--params",
        json.dumps(item.params),
        "--report",
        base + ".json",
    ]
    with open(base + ".out", "wb") as output:
        proc = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, start_new_session=True
        )
    return _Child(index, item, proc, base + ".json", base + ".out", time.monotonic())


def _child_result(c: _Child) -> tuple[int, str]:
    """The exit code and the run directory of a finished child."""
    try:
        with open(c.report, encoding="utf-8") as f:
            report = json.load(f)
        return int(report["code"]), str(report["run_dir"])
    except (OSError, ValueError, KeyError, TypeError):
        return int(c.proc.returncode or 2), ""  # the run did not start: see the .out file


def read_ledger(path: str) -> list[dict[str, Any]] | None:
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    entries = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            entries.append(e)
    return entries


def append_ledger(path: str, e: dict[str, Any]) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(e) + "\n")


def table(rows: list[list[str]]) -> str:
    """The rows as text columns. Each column has the width of its widest cell plus two spaces."""
    widths: dict[int, int] = {}
    for row in rows:
        for i, cell in enumerate(row[:-1]):
            widths[i] = max(widths.get(i, 0), len(cell) + 2)
    return "".join("".join(cell.ljust(widths[i]) for i, cell in enumerate(row[:-1])) + row[-1] + "\n" for row in rows)


def compare(paths: list[str], out: TextIO) -> None:
    """For each test, write the statuses and the median, min and max of each metric over its runs."""
    runs: dict[str, list[str]] = {}  # in the order of the first run of each test

    for p in paths:
        entries = read_ledger(os.path.join(p, "trials.jsonl"))
        if entries is not None:
            for e in entries:
                scenario = os.path.basename(str(e.get("scenario") or ""))
                runs.setdefault(scenario.removesuffix(".py"), []).append(str(e.get("run_dir") or ""))
            continue
        try:
            with open(os.path.join(p, "run.json"), encoding="utf-8") as f:
                info = json.load(f)
        except OSError:
            raise KtestError(f"{p}: not a sweep directory or a run directory") from None
        except ValueError:
            info = {}
        runs.setdefault(str(((info or {}).get("meta") or {}).get("name") or ""), []).append(p)
    rows: list[list[str]] = []
    for name, dirs in runs.items():
        values: dict[str, list[float]] = {}
        statuses: dict[str, int] = {}
        for d in dirs:
            status = ""
            try:
                with open(os.path.join(d, "verdicts.json"), encoding="utf-8") as f:
                    status = str(json.load(f).get("status") or "")
            except (OSError, ValueError, AttributeError):
                pass
            statuses[status] = statuses.get(status, 0) + 1
            try:
                with open(os.path.join(d, "metrics.json"), encoding="utf-8") as f:
                    metrics = json.load(f) or []
            except (OSError, ValueError):
                metrics = []
            for m in metrics:
                values.setdefault(str(m.get("name") or ""), []).append(float(m.get("value") or 0))
        st = sorted(f"{k}={n}" for k, n in statuses.items())
        rows.append([name, f"{len(dirs)} runs", " ".join(st)])
        for k in sorted(values):
            v = sorted(values[k])
            rows.append(
                [f"  {k}", f"median {v[len(v) // 2]:.1f}", f"min {v[0]:.1f}", f"max {v[-1]:.1f}", f"n={len(v)}"]
            )
    out.write(table(rows))


# --- doctor ---------------------------------------------------------------------------------------

NODE_TOOLS = [
    "iptables",
    "iptables-save",
    "nft",
    "tc",
    "ip",
    "bridge",
    "conntrack",
    "journalctl",
    "systemctl",
    "systemd-run",
    "crictl",
]


def doctor(ctx: Context, site_path: str, out: TextIO) -> int:
    """Check the API, and each node over SSH: sudo, the clock and the tools. Return 1 if a node is not usable."""
    env = load_env(ctx, site_path, out)
    try:
        server = env.kube.server_version(ctx)
    except Exception as e:
        raise KtestError(f"API {env.kube.host}: {e}") from None
    out.write(f"site:     {env.site.path}\n")
    out.write(f"cluster:  {env.kube.host} (kubernetes {server}), {len(env.nodes)} nodes\n")
    try:
        Runner(env.site.ansible, lambda _: None).available()
        out.write(
            f'ansible:  {env.site.ansible.playbook}, project dir "{env.site.ansible.project_dir}", '
            f'inventory "{env.site.ansible.inventory}"\n'
        )
    except AnsibleError as e:
        out.write(f"ansible:  not available ({e}). A call to ansible.play fails.\n")
    sdk = sdk_path()
    out.write(f"sdk:      {sdk} ({sys.executable})\n\n")
    reports: list[dict[str, Any]] = [{} for _ in env.nodes]
    threads = [threading.Thread(target=_check_into, args=(ctx, env, i, reports)) for i in range(len(env.nodes))]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    code = 0
    rows = [["NODE", "ADDRESS", "SSH", "SUDO", "SKEW", "KERNEL / MISSING TOOLS"]]
    for rep, n in zip(reports, env.nodes, strict=True):
        addr = f"{n.user}@{n.address}" if n.user else n.address
        if rep.get("err"):
            code = 1
            rows.append([n.name, addr, "FAIL", first_line(rep["err"])])
            continue
        missing = " / missing: " + " ".join(rep["missing"]) if rep["missing"] else ""
        rows.append([n.name, addr, "ok", rep["sudo"], f"{rep['skew']:.1f}s", rep["kernel"] + missing])
        if rep["sudo"] == "FAIL":
            code = 1
    out.write(table(rows))
    return code


def _check_into(ctx: Context, env: Env, i: int, reports: list[dict[str, Any]]) -> None:
    reports[i] = check_node(ctx, env, i)


def check_node(ctx: Context, env: Env, i: int) -> dict[str, Any]:
    n = env.nodes[i]
    cctx = ctx.with_timeout(30)
    script = (
        "cat /proc/sys/kernel/random/boot_id\nuname -r\ndate +%s.%N\nPATH=$PATH:/usr/sbin:/sbin\nfor t in "
        + " ".join(NODE_TOOLS)
        + '; do\n  if ! command -v "$t" >/dev/null 2>&1; then\n    echo "missing:$t"\n  fi\ndone'
    )
    before = time.time_ns()
    try:
        res = env.ssh.run(cctx, n, script, False)
    except Exception as e:
        return {"err": str(e)}
    after = time.time_ns()
    lines = res.stdout.strip().split("\n")
    if len(lines) < 3:
        return {"err": f"unexpected output: {json.dumps(res.stdout)} {json.dumps(res.stderr)}"}
    skew = 0.0
    try:
        remote = float(lines[2])
        mid = (before + after) / 2e9
        skew = round(remote - mid, 1)
    except ValueError:
        pass
    rep: dict[str, Any] = {
        "boot_id": lines[0],
        "kernel": lines[1],
        "skew": skew,
        "missing": [line.removeprefix("missing:") for line in lines[3:] if line.startswith("missing:")],
        "sudo": "not used",
    }
    if env.site.ssh.become == "sudo":
        try:
            sres = env.ssh.run(cctx, n, "true", True)
            rep["sudo"] = "ok" if sres.rc == 0 else "FAIL"
        except Exception:
            rep["sudo"] = "FAIL"
    return rep
