# memory — data stores for the memory platform

Namespace `memory`. Implements nwlnexus/olympus-sdk#449 (epic #444, spec sections D3, D4
and 5.2). This directory holds the **store** (Postgres) and the schema (migrations 0001-0018, see below); the
gateway (#450, see `gateway/README.md`; deployed by its own Flux Kustomization), workers (#453, see
`workers/README.md`) and the CPU embedding service (olympus-sdk#529, see `embedder/README.md`) have their
own manifests and Flux Kustomizations.

| Object | What |
|---|---|
| `Cluster/memory-pg` | The database: CloudNativePG, 2 instances (Postgres 16 + pgvector, image pinned by digest), synchronous replication, 20Gi `local-path-retain` each. See "CloudNativePG" below |
| `Service/postgres` | ClusterIP, port 5432, selects the `memory-pg` primary. The host every client uses. Nothing exposes it outside the cluster |
| `StatefulSet/postgres` | Retired by the cutover (olympus-sdk#1271): `replicas: 0`, 50Gi `qnap-iscsi` PVC `data-postgres-0` kept for the rollback window. `postgres-headless` is its identity |
| `Job/memory-migrate` + `migrations/` | Versioned, idempotent SQL applied in order, ledger in `memory.schema_migrations` |
| `CronJob/postgres-backup` | Nightly 03:00 UTC to PVC `memory-backups` (10Gi, `qnap-nfs`), 14 kept |
| `ExternalSecret/memory-stores` | Credentials from 1Password |
| `NetworkPolicy` | Default deny ingress; Postgres reachable from this namespace and the blackbox-exporter only |

FalkorDB (the Graphiti graph store) was removed under olympus-sdk#456: Graphiti was dropped on
2026-10-21 and the graph, when it ships, lives in Postgres (gateway design §3.6). Its final RDB
dumps stay in `memory-backups` under `falkordb/`; the PVC `data-falkordb-0` was not created from
git (StatefulSet volumeClaimTemplate) and is deleted by hand (#456).

Scheduling (owner decision 2026-11-01, olympus-sdk#707; until then every memory workload was
pinned to the agent-services onodes, olympus-sdk#567):

- **Spread across the cluster, the arm64 Mac VMs included:** the gateway, both workers and the
  knowledge indexer. No nodeSelector; they tolerate `olympus.io/role=agent-services` (so
  onode-0636e4/062caa stay usable) and `olympus.io/arch=arm64` (their images are multi-arch
  indexes). Pods reach the tailnet (LiteLLM's backends) through the node's own tailscaled, and every
  node, the Mac VMs included, is `tag:k8s` on the tailnet.
- **The backup CronJob spreads too, the Mac VMs included:** its `memory-backups` PVC is qnap-nfs, and the
  VMs have had the NFS client (nfs-common, node-prereqs) since olympus-infra#128.
- **Still pinned** (nodeSelector `olympus.io/role: agent-services` plus the toleration): the embedder
  (amd64-only image).
- **Postgres (`memory-pg`):** amd64 only, one instance per node, the agent-services onodes preferred. Each
  instance stays with its node's disk; the `postgres` Service follows the primary.
`Job/memory-migrate` is not pinned: it is a short-lived client, and changing its template would
force a re-run.

## Prerequisite: the 1Password item

The ExternalSecret reads a **new** item in vault **Dev**:

- item name: `memory-stores`
- fields: `postgres-password`, `gateway-db-password`,
  `worker-db-password` (concealed; generate each with `openssl rand -hex 24`). The last two
  are the passwords of the Postgres roles `memory_gateway` and `memory_worker` (migration
  0004); the store itself only needs the first. (`falkordb-password` is no longer read and
  can be deleted from the item.)

Create it before the PR is merged. Until it exists the Secret `memory-stores` does not,
the StatefulSet waits in `CreateContainerConfigError`, and the `memory` Flux Kustomization
stays not-Ready (nothing depends on it).

To rotate the `postgres` superuser password: change the 1Password field and wait for the ExternalSecrets
`memory-stores` and `memory-pg-superuser` to refresh (or force-sync both). CloudNativePG applies the new
password from `memory-pg-superuser` itself; the migrate Job and the backup CronJob read the same field from
`memory-stores`. (The retired StatefulSet read `POSTGRES_PASSWORD` only when it initialised an empty data
directory.)

## Adding a migration

Migrations are plain SQL files in `migrations/`, named `NNNN_short_description.sql`
(zero-padded, next free number), applied in filename order by `Job/memory-migrate`.

1. Create `migrations/<next number>_<what>.sql` (the next free number is `0019`). It must be **idempotent** (`CREATE ... IF NOT EXISTS`,
   `ADD COLUMN IF NOT EXISTS`, `DO $$ ... $$` guards), because it is run once per database but
   may be replayed by hand or after a restore. Do not put `BEGIN`/`COMMIT` in it: the runner
   wraps each file and its ledger row in one transaction, so a failing file leaves nothing behind.
   Statements that cannot run in a transaction (`CREATE INDEX CONCURRENTLY`) need their own
   mechanism; raise it in the PR.
2. Add the file to the `memory-migrations` generator in `kustomization.yaml` (kustomize does not
   glob). The ConfigMap name carries a content hash, so the Job's pod template changes and
   Flux recreates the Job (`kustomize.toolkit.fluxcd.io/force: enabled`), which re-runs the
   runner. Already-applied versions are skipped.
3. **Never edit an applied migration.** The runner stores each file's sha256 in
   `memory.schema_migrations` and fails the Job if an applied file has changed. Fix forward
   with a new file.

Inspect state: `kubectl -n memory logs job/memory-migrate` and
`kubectl -n memory exec postgres-0 -- psql -U postgres -d memory -c 'SELECT * FROM memory.schema_migrations ORDER BY version'`.

The Job connects as the `postgres` superuser.

### Migrations 0001-0004

| File | What |
|---|---|
| `0001_init.sql` | `vector` extension, schema `memory`, the ledger `memory.schema_migrations` |
| `0002_core.sql` | `client`, `episode`, `fact`, `fact_revision`, `fact_embedding` (vector(768), HNSW), `import_ledger`, `audit_log`, `touch_updated_at()` |
| `0003_queue_and_graph.sql` | `capture_queue` (the durable job queue), `fact_graph_episode`, and the Postgres mirror of the Graphiti graph (`entity`, `entity_edge`, `fact_entity`) |
| `0004_roles.sql` | least-privilege login roles `memory_gateway` and `memory_worker` with their grants (no password in SQL) |

0002-0004 are copied verbatim from the approved contract,
[`docs/superpowers/specs/2026-10-21-memory-gateway-contract-design.md`](https://github.com/nwlnexus/olympus-sdk/blob/main/docs/superpowers/specs/2026-10-21-memory-gateway-contract-design.md)
section 3 in olympus-sdk (epic #444, issue #450). That document is the authority for the
tables, the roles' privileges and the queue semantics; do not edit these files, add a new
migration instead. The gateway and the workers connect as `memory_gateway` / `memory_worker`,
never as `postgres`.

### Migrations 0005 and 0011: the Postgres graph

| File | What |
|---|---|
| `0005_postgres_graph.sql` | the knowledge graph in Postgres only (olympus-sdk#513, design §3.6 and §14): `memory.graph_norm()`, `graph_predicate` (the relation vocabulary), `entity_alias`, entity name embeddings, literal objects / polarity / `invalidated_by` / constraints on `entity_edge`, per-fact graph state, `supersession_suggestion`, `worker_pause`, the `graph_detach_fact()` and `graph_merge_entities()` functions (SECURITY DEFINER) and the grants for `memory_gateway` / `memory_worker` |
| `0011_audit_actions_union.sql` | restores the full audit action list (0005 and 0009 each replace `audit_log_action_check`; on a fresh database 0009 runs after 0005) |

0005 is the block of design §3.6 with one deviation: its audit action list also carries `suggest_closed`, which 0009 added after
the design was written (without it 0005 fails on the existing `suggest_closed` audit rows). The graph files are 0005 and 0011
because 0010 was taken by the extractor provenance (olympus-sdk#672) while this was in review; `0006` was kept for the
cleanup (§14.10 step 4, below).

### Migrations 0007 to 0010

| File | What |
|---|---|
| `0007_knowledge.sql` | `knowledge_page`, the curated wiki index (olympus-sdk#563) |
| `0008_capture_key_per_client.sql` | transcript-capture idempotency key `(session_id, seq)` becomes `(client_id, session_id, seq)`: new unique index `episode_client_session_seq_uq`, drops `episode_session_seq_uq` (olympus-sdk#503) |
| `0009_closure_suggestion.sql` | `fact.possibly_closed_by` (the fact that probably finished a to-do; session start shows it as "possibly done") and the audit action `suggest_closed` (olympus-sdk#726). Apply before the gateway/workers images that use it |
| `0010_fact_extract_provenance.sql` | `fact.extract_model` and `fact.extract_prompt_version` (both set by the extract worker, both NULL otherwise; olympus-sdk#672). Apply before the gateway/workers images that use them |

### Migration 0012: usage-labelled recall evaluation

| File | What |
|---|---|
| `0012_recall_usage.sql` | `recall_injection` (one row per rendering recall showed a model: surface, session id, client, project, sha256 of the query) and `recall_injection_fact` (fact id, rank, `used`, `used_via`) for the live hit-rate / MRR evaluation (olympus-sdk#666). Ids and flags only, no text. The gateway writes it best-effort, so the order against the gateway image does not matter |

### Migration 0013: graph function repairs (R1 review)

| File | What |
|---|---|
| `0013_graph_detach_repair.sql` | `CREATE OR REPLACE` of `graph_detach_fact` and `graph_merge_entities` (same signatures and grants) plus the helper `graph_repair_invalidated`, from the independent review olympus-sdk#518: a forget no longer aborts with 23505 when it revives an edge whose dying twin is still present (the dead edges are deleted first); a revived edge is never re-pointed to a statement of its own fact, and it invalidates the older current statements it contradicts; a self-edge dropped by a merge has the edges it had invalidated repaired instead of left invalid for ever. No table change; order against the gateway and worker images does not matter |

### Migrations 0006 and 0014: graph phase C (olympus-sdk#519)

| File | What |
|---|---|
| `0006_graph_cleanup.sql` | removes what 0005 left inert (design §14.10 step 4, task P2): legacy `graph_forget` jobs (the graph of a still-forgotten fact is detached first through `graph_detach_fact`, as the old drain did), the stage `graph_forget` from the `capture_queue` stage and target CHECKs, `fact_graph_episode`, and `entity_name_lower_idx`. On the cluster it runs after 0013 (the runner skips applied versions and applies the rest in lexical order); on a fresh database between 0005 and 0007. Apply only after the gateway and worker images of olympus-gitops#230 (no `graph_forget`, purge without `fact_graph_episode`) are live |
| `0014_graph_retry_failed_audit.sql` | the audit action `graph_retry_failed` of `memory-admin graph retry-failed` (one row per fact): 0011's list plus the new action. Not in 0006, because on a fresh database 0011 runs after 0006 and re-asserts the list; 0013 does not touch the list |

### Migration 0017: supersession noise (olympus-sdk#967)

| File | What |
|---|---|
| `0017_graph_supersession_noise.sql` | `CREATE OR REPLACE` of `graph_repair_invalidated` and `graph_merge_entities` of 0015 (same signatures and grants) plus the internal helper `graph_single_valued_target`: only the lifecycle values of `HAS_STATUS` (live, retired, read-only, decommissioned, dropped, not built) take part in its single-valued rule, so an older free-text status neither invalidates nor is invalidated; a merge proposes no suggestion whose older fact is an `event` or has a `valid_to` in the past, and at most one per invalidated edge (the most recent older fact that can still be superseded against the most recent live newer fact). Edges are invalidated as before. Functions only, `lock_timeout` 5 s: safe while the gateway and workers write; order against the images does not matter (the workers image of olympus-sdk#967 applies the same rules on its side and needs no new column or function) |

### Migration 0016: knowledge source (olympus-sdk#853)

| File | What |
|---|---|
| `0016_knowledge_source.sql` | adds `memory.knowledge_page.source` (default `wiki`) so the generated code pages (olympus-knowledge `repos/<repo>/pages/*.md`) sit next to the curated wiki; replaces the path CHECK with one that ties the source to the path prefix; no grant changes (the table-level grants of 0007 cover the column) |

### Migration 0015: graph forget and merge hardening (olympus-sdk#804, #807)

| File | What |
|---|---|
| `0015_graph_forget_hardening.sql` | `CREATE OR REPLACE` of the three graph functions of 0013 (same signatures and grants) plus the internal helper `graph_neutral_sentence`: a shared edge that loses a forgotten fact gets the neutral sentence `source RELATION target` instead of keeping that fact's wording (and a rename in the same forget re-renders neutral sentences with the new name); the gateway role may detach only a forgotten fact; a merge applies the §14.5 conflict rule to the kept entity's current statements (newest wins, suggestions for the live facts); a fold keeps the newer sentence. Functions only, `lock_timeout` 5 s: safe while the gateway and workers write; order against the images does not matter |

### Migration 0018: supersession judge (olympus-sdk#968)

| File | What |
|---|---|
| `0018_supersession_judge.sql` | the judge's verdict on `memory.supersession_suggestion`: `judge_verdict` (`accept`, `reject`, `unsure`, `error`), `judge_reason` (at most 500 characters), `judge_model`, `judged_at`, written together; a partial index on the pending suggestions without a verdict; the client row `internal:judge` (kind `internal`, no scopes), which its decisions and audit rows carry. No grant changes (the table-level grants of 0004 and 0005 cover the columns). Apply before the worker and gateway images that use it. Independent of 0017 (graph functions only) |

### Role passwords

Migration 0004 creates the two roles with `LOGIN` but no password, so until the password step
has run they cannot authenticate. After the migration loop the same Job sets both passwords
from the Secret `memory-stores` (keys `gateway-db-password` and `worker-db-password`, from the
1Password item of the same name):

- Each password goes to `psql` through its **environment** and is read by a `\set` backtick
  (`printf %s "$DB_PW"`), then substituted with `ALTER ROLE :"role" PASSWORD :'pw'`. It is on
  no command line (so not in the process list), not in a SQL file, not in the ConfigMap, and
  never echoed; the Job only logs `password set for role <name>`. The session also sets
  `log_min_duration_statement = -1` and `log_min_error_statement = panic` so the statement
  cannot reach the server log.
- The step is idempotent (`ALTER ROLE ... PASSWORD` can be repeated) and runs on every Job run,
  including runs where every migration was skipped. An empty value fails the Job.
- **Merging before the 1Password fields exist is safe but leaves the Job pending.** The
  ExternalSecret then fails to sync (`SecretSyncedError`; the Secret keeps its existing keys),
  the Job's `secretKeyRef` for the new keys cannot be resolved, and the Job pod sits in
  `CreateContainerConfigError` (`kubectl -n memory describe pod -l app.kubernetes.io/name=memory-migrate`
  says `couldn't find key gateway-db-password`). It does not crash-loop and does not consume
  `backoffLimit`; the new env vars are deliberately **not** `optional: true` (fail closed: an
  optional reference would start the Job with empty passwords, which it rejects, burning
  `backoffLimit` and ending Failed, which only a spec change could retry). Migrations 0002-0004
  are not applied during the wait either, because the container does not start. Once the fields
  exist, the next ExternalSecret refresh (hourly, or
  `kubectl -n memory annotate externalsecret memory-stores force-sync=$(date +%s) --overwrite`)
  creates the keys and the kubelet starts the pod by itself. The stores are unaffected; the
  `memory` Kustomization only health-checks the Cluster `memory-pg`.
- **Rotating a role password:** change the 1Password field, wait for the Secret to refresh,
  then re-run the Job (`kubectl -n memory delete job memory-migrate`, then
  `flux reconcile kustomization memory -n flux-system`). Running pods that use the old password
  keep working until they reconnect; restart them afterwards.
- To log in as a role from inside the cluster, for example to test grants:
  `kubectl -n memory exec -it "$(kubectl -n memory get pod -l cnpg.io/cluster=memory-pg,cnpg.io/instanceRole=primary -o name)" -c postgres -- psql -h postgres -U memory_gateway -d memory`
  (`-h postgres` forces TCP password authentication; type the password at the prompt rather
  than putting it on a command line).

## Backups

The CronJob writes to the `memory-backups` PVC (`qnap-nfs`), in `postgres/`, keeping the
newest 14 files. `falkordb/` and `retired-456/` hold the final exports of FalkorDB, OpenMemory
(qdrant snapshot, SQLite registry) and Moneta (D1 SQL) from olympus-sdk#456; nothing rotates them. Files are written under a dot-prefixed temp
name, verified, then renamed; retention runs only after a verified write. The PVC carries
`kustomize.toolkit.fluxcd.io/prune: disabled` because the `qnap-nfs` class has
`reclaimPolicy: Delete` / `archiveOnDelete: false` (deleting the PVC deletes every backup).

Run one on demand: `kubectl -n memory create job --from=cronjob/postgres-backup pg-backup-manual`.

- **Postgres:** `pg_dump --format=custom` of database `memory` to `postgres/memory-<UTC>.dump`.

### Restore Postgres

List the dumps, then restore one with a throwaway Job (restricted-compliant, mounts the backup
PVC read-only). `--clean --if-exists` drops and recreates the objects in the dump inside the
existing `memory` database; stop writers (gateway/workers) first.

```sh
kubectl -n memory run pg-restore --rm -i --restart=Never \
  --image=pgvector/pgvector:pg16@sha256:7b822b0aac60967beb1ea5e576b8602c94c300a157d187f385ae3e0da199b90a \
  --overrides='{
    "spec": {
      "securityContext": {"runAsNonRoot": true, "runAsUser": 999, "runAsGroup": 999,
                          "seccompProfile": {"type": "RuntimeDefault"}},
      "volumes": [{"name": "backup", "persistentVolumeClaim": {"claimName": "memory-backups", "readOnly": true}}],
      "containers": [{
        "name": "pg-restore", "image": "pgvector/pgvector:pg16@sha256:7b822b0aac60967beb1ea5e576b8602c94c300a157d187f385ae3e0da199b90a",
        "stdin": true, "tty": false,
        "command": ["/bin/sh", "-c", "ls -1 /backup/postgres/; pg_restore --clean --if-exists --no-owner -h postgres -U postgres -d memory \"/backup/postgres/$DUMP\""],
        "env": [{"name": "DUMP", "value": "memory-YYYYMMDDTHHMMSSZ.dump"},
                {"name": "PGPASSWORD", "valueFrom": {"secretKeyRef": {"name": "memory-stores", "key": "postgres-password"}}}],
        "securityContext": {"allowPrivilegeEscalation": false, "capabilities": {"drop": ["ALL"]}},
        "volumeMounts": [{"name": "backup", "mountPath": "/backup", "readOnly": true}]
      }]
    }
  }'
```

Replace `DUMP` with a file from the listing. To rebuild into an empty cluster instead: let the
`memory` Kustomization create the stores and run `memory-migrate` first (creates the extension
and schema), then run the same restore.

## Growing a volume

`memory-pg` is on `local-path-retain`: a directory on the node's root disk. The size in the claim (20Gi) is
not enforced and cannot be expanded; the real limit is the node's free disk (more than 230 GB on the
agent-services onodes at the cutover). kubelet reports no volume stats for these claims, so
`MemoryStorePVCFillingUp` does not see them. `MemoryPgDatabaseLarge` warns when the databases pass 14Gi
(`cnpg_pg_database_size_bytes`, scrape job `cnpg-memory`), alongside the other `MemoryPg*` alerts
(instances ready, replication lag, synchronous standby) in `../observability/prometheus-helmrelease.yaml`.

The retired `data-postgres-0` (`qnap-iscsi`, expansion allowed, `reclaimPolicy: Retain`) is kept unchanged
until it is deleted after the rollback window.

## CloudNativePG (replication, olympus-sdk#1271)

The memory database is the two-instance CloudNativePG Cluster `memory-pg` (design: olympus-sdk
`docs/plans/2026-12-12-1271-replication-design.md`; cutover runbook: olympus-sdk
`docs/runbooks/2026-12-1271-postgres-cutover.md`). It was created by a `monolith` import (pg_dump and
pg_restore) from the StatefulSet with the writers stopped.

| Object | What |
|---|---|
| `Cluster/memory-pg` | 2 instances, synchronous replication when both are healthy (`dataDurability: preferred`), 20Gi `local-path-retain` each, amd64, one per node. CNPG also creates `memory-pg-rw`, `-ro` and `-r` Services; clients use `postgres` |
| `Service/postgres` | Selector `cnpg.io/cluster: memory-pg`, `cnpg.io/instanceRole: primary` (postgres.yaml) |
| `ExternalSecret/memory-pg-superuser` | `kubernetes.io/basic-auth` superuser Secret for CNPG, from the same `memory-stores` / `postgres-password` field |
| `NetworkPolicy/allow-cnpg-ingress` | CNPG instance pods: 5432 from this namespace and the blackbox-exporter, 8000 from the operator, 9187 (metrics) from Prometheus |
| `StatefulSet/postgres`, `postgres-headless`, `allow-store-ingress` | Retired; kept at 0 replicas with the claim `data-postgres-0` for 14 days (rollback), then removed in P5 |

The operator and the StorageClass `local-path-retain` (node-local disk, reclaim Retain) are in
`../cnpg-system/`. Egress from the gateway and workers admits the `memory-pg` instances
(`cnpg.io/cluster: memory-pg`).

Useful reads: `kubectl -n memory get cluster memory-pg` (instances, ready, primary),
`kubectl -n memory get pods -l cnpg.io/cluster=memory-pg -L cnpg.io/instanceRole`,
`kubectl -n memory get endpointslices -l kubernetes.io/service-name=postgres` (one address, the primary).

**Backups.** The nightly `postgres-backup` CronJob is unchanged: it dumps through the `postgres` Service, so it
reads the current primary. That dump on the QNAP is the only copy off the nodes (no WAL archiving).

**Prune guard.** `kustomization.yaml` annotates every CNPG `Cluster` with
`kustomize.toolkit.fluxcd.io/prune: disabled`: removing one from git does not delete it. To delete a
Cluster, remove it from git, then `kubectl -n memory delete cluster <name>`. Its claims go with it, but
the PVs stay (`Released`, reclaim Retain) with the data in a directory on each node's disk; delete the
PV and that directory by hand once the data is no longer wanted.

## Network

Default-deny ingress for the namespace. Postgres (the `memory-pg` instances) accepts connections from pods in
`memory` and from the blackbox-exporter pod in `observability`. Egress is unrestricted. Note
that default-deny also covers future pods here: the gateway (#450) has its own allow rules in
`gateway/networkpolicy.yaml` (Tailscale proxy and blackbox exporter to 8080, Prometheus to 9090);
the store's rule already admits the gateway pods.

## Monitoring

The cluster runs the community `prometheus` chart without the Prometheus operator, so
ServiceMonitor/PrometheusRule objects would be inert. Instead
`../observability/prometheus-helmrelease.yaml` has a `blackbox-memory-tcp` scrape job
(tcp_connect to `postgres.memory.svc:5432` through the
blackbox-exporter) and a `memory` rule group: `MemoryStoreDown`, `MemoryStorePVCFillingUp`,
`MemoryBackupStale`, plus the gateway's `blackbox-memory-http` probe (`/readyz`) and the queue/capture/gateway
alerts of the design (section 9). The gateway's own metrics (:9090) are scraped by the default `kubernetes-pods`
job through the `prometheus.io/*` pod annotations. Rules are unit-tested:
`python3 ../observability/tests/check_prometheus.py` (promtool and PyYAML required).

The knowledge indexer (olympus-sdk#563, `gateway/knowledge-indexer-cronjob.yaml`) is watched the same way, without a
ServiceMonitor: `MemoryKnowledgeIndexerFailing` (kube-state-metrics: the latest scheduled run has not succeeded for
2h) and `MemoryKnowledgeIndexStale` (the gateway's `memory_knowledge_last_indexed_timestamp_seconds`, older than
36h or never). `MemoryBackupStale` covers the two backup CronJobs only.

The forget purge (olympus-sdk#734, `gateway/purge-cronjob.yaml`, daily 04:17 UTC, role `memory_worker` through
Secret `memory-purge`) erases what `forget` only hides: after the 7-day retention window it blanks the fact or
episode text, deletes the fact's revisions, embedding and links, and prunes done queue rows. Watched by
`MemoryPurgeStale` (no successful run for 48h, from the kube-state-metrics CronJob series). The real bound for a
forgotten memory: hidden at once, erased from the database after 7 days, gone from the 14 nightly backups 14 days
after that.
