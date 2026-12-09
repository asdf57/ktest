"""Network checks on the objects tests already hold. A Node (its host network
namespace) and a Pod (its own, entered from its node) are both endpoints:

    a, b = t.k8s.pods("demo")
    a.probe(b).run().expect_reachable()                       # ping from a's netns to b's IP
    a.probe(b).run().expect_path(arrives_on="eth0")           # seen arriving on b's eth0
    node.probe(other.at("eth0.100")).via("eth0.100").run().expect_unreachable()
    node.tc("eth0").expect_filter("ingress", kind="flower", match={"keys": {"ip_proto": "icmp"}}, offloaded=False)

Commands run with
the node's own tools (ip, ping, tcpdump, tc), so they work in any pod, even one
whose image has no shell.
"""

import json
import re
import shlex
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ._json import JSON, Json, JSONInput, JSONValue, get_dict, get_list, loads, plain
from ._engine import call, engine

if TYPE_CHECKING:
    from ._api import Duration, Result


def _loads(text: str) -> list[Json]:
    """A JSON list of objects printed by ip/tc (empty output: none)."""
    return [Json(get_dict(item)) for item in get_list(loads(text or "[]"))]


# Echo requests ping sends 0.2 s apart; a reply is waited for at most this long.
REPLY_WAIT = 2


def _record(name: str, ok: object, node: str | None, evidence: JSONInput) -> bool:
    call(engine().check, name=name, ok=bool(ok), severity="fail", node=node, evidence=evidence)
    return bool(ok)


@dataclass(frozen=True)
class Interface:
    name: str
    kind: str  # "vlan", "veth", "bridge", "vxlan", ... ("" for a plain device)
    vlan_id: int | None
    mtu: int
    up: bool
    addresses: list[str]  # IPv4 and IPv6, without prefix length


class Endpoint:
    """What Node and Pod share: a network namespace you can run commands in. Subclasses provide
    run(cmd) (runs in the namespace) and the two names below."""

    def run(self,
            cmd: str,
            sudo: bool = True,
            timeout: "Duration" = 60,
            stdin: str | None = None,
            check: bool = True,
            undo: str | None = None) -> "Result":
        raise NotImplementedError

    @property
    def host(self) -> str:
        """The node the commands run on (for checks)."""
        raise NotImplementedError

    @property
    def label(self) -> str:
        """How the endpoint is named in check names and logs."""
        raise NotImplementedError

    def interfaces(self) -> list[Interface]:
        """The namespace's interfaces (ip -j -d addr)."""
        found: list[Interface] = []
        for link in _loads(self.run("ip -j -d addr show", timeout=30, check=False).stdout):
            kind = link.str("linkinfo", "info_kind", default="")
            vlan_id = link.int("linkinfo", "info_data", "id", default=None) if kind == "vlan" else None
            found.append(
                Interface(
                    name=link.str("ifname"),
                    kind=kind,
                    vlan_id=vlan_id,
                    mtu=link.int("mtu", default=0),
                    up="UP" in link.strs("flags"),
                    addresses=[a.str("local") for a in link.objs("addr_info") if a.str("scope", default="") != "host"],
                ))
        return found

    def address_of(self, ifname: str | None = None) -> str:
        """The first IPv4 address of interface `ifname`, or by default of the first interface that has one
        (eth0 for a pod)."""
        for interface in self.interfaces():
            if ifname is not None and interface.name != ifname:
                continue
            ipv4 = [address for address in interface.addresses if ":" not in address]
            if ipv4:
                return ipv4[0]
        raise LookupError(f"{self.label}: no IPv4 address on {ifname or 'any interface'}")

    def at(self, ifname: str) -> "Target":
        """This endpoint, addressed through one of its interfaces: probe(other.at("eth0.100"))."""
        return Target(self, self.address_of(ifname), ifname)

    def probe(self, destination: "Endpoint | Target | str") -> "Probe":
        """Start building a probe from this endpoint; .run() sends it."""
        return Probe(self, _target(destination))

    def tc(self, dev: str) -> "TcState":
        """The tc qdiscs and filters on one device in this namespace (tc -j -s -d)."""
        qdiscs = _loads(self.run(f"tc -j -s -d qdisc show dev {shlex.quote(dev)}", timeout=30, check=False).stdout)
        filters: dict[str, list[Json]] = {}
        for direction in ("ingress", "egress"):
            out = self.run(f"tc -j -s -d filter show dev {shlex.quote(dev)} {direction}", timeout=30,
                           check=False).stdout
            filters[direction] = [e for e in _loads(out) if e.has("options")]
        return TcState(self, dev, qdiscs, filters)


@dataclass(frozen=True)
class Target:
    endpoint: Endpoint | None  # None: a plain address, nothing observed at the far end
    address: str
    ifname: str | None = None


def _target(destination: "Endpoint | Target | str") -> Target:
    if isinstance(destination, Target):
        return destination
    if isinstance(destination, str):
        return Target(None, destination)
    return Target(destination, destination.address_of())


class Probe:
    """An ICMP probe being built: from an endpoint to a target, optionally through one interface, with a
    packet size (Don't Fragment set) and a count. Nothing is sent until run()."""

    def __init__(self, source: Endpoint, target: Target) -> None:
        self.source = source
        self.target = target
        self._via: str | None = None
        self._count = 3

    def via(self, ifname: str) -> "Probe":
        """Send through this interface of the source (ping -I)."""
        self._via = ifname
        return self

    def count(self, n: int) -> "Probe":
        self._count = n
        return self

    def describe(self) -> str:
        text = f"{self.source.label} -> {self.target.address}"
        if self.target.endpoint is not None:
            text = f"{self.source.label} -> {self.target.endpoint.label} ({self.target.address})"
        if self._via:
            text += f" via {self._via}"
        return text

    def _ping(self, size: int | None) -> str:
        cmd = f"ping -n -c {self._count} -i 0.2 -W {REPLY_WAIT}"
        if self._via:
            cmd += f" -I {shlex.quote(self._via)}"
        if size:
            cmd += f" -M do -s {size - 28}"  # 20 bytes IP header + 8 bytes ICMP header
        return cmd + f" {shlex.quote(self.target.address)} 2>&1"

    def run(self) -> "ProbeResult":
        result = ProbeResult(self)
        route_cmd = f"ip -j route get {shlex.quote(self.target.address)}"
        if self._via:
            route_cmd += f" oif {shlex.quote(self._via)}"
        routes = _loads(self.source.run(route_cmd + " 2>/dev/null || echo []", timeout=30, check=False).stdout)
        if routes:
            result.out_interface = routes[0].str("dev", default="")
            result.source_address = routes[0].str("prefsrc", default="")
        watcher = None
        if self.target.endpoint is not None:
            watcher = threading.Thread(target=result._watch_arrivals, daemon=True)  # pylint: disable=protected-access
            watcher.start()
            time.sleep(1)  # let tcpdump start before the first packet
        result.output = self.source.run(self._ping(None), timeout=self._count + REPLY_WAIT + 30, check=False).stdout
        result.sent, result.received, result.rtt_avg, result.rtt_max = _parse_ping(result.output)
        if watcher is not None:
            watcher.join(timeout=REPLY_WAIT + 10)
        return result


def _parse_ping(output: str) -> tuple[int, int, float | None, float | None]:
    counts = re.search(r"(\d+) packets transmitted, (\d+) received", output)
    sent = 0
    received = 0
    if counts:
        sent = int(counts.group(1))
        received = int(counts.group(2))
    rtt = re.search(r"= [\d.]+/([\d.]+)/([\d.]+)/", output)
    if rtt is None:
        return sent, received, None, None
    return sent, received, float(rtt.group(1)), float(rtt.group(2))


@dataclass
class Arrival:
    interface: str
    source_address: str


@dataclass
class ProbeResult:  # pylint: disable=protected-access  # one unit with Probe
    """What a probe saw: replies and round trips at the source, the route it took out, and (when the target
    is an endpoint) the interfaces the echo requests arrived on at the far end."""

    probe: Probe
    sent: int = 0
    received: int = 0
    rtt_avg: float | None = None  # ms
    rtt_max: float | None = None  # ms
    out_interface: str = ""
    source_address: str = ""
    arrivals: list[Arrival] = field(default_factory=list)
    output: str = ""

    def _watch_arrivals(self) -> None:
        target = self.probe.target
        if target.endpoint is None:
            return
        listen = REPLY_WAIT + self.probe._count + 3
        cmd = (f"timeout {listen} tcpdump -i any -nn -l -q -c {self.probe._count} "
               f"'icmp[icmptype] = icmp-echo and dst host {target.address}' 2>/dev/null")
        out = target.endpoint.run(cmd, timeout=listen + 30, check=False).stdout
        for line in out.splitlines():
            # 16:50:01.123456 eth0  In  IP 10.244.1.2 > 10.244.0.5: ICMP echo request, ...
            found = re.match(r"\S+ (\S+) +\S+ +IP (\S+) > ", line)
            if found:
                self.arrivals.append(Arrival(found.group(1), found.group(2)))

    def _evidence(self) -> JSON:
        evidence: JSON = {
            "probe": self.probe.describe(),
            "sent": self.sent,
            "received": self.received,
            "rtt_avg_ms": self.rtt_avg,
            "out_interface": self.out_interface,
            "source_address": self.source_address,
            "arrived_on": [a.interface for a in self.arrivals],
            "ping": [*self.output.strip().splitlines()[-3:]],
        }
        return evidence

    def expect_reachable(self) -> bool:
        """At least one echo came back."""
        return _record(f"reachable: {self.probe.describe()}", self.received > 0, self.probe.source.host,
                       self._evidence())

    def expect_unreachable(self) -> bool:
        """Nothing came back (for paths that must stay isolated, e.g. across VLANs)."""
        return _record(f"not reachable: {self.probe.describe()}", self.sent > 0 and self.received == 0,
                       self.probe.source.host, self._evidence())

    def expect_loss(self, below: float) -> bool:
        """Less than `below` percent of the echoes were lost."""
        loss = 100.0
        if self.sent:
            loss = 100.0 * (self.sent - self.received) / self.sent
        return _record(f"loss under {below:g}%: {self.probe.describe()}", loss < below, self.probe.source.host, {
            **self._evidence(), "loss_percent": loss
        })

    def expect_latency(self, max_below_ms: float) -> bool:
        """Every echo came back within `max_below_ms` milliseconds."""
        ok = self.rtt_max is not None and self.rtt_max < max_below_ms
        return _record(f"latency under {max_below_ms:g} ms: {self.probe.describe()}", ok, self.probe.source.host,
                       self._evidence())

    def expect_path(self, out: str | None = None, source: str | None = None, arrives_on: str | None = None) -> bool:
        """The probe left through interface `out` with source address `source` (the source's route), and its
        echo requests arrived on interface `arrives_on` at the far end (seen there by tcpdump)."""
        problems = []
        if out is not None and self.out_interface != out:
            problems.append(f"left through {self.out_interface or '?'}, not {out}")
        if source is not None and self.source_address != source:
            problems.append(f"source address {self.source_address or '?'}, not {source}")
        if arrives_on is not None:
            seen = sorted({a.interface for a in self.arrivals})
            if arrives_on not in seen:
                problems.append(f"arrived on {seen or 'nothing'}, not {arrives_on}")
        evidence = {**self._evidence(), "problems": problems}
        return _record(f"path: {self.probe.describe()}", not problems, self.probe.source.host, evidence)

    def expect_mtu(self, mtu: int) -> bool:
        """The path carries packets of exactly `mtu` bytes with Don't Fragment set, and nothing larger."""
        fits = self._resend(mtu)
        too_big = self._resend(mtu + 1)
        ok = fits.received > 0 and too_big.received == 0
        evidence = {
            "probe": self.probe.describe(),
            f"{mtu} bytes received": fits.received,
            f"{mtu + 1} bytes received": too_big.received
        }
        return _record(f"path MTU {mtu}: {self.probe.describe()}", ok, self.probe.source.host, evidence)

    def _resend(self, size: int) -> "ProbeResult":
        again = ProbeResult(self.probe)
        again.output = self.probe.source.run(self.probe._ping(size),
                                             timeout=self.probe._count + REPLY_WAIT + 30,
                                             check=False).stdout
        again.sent, again.received, again.rtt_avg, again.rtt_max = _parse_ping(again.output)
        return again


def _matches(actual: JSONValue, wanted: JSONInput) -> bool:
    """Every key of `wanted` is in `actual` with a matching value (recursively); other keys are ignored."""
    if isinstance(wanted, Mapping):
        if not isinstance(actual, dict):
            return False
        return all(key in actual and _matches(actual[key], value) for key, value in wanted.items())
    return actual == plain(wanted)


def _offloaded(entry: Json) -> bool:
    """The filter is in hardware: in_hw set (and in_hw_count above 0 where the kernel reports it)."""
    options = entry.obj("options")
    if options.get("not_in_hw") or not options.get("in_hw"):
        return False
    return options.int("in_hw_count", default=1) > 0


@dataclass
class TcState:
    """tc qdiscs and filters on one device, as read; expect_* record checks, packets() reads counters."""

    endpoint: Endpoint
    dev: str
    qdiscs: list[Json]
    filters: dict[str, list[Json]]  # "ingress" / "egress" -> filter entries with options

    def find(self, direction: str, kind: str | None = None, match: Mapping[str, JSONInput] | None = None) -> list[Json]:
        """The filters in `direction` of this kind whose options contain `match`
        (e.g. {"keys": {"ip_proto": "icmp"}})."""
        found: list[Json] = []
        for entry in self.filters.get(direction, []):
            if kind is not None and entry.get("kind") != kind:
                continue
            if match is not None and not _matches(entry.obj("options"), match):
                continue
            found.append(entry)
        return found

    def expect_qdisc(self, kind: str) -> bool:
        kinds = [q.str("kind", default="") for q in self.qdiscs]
        return _record(f"tc qdisc {kind} on {self.endpoint.label} {self.dev}", kind in kinds, self.endpoint.host,
                       {"qdiscs": kinds})

    def expect_filter(self,
                      direction: str,
                      kind: str,
                      match: Mapping[str, JSONInput] | None = None,
                      offloaded: bool | None = None) -> bool:
        """A filter of this kind in `direction` whose options contain `match`. With offloaded=True it must be in
        hardware (in_hw); with offloaded=False it must not be."""
        found = self.find(direction, kind, match)
        if offloaded is not None:
            found = [entry for entry in found if _offloaded(entry) == offloaded]
        name = f"tc {direction} {kind} filter on {self.endpoint.label} {self.dev}"
        if match is not None:
            name += f" matching {json.dumps(plain(match), separators=(',', ':'))}"
        if offloaded is True:
            name += ", in hardware"
        if offloaded is False:
            name += ", in software"
        return _record(name, found, self.endpoint.host, {"filters": list(self.filters.get(direction, []))})

    def packets(self, direction: str, kind: str | None = None, match: Mapping[str, JSONInput] | None = None) -> int:
        """Packets the matching filters' actions have seen (read tc again for a newer count)."""
        total = 0
        for entry in self.find(direction, kind, match):
            for action in entry.objs("options", "actions"):
                total += action.int("stats", "packets", default=0)
        return total


# Pods enter their netns from the node: the sandbox's pid comes from crictl, by the pod's UID.
def pod_netns_command(pod_uid: str, cmd: str) -> str:
    sandbox = f"$(crictl pods -q --label io.kubernetes.pod.uid={shlex.quote(pod_uid)} --state ready | head -1)"
    pid = f"$(crictl inspectp -o go-template --template '{{{{.info.pid}}}}' {sandbox})"
    return f"nsenter -t {pid} -n -- sh -c {shlex.quote(cmd)}"
