# inference: LiteLLM in the cluster (olympus-sdk#569, HW11)

The cluster's only LLM routing layer (spec decision H9; owner scope change 2026-10-28: **no cloud tier**).
Clients call capability aliases; each alias goes to the A9; only `coder-light` falls back to data-hub (olympus-sdk#701 removed the
data-hub 27B fallbacks: they served 0 requests in 7 days).

| Alias | Primary: A9 (`<a9 tailnet IP>`) | Fallback: data-hub (`<data-hub tailnet IP>`) | Clients |
|---|---|---|---|
| `memory-extract` | `:8081` qwen3.6-27b | none | memory workers |
| `coder-heavy` | `:8085` qwen3.6-27b-coder (own process, 64k) | none | #197 executor (olympus-kvm runners; key pending, #642), code-knowledge job (olympus-knowledge runner, #852) |
| `coder-medium` | `:8084` qwen3.6-35b-a3b (MoE, 3B active, 64k) | none | #197 executor (olympus-kvm runners; key pending, #642), Cloudflare OS as `tier-medium` (olympus-os W3) |
| `coder-light` | `:8082` qwen3.5-9b | `:8082` qwen2.5-7b-instruct (`coder-light-datahub`, fallback only) | #197 executor (olympus-kvm runners; key pending, #642), Cloudflare OS as `tier-light` (olympus-os W3) |

Tier aliases (olympus-sdk#646, `router_settings.model_group_alias`): `tier-light` -> `coder-light`, `tier-medium` ->
`coder-medium`, `tier-heavy` -> `coder-heavy`. They are the routing policy's tiers (olympus-sdk `config/routing-policy.yaml`);
the executor calls them, so only this map knows the model behind a tier. `system1` is reserved and has no alias.

Not here: `memory-embed` (the gateway and workers embed through `memory/embedder`), `coder-cloud` (no cloud tier).

| File | What |
|---|---|
| `litellm-config.yaml` | model list, fallbacks, retries, timeouts, Prometheus callback (ConfigMap `litellm-config-<hash>`) |
| `custom_auth.py` | per-client keys without a database (absorbs olympus-sdk#490) |
| `litellm.yaml` | `Service/litellm` (:4000), `PodDisruptionBudget/litellm`, `Deployment/litellm` (2 replicas, spread across nodes incl. the arm64 Mac VMs, olympus-sdk#707) |
| `externalsecret.yaml` | `Secret/litellm` (master key) and `Secret/litellm-client-keys` (one file per client) |
| `networkpolicy.yaml` | default deny; in: memory-worker-extract, Prometheus, blackbox, runner pods, cloudflared (public path); out: CoreDNS, the A9 on 8081-8082 and 8084-8085, data-hub on 8082 only |

URL for clients: `http://litellm.inference.svc:4000/v1`. Public path for Cloudflare OS only (olympus-os W3):
`https://llm.nwlnexus.io/v1`, a cloudflared tunnel rule straight to Service `litellm` behind the Access application
`litellm` (olympus-infra `roles/cloudflare-access`), which admits only the service token `cloudflare-os-llm` (no human
policy). A caller needs both the Access headers and its LiteLLM key.

## Routing, retries, timeouts

- Fallback (`router_settings.fallbacks`): only `coder-light` has one (A9 group, then `coder-light-datahub`, then the
  error). The other aliases fail straight to the client; the memory worker retries a failed extract job itself.
- One immediate retry on the same deployment for connection errors and 5xx (llama-server answers 503 while it
  loads, 3-7 s after a restart); no retry on timeouts. A refused A9 costs about 2.5 s before data-hub answers (coder-light)
  (measured locally with this image and config).
- Timeouts: A9 300 s, data-hub 210 s (coder-light fallback only); memory-extract has no fallback, so its 300 s is
  below the worker's 540 s (`MEMORY_EXTRACT_TIMEOUT_SECONDS`) and LiteLLM always answers before the worker gives up (#591). A9 p50 11.6 s / p95 16 s per golden episode (#530).
- Readiness is `/health/readiness` and liveness `/health/liveliness`: neither calls a backend, so a backend
  outage never empties the Service. `/health` calls every model and is not used as a probe.

## Per-client keys

`custom_auth.py` maps the presented bearer key to a client by comparing it with the files in
`/etc/litellm/client-keys` (file name = client) and checks the requested alias against
`LITELLM_CLIENT_SCOPES` (`litellm.yaml`). Unknown key: 401. Alias or route outside the client's scope: 403.
Only inference routes and the model list are open; no admin, UI or key management (there is no database).
Metrics identify the client as `api_key_alias`. A key rotated in 1Password is picked up after the ESO refresh
(1 h, or `kubectl annotate externalsecret ... force-sync=$(date +%s)`) without a restart.

**Keys:** 1Password item `litellm-cluster` (vault Dev): `master-key` (Secret `litellm`) and `memory-workers-key`
(file `memory-workers`; the same field feeds `../memory/workers/externalsecret.yaml`); `executor-key` (#642, added by the
owner; ExternalSecret `litellm-executor-key` -> Secret `litellm-executor-key`, mounted as file `executor` through a projected
volume with `optional: true`, kept apart so a missing field never affects the other two ExternalSecrets). Limits for the
executor (`LITELLM_CLIENT_LIMITS`): 60 requests/min and 3 parallel requests per replica.
`monitor-key` (#649, the blackbox `/v1/models` probe): client `monitor`, ExternalSecret `litellm-monitor-key` (a second copy in ns `observability`,
`../observability/litellm-monitor-externalsecret.yaml`, is mounted into the blackbox exporter). `LITELLM_CLIENT_ROUTES` limits `monitor` to
`/v1/models` and `/models`; its scope lists the four aliases so the list is complete, but it cannot run inference.
`knowledge-key` (#852): client `knowledge`, the code-knowledge pack job on the `olympus-knowledge` runner (scope
`coder-heavy` only, 30 requests/min and 1 parallel per replica); ExternalSecret `litellm-knowledge-key`, optional in the
projected volume like the executor key. The job reads the same value from `CI/litellm-knowledge` field `credential`.
`cloudflare-os-key` (olympus-os W3): client `cloudflare-os`, Cloudflare OS at os.nwlnexus.io through `https://llm.nwlnexus.io`
(scope `tier-light` and `tier-medium` only: `tier-heavy` shares the coder-heavy process with the knowledge job; 60
requests/min and 3 parallel per replica, like the executor); ExternalSecret `litellm-cloudflare-os-key`, optional in the
projected volume. The owner pastes the same value into the model's API token in Cloudflare OS.

Who may call LiteLLM (ingress 4000): memory workers (`memory`), Prometheus and blackbox (`observability`), `olympus-kvm`
runner pods (`arc-runners`, label `olympus.io/ci-kvm`; executor scope `coder-*` and `tier-*` only), `olympus-knowledge`
runner pods (`arc-runners`, label `olympus.io/ci-knowledge`; scope `coder-heavy` only, #852), the cloudflared pods
(`cloudflared`, label `app: cloudflared`; the public path above, olympus-os W3; scope by key: `cloudflare-os`).
For a rotation, add a file `<client>.<suffix>` (for example `memory-workers.previous`) to the Secret: `custom_auth.py`
accepts it as a second key of the same client until it is removed.

## Metrics and alerts

Scraped by the dedicated job `inference-litellm` (`../observability/prometheus-helmrelease.yaml`), which drops
`hashed_api_key` (LiteLLM writes the raw presented key into it when it refuses a request), `client_ip` and
`user_agent`. Probes: job `blackbox-inference-http` (LiteLLM readiness, A9 `:8081`/`:8082`/`:8084`/`:8085` `/health`); data-hub
backends are probed by `blackbox-datahub-http` (only the 7B on `:8082`, the coder-light fallback). Alerts (group `inference`, tests in
`../observability/tests/inference-alerts.test.yaml`): `LiteLLMDown`, `InferenceBackendDown` (coder-light, has a fallback),
`InferenceBackendDownNoFallback` (every other A9 backend), `InferenceAllBackendsDown` (coder-light on both hosts), `LiteLLMFailoverActive`, `LiteLLMFallbackFailed`, `LiteLLMHighErrorRate`,
`LiteLLMModelListEmpty` (job `blackbox-litellm-models`, blackbox module `litellm_models`: authenticated `GET /v1/models` answers 200 but the body lacks one of
the four aliases; **when you add or rename an alias, update the regex list in `../observability/blackbox-exporter-helmrelease.yaml` and the `monitor` scope in `litellm.yaml`**)
and `LiteLLMModelsProbeFailing` (the same probe gets a non-200 or no answer, e.g. 401 for a missing key).

Failover is visible as `litellm_deployment_successful_fallbacks_total{requested_model, fallback_model}` and
`litellm_deployment_failure_responses_total{model_id, exception_class}`, and on the backends as
`llamacpp:requests_processing` moving from the A9 to data-hub.

## Verify

```sh
kubectl -n inference get pods -o wide            # 2/2 Running, on two different nodes
kubectl -n inference logs deploy/litellm | grep -m1 "Uvicorn running"
# from a memory worker pod (the only client the NetworkPolicy admits):
kubectl -n memory exec deploy/memory-worker-extract -- python -c \
  'import urllib.request;print(urllib.request.urlopen("http://litellm.inference.svc:4000/health/readiness").read())'
```

Roll back: remove `flux-kustomizations/inference.yaml` from `../kustomization.yaml` (prune deletes the
namespace's objects); clients still on the data-hub URL are unaffected.
