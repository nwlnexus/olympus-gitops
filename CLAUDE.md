# olympus-gitops

Part of **olympus-suite**. Suite-wide rules and the repo map come from the `olympus-suite` plugin (olympus-private marketplace); this file holds only this repo's own rules.

Flux CD manifests for the single gitops-managed cluster (`compute-hub`). Flux syncs `./clusters/olympus`. `AGENTS.md` is the reference (topology, app layout, secrets, cert and ingress patterns, Flux and k3s upgrade rules); read it before changing manifests.

## Commands

- `kubectl --context compute-hub get nodes` and `flux get kustomizations` read live state.
- `python3 -m yamllint -c .yamllint.yaml clusters .github` is the lint CI runs.
- `flux reconcile kustomization <name> --with-source` forces a sync after a merge.

## Invariants

- Changes go by PR, merged via the `automerge` label once green; Flux reconciles on merge.
- Never remove `flux-system` from the root kustomization (prune would delete Flux).
- k3s versions change only through system-upgrade-controller Plans: pin an exact `version:`, never `channel`, never `drain`.
- Secrets come from ExternalSecrets; never commit secret values, addresses or 1Password paths. Those live in the private suite reference in olympus-sdk (`docs/reference/suite-private-reference.md`).
- `data-hub` is a host, not a cluster. This repo has no GitNexus index on purpose.
