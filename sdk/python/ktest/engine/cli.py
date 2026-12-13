"""`ktest` on the command line: the built-in commands (run, ls, compare, describe, doctor, health,
recover, init) and one command for each Python file in the cmd/ directory of ktest."""

import ast
import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TextIO, override

import click

from ktest_api import KtestError
from ktest_api.engine.ansible import AnsibleError, Runner
from ktest_api.engine.engine import Env
from ktest_api.engine.proc import Context, background

from .._paths import sdk_path, shipped
from ..cli import fail, site_option, yes_option
from .core import (Options, ParamError, Run, describe, health, interrupted, is_terminal, load_env, paint,
                   resolve_params, run, run_scenario, stamp)
from .results import ERROR, FAILED, INCOMPLETE, PASSED, compute_status, first_line, write_json
from .schedule import Item, groups, plan_text
from .site import InitOptions, render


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


@click.group(cls=Commands)
def main() -> None:
    """ktest: tests for Kubernetes nodes."""


def _finish(fn: Callable[[Context], int | None]) -> None:
    """Run a built-in command and exit with its code. An error gives `ktest: <error>` and code 2."""
    try:
        code = fn(background()) or 0
    except Exception as e:
        fail(e)
    sys.exit(code)


@main.command("run")
@click.argument("paths", nargs=-1, required=True)
@click.option("--set",
              "sets",
              multiple=True,
              metavar="KEY=VALUE",
              help="A param of a test (repeatable). With more than one test, ktest gives it to each test that "
              "has the param.")
@click.option("--repeat", default=1, help="Run each test this number of times.")
@click.option("--resume", default="", metavar="DIR", help="Continue the sweep in this directory.")
@click.option("--jobs",
              default=4,
              show_default=True,
              help="At most this number of runs at the same time. Only tests with parallel=True run together.")
@site_option
@yes_option
def run_cmd(paths: tuple[str, ...], sets: tuple[str, ...], repeat: int, resume: str, jobs: int, site: str,
            yes: bool) -> None:
    """Run tests. A path is a test file or a directory. A directory gives each test file in it and in
    its subdirectories (not lib/), sorted by name.

    One test file gives one run. A directory, more than one file, or --repeat gives a sweep. ktest
    runs the tests in alternating order (a b a b) and records the runs in runs/sweep-<id>. At the
    end, it shows the status of each run. If a test needs a param that --set does not give, no test
    runs.

    In a sweep, the tests with parallel=True run together, at most --jobs at the same time. Each
    other test runs alone. `ktest plan` shows the schedule."""

    paths = tuple(scenario_path(p) for p in paths)

    def start(ctx: Context) -> int:
        if len(paths) == 1 and not os.path.isdir(paths[0]) and repeat == 1 and not resume:
            return run(ctx, Options(site, paths[0], list(sets), yes, sys.stdout))
        return sweep(ctx, site, scenario_files(paths), list(sets), Sweep(repeat, resume, yes, jobs), sys.stdout)

    _finish(start)


@main.command("plan")
@click.argument("paths", nargs=-1, required=True)
@click.option("--set", "sets", multiple=True, metavar="KEY=VALUE", help="A param of a test, as in `ktest run`.")
@click.option("--repeat", default=1, help="The number of rounds, as in `ktest run`.")
@click.option("--jobs", default=4, show_default=True, help="At most this number of runs at the same time.")
def plan_cmd(paths: tuple[str, ...], sets: tuple[str, ...], repeat: int, jobs: int) -> None:
    """Show the schedule of `ktest run PATHS`, and run nothing. The schedule shows the order of the
    tests, the tests that run alone, and the tests that run together."""

    def show(_: Context) -> int:
        items = collect(scenario_files(tuple(scenario_path(p) for p in paths)), list(sets))
        click.echo(plan_text(items, jobs, repeat), nl=False)
        return 0

    _finish(show)


@main.command("_run-one", hidden=True)
@click.argument("path")
@click.option("--params", default="{}", help="The resolved params, as JSON.")
@click.option("--report", required=True, help="Write {code, run_dir} to this file at the end.")
@site_option
@yes_option
def run_one_cmd(path: str, params: str, report: str, site: str, yes: bool) -> None:
    """Do one run of a group of parallel runs. The sweep starts this command. The run does not use
    the health recipes: the sweep checks the system before and after the group."""

    def start(ctx: Context) -> int:
        env = load_env(ctx, site, sys.stdout)
        code, run_dir = run_scenario(ctx, env, path, describe(path), json.loads(params),
                                     Options(site, path, [], yes, sys.stdout, health_recipes=False))
        write_json(report, {"code": code, "run_dir": run_dir})
        return code

    _finish(start)


def scenario_path(path: str) -> str:
    """The path of a test. A path that does not exist in the current directory is a path in the
    scenarios/ directory of ktest. Thus `scenarios/portmap` and `portmap` work in any directory, also
    with an installed package."""
    if os.path.exists(path):
        return path
    parts = os.path.normpath(path).split(os.sep)
    if parts[0] == "scenarios":
        parts = parts[1:]
    found = os.path.join(shipped("scenarios"), *parts)
    return found if os.path.exists(found) else path


@main.command("ls")
@click.argument("path", default="")
def ls_cmd(path: str) -> None:
    """List the tests of ktest (or the tests in PATH), each with the first line of its docstring.
    Each directory has its own line, and its files are indented below it. `ktest run` accepts the
    directory and the file name joined."""

    def show(_: Context) -> int:
        root = shipped("scenarios")
        files = scenario_files((scenario_path(path) if path else root, ))
        rows: list[tuple[str, str]] = []
        for f in files:
            inside = os.path.commonpath([os.path.abspath(f), root]) == root
            name = os.path.join("scenarios", os.path.relpath(f, root)) if inside else f
            with open(f, encoding="utf-8") as text:
                doc = ast.get_docstring(ast.parse(text.read(), f)) or ""
            rows.append((name, doc.partition("\n")[0]))
        width = max(len(os.path.basename(name)) for name, _ in rows) + 2
        directory = None
        for name, doc in rows:
            if os.path.dirname(name) != directory:
                directory = os.path.dirname(name)
                click.echo(f"{directory or '.'}/")
            click.echo(f"  {os.path.basename(name):<{width}}{doc}".rstrip())
        return 0

    _finish(show)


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
                os.path.join(directory, n) for n in sorted(names)
                if n.endswith(".py") and has_scenario(os.path.join(directory, n))
            ]
        if not found:
            raise ParamError(f"{path}: no test files (a test file has a @scenario function)")
        files += found
    return files


def has_scenario(path: str) -> bool:
    """True if the file has a top-level function with @scenario or @ktest.scenario. ktest reads the
    file with ast and does not import it."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            for decorator in node.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                if isinstance(target, ast.Name) and target.id == "scenario" or isinstance(
                        target, ast.Attribute) and target.attr == "scenario":
                    return True
    return False


@main.command("compare")
@click.argument("dirs", nargs=-1, required=True)
def compare_cmd(dirs: tuple[str, ...]) -> None:
    """Show the metrics of each test over the runs of a sweep (or of run directories)."""
    _finish(lambda _: compare(list(dirs), sys.stdout))


@main.command("describe")
@click.argument("paths", nargs=-1, required=True)
def describe_cmd(paths: tuple[str, ...]) -> None:
    """Show the docstring and the params of tests, as JSON. A path is a test file or a directory, as
    in `ktest run`. One file gives one object. Other paths give a list, and each object has the path
    of its file."""
    found = tuple(scenario_path(p) for p in paths)

    def show(_: Context) -> int:
        if len(found) == 1 and not os.path.isdir(found[0]):
            out: Any = describe(found[0]).describe()
        else:
            out = [{"path": path, **describe(path).describe()} for path in scenario_files(found)]
        click.echo(json.dumps(out, indent=2))
        return 0

    _finish(show)


@main.command("doctor")
@site_option
def doctor_cmd(site: str) -> None:
    """Check the site: the API, SSH, sudo, the clocks, and the tools on each node."""
    _finish(lambda ctx: doctor(ctx, site, sys.stdout))


@main.command("health")
@site_option
def health_cmd(site: str) -> None:
    """Run the health recipes of the site: check the system, and fix the problems."""
    _finish(lambda ctx: health(ctx, site, sys.stdout))


@main.command("recover")
@click.argument("run_dir")
@click.option("--site", default="", help="The site file (default: the site file of the run).")
def recover_cmd(run_dir: str, site: str) -> None:
    """Run the pending undo entries of a run."""
    _finish(lambda ctx: recover(ctx, run_dir, site, sys.stdout))


@main.command("init")
@site_option
@click.option("--kubeconfig", default=lambda: os.environ.get("KUBECONFIG", ""), help="The kubeconfig (required).")
@click.option("--ssh-user", "user", default="", help="The SSH user.")
@click.option("--identity", default="", help="The SSH private key.")
@click.option("--certificate", default="", help="The SSH certificate.")
@click.option("--proxy-jump", default="", help="The SSH jump host.")
@click.option("--become", default="sudo", type=click.Choice(["sudo", "none"]))
@click.option("--from-ansible-inventory",
              "inventory",
              default="",
              metavar="INVENTORY",
              help="Read the node addresses and users from this Ansible inventory.")
@click.option("--group", default="", help="The inventory group to read (default: all).")
@click.option("--ansible-project-dir", "project_dir", default="", help="The base directory for ansible.play paths.")
@click.option("--force", is_flag=True, help="Replace a site file that exists.")
def init_cmd(site: str, force: bool, **fields: str) -> None:
    """Write a site file (nodes, SSH, kubeconfig)."""
    _finish(lambda _: init_site(site, force, InitOptions(**fields), sys.stdout))


def init_site(site: str, force: bool, opts: InitOptions, out: TextIO) -> int:
    if not opts.kubeconfig:
        raise ParamError("init: --kubeconfig is required (or set KUBECONFIG)")
    if opts.inventory and not opts.project_dir:
        opts.project_dir = "."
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
    yes: bool = False
    jobs: int = 1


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
        raise ParamError(f"{len(problems)} of {len(scenarios)} tests cannot run. Thus no test runs:\n" +
                         "\n".join(problems))
    return items


def sweep(ctx: Context, site_path: str, scenarios: list[str], sets: list[str], opts: Sweep, out: TextIO) -> int:
    """Run each test `repeat` times in alternating order (all one time, then all again). Thus a slow
    change in the system has the same effect on each test. In a round, the tests with parallel=True
    run together (schedule.groups). Before the first run, check the params of all tests. A resumed
    sweep skips the finished runs and runs the runs with errors again. A sweep stops if the undo is
    incomplete, if the system is unhealthy, or after an interrupt. At the end, show the status of
    each run."""

    def say(text: str) -> None:
        out.write(paint(text) if is_terminal(out) else text)
        out.flush()

    repeat = max(opts.repeat, 1)
    items = collect(scenarios, sets)
    env = load_env(ctx, site_path, out)
    directory = opts.resume or os.path.join(env.settings.results.dir, "sweep-" + stamp())
    os.makedirs(directory, exist_ok=True)
    ledger = os.path.join(directory, "trials.jsonl")
    done = {int(e.get("index", 0)): e for e in read_ledger(ledger) or [] if e.get("status") in (PASSED, FAILED)}
    total = len(items) * repeat
    say(f"sweep {directory}: {len(items)} tests x {repeat} = {total} runs ({len(done)} already done)\n")
    statuses = {i: str(e.get("status")) for i, e in done.items()}
    worst, stopped = 0, ""

    def label(index: int) -> str:
        r = index // len(items) + 1
        return f"[{index + 1}/{total}] {os.path.relpath(items[index % len(items)].path)}" + (f" (repeat {r})"
                                                                                             if repeat > 1 else "")

    def finish(index: int, code: int, run_dir: str) -> None:
        """Record a finished run. Stop the sweep if the system has a problem."""
        nonlocal worst, stopped
        item = items[index % len(items)]
        statuses[index] = {0: PASSED, 1: FAILED, 2: ERROR, 3: INCOMPLETE}.get(code, ERROR)
        append_ledger(
            ledger, {
                "index": index,
                "scenario": item.path,
                "repeat": index // len(items) + 1,
                "run_dir": run_dir,
                "status": statuses[index],
                "exit": code,
                "finished": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            })
        worst = max(worst, code)
        if stopped:
            return
        if run_dir and health_broken(run_dir):
            worst = max(worst, 2)
            stopped = (f"sweep stopped: the system is unhealthy after {item.scenario.name} (a health recipe could "
                       f"not fix it). Fix the problem. Check with `ktest health`. Then use --resume {directory}")
        elif interrupted.is_set():
            worst = max(worst, 2)
            stopped = f"sweep interrupted. To continue: ktest run ... --resume {directory}"
        elif code == 3:
            stopped = f"sweep stopped: the undo of {item.scenario.name} is incomplete (ktest recover {run_dir})"

    for r in range(repeat):
        for group in groups(items, opts.jobs):
            todo = [r * len(items) + i for i in group if r * len(items) + i not in done]
            if stopped or not todo:
                continue
            if len(todo) == 1:
                index = todo[0]
                item = items[index % len(items)]
                say(f"\n━━ {label(index)}\n")
                code, run_dir = run_scenario(ctx, env, item.path, item.scenario, item.params,
                                             Options(site_path, item.path, [], opts.yes, out))
                finish(index, code, run_dir)
                continue
            say(f"\n━━ together: {len(todo)} runs, at most {opts.jobs} at the same time\n")
            problem = _together(ctx, site_path, directory, [(i, items[i % len(items)]) for i in todo], opts, out, say,
                                finish)
            if problem and not stopped:
                worst, stopped = max(worst, 2), problem
    lines = ["", "summary:"]
    for index in range(total):
        path = items[index % len(items)].path
        name = os.path.relpath(path) + (f" (repeat {index // len(items) + 1})" if repeat > 1 else "")
        lines.append(f"  {statuses.get(index, 'not run'):<10} {name}")
    lines.append("")
    lines.append(stopped or f"sweep done: {directory} (compare: ktest compare {directory})")
    say("\n".join(lines) + "\n")
    return worst


@dataclass
class _Child:
    index: int
    item: Item
    proc: subprocess.Popen[bytes]
    report: str
    output: str
    started: float


def _together(ctx: Context, site_path: str, directory: str, runs: list[tuple[int, Item]], opts: Sweep, out: TextIO,
              say: Callable[[str], None], finish: Callable[[int, int, str], None]) -> str:
    """Run a group of parallel runs, each in its own `ktest _run-one` process, at most opts.jobs at the
    same time. The health recipes check and fix the system before and after the group, not during it.
    Return the reason why the sweep must stop, or ""."""
    say("health before the group:\n")
    if health(ctx, site_path, out) != 0:
        return "sweep stopped: the system is unhealthy before a group of parallel runs. Check it with `ktest health`."
    pending = list(runs)
    running: list[_Child] = []

    def on_signal(signum: int, _frame: Any) -> None:
        interrupted.set()  # start no more runs. Each child stops its test and runs its undo.
        for c in running:
            c.proc.send_signal(signum)

    previous = {s: signal.signal(s, on_signal) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        while pending or running:
            while pending and len(running) < opts.jobs and not interrupted.is_set():
                index, item = pending.pop(0)
                running.append(_start_child(site_path, directory, index, item, opts.yes))
                say(f"  start  [{index + 1}] {os.path.relpath(item.path)}\n")
            if not running:
                break
            time.sleep(0.2)
            for c in [c for c in running if c.proc.poll() is not None]:
                running.remove(c)
                code, run_dir = _child_result(c)
                finish(c.index, code, run_dir)
                status = {0: PASSED, 1: FAILED, 2: ERROR, 3: INCOMPLETE}.get(code, ERROR)
                say(f"  {status:<6} [{c.index + 1}] {os.path.relpath(c.item.path)} "
                    f"({time.monotonic() - c.started:.0f}s) {run_dir or c.output}\n")
    finally:
        for s, h in previous.items():
            signal.signal(s, h)
    if interrupted.is_set():
        return ""
    say("health after the group:\n")
    if health(ctx, site_path, out) != 0:
        return ("sweep stopped: the system is unhealthy after a group of parallel runs (a health recipe could not "
                "fix it). Check it with `ktest health`.")
    return ""


def _start_child(site_path: str, directory: str, index: int, item: Item, yes: bool) -> _Child:
    """Start `ktest _run-one` for the item. Its output goes to <sweep>/<index>-<name>.out. The child
    has its own session. Thus a signal gets to the child only through the sweep (one signal for each
    signal)."""
    base = os.path.join(directory, f"{index + 1}-{item.scenario.name}")
    args = [
        sys.executable, "-m", "ktest.engine", "_run-one", item.path, "--site", site_path, "--params",
        json.dumps(item.params), "--report", base + ".json"
    ]
    if yes:
        args.append("--yes")
    with open(base + ".out", "wb") as output:
        proc = subprocess.Popen(args,
                                stdin=subprocess.DEVNULL,
                                stdout=output,
                                stderr=subprocess.STDOUT,
                                start_new_session=True)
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


def health_broken(run_dir: str) -> bool:
    try:
        with open(os.path.join(run_dir, "verdicts.json"), encoding="utf-8") as f:
            return bool(json.load(f).get("health_broken"))
    except (OSError, ValueError, AttributeError):
        return False


def compare(paths: list[str], out: TextIO) -> None:
    """For each test, write the statuses and the median, min and max of each metric over its runs."""
    runs: dict[str, list[str]] = {}
    order: list[str] = []

    def add(name: str, d: str) -> None:
        if name not in runs:
            order.append(name)
            runs[name] = []
        runs[name].append(d)

    for p in paths:
        entries = read_ledger(os.path.join(p, "trials.jsonl"))
        if entries is not None:
            for e in entries:
                scenario = os.path.basename(str(e.get("scenario") or ""))
                add(scenario.removesuffix(".py"), str(e.get("run_dir") or ""))
            continue
        try:
            with open(os.path.join(p, "run.json"), encoding="utf-8") as f:
                info = json.load(f)
        except OSError:
            raise KtestError(f"{p}: not a sweep directory or a run directory") from None
        except ValueError:
            info = {}
        add(str(((info or {}).get("meta") or {}).get("name") or ""), p)
    rows: list[list[str]] = []
    for name in order:
        values: dict[str, list[float]] = {}
        statuses: dict[str, int] = {}
        for d in runs[name]:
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
        rows.append([name, f"{len(runs[name])} runs", " ".join(st)])
        for k in sorted(values):
            v = sorted(values[k])
            rows.append(
                [f"  {k}", f"median {v[len(v) // 2]:.1f}", f"min {v[0]:.1f}", f"max {v[-1]:.1f}", f"n={len(v)}"])
    out.write(table(rows))


# --- recover --------------------------------------------------------------------------------------


def recover(ctx: Context, run_dir: str, site_path: str, out: TextIO) -> int:
    """Run the pending undo entries of a run. Use it when the runner stopped or when an undo failed."""
    if not site_path:
        with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as f:
            site_path = str(json.load(f).get("site") or "")
    env = load_env(ctx, site_path, out)
    r = Run(env, "recover", out, directory=run_dir)
    try:
        r.log.line(f"recover {run_dir}: {len(r.engine.j.pending())} pending undo entries")
        left = r.engine.undo_all(ctx)
        try:
            update_verdicts(os.path.join(run_dir, "verdicts.json"), left)
        except (OSError, ValueError) as e:
            r.log.line(f"cannot update the verdicts: {e}")
        if left > 0:
            r.log.line(f"{left} undo entries still left")
            return 3
        r.log.line("undo complete")
        return 0
    finally:
        r.close()


def update_verdicts(path: str, left: int) -> None:
    """Write the new undo count and the new status. If a run has no verdicts, its runner stopped
    before the end of the run."""
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f)
    except FileNotFoundError:
        errs = ["the runner stopped before the end of the run. ktest recover ran the undo."]
        write_json(
            path, {
                "status": compute_status([], errs, left),
                "checks": [],
                "errors": errs,
                "undo_left": left,
                "started_at": "",
                "finished_at": ""
            })
        return
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from None
    v["undo_left"] = left
    v["status"] = compute_status(v.get("checks") or [], v.get("errors") or [], left)
    write_json(path, v)


# --- doctor ---------------------------------------------------------------------------------------

NODE_TOOLS = [
    "iptables", "iptables-save", "nft", "tc", "ip", "bridge", "conntrack", "journalctl", "systemctl", "systemd-run",
    "crictl"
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
        out.write(f'ansible:  {env.site.ansible.playbook}, project dir "{env.site.ansible.project_dir}", '
                  f'inventory "{env.site.ansible.inventory}"\n')
    except AnsibleError as e:
        out.write(f"ansible:  not available ({e}). A call to ansible.play fails.\n")
    sdk = sdk_path()
    out.write(f"sdk:      {sdk} ({sys.executable})\n\n")
    reports: list[dict[str, Any]] = [{} for _ in env.nodes]

    def check(i: int) -> None:
        reports[i] = check_node(ctx, env, i)

    threads = [threading.Thread(target=check, args=(i, )) for i in range(len(env.nodes))]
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


def check_node(ctx: Context, env: Env, i: int) -> dict[str, Any]:
    n = env.nodes[i]
    cctx = ctx.with_timeout(30)
    script = ("cat /proc/sys/kernel/random/boot_id\nuname -r\ndate +%s.%N\nPATH=$PATH:/usr/sbin:/sbin\nfor t in " +
              " ".join(NODE_TOOLS) +
              '; do\n  if ! command -v "$t" >/dev/null 2>&1; then\n    echo "missing:$t"\n  fi\ndone')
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
        "sudo": "not used"
    }
    if env.site.ssh.become == "sudo":
        try:
            sres = env.ssh.run(cctx, n, "true", True)
            rep["sudo"] = "ok" if sres.rc == 0 else "FAIL"
        except Exception:
            rep["sudo"] = "FAIL"
    return rep
