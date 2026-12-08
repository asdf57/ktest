"""`ktest` on the command line: run, sweep, compare, describe, doctor, health, recover, init."""

import argparse
import json
import os
import sys
import threading
import time
from typing import Any, TextIO

from .ansible import AnsibleError, Runner
from .core import (EXIT_CODES, Env, Logger, Meta, Options, ParamError, Run, RunError, describe, health, interrupted,
                   load_env, resolve_params, run, run_scenario, sdk_path, stamp)
from .journal import Journal
from .proc import Context, background
from .results import ERROR, FAILED, INCOMPLETE, PASSED, compute_status, first_line, write_json
from .site import InitOptions, render


def parser() -> argparse.ArgumentParser:
    site = argparse.ArgumentParser(add_help=False)
    site.add_argument("--site",
                      default=os.environ.get("KTEST_SITE") or "site.yaml",
                      help="site file (default $KTEST_SITE or ./site.yaml)")
    yes = argparse.ArgumentParser(add_help=False)
    yes.add_argument("--yes", action="store_true", help="do not ask before reboots")
    p = argparse.ArgumentParser(prog="ktest")
    sub = p.add_subparsers(dest="command", required=True, metavar="<command>")

    c = sub.add_parser("run", parents=[site, yes], help="run a scenario")
    c.add_argument("scenario")
    c.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="scenario param (repeatable)")

    c = sub.add_parser("sweep", parents=[site, yes], help="run scenarios --repeat N times, interleaved")
    c.add_argument("scenarios", nargs="+")
    c.add_argument("--set",
                   action="append",
                   default=[],
                   metavar="KEY=VALUE",
                   help="param for every scenario that declares it (repeatable)")
    c.add_argument("--repeat", type=int, default=1, help="runs per scenario")
    c.add_argument("--resume", default="", metavar="DIR", help="continue this sweep dir")

    c = sub.add_parser("compare", help="metrics per scenario over the runs of a sweep (or run dirs)")
    c.add_argument("dirs", nargs="+")

    c = sub.add_parser("describe", help="print a scenario's params")
    c.add_argument("scenario")

    sub.add_parser("doctor", parents=[site], help="check the site: API, SSH, sudo, clocks, tools on every node")
    sub.add_parser("health", parents=[site], help="check the site's health recipes and fix what is broken")

    c = sub.add_parser("recover", help="replay the pending undo entries of a run")
    c.add_argument("run_dir")
    c.add_argument("--site", default="", help="site file (default: the one the run used)")

    c = sub.add_parser("init", parents=[site], help="write a site file (nodes, SSH, kubeconfig)")
    c.add_argument("--kubeconfig", default=os.environ.get("KUBECONFIG", ""), help="kubeconfig path (required)")
    c.add_argument("--ssh-user", default="", help="SSH user")
    c.add_argument("--identity", default="", help="SSH private key")
    c.add_argument("--certificate", default="", help="SSH certificate")
    c.add_argument("--proxy-jump", default="", help="SSH jump host")
    c.add_argument("--become", default="sudo", choices=["sudo", "none"])
    c.add_argument("--from-ansible-inventory",
                   default="",
                   metavar="INVENTORY",
                   help="take node addresses/users from this Ansible inventory")
    c.add_argument("--group", default="", help="inventory group to import (default all)")
    c.add_argument("--ansible-project-dir", default="", help="base dir for ansible.play paths")
    c.add_argument("--force", action="store_true", help="overwrite an existing site file")
    return p


# --- commands ----------------------------------------------------------------------------------


def command() -> None:
    """The `ktest` command (pyproject.toml [project.scripts]; `uv run ktest ...`)."""
    sys.exit(main(sys.argv[1:]))


def main(argv: list[str], out: TextIO = sys.stdout, err: TextIO = sys.stderr) -> int:
    try:
        a = parser().parse_args(argv)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 2
    ctx = background()
    code = 0
    try:
        if a.command == "run":
            code = run(ctx, Options(a.site, a.scenario, a.set, a.yes, out))
        elif a.command == "sweep":
            code = sweep(ctx, a.site, a.scenarios, a.set, a.repeat, a.resume, a.yes, out)
        elif a.command == "compare":
            compare(a.dirs, out)
        elif a.command == "describe":
            out.write(json.dumps(describe(ctx, a.scenario).to_json(), indent=2) + "\n")
        elif a.command == "doctor":
            code = doctor(ctx, a.site, out)
        elif a.command == "health":
            code = health(ctx, a.site, out)
        elif a.command == "recover":
            code = recover(ctx, a.run_dir, a.site, out)
        elif a.command == "init":
            code = init_site(a, out)
    except Exception as e:
        out.flush()
        err.write(f"ktest: {e}\n")
        return code or 2
    return code


def init_site(a: argparse.Namespace, out: TextIO) -> int:
    opts = InitOptions(a.kubeconfig, a.ssh_user, a.identity, a.certificate, a.proxy_jump, a.become,
                       a.from_ansible_inventory, a.group, a.ansible_project_dir)
    if not opts.kubeconfig:
        raise ParamError("init: --kubeconfig is required (or set KUBECONFIG)")
    if opts.inventory and not opts.project_dir:
        opts.project_dir = "."
    if os.path.exists(a.site) and not a.force:
        raise ParamError(f"init: {a.site} exists (use --force to overwrite)")
    data = render(opts)
    with open(a.site, "w", encoding="utf-8") as f:
        f.write(data)
    out.write(f"wrote {a.site}; check it with: ktest doctor --site {a.site}\n")
    return 0


# --- sweep and compare ---------------------------------------------------------------------------


def sweep(ctx: Context, site_path: str, scenarios: list[str], sets: list[str], repeat: int, resume: str, yes: bool,
          out: TextIO) -> int:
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
            code, run_dir = run_scenario(ctx, env, path, meta, params, Options(site_path, path, [], yes, out))
            status = {0: PASSED, 1: FAILED, 2: ERROR, 3: INCOMPLETE}.get(code, "")
            append_ledger(
                ledger, {
                    "index": index,
                    "scenario": path,
                    "repeat": r,
                    "run_dir": run_dir,
                    "status": status,
                    "exit": code,
                    "finished": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                })
            worst = max(worst, code)
            if health_broken(run_dir):
                out.write(
                    f"sweep stopped: the system is unhealthy after {meta.name} (a health recipe could not fix it); "
                    f"fix it, check with `ktest health`, then resume with --resume {directory}\n")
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


def append_ledger(path: str, e: dict[str, Any]) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(e) + "\n")


def table(rows: list[list[str]]) -> str:
    """Rows as text columns, each as wide as its widest cell plus two spaces."""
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
            v = json.load(f)
    except FileNotFoundError:
        errs = ["the runner died before the run finished; cleanup was done by ktest recover"]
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
        out.write(f'ansible:  {env.site.ansible.playbook}, project dir "{env.site.ansible.project_dir}", '
                  f'inventory "{env.site.ansible.inventory}"\n')
    except AnsibleError as e:
        out.write(f"ansible:  not available ({e}); ansible.play scenarios will refuse to start\n")
    sdk = sdk_path()
    out.write(f"sdk:      {sdk} ({sys.executable})\n")
    out.write(f"reboot:   {env.site.reboot or 'systemctl reboot over SSH'}\n\n")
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


__all__ = ["EXIT_CODES", "main"]

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
