"""`ktest` on the command line: run, sweep, compare, describe, doctor, health, recover, init,
version (cmd/ktest and internal/engine/sweep.go, recover.go, doctor.go)."""

import json
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, TextIO

from ._go import Context, Struct, TabWriter, background, dumps, stamp
from .ansible import AnsibleError, Runner
from .core import (EXIT_CODES, Env, Logger, Meta, Options, ParamError, Run, RunError, describe, health, interrupted, load_env,
                   python, resolve_params, run, run_scenario, sdk_path, version)
from .journal import Journal
from .results import ERROR, FAILED, INCOMPLETE, PASSED, compute_status, first_line, write_json
from .site import InitOptions, SiteError, render

USAGE = """usage: ktest <command> [flags]

commands:
  run <scenario.py>     run a scenario (--set key=value, --dry-run, --yes)
  sweep <scenario.py>...  run scenarios --repeat N times, interleaved (--set, --resume DIR, --yes)
  compare <dir>...      metrics per scenario over the runs of a sweep (or run dirs)
  describe <scenario.py> print a scenario's params and requirements
  doctor                check the site: API, SSH, sudo, clocks, tools on every node
  init                  write a site file (nodes, SSH, kubeconfig)
  recover <run-dir>     replay the pending undo entries of a run
  health                check the site's health recipes and fix what is broken
  version               print the version

global: --site FILE (default $KTEST_SITE or ./site.yaml)
"""


# --- Go's flag package ---------------------------------------------------------------------------

class FlagError(Exception):
    pass


@dataclass
class Flag:
    name: str
    kind: str  # "string", "bool", "int", "multi"
    default: Any
    usage: str
    value: Any = None
    set: bool = False


@dataclass
class FlagSet:
    name: str
    flags: dict[str, Flag] = field(default_factory=dict)

    def add(self, name: str, kind: str, default: Any, usage: str) -> None:
        self.flags[name] = Flag(name, kind, default, usage, [] if kind == "multi" else default)

    def get(self, name: str) -> Any:
        return self.flags[name].value

    def parse(self, args: list[str], err: TextIO) -> list[str]:
        """flag.FlagSet.Parse, then again after each positional (parseInterspersed)."""
        positional: list[str] = []
        i = 0
        while i < len(args):
            a = args[i]
            if len(a) < 2 or a[0] != "-":
                positional.append(a)
                i += 1
                continue
            if a == "--":
                positional += args[i + 1:]
                break
            name = a[2:] if a.startswith("--") else a[1:]
            if not name or name[0] in "-=":
                self._fail(f"bad flag syntax: {a}", err)
            value: str | None = None
            if "=" in name:
                name, value = name.split("=", 1)
            if name in ("h", "help") and name not in self.flags:
                self.usage(err)
                raise FlagError("flag: help requested")
            f = self.flags.get(name)
            if f is None:
                self._fail(f"flag provided but not defined: -{name}", err)
            assert f is not None
            if f.kind == "bool":
                if value is None:
                    f.value = True
                else:
                    if value not in ("1", "t", "T", "TRUE", "true", "True", "0", "f", "F", "FALSE", "false", "False"):
                        self._fail(f'invalid boolean value "{value}" for -{name}: parse error', err)
                    f.value = value in ("1", "t", "T", "TRUE", "true", "True")
            else:
                if value is None:
                    if i + 1 >= len(args):
                        self._fail(f"flag needs an argument: -{name}", err)
                    i += 1
                    value = args[i]
                if f.kind == "int":
                    try:
                        f.value = int(value, 0)
                    except ValueError:
                        self._fail(f'invalid value "{value}" for flag -{name}: parse error', err)
                elif f.kind == "multi":
                    f.value.append(value)
                else:
                    f.value = value
            f.set = True
            i += 1
        return positional

    def _fail(self, message: str, err: TextIO) -> None:
        err.write(message + "\n")
        self.usage(err)
        raise FlagError(message)

    def usage(self, err: TextIO) -> None:
        err.write(f"Usage of {self.name}:\n")
        for name in sorted(self.flags):
            f = self.flags[name]
            line = f"  -{name}"
            typ = {"string": "string", "int": "int", "multi": "value", "bool": ""}[f.kind]
            if "`" in f.usage:
                pre, rest = f.usage.split("`", 1)
                typ, post = rest.split("`", 1)
                usage = pre + typ + post
            else:
                usage = f.usage
            if typ:
                line += " " + typ
            line += "\n    \t" if len(line) > 4 else "\t"
            line += usage.replace("\n", "\n    \t")
            if f.kind == "string" and f.default != "":
                line += f' (default "{f.default}")'
            elif f.kind == "int" and f.default != 0:
                line += f" (default {f.default})"
            err.write(line + "\n")


def _flagset(command: str) -> FlagSet:
    fs = FlagSet("ktest " + command)
    fs.add("site", "string", os.environ.get("KTEST_SITE") or "site.yaml", "site file")
    return fs


# --- commands ----------------------------------------------------------------------------------

def main(argv: list[str], out: TextIO = sys.stdout, err: TextIO = sys.stderr) -> int:
    if not argv:
        err.write(USAGE)
        return 2
    ctx = background()
    command, args = argv[0], argv[1:]
    fs = _flagset(command)
    code = 0
    try:
        if command == "run":
            fs.add("set", "multi", None, "scenario param key=value (repeatable)")
            fs.add("dry-run", "bool", False, "log changes instead of making them")
            fs.add("yes", "bool", False, "do not ask before guarded actions (reboots)")
            pos = fs.parse(args, err)
            if len(pos) != 1:
                err.write("usage: ktest run <scenario.py> [--set key=value ...] [--dry-run] [--yes]\n")
                return 2
            code = run(ctx, Options(fs.get("site"), pos[0], fs.get("set"), fs.get("dry-run"), fs.get("yes"), out))
        elif command == "sweep":
            fs.add("set", "multi", None, "param key=value for every scenario that declares it (repeatable)")
            fs.add("repeat", "int", 1, "runs per scenario")
            fs.add("resume", "string", "", "continue this sweep dir")
            fs.add("yes", "bool", False, "do not ask before guarded actions (reboots)")
            pos = fs.parse(args, err)
            if not pos:
                err.write("usage: ktest sweep <scenario.py>... [--repeat N] [--set key=value] [--resume DIR] [--yes]\n")
                return 2
            code = sweep(ctx, fs.get("site"), pos, fs.get("set"), fs.get("repeat"), fs.get("resume"), fs.get("yes"), out)
        elif command == "compare":
            pos = fs.parse(args, err)
            if not pos:
                err.write("usage: ktest compare <sweep-or-run-dir>...\n")
                return 2
            compare(pos, out)
        elif command == "describe":
            pos = fs.parse(args, err)
            if len(pos) != 1:
                err.write("usage: ktest describe <scenario.py>\n")
                return 2
            meta = describe(ctx, pos[0])
            out.write(dumps(meta.to_json(), indent="  ") + "\n")
        elif command == "doctor":
            fs.parse(args, err)
            code = doctor(ctx, fs.get("site"), out)
        elif command == "health":
            fs.add("dry-run", "bool", False, "only check, do not fix")
            fs.parse(args, err)
            code = health(ctx, fs.get("site"), fs.get("dry-run"), out)
        elif command == "recover":
            pos = fs.parse(args, err)
            if len(pos) != 1:
                err.write("usage: ktest recover <run-dir> [--site FILE]\n")
                return 2
            code = recover(ctx, pos[0], fs.get("site") if fs.flags["site"].set else "", out)
        elif command == "init":
            code = init_site(fs, args, out, err)
        elif command == "version":
            out.write(version() + "\n")
        elif command in ("-h", "--help", "help"):
            out.write(USAGE)
        else:
            err.write(f'unknown command "{command}"\n\n{USAGE}')
            return 2
    except FlagError:
        return 2
    except (ParamError, SiteError, RunError, AnsibleError, OSError, Exception) as e:
        out.flush()
        err.write(f"ktest: {e}\n")
        return code or 2
    return code


def init_site(fs: FlagSet, args: list[str], out: TextIO, err: TextIO) -> int:
    fs.add("kubeconfig", "string", os.environ.get("KUBECONFIG", ""), "kubeconfig path (required)")
    fs.add("ssh-user", "string", "", "SSH user")
    fs.add("identity", "string", "", "SSH private key")
    fs.add("certificate", "string", "", "SSH certificate")
    fs.add("proxy-jump", "string", "", "SSH jump host")
    fs.add("become", "string", "sudo", "sudo or none")
    fs.add("from-ansible-inventory", "string", "", "take node addresses/users from this Ansible inventory")
    fs.add("group", "string", "", "inventory group to import (default all)")
    fs.add("ansible-project-dir", "string", "", "base dir for ansible.play paths")
    fs.add("force", "bool", False, "overwrite an existing site file")
    try:
        fs.parse(args, err)
    except FlagError:
        return 2
    opts = InitOptions(fs.get("kubeconfig"), fs.get("ssh-user"), fs.get("identity"), fs.get("certificate"), fs.get("proxy-jump"),
                       fs.get("become"), fs.get("from-ansible-inventory"), fs.get("group"), fs.get("ansible-project-dir"))
    if not opts.kubeconfig:
        raise ParamError("init: --kubeconfig is required (or set KUBECONFIG)")
    if opts.inventory and not opts.project_dir:
        opts.project_dir = "."
    if opts.become not in ("sudo", "none"):
        raise ParamError("init: --become must be sudo or none")
    path = fs.get("site")
    if os.path.exists(path) and not fs.get("force"):
        raise ParamError(f"init: {path} exists (use --force to overwrite)")
    data = render(opts)
    with open(path, "w", encoding="utf-8") as f:
        f.write(data)
    out.write(f"wrote {path}; check it with: ktest doctor --site {path}\n")
    return 0


# --- sweep and compare ---------------------------------------------------------------------------

def sweep(ctx: Context, site_path: str, scenarios: list[str], sets: list[str], repeat: int, resume: str, yes: bool, out: TextIO) -> int:
    """Every scenario `repeat` times, interleaved (all once, then all again) so drift over hours
    does not favour one. Finished entries of a resumed sweep are skipped; errored ones run again.
    It stops when a run leaves cleanup incomplete."""
    repeat = max(repeat, 1)
    env = load_env(ctx, site_path, out)
    directory = resume or os.path.join(env.site.results.dir, "sweep-" + stamp())
    os.makedirs(directory, exist_ok=True)
    ledger = os.path.join(directory, "trials.jsonl")
    done = {int(e.get("index", 0)): e for e in read_ledger(ledger) or [] if e.get("status") in (PASSED, FAILED)}
    items: list[tuple[str, Meta, dict[str, Any]]] = []
    for sc in scenarios:
        path = os.path.abspath(sc)
        meta = describe(ctx, path)
        mine = [kv for kv in sets if kv.partition("=")[0] in meta.params]
        try:
            params = resolve_params(meta, mine)
        except ParamError as e:
            raise ParamError(f"{sc}: {e}") from None
        items.append((path, meta, params))
    total = len(items) * repeat
    out.write(f"sweep {directory}: {len(items)} scenarios x {repeat} = {total} runs ({len(done)} already done)\n")
    out.flush()
    worst = 0
    for r in range(1, repeat + 1):
        for i, (path, meta, params) in enumerate(items):
            index = (r - 1) * len(items) + i
            if index in done:
                continue
            ctx.raise_if_done()
            out.write(f"\n=== sweep {index + 1}/{total}: {meta.name} (repeat {r})\n")
            out.flush()
            code, run_dir = run_scenario(ctx, env, path, meta, params, Options(site_path, path, [], False, yes, out))
            status = {0: PASSED, 1: FAILED, 2: ERROR, 3: INCOMPLETE}.get(code, "")
            append_ledger(ledger, Struct(index=index, scenario=path, repeat=r, run_dir=run_dir, status=status, exit=code,
                                         finished=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
            worst = max(worst, code)
            if health_broken(run_dir):
                out.write(f"sweep stopped: the system is unhealthy after {meta.name} (a health recipe could not fix it); fix it, check with `ktest health`, then resume with --resume {directory}\n")
                return 2
            if interrupted.is_set():
                out.write(f"sweep interrupted after {meta.name}; continue with: ktest sweep ... --resume {directory}\n")
                return 2
            if code == 3:
                out.write(f"sweep stopped: {meta.name} left cleanup incomplete (ktest recover {run_dir})\n")
                return 3
    out.write(f"\nsweep done: {directory} (compare: ktest compare {directory})\n")
    return worst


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


def append_ledger(path: str, e: Struct) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(dumps(e) + "\n")


def health_broken(run_dir: str) -> bool:
    try:
        with open(os.path.join(run_dir, "verdicts.json"), encoding="utf-8") as f:
            return bool(json.load(f).get("health_broken"))
    except (OSError, ValueError, AttributeError):
        return False


def compare(paths: list[str], out: TextIO) -> None:
    """Per scenario, the statuses and each metric's median, min and max over its runs."""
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
            raise RunError(f"{p}: not a sweep or run dir") from None
        except ValueError:
            info = {}
        add(str(((info or {}).get("meta") or {}).get("name") or ""), p)
    w = TabWriter(out.write, 0, 4, 2)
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
        w.write(f"{name}\t{len(runs[name])} runs\t{' '.join(st)}\t\t\n")
        for k in sorted(values):
            v = sorted(values[k])
            w.write(f"  {k}\tmedian {_f1(v[len(v) // 2])}\tmin {_f1(v[0])}\tmax {_f1(v[-1])}\tn={len(v)}\n")
    w.flush()


def _f1(f: float) -> str:
    """%.1f (round half to even on the binary value, like Go)."""
    return f"{f:.1f}"


# --- recover --------------------------------------------------------------------------------------

def recover(ctx: Context, run_dir: str, site_path: str, out: TextIO) -> int:
    """Replay the pending undo entries of a run whose runner died or whose cleanup failed."""
    if not site_path:
        with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as f:
            site_path = str(json.load(f).get("site") or "")
    env = load_env(ctx, site_path, out)
    j = Journal(os.path.join(run_dir, "undo.jsonl"))
    with open(os.path.join(run_dir, "log.txt"), "a", encoding="utf-8") as log_file:
        log = Logger(out, log_file)
        r = Run(env, "", Meta(""), {}, Options(out=out))
        r.log = log
        r.ansible = Runner(env.site.ansible, log.prefixed(""))
        r.journal = j
        log.printf(f"recover {run_dir}: {len(j.pending())} pending undo entries")
        left = j.run_all(ctx, r.undo, log.printf)
        try:
            update_verdicts(os.path.join(run_dir, "verdicts.json"), left)
        except (OSError, ValueError) as e:
            log.printf(f"updating verdicts: {e}")
        if left > 0:
            log.printf(f"{left} undo entries still left")
            return 3
        log.printf("cleanup complete")
        return 0


def update_verdicts(path: str, left: int) -> None:
    """The new undo count and status. A run without verdicts lost its runner before it finished."""
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f, object_pairs_hook=lambda pairs: Struct(pairs) if pairs and pairs[0][0] == "status" else dict(pairs))
    except FileNotFoundError:
        errs = ["the runner died before the run finished; cleanup was done by ktest recover"]
        write_json(path, Struct(status=compute_status([], errs, left), checks=[], errors=errs, undo_left=left, started_at="", finished_at=""))
        return
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from None
    v["undo_left"] = left
    v["status"] = compute_status(v.get("checks") or [], v.get("errors") or [], left)
    write_json(path, _verdicts_struct(v))


def _verdicts_struct(v: dict[str, Any]) -> Struct:
    """Verdicts re-encoded in Go's field order (what Go decodes and writes back)."""
    out = Struct(status=v.get("status", ""), checks=[_check_struct(c) for c in v.get("checks") or []])
    if v.get("errors"):
        out["errors"] = v["errors"]
    if v.get("health"):
        out["health"] = [_finding_struct(f) for f in v["health"]]
    if v.get("health_broken"):
        out["health_broken"] = True
    out["undo_left"] = v.get("undo_left", 0)
    out["started_at"] = v.get("started_at", "")
    out["finished_at"] = v.get("finished_at", "")
    return out


def _check_struct(c: dict[str, Any]) -> Struct:
    out = Struct(name=c.get("name", ""), verdict=c.get("verdict", ""), severity=c.get("severity", ""))
    if c.get("node"):
        out["node"] = c["node"]
    if c.get("evidence") is not None:
        out["evidence"] = c["evidence"]
    out["ts"] = c.get("ts", "0001-01-01T00:00:00Z")
    return out


def _finding_struct(f: dict[str, Any]) -> Struct:
    out = Struct(phase=f.get("phase", ""), recipe=f.get("recipe", ""), problem=f.get("problem", ""), fixed=bool(f.get("fixed")))
    if f.get("after"):
        out["after"] = f["after"]
    if f.get("error"):
        out["error"] = f["error"]
    out["ts"] = f.get("ts", "0001-01-01T00:00:00Z")
    return out


# --- doctor ---------------------------------------------------------------------------------------

NODE_TOOLS = ["iptables", "iptables-save", "nft", "tc", "ip", "bridge", "conntrack", "journalctl", "systemctl", "systemd-run", "crictl"]


def doctor(ctx: Context, site_path: str, out: TextIO) -> int:
    """API, every node over SSH, sudo, clocks, tools. 1 when any node is unusable."""
    env = load_env(ctx, site_path, out)
    assert env.kube is not None
    try:
        server = env.kube.server_version(ctx)
    except Exception as e:
        raise RunError(f"API {env.kube.host}: {e}") from None
    out.write(f"site:     {env.site.path}\n")
    out.write(f"cluster:  {env.kube.host} (kubernetes {server}), {len(env.nodes)} nodes\n")
    try:
        Runner(env.site.ansible, lambda _: None).available()
        out.write(f'ansible:  {env.site.ansible.playbook}, project dir "{env.site.ansible.project_dir}", inventory "{env.site.ansible.inventory}"\n')
    except AnsibleError as e:
        out.write(f"ansible:  not available ({e}); ansible.play scenarios will refuse to start\n")
    sdk = sdk_path()
    import shutil
    if not sdk:
        out.write("sdk:      NOT FOUND (set KTEST_HOME to the ktest checkout)\n")
    elif shutil.which(python()) is None:
        out.write(f"sdk:      {sdk}, but {python()} not found\n")
    else:
        out.write(f"sdk:      {sdk} ({shutil.which(python())})\n")
    out.write(f"reboot:   {env.site.backends['node.reboot'].name}\n\n")
    reports: list[dict[str, Any]] = [{} for _ in env.nodes]

    def check(i: int) -> None:
        reports[i] = check_node(ctx, env, i)

    threads = [threading.Thread(target=check, args=(i,)) for i in range(len(env.nodes))]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    code = 0
    table = TabWriter(out.write, 0, 4, 2)
    table.write("NODE\tADDRESS\tSSH\tSUDO\tSKEW\tKERNEL / MISSING TOOLS\n")
    for rep, n in zip(reports, env.nodes, strict=True):
        addr = f"{n.user}@{n.address}" if n.user else n.address
        if rep.get("err"):
            code = 1
            table.write(f"{n.name}\t{addr}\tFAIL\t{first_line(rep['err'])}\n")
            continue
        missing = " / missing: " + " ".join(rep["missing"]) if rep["missing"] else ""
        table.write(f"{n.name}\t{addr}\tok\t{rep['sudo']}\t{rep['skew']:.1f}s\t{rep['kernel']}{missing}\n")
        if rep["sudo"] == "FAIL":
            code = 1
    table.flush()
    return code


def check_node(ctx: Context, env: Env, i: int) -> dict[str, Any]:
    n = env.nodes[i]
    cctx = ctx.with_timeout(30)
    script = ("cat /proc/sys/kernel/random/boot_id\nuname -r\ndate +%s.%N\nPATH=$PATH:/usr/sbin:/sbin\nfor t in "
              + " ".join(NODE_TOOLS) + '; do\n  if ! command -v "$t" >/dev/null 2>&1; then\n    echo "missing:$t"\n  fi\ndone')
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
        x = (remote - mid) * 10
        skew = (float(int(x)) + (1.0 if x - int(x) >= 0.5 else -1.0 if x - int(x) <= -0.5 else 0.0)) / 10
    except ValueError:
        pass
    rep: dict[str, Any] = {"boot_id": lines[0], "kernel": lines[1], "skew": skew,
                           "missing": [line.removeprefix("missing:") for line in lines[3:] if line.startswith("missing:")], "sudo": "not used"}
    if env.site.ssh.become == "sudo":
        try:
            sres = env.ssh.run(cctx, n, "true", True)
            rep["sudo"] = "ok" if sres.rc == 0 else "FAIL"
        except Exception:
            rep["sudo"] = "FAIL"
    return rep


__all__ = ["EXIT_CODES", "main"]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
