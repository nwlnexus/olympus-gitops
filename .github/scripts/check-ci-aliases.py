#!/usr/bin/env python3
"""CI runner pods without DNS (nwlnexus/olympus-sdk#809): a wrong address or a way back to DNS fails here.

Needs PyYAML, kustomize and helm on PATH, and network for the two pinned charts. Checks:

1. Every Service in clusters/olympus/ci-aliases is a twin of the Service in its olympus.io/alias-of annotation
   (same namespace): the spec is equal apart from clusterIP. Originals are read from `kustomize build` of their
   app, or `helm template` of the pinned chart with the HelmRelease's values.
2. Its clusterIP is in the static band, not a known cluster address, and set by no other Service in the repo.
3. Every scale set whose pods have dnsPolicy None: nameserver 127.0.0.1 only, label olympus.io/ci-no-dns, and
   hostAliases that map exactly the three name forms of a twin's original to that twin's address; every
   in-cluster host in the template's environment is aliased; NO_PROXY keeps .svc and .cluster.local. The label
   without dnsPolicy None is an error too. No such scale set at all is fine (rollback), and noted.
4. The pinned runner scale set chart renders dnsPolicy, dnsConfig, hostAliases and the label unchanged, and the
   pod has no init container or sidecar.
5. No NetworkPolicy in arc-runners that selects those pods allows port 53 (or all ports).
6. For each aliased target a policy lets those pods out to its pods, and, where an ingress policy selects the
   target's pods, one lets them in, on a common port.
7. The Flux Kustomization ci-aliases is in the root kustomization and points at clusters/olympus/ci-aliases.

test-ci-aliases.py runs this on copies with deliberate mistakes (must fail) and rollbacks (must pass).
"""
import ipaddress
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2] / "clusters/olympus"
BAND = (ipaddress.ip_address("10.43.0.1"), ipaddress.ip_address("10.43.1.0"))
TAKEN = {"10.43.0.1", "10.43.0.10"}  # kubernetes, kube-dns: not declared in this repo
LABEL = "olympus.io/ci-no-dns"
ANNOTATION = "olympus.io/alias-of"
# Directories that declare the original Services. HelmReleases in them are rendered too.
SOURCES = {"ci-egress": "ci-egress", "inference": "inference", "otel": "otel-collector", "memory": "memory/gateway"}

errors = []


def err(msg):
    errors.append(msg)


def run(*cmd):
    return subprocess.run(cmd, check=True, stdout=subprocess.PIPE, text=True).stdout


def docs(text):
    return [d for d in yaml.safe_load_all(text) if d]


def build(directory):
    return docs(run("kustomize", "build", str(ROOT / directory)))


def key(doc):
    return doc["metadata"].get("namespace"), doc["metadata"]["name"]


CHARTS = pathlib.Path(os.environ.get("CI_ALIASES_CHARTS") or tempfile.mkdtemp(prefix="ci-aliases-charts."))


def pull(chart_args):
    """Download the chart (3 attempts, 60 s each); CI_ALIASES_CHARTS keeps it for later runs."""
    target = CHARTS / hashlib.sha256(" ".join(chart_args).encode()).hexdigest()[:16]
    target.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, 4):
        found = list(target.glob("*.tgz"))
        if found:
            return str(found[0])
        try:
            subprocess.run(["helm", "pull", *chart_args, "--destination", str(target)],
                           check=True, timeout=60, stdout=subprocess.DEVNULL)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            print(f"helm pull {chart_args[0]}: attempt {attempt} failed: {e}", file=sys.stderr)
            time.sleep(5 * attempt)
    found = list(target.glob("*.tgz"))
    if not found:
        sys.exit(f"::error title=ci-aliases::could not download chart {chart_args[0]}")
    return str(found[0])


def helm_template(release, chart_args):
    chart = pull(chart_args)
    with tempfile.NamedTemporaryFile("w", suffix=".yaml") as values:
        yaml.safe_dump(release["spec"].get("values", {}), values)
        values.flush()
        ns, name = key(release)
        return docs(run("helm", "template", name, chart, "--namespace", ns, "--values", values.name))


def selected(sel, labels):
    """Whether a label selector (None: absent, {}: everything) matches."""
    sel = sel or {}
    ok = all(labels.get(k) == v for k, v in sel.get("matchLabels", {}).items())
    for e in sel.get("matchExpressions", []):
        k, vals = e["key"], e.get("values", [])
        ok = ok and {
            "Exists": k in labels,
            "DoesNotExist": k not in labels,
            "In": labels.get(k) in vals,
            "NotIn": labels.get(k) not in vals,
        }[e["operator"]]
    return ok


def ports_allowed(policies, direction, pod_ns, pod_labels, peer_ns, peer_labels, ports):
    """Ports of `ports` that the policies selecting the pod allow towards/from the peer, or None if no
    policy of this direction selects the pod (not isolated)."""
    isolated, allowed = False, set()
    for p in policies:
        spec = p["spec"]
        if key(p)[0] != pod_ns or direction.capitalize() not in spec.get("policyTypes", []):
            continue
        if not selected(spec.get("podSelector"), pod_labels):
            continue
        isolated = True
        for rule in spec.get(direction, []):
            peers = rule.get("to" if direction == "egress" else "from")
            hit = not peers or any(
                "ipBlock" not in peer
                and (
                    selected(peer["namespaceSelector"], {"kubernetes.io/metadata.name": peer_ns})
                    if "namespaceSelector" in peer
                    else peer_ns == pod_ns
                )
                and selected(peer.get("podSelector"), peer_labels)
                for peer in peers
            )
            if hit:
                allowed |= {
                    n for n in ports
                    if not rule.get("ports")
                    or any(
                        q.get("protocol", "TCP") == "TCP"
                        and ("port" not in q or (isinstance(q["port"], int) and q["port"] <= n <= q.get("endPort", q["port"])))
                        for q in rule["ports"]
                    )
                }
    return allowed if isolated else None


def normalized(spec):
    """The Service spec with the API server defaults that matter, without its address."""
    s = {k: v for k, v in spec.items() if k not in ("clusterIP", "clusterIPs")}
    s.setdefault("type", "ClusterIP")
    s.setdefault("internalTrafficPolicy", "Cluster")
    s.setdefault("sessionAffinity", "None")
    s["ports"] = sorted(
        ({"protocol": "TCP", "targetPort": p["port"], **p} for p in s.get("ports", [])),
        key=lambda p: (p["port"], p["protocol"]),
    )
    return s


def originals():
    """Service specs, pod templates (labels, ports by name) and NetworkPolicies of the owning apps."""
    found, pods, netpols = {}, {}, []

    def add(o, default_ns):
        ns = o["metadata"].get("namespace", default_ns)
        if o["kind"] == "Service":
            found[(ns, o["metadata"]["name"])] = o["spec"]
        elif o["kind"] in ("Deployment", "StatefulSet", "DaemonSet"):
            t = o["spec"]["template"]
            named = {p["name"]: p["containerPort"] for c in t["spec"]["containers"] for p in c.get("ports", []) if "name" in p}
            pods.setdefault(ns, []).append((t["metadata"]["labels"], named))
        elif o["kind"] == "NetworkPolicy":
            netpols.append(o)

    for directory in SOURCES.values():
        objs = build(directory)
        repos = {key(o): o["spec"]["url"] for o in objs if o["kind"] == "HelmRepository"}
        for o in objs:
            add(o, None)
            if o["kind"] == "HelmRelease":
                wanted = {(a["metadata"]["namespace"], a["metadata"]["annotations"][ANNOTATION]) for a in aliases}
                if key(o) not in wanted:
                    continue
                c = o["spec"]["chart"]["spec"]
                ref = c["sourceRef"]
                url = repos[(ref.get("namespace", key(o)[0]), ref["name"])]
                for r in helm_template(o, [c["chart"], "--repo", url, "--version", str(c["version"])]):
                    add(r, key(o)[0])
    return found, pods, netpols


aliases = build("ci-aliases")
for a in aliases:
    if a["kind"] != "Service":
        err(f"ci-aliases: {a['kind']} {key(a)}: only Services belong here")
    elif not a["metadata"].get("annotations", {}).get(ANNOTATION):
        err(f"ci-aliases: Service {key(a)} has no {ANNOTATION} annotation")
aliases = [a for a in aliases if a["kind"] == "Service" and a["metadata"].get("annotations", {}).get(ANNOTATION)]
if not aliases:
    err("ci-aliases: no alias Services found")

# 1 and 2: twins and addresses
known, target_pods, target_policies = originals()
declared = {}
for path in ROOT.rglob("*.yaml"):
    if "clusterIP:" not in path.read_text():
        continue
    for d in docs(path.read_text()):
        if isinstance(d, dict) and d.get("kind") == "Service":
            declared.setdefault(str(d["spec"].get("clusterIP")), set()).add(key(d))
by_ip = {}
for a in aliases:
    ns, name = key(a)
    orig = (ns, a["metadata"]["annotations"][ANNOTATION])
    ip = str(a["spec"].get("clusterIP"))
    by_ip[ip] = orig
    if orig not in known:
        err(f"{ns}/{name}: original Service {orig} not found")
    elif normalized(a["spec"]) != normalized(known[orig]):
        err(
            f"{ns}/{name}: spec differs from {orig[1]}:\n  alias    {json.dumps(normalized(a['spec']), sort_keys=True)}"
            f"\n  original {json.dumps(normalized(known[orig]), sort_keys=True)}"
        )
    try:
        in_band = BAND[0] <= ipaddress.ip_address(ip) <= BAND[1]
    except ValueError:
        in_band = False
    if not in_band or ip in TAKEN:
        err(f"{ns}/{name}: clusterIP {ip} is not a free address in {BAND[0]}-{BAND[1]}")
    if declared.get(ip) != {(ns, name)}:
        err(f"{ns}/{name}: clusterIP {ip} is declared by {sorted(declared.get(ip, []))}")

# 3 and 4: scale sets
arc = build("arc")
chart = next(o for o in arc if o["kind"] == "OCIRepository" and o["metadata"]["name"] == "gha-runner-scale-set")
chart_ref = f"{chart['spec']['url']}@{chart['spec']['ref']['digest']}"
policies = [o for o in arc if o["kind"] == "NetworkPolicy" and key(o)[0] == "arc-runners"]
checked = []
for release in (o for o in arc if o["kind"] == "HelmRelease"):
    template = release["spec"].get("values", {}).get("template", {})
    spec = template.get("spec", {})
    labels = template.get("metadata", {}).get("labels", {})
    name = release["metadata"]["name"]
    if spec.get("dnsPolicy") != "None":
        if LABEL in labels:
            err(f"{name}: label {LABEL} without dnsPolicy None: the pod would have a resolver it cannot reach")
        if spec.get("hostAliases"):
            err(f"{name}: hostAliases without dnsPolicy None are not checked; remove them")
        continue
    checked.append(name)
    if labels.get(LABEL) != "true":
        err(f"{name}: dnsPolicy None without the label {LABEL}: \"true\"")
    if spec.get("dnsConfig") != {"nameservers": ["127.0.0.1"]}:
        err(f"{name}: dnsConfig must be exactly nameservers [127.0.0.1], got {spec.get('dnsConfig')}")
    names = {}
    for entry in spec.get("hostAliases", []):
        ip = str(entry["ip"])
        if ip not in by_ip:
            err(f"{name}: hostAlias {ip} is not the clusterIP of a Service in ci-aliases")
        else:
            ns, svc = by_ip[ip]
            want = {f"{svc}.{ns}", f"{svc}.{ns}.svc", f"{svc}.{ns}.svc.cluster.local"}
            if set(entry["hostnames"]) != want:
                err(f"{name}: hostAlias {ip} ({svc}.{ns}) must list exactly {sorted(want)}, got {entry['hostnames']}")
        for h in entry["hostnames"]:
            if h in names:
                err(f"{name}: hostname {h} is aliased twice")
            names[h] = ip
        if ip in by_ip and by_ip[ip] in known:
            ns, svc = by_ip[ip]
            backends = [(l, named) for l, named in target_pods.get(ns, []) if selected({"matchLabels": known[by_ip[ip]]["selector"]}, l)]
            if not backends:
                err(f"{name}: no workload found behind {svc}.{ns}")
            for pod_labels, named in backends:
                ports = {named.get(q.get("targetPort", q["port"]), q.get("targetPort", q["port"])) for q in known[by_ip[ip]]["ports"]}
                ports = {n for n in ports if isinstance(n, int)}
                out = ports_allowed(policies, "egress", "arc-runners", labels, ns, pod_labels, ports)
                into = ports_allowed(target_policies, "ingress", ns, pod_labels, "arc-runners", labels, ports)
                if not out:
                    err(f"{name}: no egress policy lets these pods reach {svc}.{ns} on {sorted(ports)}")
                elif into is not None and not (out & into):
                    err(f"{name}: no ingress policy in {ns} lets these pods reach {svc} on {sorted(out)}")
    for container in spec.get("containers", []):
        env_values = {e["name"]: str(e.get("value", "")) for e in container.get("env", [])}
        for var in ("NO_PROXY", "no_proxy"):
            for suffix in (".svc", ".cluster.local"):
                if suffix not in env_values.get(var, "").split(","):
                    err(f"{name}: {var} must list {suffix}: in-cluster names would go to the proxy")
        for env in container.get("env", []):
            for host in re.findall(r"://([A-Za-z0-9.-]+)", str(env.get("value", ""))):
                if host not in names:
                    err(f"{name}: env {env['name']} uses {host}, which is not in hostAliases")
    rendered = helm_template(release, [chart_ref])
    sets = [r for r in rendered if r["kind"] == "AutoscalingRunnerSet"]
    if len(sets) != 1:
        err(f"{name}: the chart rendered {len(sets)} AutoscalingRunnerSets")
    else:
        pod = sets[0]["spec"]["template"]
        for field in ("dnsPolicy", "dnsConfig", "hostAliases"):
            if pod["spec"].get(field) != spec.get(field):
                err(f"{name}: the chart does not render {field} unchanged: {pod['spec'].get(field)}")
        if pod["metadata"].get("labels", {}).get(LABEL) != "true":
            err(f"{name}: the chart does not render the label {LABEL}")
        if [c["name"] for c in pod["spec"]["containers"]] != ["runner"] or pod["spec"].get("initContainers"):
            err(f"{name}: expected the runner container only, no init containers or sidecars")
        labels = {**labels, **pod["metadata"].get("labels", {})}

    # 5: port 53
    for p in policies:
        if not selected(p["spec"].get("podSelector"), labels):
            continue
        for rule in p["spec"].get("egress", []):
            ports = rule.get("ports")
            if not ports:
                err(f"{name}: policy {p['metadata']['name']} has an egress rule for all ports")
            for port in ports or []:
                n = port.get("port")
                if not isinstance(n, int) or n <= 53 <= port.get("endPort", n):
                    err(f"{name}: policy {p['metadata']['name']} allows port 53 (or a port that cannot be checked): {port}")

if not any(
    "Egress" in p["spec"].get("policyTypes", []) and not p["spec"].get("podSelector")
    for p in policies
):
    err("arc-runners: no policy with an empty podSelector isolates egress; unmatched pods would have open egress")

# 7: the Flux Kustomization
root = yaml.safe_load((ROOT / "kustomization.yaml").read_text())
flux = ROOT / "flux-kustomizations/ci-aliases.yaml"
if "flux-kustomizations/ci-aliases.yaml" not in root["resources"]:
    err("flux-kustomizations/ci-aliases.yaml is not in clusters/olympus/kustomization.yaml: the Services would not exist")
if not flux.exists() or yaml.safe_load(flux.read_text())["spec"]["path"] != "./clusters/olympus/ci-aliases":
    err("flux-kustomizations/ci-aliases.yaml is missing or its path is not ./clusters/olympus/ci-aliases")

for e in errors:
    print(f"::error title=ci-aliases::{e}".replace("\n", "%0A"))
if not checked:
    print("note: no scale set has dnsPolicy None; only the alias Services were checked")
if errors:
    sys.exit(1)
print(f"ci-aliases: {len(by_ip)} alias Services match their originals; scale sets without DNS: {', '.join(checked) or 'none'}")
