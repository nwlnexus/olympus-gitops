# olympus-gitops — Agent Context

This repo contains Flux CD GitOps manifests for the Olympus homelab. All cluster state is
declared here and reconciled by Flux on the single managed cluster.

## Topology

There is exactly **one** gitops-managed cluster. Flux syncs the single repo path
`./clusters/olympus` onto it (kube-context `compute-hub`).

| Name | Role |
|------|------|
| **compute-hub** | The only gitops-managed cluster: k3s with five control-plane/etcd servers (two tainted `olympus.io/role=agent-services`), one amd64 worker and three arm64 VM workers (tainted `olympus.io/arch=arm64`). Read the live node set with `kubectl get nodes` rather than trusting a list here. Everything under `clusters/olympus/` reconciles here. |
| **QNAP** | Out-of-band **by design**, NOT in gitops. Provides iSCSI (Trident, StorageClass `qnap-iscsi`) to compute-hub. |
| **data-hub** | A **host only** (Mac Studio, formerly named `ai-hub`), **not a cluster**. It is the fallback inference node (a llama-server twin that only `coder-light` falls back to) and runs a macOS CI runner. Primary inference is the cluster LiteLLM (`clusters/olympus/inference/`) routing to llama-server on the A9 host. Ollama and the old data tier (Redis, ClickHouse, Kafka) are retired, and the memory database no longer runs on data-hub. Manifests referencing `data-hub` point at these host services (short name resolved by CoreDNS in `tailscale-dns/`) and are correct: do not treat data-hub as a cluster. Addresses and 1Password item paths are in the private suite reference in olympus-sdk (`docs/reference/suite-private-reference.md`). |
| ~~management-hub~~ | Retired (dead context). |

## Repository Structure

```text
clusters/
└── olympus/          # Desired state for the compute-hub cluster (Flux syncs this path)
```

The `clusters/olympus/` tree:

```text
clusters/olympus/
├── kustomization.yaml            # Root: lists all flux-kustomizations
├── flux-system/                  # Flux bootstrap (gotk-sync points at ./clusters/olympus)
├── flux-kustomizations/
│   └── <app>.yaml                # One Flux Kustomization CRD per app
└── <app>/
    ├── kustomization.yaml        # Kustomize resources list
    ├── namespace.yaml
    ├── helmrepository.yaml
    ├── helmrelease.yaml
    ├── externalsecret.yaml       # Pulls secrets from 1Password Connect
    ├── certificate.yaml          # cert-manager LE cert (DNS-01)
    └── ingressroute.yaml         # Traefik IngressRoute v3
```

## Ingress & Domains

Public ingress is via a remotely-managed Cloudflare named tunnel (`cloudflared`;
tunnel id in `cloudflared/configmap.yaml`, routing edited in the Cloudflare
dashboard, not here). `external-dns` (txtOwnerId `olympus`) manages records in
`nwlnexus.net`, `nwlnexus.xyz`, and `nwlnexus.io`. The live app set is whatever
is under `clusters/olympus/` — read that tree rather than a hand-maintained list.

## Dependency Ordering

Flux Kustomizations use `dependsOn` to enforce ordering. The base chain:

```
external-secrets → cert-manager → cert-manager-config → apps
                → external-dns
                → traefik-config
                → cloudflared
```

When adding a new app: check what it needs (secrets? certs? storage?) and set `dependsOn` accordingly.

## Adding a New App

1. Create `clusters/olympus/<app>/` with at minimum: `kustomization.yaml`, `namespace.yaml`, `helmrepository.yaml`, `helmrelease.yaml`
2. Add `clusters/olympus/flux-kustomizations/<app>.yaml` (Flux Kustomization CRD) with appropriate `dependsOn`
3. Add the new flux-kustomization to `clusters/olympus/kustomization.yaml`
4. Open a PR; changes go by PR, never a direct push to `main`. Label it `automerge`: `.github/workflows/automerge.yml` squash-merges it once the required checks are green, and Flux then reconciles automatically (or use `flux reconcile` to trigger immediately)

## Secrets Pattern

All secrets come from 1Password via External Secrets Operator:

```yaml
# ExternalSecret pulls from 1Password Connect
spec:
  secretStoreRef:
    kind: ClusterSecretStore
    name: onepassword-connect
  target:
    name: <secret-name>
    template:           # rename fields if needed
      data:
        targetKey: "{{ .sourceKey }}"
  data:
    - secretKey: sourceKey
      remoteRef:
        key: <1password-item-title>
        property: <field-name>
```

## Certificate Pattern

All TLS certs use cert-manager DNS-01 via Cloudflare:

```yaml
spec:
  issuerRef:
    name: letsencrypt-prod
    kind: ClusterIssuer
  dnsNames:
    - hostname.nwlnexus.net
```

## IngressRoute Pattern (Traefik v3)

```yaml
spec:
  entryPoints:
    - websecure
  routes:
    - match: Host(`hostname.nwlnexus.net`)
      kind: Rule
      services:
        - name: <service>
          port: <port>
  tls:
    secretName: <cert-secret>
```

HTTP → HTTPS redirect is handled globally at the Traefik level (no per-route redirect needed).

## External-DNS

compute-hub runs external-dns with `txtOwnerId: olympus`. Domain filters:
`nwlnexus.net`, `nwlnexus.xyz`, `nwlnexus.io`. Each managed record carries an
olympus-owned TXT registry entry so external-dns only touches records it owns.

## Codebase Brain

App path: `clusters/olympus/codebase-brain/` (depends on `argo-workflows`, `argo-events`).

- Webhook: the Argo Events push endpoint behind the tunnel (see `codebase-brain/README.md`)
- Job image: `ghcr.io/nwlnexus/codebase-brain:<sha>` (pinned in `workflowtemplate.yaml`)
- Secrets: ExternalSecrets (see `codebase-brain/README.md`); the Job `GH_TOKEN` is minted per Workflow from a GitHub App (item path in the private suite reference)
- Allowlist: personal `nwlnexus` repos only (mirrors nix-darwin-hm `repos.toml` `[groups.personal]`)
- Brain PRs on `second-brain` must never auto-merge

The kube-context for this cluster is `compute-hub`.

## Flux (self-managed)

Flux reconciles itself: `clusters/olympus/kustomization.yaml` includes `flux-system/`, so the controllers (`gotk-components.yaml`) and the sync objects (`gotk-sync.yaml`) are applied and pruned like any other app.

- **Upgrade Flux** with a PR that regenerates the components with a pinned version: `flux install --version=vX.Y.Z --export > clusters/olympus/flux-system/gotk-components.yaml`. Read the release's upgrade notes first (CRD storage-version migrations: `flux migrate`).
- **Never remove `flux-system` from the root kustomization**: with `prune: true` that would delete Flux itself.
- The Git credentials Secret `flux-system/flux-system` is not in git; it stays as created at bootstrap.

## k3s Upgrades (system-upgrade-controller)

App path: `clusters/olympus/system-upgrade/`. k3s versions on compute-hub change **only**
through system-upgrade-controller (SUC) `Plan`s in this directory — never by re-running the
olympus-infra `k3s` role (its install task is `creates:`-guarded and never upgrades).

- `crd.yaml` and `system-upgrade-controller.yaml` are vendored **unmodified** from the SUC
  release assets; local changes are kustomize `patches` in `kustomization.yaml`.
- **Never add `drain` to a Plan.** Use `cordon: true` only. All PVCs are single-attach RWO
  (`qnap-iscsi`) and the redpanda PDB would block eviction.
- **Never use `channel` in a Plan.** Always pin an exact `version:` (e.g. `v1.32.13+k3s1`);
  a channel such as `stable` silently jumps minors.
- One minor at a time, servers before agents, `concurrency: 1`.
- Bump `SYSTEM_UPGRADE_JOB_KUBECTL_IMAGE` (ConfigMap patch) to the nearest existing
  `rancher/kubectl` tag for each target minor; the cordon init container uses it.

## GitNexus

This repo has no GitNexus index on purpose: it is Kubernetes YAML, Flux objects and SQL with almost no code symbols (an index-only build on 2026-11-08 found 2 functions), so impact and detect_changes have nothing to analyse (olympus-sdk#836).

## Memory database

The memory database runs on the CloudNativePG `Cluster/memory-pg` (`clusters/olympus/memory/memory-pg.yaml`, two synchronous instances). The `postgres` Service in `memory` selects its primary. `StatefulSet/postgres` is retired (`replicas: 0`, its PVC kept for a rollback window) and its removal is tracked in `clusters/olympus/memory/README.md`. Nothing on data-hub serves the memory database.
