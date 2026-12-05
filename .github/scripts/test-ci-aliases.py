#!/usr/bin/env python3
"""Cases for check-ci-aliases.py: rollbacks that must pass and mistakes that must fail, on copies of the repo.

Each must-fail case names text the check has to print, so it cannot fail for another reason.
"""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
WORK = pathlib.Path(tempfile.mkdtemp(prefix="ci-aliases-test."))
ENV = {**os.environ, "CI_ALIASES_CHARTS": os.environ.get("CI_ALIASES_CHARTS") or str(WORK / "charts")}
KNOWLEDGE = "arc/helmrelease-scale-set-knowledge.yaml"
LINUX = "arc/helmrelease-scale-set.yaml"
GATE = "arc/helmrelease-scale-set-gate.yaml"
ARM64 = "arc/helmrelease-scale-set-arm64.yaml"
KVM = "arc/helmrelease-scale-set-kvm.yaml"
POLICY = "arc/networkpolicy.yaml"
ALIASES = "ci-aliases/services.yaml"
LABEL = "olympus.io/ci-no-dns"
PROXY_ENV = {"HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy", "NODE_USE_ENV_PROXY"}


def text(rel, old, new):
    def edit(root):
        path = root / rel
        s = path.read_text()
        assert s.count(old) >= 1, f"{rel}: {old!r} not found"
        path.write_text(s.replace(old, new))
    return edit


def edit_docs(rel, fn):
    def edit(root):
        path = root / rel
        out = [fn(d) for d in yaml.safe_load_all(path.read_text()) if d]
        path.write_text(yaml.safe_dump_all([d for d in out if d]))
    return edit


def scale_set(rel, fn):
    def apply(d):
        fn(d["spec"]["values"]["template"])
        return d
    return edit_docs(rel, apply)


def knowledge(fn):
    return scale_set(KNOWLEDGE, fn)


def every_no_dns_set(fn):
    """fn on the pod template of every scale set without DNS (the README rollbacks cover all of them)."""
    def edit(root):
        for path in sorted((root / "arc").glob("helmrelease-scale-set*.yaml")):
            d = yaml.safe_load(path.read_text())
            if d["spec"]["values"]["template"]["spec"].get("dnsPolicy") == "None":
                scale_set(path.relative_to(root), fn)(root)
    return edit


def fields_out(t):
    for f in ("dnsPolicy", "dnsConfig", "hostAliases"):
        t["spec"].pop(f)
    t["metadata"]["labels"].pop(LABEL)


def alias_litellm(t):
    t["spec"]["hostAliases"].append({"ip": "10.43.0.21", "hostnames": [
        "litellm.inference.svc.cluster.local", "litellm.inference.svc", "litellm.inference"]})


def policy(name, fn):
    def apply(d):
        return fn(d) if d["metadata"]["name"] == name and d["metadata"]["namespace"] == "arc-runners" else d
    return edit_docs(POLICY, apply)


def add_policy(doc):
    """Append a NetworkPolicy to networkpolicy.yaml, as a rollback that restores one from git history does."""
    def edit(root):
        path = root / POLICY
        path.write_text(path.read_text() + "---\n" + yaml.safe_dump(doc))
    return edit


def egress_dns(selector):
    """The egress-dns policy removed in olympus-sdk#809 (git history of networkpolicy.yaml), with a pod selector."""
    return {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            "metadata": {"name": "egress-dns", "namespace": "arc-runners"},
            "spec": {"podSelector": selector, "policyTypes": ["Egress"], "egress": [{
                "to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                        "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
                "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]}]}}


# As it was before its removal: every runner pod without the label.
EGRESS_DNS = egress_dns({"matchExpressions": [{"key": LABEL, "operator": "DoesNotExist"}]})
# The same policy for every runner pod, labelled or not.
DNS_FOR_ALL = egress_dns({})


def dns_and_internet():
    """The egress-dns-and-internet policy named in the proxy-outage fallback (git history of networkpolicy.yaml)."""
    d = egress_dns({})
    d["metadata"]["name"] = "egress-dns-and-internet"
    d["spec"]["egress"].append({"to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": [
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16", "127.0.0.0/8"]}}]})
    return d


def proxy_env_out(root):
    for path in sorted((root / "arc").glob("helmrelease-scale-set*.yaml")):
        d = yaml.safe_load(path.read_text())
        for c in d["spec"]["values"]["template"]["spec"]["containers"]:
            c["env"] = [e for e in c["env"] if e["name"] not in PROXY_ENV]
        path.write_text(yaml.safe_dump(d))


def env_edit(var, fn):
    def apply(t):
        for e in t["spec"]["containers"][0]["env"]:
            if e["name"] == var:
                e["value"] = fn(e["value"])
    return knowledge(apply)


def drop_rule_for_runners(root):
    edit_docs("inference/networkpolicy.yaml", lambda d: without_knowledge(d))(root)


def drop_kvm_rule_for_gateway(root):
    def apply(d):
        if d["kind"] == "NetworkPolicy" and d["spec"].get("ingress"):
            d["spec"]["ingress"] = [r for r in d["spec"]["ingress"] if "ci-kvm" not in str(r)]
        return d
    edit_docs("memory/gateway/networkpolicy.yaml", apply)(root)


def without_knowledge(d):
    d["spec"]["ingress"] = [r for r in d["spec"].get("ingress", []) if "ci-knowledge" not in str(r)]
    return d


MUST_PASS = {
    "as committed": [],
    "rollback: scale-set and policy part only": [every_no_dns_set(fields_out), add_policy(EGRESS_DNS)],
    "rollback: every set, DNS policy for all pods": [every_no_dns_set(fields_out), add_policy(DNS_FOR_ALL)],
    "egress-dns restored alone (selects no labelled pod)": [add_policy(EGRESS_DNS)],
    "rollback by hand: the four fields only": [every_no_dns_set(fields_out)],
    "rollback by hand: one set only (olympus-linux)": [scale_set(LINUX, fields_out)],
    "rollback: one set with egress-dns restored (olympus-linux)": [scale_set(LINUX, fields_out), add_policy(EGRESS_DNS)],
    "rollback by hand: one set only (olympus-kvm)": [scale_set(KVM, fields_out)],
    "proxy-outage fallback with the no-DNS fields removed": [
        add_policy(dns_and_internet()), proxy_env_out, every_no_dns_set(fields_out)],
}
MUST_FAIL = {
    "proxy-outage fallback that keeps the no-DNS fields": (
        [add_policy(dns_and_internet()), proxy_env_out], "policy egress-dns-and-internet allows port 53"),
    "alias address with no Service": ([text(KNOWLEDGE, "ip: 10.43.0.21", "ip: 10.43.0.29")], "is not the clusterIP"),
    "alias address of another Service": ([text(KNOWLEDGE, "ip: 10.43.0.21", "ip: 10.43.0.20")], "must list exactly"),
    "Service address outside the band": ([text(ALIASES, "10.43.0.22", "10.43.9.22")], "is not a free address"),
    "Service address of kube-dns": ([text(ALIASES, "10.43.0.22", "10.43.0.10")], "is not a free address"),
    "two Services on one address": ([text(ALIASES, "10.43.0.22", "10.43.0.21")], "is declared by"),
    "alias selector differs": ([text(ALIASES, "standalone-collector", "agent")], "spec differs"),
    "alias port differs": ([text(ALIASES, "port: 4000", "port: 4001")], "spec differs"),
    "chart-rendered original changes": (
        [text("otel-collector/helmrelease.yaml", "servicePort: 4318", "servicePort: 4319")], "spec differs"),
    "label missing": ([knowledge(lambda t: t["metadata"]["labels"].pop(LABEL))], "without the label"),
    "dnsPolicy missing": ([knowledge(lambda t: t["spec"].pop("dnsPolicy"))], "without dnsPolicy None"),
    "another nameserver": (
        [knowledge(lambda t: t["spec"].update(dnsConfig={"nameservers": ["10.43.0.10"]}))], "dnsConfig must be"),
    "a name form missing": (
        [knowledge(lambda t: t["spec"]["hostAliases"][1]["hostnames"].remove("litellm.inference.svc"))], "must list exactly"),
    "environment host not aliased": (
        [env_edit("HTTP_PROXY", lambda v: v.replace("egress-proxy", "other-proxy"))], "not in hostAliases"),
    "NO_PROXY without .svc": ([env_edit("no_proxy", lambda v: v.replace(".svc,.cluster", ".cluster"))], "must list .svc"),
    "a DNS policy for every pod is re-added": ([add_policy(DNS_FOR_ALL)], "policy egress-dns allows port 53"),
    "a DNS policy that selects the label is added": (
        [add_policy(egress_dns({"matchLabels": {LABEL: "true"}}))], "policy egress-dns allows port 53"),
    "egress policy for a target missing": ([policy("egress-litellm-knowledge", lambda d: None)], "no egress policy"),
    "ingress rule for a target missing": ([drop_rule_for_runners], "no ingress policy"),
    "rollback that keeps one set without DNS": (
        [scale_set(LINUX, fields_out), scale_set(GATE, fields_out), add_policy(DNS_FOR_ALL)],
        "olympus-knowledge: policy egress-dns allows port 53"),
    "olympus-linux without the proxy alias": (
        [scale_set(LINUX, lambda t: t["spec"].pop("hostAliases"))], "olympus-linux: env HTTP_PROXY uses"),
    "olympus-arm64 without the proxy alias": (
        [scale_set(ARM64, lambda t: t["spec"].pop("hostAliases"))], "olympus-arm64: env HTTP_PROXY uses"),
    "memory gateway alias port differs": ([text(ALIASES, "      port: 80\n", "      port: 8080\n")], "spec differs"),
    "olympus-kvm: memory gateway egress policy missing": (
        [policy("egress-memory-gateway-kvm", lambda d: None)], "olympus-kvm: no egress policy lets these pods reach memory-gateway"),
    "olympus-kvm: memory gateway ingress rule missing": (
        [drop_kvm_rule_for_gateway], "olympus-kvm: no ingress policy in memory"),
    "olympus-gate label without dnsPolicy None": (
        [scale_set(GATE, lambda t: t["spec"].pop("dnsPolicy"))], "olympus-gate: label"),
    "olympus-gate aliases a target its policies do not allow": (
        [scale_set(GATE, alias_litellm)], "olympus-gate: no egress policy lets these pods reach litellm"),
    "Flux Kustomization not in the root": (
        [text("kustomization.yaml", "  - flux-kustomizations/ci-aliases.yaml\n", "")], "is not in clusters/olympus"),
}


def check(name, edits):
    copy = WORK / f"{len(list(WORK.iterdir())):02d}"
    (copy / "clusters").mkdir(parents=True)
    shutil.copytree(REPO / "clusters/olympus", copy / "clusters/olympus")
    (copy / ".github/scripts").mkdir(parents=True)
    script = shutil.copy(REPO / ".github/scripts/check-ci-aliases.py", copy / ".github/scripts")
    for edit in edits:
        edit(copy / "clusters/olympus")
    return subprocess.run([sys.executable, script], env=ENV, text=True, timeout=300,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


canary = yaml.safe_load((REPO / "clusters/olympus" / KNOWLEDGE).read_text())["spec"]["values"]["template"]
if canary["spec"].get("dnsPolicy") != "None":
    # Rolled back: the cases below edit the no-DNS fields, which are gone. The check itself must still pass.
    print("note: olympus-knowledge has no dnsPolicy None; only the committed state is tested")
    MUST_PASS = {"as committed": []}
    MUST_FAIL = {}

bad = 0
for name, edits in MUST_PASS.items():
    r = check(name, edits)
    ok = r.returncode == 0
    bad += not ok
    print(f"{'ok  ' if ok else 'BAD '} must pass: {name}" + ("" if ok else f"\n{r.stdout}"), flush=True)
for name, (edits, want) in MUST_FAIL.items():
    r = check(name, edits)
    ok = r.returncode == 1 and "::error title=ci-aliases::" in r.stdout and want in r.stdout
    bad += not ok
    out = r.stdout.replace("::error", ": :error")
    print(f"{'ok  ' if ok else 'BAD '} must fail: {name}" + ("" if ok else f"\n{out}"), flush=True)
if bad:
    sys.exit(f"::error title=ci-aliases::{bad} case(s) of test-ci-aliases.py gave the wrong result")
