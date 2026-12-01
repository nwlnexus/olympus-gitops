#!/usr/bin/env bash
# The CI runner resolver's Corefile (olympus-sdk#809, clusters/olympus/ci-dns): a config CoreDNS rejects would
# crash-loop the resolver, and one that forwards would reopen DNS exfiltration. Runs the committed Corefile in the exact
# image the Deployment pins, under the Deployment's restrictions, with a fake ServiceAccount and no API server, and checks:
#   1. the config parses and the server starts;
#   2. public names and reverse lookups get NXDOMAIN, and are logged as "ci-dns denied";
#   3. cluster.local is served by the kubernetes plugin (SERVFAIL here: no API server), not by the catch-all;
#   4. no plugin that sends queries elsewhere is configured.
# Needs docker or podman, and python3 with PyYAML.
set -euo pipefail
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
dir=$repo/clusters/olympus/ci-dns
engine=$(command -v docker || command -v podman)
image=$(grep -oE 'docker\.io/coredns/coredns@sha256:[0-9a-f]{64}' "$dir/deployment.yaml")
tmp=$(mktemp -d)
cid=
cleanup() { [ -z "$cid" ] || "$engine" rm -f "$cid" >/dev/null 2>&1 || true; rm -rf "$tmp"; }
trap cleanup EXIT
mkdir -p "$tmp/conf" "$tmp/sa"
python3 -c 'import sys, yaml; sys.stdout.write(yaml.safe_load(open(sys.argv[1]))["data"]["Corefile"])' \
  "$dir/configmap.yaml" > "$tmp/conf/Corefile"
echo fake > "$tmp/sa/token"; echo ci-dns > "$tmp/sa/namespace"
chmod -R a+rX "$tmp"

if grep -nE '^[[:space:]]*(forward|grpc|import|etcd|route53|azure|clouddns|secondary|rewrite|unbound|recursor)\b' "$tmp/conf/Corefile"; then
  echo "FAIL: the Corefile may not send queries elsewhere (see configmap.yaml)" >&2; exit 1
fi

cid=$("$engine" run -d --read-only --user 65532:65532 --cap-drop ALL --cap-add NET_BIND_SERVICE \
  --security-opt no-new-privileges -e KUBERNETES_SERVICE_HOST=127.0.0.1 -e KUBERNETES_SERVICE_PORT=1 \
  -v "$tmp/conf:/etc/coredns:ro" -v "$tmp/sa:/var/run/secrets/kubernetes.io/serviceaccount:ro" \
  -p 127.0.0.1::1053/udp "$image" -conf /etc/coredns/Corefile)
port=$("$engine" port "$cid" 1053/udp | head -n 1 | sed 's/.*://')

rc=0
python3 - "$port" <<'PY' || rc=$?
import random, socket, struct, sys, time
port = int(sys.argv[1])
RCODES = {0: "NOERROR", 2: "SERVFAIL", 3: "NXDOMAIN", 5: "REFUSED"}

def query(name, qtype):
    qid = random.randrange(65536)
    q = struct.pack("!6H", qid, 0x0100, 1, 0, 0, 0)
    q += b"".join(bytes([len(l)]) + l.encode() for l in name.split(".")) + b"\0" + struct.pack("!2H", qtype, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(2)
    try:
        s.sendto(q, ("127.0.0.1", port))
        r = s.recv(4096)
    except OSError:
        return None
    finally:
        s.close()
    if r[:2] != q[:2]:
        return None
    code = r[3] & 15
    return RCODES.get(code, str(code))

# The kubernetes plugin waits a few seconds for the API server before the server starts.
end = time.time() + 45
while query("ready.invalid", 1) is None:
    if time.time() > end:
        print("FAIL: the resolver did not start")
        sys.exit(1)
    time.sleep(1)

bad = 0
for name, qtype, want in [
    ("example.org", 1, "NXDOMAIN"), ("example.org", 28, "NXDOMAIN"), ("c2VjcmV0.attacker.example", 16, "NXDOMAIN"),
    ("github.com", 1, "NXDOMAIN"), ("local", 1, "NXDOMAIN"), ("8.8.8.8.in-addr.arpa", 12, "NXDOMAIN"),
    ("egress-proxy.ci-egress.svc.cluster.local", 1, "SERVFAIL"),
]:
    got = query(name, qtype)
    print("%s %s type=%d expected=%s got=%s" % ("PASS" if got == want else "FAIL", name, qtype, want, got))
    bad += got != want
sys.exit(1 if bad else 0)
PY
"$engine" logs "$cid" > "$tmp/log" 2>&1 || true
if ! grep -q 'ci-dns denied client=.* name=example.org. rcode=NXDOMAIN' "$tmp/log"; then
  echo "FAIL: no 'ci-dns denied' line for example.org"; rc=1
fi
if [ "$rc" -ne 0 ]; then cat "$tmp/log"; fi
exit "$rc"
