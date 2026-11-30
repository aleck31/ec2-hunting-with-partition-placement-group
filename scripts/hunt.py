#!/usr/bin/env python3
"""Run one synchronized measurement on every hunted instance, collect the samples from S3 and rank the instances.

  scripts/hunt.py run --profile targets/binance-usdm.toml                    # TCP handshake probe of every endpoint
  scripts/hunt.py run --profile targets/binance-usdm.toml --endpoint ws-api  # that endpoint's own protocol
  scripts/hunt.py run probe --hosts ws-fapi.binance.com -- --count 500       # ad hoc, without a profile
  scripts/hunt.py run ws -- 16.76.26.173 --url wss://ws-fapi.binance.com/ws-fapi/v1 --connections 5
  scripts/hunt.py compare results/<run-id> [results/<run-id> ...]

A profile (targets/*.toml) describes an exchange's endpoints and how to measure each; see docs/target-profiles.md. Arguments after
"--" go to cex_latency unchanged. Run from the repo root (it reads `terraform output`); needs the AWS CLI with credentials
for the account and Python 3.11+. Ranking compares instances slot by slot against the fleet median, so load swings on the exchange side cancel
out; stream runs are reported but not ranked, since instance clocks only agree to ~100 µs.
"""

import argparse
import csv
import ipaddress
import json
import math
import random
import re
import shlex
import statistics
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

BIN = "/share/bench/sources/cex_latency/target/release/cex_latency"
BARS = " ▁▂▃▄▅▆▇█"
# Profile protocol -> cex_latency mode
MODES = {"tcp": "probe", "ws": "ws", "stream": "stream", "http": "http"}
DEFAULT_PORTS = {"https": 443, "wss": 443, "http": 80, "ws": 80}
# A probe slot where the fleet median is this far above the target's run median is slow on the exchange side
BURST_US = 1000


def sh(*args: str) -> str:
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def aws(region: str, *args: str) -> dict:
    out = sh("aws", "--region", region, "--output", "json", *args)
    return json.loads(out) if out.strip() else {}


def ssm_run(region: str, ids: list, commands: list, timeout_s: int) -> dict:
    """Runs a shell script on the instances via SSM and returns {instance_id: (status, stdout)}."""
    params = json.dumps({"commands": commands, "executionTimeout": [str(timeout_s)]})
    cid = aws(region, "ssm", "send-command", "--document-name", "AWS-RunShellScript", "--timeout-seconds", "600",
              "--parameters", params, "--instance-ids", *ids)["Command"]["CommandId"]
    deadline = time.time() + timeout_s + 300
    while time.time() < deadline:
        time.sleep(10)
        inv = aws(region, "ssm", "list-command-invocations", "--command-id", cid)["CommandInvocations"]
        running = [i for i in inv if i["Status"] in ("Pending", "InProgress", "Delayed")]
        if len(inv) == len(ids) and not running:
            break
        print(f"  {len(ids) - len(running)}/{len(ids)} instances done", file=sys.stderr)
    results = {}
    for iid in ids:
        r = aws(region, "ssm", "get-command-invocation", "--command-id", cid, "--instance-id", iid)
        results[iid] = (r["Status"], r.get("StandardOutputContent", "") + r.get("StandardErrorContent", ""))
    return results


def resolve(region: str, iid: str, hosts: list, rounds: int) -> dict:
    """{host: [IPv4, ...]} from an instance. Each answer is a rotating subset, and the VPC resolver caches it for the
    TTL (600 s for Binance), so this asks the zone's authoritative name servers directly, plus the local resolver."""
    names = " ".join(shlex.quote(h) for h in hosts)
    dig = "dig +time=2 +tries=1"
    script = "\n".join([
        "command -v dig >/dev/null || dnf install -y -q bind-utils >/dev/null 2>&1 || true",
        f"for h in {names}; do",
        "  getent ahostsv4 \"$h\" | awk -v h=\"$h\" '{print h, $1}'",
        # Follow a CNAME (e.g. to a load balancer name), then walk up to the zone apex that has NS records
        f"  t=$({dig} +short CNAME \"$h\" | tail -1); t=${{t%.}}; t=${{t:-$h}}",
        f"  z=$t; ns=''; while [ -z \"$ns\" ] && [ \"${{z#*.}}\" != \"$z\" ]; do ns=$({dig} +noall +answer NS \"$z\" | awk '$4==\"NS\"{{print $5}}'); [ -n \"$ns\" ] || z=${{z#*.}}; done",
        f"  for n in $ns; do for i in $(seq {rounds}); do {dig} +short A \"$t\" @\"$n\" | awk -v h=\"$h\" '/^[0-9.]+$/{{print h, $1}}'; done; done",
        "done | sort -u",
    ])
    status, out = ssm_run(region, [iid], [script], rounds * 30 + 120)[iid]
    if status != "Success":
        sys.exit(f"Resolving {', '.join(hosts)} on {iid} ended with {status}:\n{out}")
    by_host = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in hosts and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", parts[1]):
            by_host.setdefault(parts[0], set()).add(parts[1])
    return {h: sorted(ips, key=ipaddress.IPv4Address) for h, ips in by_host.items()}


# Runs on each instance: picks the cores for the client and writes meta.json with the host's tuning state
HOST_PY = r'''
import glob, json, os, subprocess

def rd(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default

def expand(cpulist):
    out = []
    for part in filter(None, cpulist.split(",")):
        a, _, b = part.partition("-")
        out += range(int(a), int(b or a) + 1)
    return out

def compact(cpus):
    ranges = []
    for c in cpus:
        if ranges and c == ranges[-1][1] + 1:
            ranges[-1][1] = c
        else:
            ranges.append([c, c])
    return ",".join(f"{a}-{b}" if b > a else str(a) for a, b in ranges)

def run(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""

env = os.environ.get
iface = env("IFACE", "")
cmdline = dict(a.partition("=")[::2] for a in rd("/proc/cmdline").split())
isolated = expand(rd("/sys/devices/system/cpu/isolated"))
pool = isolated or expand(rd("/sys/devices/system/cpu/online"))
nodes = len(glob.glob("/sys/devices/system/node/node[0-9]*"))
nic_node = int(rd(f"/sys/class/net/{iface}/device/numa_node", "-1") or -1)
# On multi-NUMA hosts run next to the NIC; memory follows, since the default policy allocates on the local node
node_cpus = expand(rd(f"/sys/devices/system/node/node{nic_node}/cpulist")) if nodes > 1 and nic_node >= 0 else []
local = [c for c in pool if c in node_cpus]
cpus = compact(local or pool)
coal = dict(line.split(":", 1) for line in run("ethtool", "-c", iface).splitlines() if ":" in line)
tuning = {
    "isolated": rd("/sys/devices/system/cpu/isolated"), "nohz_full": cmdline.get("nohz_full"), "idle": cmdline.get("idle"),
    # C-states can be limited without idle=poll, as AMIs baked with trading-latency-benchmark's tune_os.yaml do
    "intel_idle_max_cstate": cmdline.get("intel_idle.max_cstate"), "processor_max_cstate": cmdline.get("processor.max_cstate"),
    "cpuidle_off": cmdline.get("cpuidle.off"), "cpuidle_driver": rd("/sys/devices/system/cpu/cpuidle/current_driver") or None,
    "clocksource": rd("/sys/devices/system/clocksource/clocksource0/current_clocksource"),
    "smt_active": rd("/sys/devices/system/cpu/smt/active") or None,
    "busy_poll": rd("/proc/sys/net/core/busy_poll") or None, "busy_read": rd("/proc/sys/net/core/busy_read") or None,
    "irqbalance": run("systemctl", "is-active", "irqbalance").strip() or None, "nic": iface or None,
    "adaptive_rx": (coal.get("Adaptive RX", "").split() or [None])[0], "rx_usecs": coal.get("rx-usecs", "").strip() or None,
    "numa_nodes": nodes, "nic_numa_node": nic_node, "cpus": cpus,
}
meta = {"instance_id": env("IID"), "instance_type": env("TYPE"), "ami_id": env("AMI"), "kernel": os.uname().release,
        "az_id": env("AZ"), "partition": env("PART"), "tuning": tuning}
with open("meta.json", "w") as f:
    json.dump(meta, f)
with open("summary.txt", "a") as f:
    if not isolated:
        f.write("WARNING: no isolated CPUs\n")
    f.write(f"pinned: cores {cpus}" + (f" on NUMA node {nic_node} with the NIC\n" if local else "\n"))
print(cpus)
'''


def instance_script(run_id: str, bucket: str, region: str, mode: str, cex_args: list, start_at: int) -> list:
    args = " ".join(shlex.quote(a) for a in [mode, *cex_args, "--start-at", str(start_at), "--out", "samples.csv"])
    return [
        "set -u",
        f"OUT=/home/ec2-user/results/{run_id}; mkdir -p $OUT; cd $OUT",
        "T=$(curl -sf -X PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 600')",
        'md() { curl -sf -H "X-aws-ec2-metadata-token: $T" http://169.254.169.254/latest/meta-data/$1 || true; }',
        "IID=$(md instance-id)",
        "IFACE=$(ip -o route show default 2>/dev/null | awk '{print $5; exit}')",
        'export IID IFACE TYPE="$(md instance-type)" AMI="$(md ami-id)" AZ="$(md placement/availability-zone-id)" PART="$(md placement/partition-number)"',
        "CPUS=$(python3 - <<'PY'", *HOST_PY.strip().splitlines(), "PY", ")",
        '[ -n "$CPUS" ] || { CPUS=0-$(($(getconf _NPROCESSORS_ONLN) - 1)); echo "WARNING: host check failed (python3?), no meta.json, running on all cores" >> summary.txt; }',
        "chronyc tracking > chrony-before.txt 2>&1 || true",
        f'taskset -c "$CPUS" {BIN} {args} >> summary.txt 2>&1; echo "exit=$?" >> summary.txt',
        "chronyc tracking > chrony-after.txt 2>&1 || true",
        f"aws --region {region} s3 cp --only-show-errors --recursive . s3://{bucket}/results/{run_id}/$IID/",
        "tail -n 60 summary.txt",
    ]


def load_profile(path: str) -> dict:
    with open(path, "rb") as f:
        profile = tomllib.load(f)
    for ep in profile.get("endpoints", []):
        if ep.get("protocol") not in MODES:
            sys.exit(f"{path}: endpoint {ep.get('name')!r} needs protocol = one of {', '.join(MODES)}")
        if ep["protocol"] != "tcp" and "url" not in ep:
            sys.exit(f"{path}: endpoint {ep['name']!r} ({ep['protocol']}) needs a url")
    if not profile.get("endpoints"):
        sys.exit(f"{path}: no [[endpoints]]")
    return profile


def host_port(ep: dict) -> tuple:
    """Where TCP goes for an endpoint: from its url, or host and port for plain tcp endpoints."""
    if "url" in ep:
        u = urlsplit(ep["url"])
        return u.hostname, ep.get("port") or u.port or DEFAULT_PORTS[u.scheme]
    return ep["host"], ep.get("port", 443)


def endpoint_args(ep: dict) -> list:
    """cex_latency options for an endpoint, after the target IP."""
    args = ["--url", ep["url"]] if "url" in ep else []
    for key, flag in (("request", "--request"), ("id_field", "--id-field"), ("subscribe", "--subscribe"),
                      ("key_field", "--key"), ("event_time_field", "--event-time"), ("method", "--method"),
                      ("body", "--body")):
        if key in ep:
            args += [flag, ep[key]]
    for header in ep.get("headers", []):
        args += ["--header", header]
    return args + list(ep.get("args", []))


def role_of(ep: dict) -> str:
    """What the endpoint is for: "md" (market data) for streams, "order" (order entry) otherwise, unless set."""
    return ep.get("role") or ("md" if ep["protocol"] == "stream" else "order")


def probe_targets(endpoints: list, resolved: dict) -> tuple:
    """Every IP:port behind the endpoints, a label naming its endpoints and the roles it serves."""
    labels, roles = {}, {}
    for ep in endpoints:
        host, port = host_port(ep)
        for ip in resolved.get(host, []):
            labels.setdefault(f"{ip}:{port}", []).append(ep["name"])
            roles.setdefault(f"{ip}:{port}", set()).add(role_of(ep))
    targets = sorted(labels, key=target_key)
    return targets, {t: "+".join(labels[t]) for t in targets}, {t: "+".join(sorted(roles[t])) for t in targets}


def sample_hosts(resolved: dict, limit: int) -> dict:
    """At most `limit` IPs per host. Some hosts front hundreds of rotating IPs (Binance fstream: ~470), where the useful
    question is how an instance does across them, so a fixed-seed sample keeps probe runs bounded and comparable."""
    out = {}
    for host, ips in resolved.items():
        pick = sorted(random.Random(host).sample(ips, limit), key=ipaddress.IPv4Address) if len(ips) > limit else ips
        note = f" (sampled {len(pick)} of {len(ips)})" if len(pick) < len(ips) else ""
        print(f"Resolved {len(ips)} IPs for {host}{note}: {' '.join(pick)}", flush=True)
        out[host] = pick
    return out


def probe_minutes(n_targets: int, cex_args: list) -> float:
    """Run time implied by the probe options (cex_latency defaults where not given)."""
    opt = {"--count": 200, "--warmup": 2, "--interval-ms": 25}
    for i, arg in enumerate(cex_args[:-1]):
        if arg in opt:
            opt[arg] = int(cex_args[i + 1])
    return n_targets * (opt["--count"] + opt["--warmup"]) * opt["--interval-ms"] / 60000


def target_key(t: str) -> tuple:
    ip, _, port = t.partition(":")
    return ipaddress.IPv4Address(ip), int(port or 0)


# Ready once the boot script has finished: client built and cores isolated, or tuning left to the user's AMI, or too few CPUs to isolate
READY_CHECK = [
    "s=$(cloud-init status 2>/dev/null | awk '{print $2}')",
    'if [ "$s" != done ]; then echo "boot ${s:-unknown}"',
    f'elif [ ! -x {BIN} ]; then echo "client not built"',
    "elif ! grep -qE 'HUNT: (cmdline: (active|the AMI sets its own isolcpus|only [0-9]+ CPUs)|tuning: left to the AMI)' /var/log/cloud-init-output.log; then echo \"cores not isolated\"",
    "else echo ready; fi",
]


def not_ready(region: str, instances: dict) -> list:
    """Instances whose boot script hasn't built the client and isolated the cores yet, each with the reason."""
    index = {v["id"]: k for k, v in instances.items()}
    out = []
    for iid, (status, text) in ssm_run(region, list(index), READY_CHECK, 60).items():
        reason = text.strip().splitlines()[-1] if text.strip() else f"check {status}"
        if reason != "ready":
            out.append((int(index[iid]), f"{index[iid]}:{iid} ({reason})"))
    return [s for _, s in sorted(out)]


def ssm_offline(region: str, instances: dict) -> list:
    """Instances SSM can't reach now: agent stopped or disabled (e.g. by the AMI), or not registered yet after launch."""
    info = aws(region, "ssm", "describe-instance-information", "--filters", "Key=InstanceIds,Values=" + ",".join(v["id"] for v in instances.values()))
    online = {i["InstanceId"] for i in info.get("InstanceInformationList", []) if i.get("PingStatus") == "Online"}
    return [f"{k}:{v['id']}" for k, v in sorted(instances.items(), key=lambda kv: int(kv[0])) if v["id"] not in online]


def cmd_run(a) -> None:
    outs = {k: v["value"] for k, v in json.loads(sh("terraform", f"-chdir={a.tf_dir}", "output", "-json")).items()}
    region, bucket, instances = outs["aws_region"], outs["s3_bucket"], outs["instances"]
    ids = [instances[k]["id"] for k in sorted(instances, key=int)]
    offline = ssm_offline(region, instances)
    if offline:
        sys.exit(f"Not online in SSM: {', '.join(offline)}. hunt.py reaches instances only through SSM: wait for a new instance "
                 f"to finish booting, or check that its AMI runs amazon-ssm-agent and that it reaches the internet through the "
                 f"Internet Gateway (VPC Block Public Access blocks that)")
    pending = not_ready(region, instances)
    if pending:
        sys.exit(f"Not ready: {', '.join(pending)}. Each instance builds the client at boot, after tuning and one reboot with "
                 f"the default AMI (about 2 minutes on c8i.2xlarge); `grep HUNT: /var/log/cloud-init-output.log` on it shows how far it got")
    cex_args, hosts, resolved, labels, roles, mode = list(a.cex_args), {}, {}, {}, {}, a.mode
    profile = load_profile(a.profile) if a.profile else None
    endpoints = profile["endpoints"] if profile else []
    if a.endpoint:
        endpoints = [ep for ep in endpoints if ep["name"] == a.endpoint]
        if not endpoints:
            sys.exit(f"No endpoint {a.endpoint!r} in {a.profile}")
        mode = mode or MODES[endpoints[0]["protocol"]]
    elif profile:
        mode = mode or "probe"
    if not mode:
        sys.exit("Give a mode, or --profile")

    if mode == "probe" and (endpoints or a.hosts):
        names = sorted({host_port(ep)[0] for ep in endpoints} | set(a.hosts.split(",") if a.hosts else []))
        resolved = resolve(region, ids[0], names, a.resolve_rounds)
        hosts = sample_hosts(resolved, a.max_targets_per_host)
        adhoc = [{"name": h, "protocol": "tcp", "host": h, "port": 443} for h in (a.hosts.split(",") if a.hosts else [])]
        targets, labels, roles = probe_targets(endpoints + adhoc, hosts)
        if not targets:
            sys.exit("No IPv4 addresses resolved")
        cex_args += ["--targets", ",".join(targets)]
        minutes = probe_minutes(len(targets), cex_args)
        print(f"Probe: {len(targets)} targets, ~{minutes:.1f} min", flush=True)
        if minutes > a.max_minutes:
            sys.exit(f"Estimated {minutes:.1f} min exceeds --max-minutes {a.max_minutes:g}; lower --count, raise --interval-ms "
                     f"or --max-targets-per-host, or raise --max-minutes")
    elif endpoints:
        ep = endpoints[0]
        ip = a.ip
        if not ip:
            host = host_port(ep)[0]
            ips = resolve(region, ids[0], [host], 1).get(host, [])
            if not ips:
                sys.exit(f"No IPv4 address resolved for {host}")
            ip = ips[0]
            print(f"Using {ip} for {host} (of {len(ips)}); pass --ip to pick the one you hunted for", flush=True)
        cex_args = [ip, *endpoint_args(ep), *cex_args]
    run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{a.endpoint or mode}"
    start_at = int(time.time() * 1000) + a.lead_s * 1000
    print(f"Run {run_id}: {len(ids)} instances, start at {start_at} (in {a.lead_s} s)", flush=True)
    results = ssm_run(region, ids, instance_script(run_id, bucket, region, mode, cex_args, start_at), a.timeout_s)
    for iid, (status, out) in results.items():
        print(f"===== {iid} {status}\n{out.strip()}")
    local = Path(a.results_dir) / run_id
    sh("aws", "--region", region, "s3", "cp", "--only-show-errors", "--recursive", f"s3://{bucket}/results/{run_id}/", str(local))
    meta = {"mode": mode, "profile": profile and profile.get("name"), "endpoint": a.endpoint, "start_at": start_at,
            "cex_args": cex_args, "hosts": hosts, "resolved_counts": {h: len(v) for h, v in resolved.items()},
            "target_labels": labels, "target_roles": roles,
            "weights": (profile or {}).get("weights", {}), "instances": instances, "profile_config": profile}
    (local / "run.json").write_text(json.dumps(meta, indent=2))
    print(f"\nResults in {local}\n")
    if mode == "probe":
        save_history(local, meta, run_id, region, bucket)
    compare([local])


# ---------- analysis ----------

def clock_error_us(inst_dir: Path):
    """chrony's bound on this clock's error, |offset| + root delay / 2 + root dispersion, worst of before/after."""
    worst = None
    for name in ("chrony-before.txt", "chrony-after.txt"):
        p = inst_dir / name
        text = p.read_text() if p.exists() else ""
        f = {k: float(v) for k, v in re.findall(r"^(System time|Root delay|Root dispersion)\s*:\s*([\d.]+)", text, re.M)}
        if len(f) == 3:
            bound = (f["System time"] + f["Root delay"] / 2 + f["Root dispersion"]) * 1e6
            worst = bound if worst is None else max(worst, bound)
    return worst


def load_run(run_dir: Path) -> dict:
    run = json.loads((run_dir / "run.json").read_text()) if (run_dir / "run.json").exists() else {}
    index = {v["id"]: k for k, v in run.get("instances", {}).items()}
    insts = []
    for d in sorted(p for p in run_dir.iterdir() if p.is_dir()):
        if not (d / "samples.csv").exists():
            continue
        meta = json.loads((d / "meta.json").read_text()) if (d / "meta.json").exists() else {"instance_id": d.name}
        with open(d / "samples.csv", newline="") as f:
            rows = list(csv.DictReader(f))
        iid = meta["instance_id"]
        insts.append({"name": f"{index.get(iid, '?')}:{iid}", "id": iid, "partition": meta.get("partition") or "-",
                      "rows": rows, "clock_us": clock_error_us(d), "meta": meta})
    header = set(insts[0]["rows"][0]) if insts and insts[0]["rows"] else set()
    mode = ("probe" if "syn_rtt_us" in header else "http" if "http_status" in header else "ws" if "rtt_us" in header
            else "stream" if "recv_wall_us" in header else run.get("mode"))
    labels = run.get("target_labels") or {ip: h for h, ips in run.get("hosts", {}).items() for ip in ips}
    return {"dir": run_dir, "mode": mode, "insts": insts, "host_of": labels, "roles": run.get("target_roles", {}),
            "weights": run.get("weights", {})}


def series(inst: dict, mode: str) -> dict:
    """Per instance {slot: RTT µs} of measured samples."""
    out = {}
    for r in inst["rows"]:
        if r["status"] == "ok" and r["warmup"] == "0":
            # Kernel SYN RTT, falling back to connect() time where the kernel gave no sample
            v = (float(r["syn_rtt_us"]) or float(r["connect_us"])) if mode == "probe" else float(r["rtt_us"])
            out[int(r["slot"])] = v
    return out


def relative(all_series: dict) -> dict:
    """Each instance's value minus the fleet median for the same slot."""
    rel = {name: [] for name in all_series}
    for k in set().union(*all_series.values()):
        vals = {n: s[k] for n, s in all_series.items() if k in s}
        if len(vals) < 2:
            continue
        ref = statistics.median(vals.values())
        for n, v in vals.items():
            rel[n].append(v - ref)
    return rel


def median_ci(values: list, b: int = 300, seed: int = 1) -> tuple:
    """Bootstrap 95% confidence interval of the median."""
    if not values:
        return float("nan"), float("nan")
    rng = random.Random(seed)
    meds = sorted(statistics.median(rng.choices(values, k=len(values))) for _ in range(b))
    return meds[int(0.025 * b)], meds[int(0.975 * b) - 1]


def percentiles(values: list) -> str:
    v = sorted(values)
    n = len(v)
    if not n:
        return "n=0"
    cols = [f"min={v[0]:.0f}"]
    for label, p in (("p50", 0.5), ("p90", 0.9), ("p99", 0.99), ("p99.9", 0.999)):
        cols.append(f"{label}={v[round((n - 1) * p)]:.0f}" if n * (1 - p) >= 5 else f"{label}=-")
    return " ".join(cols + [f"max={v[-1]:.0f}", f"n={n}"])


def histograms(named: dict, bins: int = 24) -> list:
    """One sparkline per instance over shared bins between the pooled p0.5 and p99.5."""
    pooled = sorted(v for vals in named.values() for v in vals)
    if len(pooled) < 2:
        return []
    lo, hi = pooled[int(0.005 * len(pooled))], pooled[int(0.995 * len(pooled)) - 1]
    width = (hi - lo) / bins or 1
    lines = [f"  histogram {lo:.0f}..{hi:.0f} µs, {width:.1f} µs per bin (outliers in the end bins)"]
    for name, vals in named.items():
        counts = [0] * bins
        for v in vals:
            counts[min(bins - 1, max(0, int((v - lo) / width)))] += 1
        top = max(counts) or 1
        lines.append(f"  {name:<24} |{''.join(BARS[round(c / top * (len(BARS) - 1))] for c in counts)}|")
    return lines


def trimmed_mean(values: list, cut: float = 0.1) -> float:
    v = sorted(values)
    k = int(len(v) * cut)
    v = v[k:len(v) - k] or v
    return sum(v) / len(v) if v else float("nan")


def rank(run: dict) -> list:
    """Instances ordered best first by median relative value; the 10% trimmed mean breaks ties (values are whole µs)."""
    mode = run["mode"]
    s = {i["name"]: series(i, mode) for i in run["insts"]}
    rel = relative(s)
    rows = []
    for inst in run["insts"]:
        lo, hi = median_ci(rel[inst["name"]])
        med = statistics.median(rel[inst["name"]]) if rel[inst["name"]] else float("nan")
        rows.append({"inst": inst, "median": med, "mean": trimmed_mean(rel[inst["name"]]), "ci": (lo, hi),
                     "rel": rel[inst["name"]], "values": list(s[inst["name"]].values())})
    return sorted(rows, key=lambda r: (r["median"], r["mean"]))


def verdict(run: dict, ranked: list, min_diff_us: float = 5.0) -> str:
    if len(ranked) < 2:
        return "only one instance"
    a, b = ranked[0], ranked[1]
    sa, sb = series(a["inst"], run["mode"]), series(b["inst"], run["mode"])
    diffs = [sa[k] - sb[k] for k in sa.keys() & sb.keys()]
    if not diffs:
        return "no common samples"
    med = statistics.median(diffs)
    lo, hi = median_ci(diffs)
    text = f"{a['inst']['name']} vs runner-up {b['inst']['name']}: median paired diff {med:+.1f} µs, 95% CI [{lo:+.1f}, {hi:+.1f}]"
    if hi < 0:
        return text + (f" -> negligible (below {min_diff_us:g} µs)" if abs(med) < min_diff_us else " -> significant")
    if abs(med) < min_diff_us:
        return text + f" -> NOT significant (no lead above {min_diff_us:g} µs)"
    # The CI half-width shrinks with sqrt(n); this lead is clear once the half-width is below |med| / 2
    need = len(diffs) * ((hi - lo) / 2 / (abs(med) / 2)) ** 2
    return text + f" -> NOT significant; ~{need:,.0f} paired samples (have {len(diffs):,}) would resolve this lead"


def report_stream(run: dict) -> list:
    """Stream arrivals carry wall-clock times; instances agree only to their chrony error (~100 µs on the basic Time Sync
    Service), more than placements differ, so this reports the data without ranking. Rank MD distance by probe RTT."""
    print(f"Run {run['dir'].name}: stream, {len(run['insts'])} instances (not ranked: cross-instance arrival times are only "
          "as good as the clocks; use the md-role probe ranking)")
    for inst in run["insts"]:
        rows = inst["rows"]
        lag = sorted(int(r["recv_wall_us"]) - int(r["event_time_ms"]) * 1000 for r in rows if r["event_time_ms"] != "0")
        mid = f"{lag[len(lag) // 2] / 1000:.1f} ms" if lag else "-"
        clock = f"±{inst['clock_us']:.0f} µs" if inst["clock_us"] is not None else "-"
        print(f"  {inst['name']:<24} part {inst['partition']:>2}  events {len(rows):>7}  receive − event time p50 {mid}  clock {clock}")
    print("")
    export(run)
    return []


def by_role(run: dict, role: str) -> dict:
    """The run restricted to targets serving `role`."""
    keep = {t for t, r in run["roles"].items() if role in r.split("+")}
    insts = [{**i, "rows": [r for r in i["rows"] if r["target"] in keep]} for i in run["insts"]]
    return {**run, "insts": insts}


def spearman(a: list, b: list) -> float:
    ra = {v: i for i, v in enumerate(sorted(range(len(a)), key=lambda k: a[k]))}
    rb = {v: i for i, v in enumerate(sorted(range(len(b)), key=lambda k: b[k]))}
    n = len(a)
    return 1 - 6 * sum((ra[k] - rb[k]) ** 2 for k in range(n)) / (n * (n * n - 1)) if n > 1 else float("nan")


def report_roles(run: dict, weights: dict, min_diff_us: float) -> None:
    """Per-role rankings (order entry, market data), how they agree, and a weighted pick for one host doing both."""
    roles = sorted({r for v in run["roles"].values() for r in v.split("+")})
    if len(roles) < 2:
        return
    w = {r: float(weights.get(r, 1)) for r in roles}
    total = sum(w.values()) or 1
    scores, means = {}, {}
    print("  per role (trimmed mean Δ vs fleet, µs; lower is closer):")
    for role in roles:
        sub_run = by_role(run, role)
        ranked = rank(sub_run)
        means[role] = {r["inst"]["name"]: r["mean"] for r in ranked}
        order = ", ".join(f"{r['inst']['name'].split(':')[0]}({r['mean']:+.1f})" for r in ranked)
        print(f"    {role:<6} weight {w[role] / total:.2f}: {order}")
        print(f"           {verdict(sub_run, ranked, min_diff_us)}")
    names = list(means[roles[0]])
    if len(roles) == 2:
        rho = spearman([means[roles[0]][n] for n in names], [means[roles[1]][n] for n in names])
        print(f"    rank correlation {roles[0]} vs {roles[1]}: {rho:+.2f} (near +1: the same hosts are close to both)")
    for n in names:
        scores[n] = sum(w[r] / total * means[r][n] for r in roles)
    best = sorted(scores, key=scores.get)
    print("    weighted score: " + ", ".join(f"{n.split(':')[0]}({scores[n]:+.1f})" for n in best))
    print(f"    suggested: keep_instances = [{best[0].split(':')[0]}]   (confirm with runs at other times)")


def lost_slots(inst: dict) -> dict:
    """Measured slots without a sample, by status (late, timeout, noconn, error)."""
    out = {}
    for r in inst["rows"]:
        if r.get("warmup") == "0" and r.get("status") != "ok":
            out[r["status"]] = out.get(r["status"], 0) + 1
    return out


def report(run: dict, min_diff_us: float = 5.0, weights: dict = None) -> list:
    if run["mode"] == "stream":
        return report_stream(run)
    mode, ranked = run["mode"], rank(run)
    metric = {"probe": "TCP handshake RTT (kernel)", "ws": "app round trip", "http": "HTTP round trip"}[mode]
    print(f"Run {run['dir'].name}: {mode}, {len(ranked)} instances, metric: {metric}")
    print(f"  {'rank':<5}{'instance':<24}{'part':>5}  {'median Δ vs fleet':>18}  {'95% CI':>18}  {'trim. mean Δ':>12}  {'lost':>5}  distribution (µs)")
    for i, r in enumerate(ranked, 1):
        lost = sum(lost_slots(r["inst"]).values())
        print(f"  {i:<5}{r['inst']['name']:<24}{r['inst']['partition']:>5}  {r['median']:>+15.1f} µs  [{r['ci'][0]:+7.1f}, {r['ci'][1]:+7.1f}]  {r['mean']:>+9.1f} µs  {lost:>5}  {percentiles(r['values'])}")
    details = [f"{r['inst']['name']} " + " ".join(f"{k}={v}" for k, v in sorted(lost_slots(r["inst"]).items())) for r in ranked if lost_slots(r["inst"])]
    if details:
        print("  lost slots (excluded from pairing): " + "; ".join(details))
    print("\n".join(histograms({r["inst"]["name"]: r["values"] for r in ranked})))
    if mode == "probe":
        per_target(run)
        report_roles(run, weights or run["weights"], min_diff_us)
        report_bursts(run)
        report_draws(run)
    if mode in ("ws", "http"):
        for r in ranked:
            by_conn = {}
            for row in r["inst"]["rows"]:
                if row["status"] == "ok" and row["warmup"] == "0":
                    by_conn.setdefault(row["conn"], []).append(float(row["rtt_us"]))
            print(f"  {r['inst']['name']:<24} p50 per connection: " + " ".join(f"{statistics.median(v):.0f}" for _, v in sorted(by_conn.items())))
    print("  " + verdict(run, ranked, min_diff_us) + "\n")
    export(run)
    return [r["inst"]["id"] for r in ranked]


def target_values(inst: dict, skip: frozenset = frozenset()) -> dict:
    """Probe: {target: measured RTTs µs} of one instance, leaving out the slots in skip."""
    out = {}
    for r in inst["rows"]:
        if r["status"] == "ok" and r["warmup"] == "0" and int(r["slot"]) not in skip:
            out.setdefault(r["target"], []).append(float(r["syn_rtt_us"]) or float(r["connect_us"]))
    return out


def deciles(vals: list) -> list:
    return statistics.quantiles(vals, n=10, method="inclusive") if len(vals) > 1 else vals * 9


def burst_slots(run: dict) -> tuple:
    """Probe slots where most of the fleet was slow at once, i.e. the exchange or the shared path rather than the hosts;
    returns them and the number of slots with at least two instances to judge by."""
    by_slot, by_target = {}, {}
    for inst in run["insts"]:
        for r in inst["rows"]:
            if r["status"] == "ok" and r["warmup"] == "0":
                v = float(r["syn_rtt_us"]) or float(r["connect_us"])
                by_slot.setdefault(int(r["slot"]), (r["target"], []))[1].append(v)
                by_target.setdefault(r["target"], []).append(v)
    base = {t: statistics.median(v) for t, v in by_target.items()}
    judged = {k: tv for k, tv in by_slot.items() if len(tv[1]) >= 2}
    return frozenset(k for k, (t, v) in judged.items() if statistics.median(v) > base[t] + BURST_US), len(judged)


def report_bursts(run: dict) -> None:
    slots, judged = burst_slots(run)
    if not judged:
        return
    line = f"  exchange-side slow slots: {len(slots) / judged:.1%} (most of the fleet over {BURST_US} µs above the target's median at once, so not the hosts)"
    if slots:
        every = deciles([v for i in run["insts"] for vals in target_values(i).values() for v in vals])
        calm = deciles([v for i in run["insts"] for vals in target_values(i, slots).values() for v in vals])
        line += (f"; without them fleet p50 {every[4]:.0f} -> {calm[4]:.0f} µs, p90 {every[8]:.0f} -> {calm[8]:.0f} µs. "
                 f"The ranking compares instances within each slot, so it is unaffected")
    print(line)


def per_target(run: dict) -> None:
    """Best instance per target IP by p50; rankings can differ between the IPs behind one hostname."""
    p50 = {}
    for inst in run["insts"]:
        for t, vals in target_values(inst).items():
            p50.setdefault(t, {})[inst["name"]] = statistics.median(vals)
    wins = {}
    print("  per target (p50 µs): target, endpoint, best instance, best, runner-up")
    for t in sorted(p50, key=target_key):
        order = sorted(p50[t].items(), key=lambda kv: kv[1])
        wins[order[0][0]] = wins.get(order[0][0], 0) + 1
        second = f"{order[1][1]:.0f}" if len(order) > 1 else "-"
        label = run["host_of"].get(t) or run["host_of"].get(t.partition(":")[0], "-")
        print(f"    {t:<22} {label:<24} {order[0][0]:<24} {order[0][1]:>6.0f} {second:>6}")
    print("  targets won: " + ", ".join(f"{n}={c}" for n, c in sorted(wins.items(), key=lambda kv: -kv[1])))


def draws(n: int, q: float, conf: float = 0.95) -> tuple:
    """Chance that the best of n independent placement draws is among the AZ's best q of hosts, and the draws that reach conf."""
    return 1 - (1 - q) ** n, math.ceil(math.log(1 - conf) / math.log(1 - q))


def report_draws(run: dict) -> None:
    parts = {i["partition"] for i in run["insts"] if i["partition"] != "-"}
    outside = sum(i["partition"] == "-" for i in run["insts"])
    n = len(parts) + outside
    if n:
        (p10, n10), (p20, n20) = draws(n, 0.1), draws(n, 0.2)
        print(f"  placement draws: {n} ({len(parts)} partitions + {outside} outside the group; instances in one partition share racks and count once). "
              f"If draws were independent, the winner is among the best 10% of the hosts this type and group can get in the AZ with {p10:.0%} probability ({n10} draws for 95%), "
              f"best 20% with {p20:.0%} ({n20} for 95%)")


def history_records(run: dict, meta: dict, run_id: str) -> list:
    """A run header, then absolute SYN RTT stats per instance and target, with the fields to filter history by later."""
    index = {v["id"]: k for k, v in meta.get("instances", {}).items()}
    metas = [i["meta"] for i in run["insts"]]
    base = {"run_id": run_id, "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(meta["start_at"] / 1000)),
            "profile": meta.get("profile") or "adhoc", "az_id": next((m["az_id"] for m in metas if m.get("az_id")), None)}
    targets = sorted({r["target"] for i in run["insts"] for r in i["rows"]}, key=target_key)
    label = lambda t: run["host_of"].get(t) or run["host_of"].get(t.partition(":")[0])
    # Hosts with many rotating IPs are sampled (seeded by the host name), so runs probe different IPs of them
    sampled = [{"host": h, "resolved": meta.get("resolved_counts", {}).get(h), "sampled": len(v), "seed": h} for h, v in meta.get("hosts", {}).items()]
    bursts, judged = burst_slots(run)
    out = [{"record": "run", **base, "profile_config": meta.get("profile_config"), "cex_args": meta.get("cex_args"), "hosts": sampled,
            "targets": [{"target": t, "endpoint": label(t), "role": run["roles"].get(t)} for t in targets],
            "burst_share": len(bursts) / judged if judged else None, "burst_threshold_us": BURST_US}]
    for inst in run["insts"]:
        m, idx = inst["meta"], index.get(inst["id"])
        host = {"instance_id": inst["id"], "index": idx, "instance_type": m.get("instance_type"), "ami_id": m.get("ami_id"),
                "kernel": m.get("kernel"), "partition": m.get("partition") or None,
                "in_placement_group": meta.get("instances", {}).get(idx, {}).get("in_placement_group"), "tuning": m.get("tuning")}
        calm = target_values(inst, bursts)
        for t, vals in sorted(target_values(inst).items(), key=lambda kv: target_key(kv[0])):
            q = deciles(vals)
            # Without exchange-side slow slots, so busy periods at the exchange don't read as worse hosts
            c = deciles(calm[t]) if calm.get(t) else [None] * 9
            out.append({"record": "sample", **base, **host, "target": t, "endpoint": label(t), "role": run["roles"].get(t),
                        "n": len(vals), "min_us": min(vals), "p10_us": q[0], "p50_us": q[4], "p90_us": q[8],
                        "n_calm": len(calm.get(t, [])), "p50_calm_us": c[4], "p90_calm_us": c[8]})
    return out


def save_history(local: Path, meta: dict, run_id: str, region: str, bucket: str) -> None:
    """Keep every probe run's stats, locally and in s3://<bucket>/history/<profile>/<az-id>/, to judge winners against earlier runs."""
    records = history_records(load_run(local), meta, run_id)
    path = local / "history.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    key = f"history/{records[0]['profile']}/{records[0]['az_id'] or 'unknown-az'}/{run_id}.jsonl"
    try:
        sh("aws", "--region", region, "s3", "cp", "--only-show-errors", str(path), f"s3://{bucket}/{key}")
        print(f"History: s3://{bucket}/{key}\n")
    except subprocess.CalledProcessError as e:
        print(f"WARNING: history upload failed ({e}); kept in {path}\n")


def export(run: dict) -> None:
    """All instances' samples in one CSV, for histograms or other offline analysis."""
    insts = run["insts"]
    if not insts or not insts[0]["rows"]:
        return
    cols = list(insts[0]["rows"][0])
    with open(run["dir"] / "combined.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["instance", "partition", *cols])
        for inst in insts:
            for r in inst["rows"]:
                w.writerow([inst["name"], inst["partition"], *(r[c] for c in cols)])


def compare(dirs: list, min_diff_us: float = 5.0, weights: dict = None) -> None:
    rankings = [r for r in (report(load_run(Path(d)), min_diff_us, weights) for d in dirs) if r]
    if len(rankings) > 1:
        print("Rank per run (a winner should hold across runs taken at different times):")
        for iid in rankings[0]:
            print(f"  {iid:<22} " + " ".join(f"{r.index(iid) + 1 if iid in r else '-':>3}" for r in rankings))
        tops = {r[0] for r in rankings}
        print("  consistent winner: " + (tops.pop() if len(tops) == 1 else "none"))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run cex_latency on all instances at the same start time and collect results")
    r.add_argument("mode", nargs="?", choices=["probe", "ws", "http", "stream"], help="default: from --profile/--endpoint")
    r.add_argument("--profile", help="targets/*.toml describing the exchange's endpoints")
    r.add_argument("--endpoint", help="measure this profile endpoint with its own protocol (default: probe all)")
    r.add_argument("--ip", help="target IP for ws/http/stream endpoints (default: first resolved)")
    r.add_argument("--hosts", help="probe: extra comma-separated hostnames (port 443) to resolve into --targets")
    r.add_argument("--resolve-rounds", type=int, default=20, help="DNS lookups per host and name server (answers rotate)")
    r.add_argument("--max-targets-per-host", type=int, default=16, help="probe: fixed-seed sample of each host's IPs")
    r.add_argument("--max-minutes", type=float, default=10, help="probe: refuse runs estimated to take longer")
    r.add_argument("--lead-s", type=int, default=60, help="seconds between now and the shared start time (SSM delivery to every instance must fit)")
    r.add_argument("--timeout-s", type=int, default=3600, help="max run time on the instances")
    r.add_argument("--tf-dir", default=".", help="Terraform root to read outputs from")
    r.add_argument("--results-dir", default="results")
    c = sub.add_parser("compare", help="rank instances from downloaded results; several runs show consistency")
    c.add_argument("dirs", nargs="+")
    c.add_argument("--min-diff-us", type=float, default=5.0, help="smaller winner leads are reported as negligible")
    c.add_argument("--weights", help="role weights for the combined score, e.g. order=0.7,md=0.3 (default: profile, else equal)")
    # Everything after the first "--" is passed to cex_latency untouched
    argv = sys.argv[1:]
    cut = argv.index("--") if "--" in argv else len(argv)
    a = p.parse_args(argv[:cut])
    a.cex_args = argv[cut + 1:]
    if a.cmd == "run":
        cmd_run(a)
    else:
        weights = dict(kv.split("=", 1) for kv in a.weights.split(",")) if a.weights else None
        compare(a.dirs, a.min_diff_us, weights)


if __name__ == "__main__":
    main()
