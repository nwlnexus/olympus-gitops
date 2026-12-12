# olympus-os W3: LiteLLM client `cloudflare-os` and the public path

Part of the olympus-os plan (repository `nwlnexus/olympus-os`, plan `docs/plans/2026-12-12-w3-models.md`
there). Cloudflare OS on `os.nwlnexus.io` gets the cluster's local models through `https://llm.nwlnexus.io/v1`.
The cluster LiteLLM stays local only (no cloud tier); Anthropic goes through AI Gateway in olympus-os.

| Task | Model | Why |
| --- | --- | --- |
| Client, ExternalSecret, NetworkPolicy, README | opus | Small change copying the executor/knowledge client pattern |

## Steps

1. Client `cloudflare-os` in `inference/litellm.yaml`: scope `tier-light` and `tier-medium` only (owner decision
   2026-12-12: no `tier-heavy`, which shares the coder-heavy process with the knowledge job), limits 60 rpm and
   3 parallel per replica, like the executor.
2. Its key from 1Password `Dev/litellm-cluster` field `cloudflare-os-key` through its own ExternalSecret
   `litellm-cloudflare-os-key`, mounted `optional: true` in the projected key volume, so a missing field affects
   no other client.
3. `inference/networkpolicy.yaml`: ingress 4000 from the cloudflared pods (ns `cloudflared`, `app: cloudflared`).
4. README: the client, the key, the public path and who may call.

## Not here

* The tunnel hostname rule and its CNAME: the tunnel is remotely managed (`cloudflared/configmap.yaml`); the rule
  `llm.nwlnexus.io -> http://litellm.inference.svc.cluster.local:4000` comes from olympus-infra
  `roles/cloudflare-access` together with the Access application, as for memory.
* Monitor scope and probe lists: unchanged. The README asks for that only when an alias is added or renamed.

## Owner steps

* Add the field `cloudflare-os-key` (a random key) to `Dev/litellm-cluster`. ESO syncs within an hour.

## Done when (W3)

LiteLLM metrics show `api_key_alias="cloudflare-os"` after a Cloudflare OS chat on `tier-light`.
