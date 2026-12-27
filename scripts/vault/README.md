# Backend DB password rotation (GPU-446)

Targets: `backend_auth` (operator login) and `backend_ro` (data reads), PostgreSQL
`gpuf_data`, primary VIP `172.30.0.49:5432`. Vault CE Database secrets engine
`database-backend/`, static roles `backend-operator-db` and `backend-db`, password
rotation period **604800 seconds (7 days)**. This rotates existing passwords;
it does not issue short-lived database accounts or make credentials expire at TTL.

`backend-rotation.sql` creates a dedicated manager with no superuser, CREATEROLE,
CREATEDB, replication or data-reader privileges. A SECURITY DEFINER function,
owned by postgres, can change ONLY the passwords of the two allowlisted roles.
The function quotes identifiers/literals, pins its search path and denies PUBLIC
execution. Other application grants and schemas are unchanged. A 40-character
alphanumeric Vault password policy keeps the SQL template and URI safe.

## Preconditions and rollout order

1. Review/merge the IaC and Gitops PRs to main. Do not manually sync the two Vault
   Argo applications before the coordinated migration. They remain manual-sync;
   changing kinds without orphaning the old resource could delete a Secret.
2. Use an approved operator machine with Python 3, `paramiko`, `PyYAML`, local
   `kubectl`, known SSH host keys, and checkouts of both repositories. The Vault
   VM needs Vault CLI login and the public CA `~/vault-ca.crt`. DB SSH requires
   sudo on the current primary; never copy private keys to servers.
3. Preserve both original Vault KV versions until the rollback window closes.
   Credentials are read in memory and never printed or written to Git. Recovery
   state is mode 0600 and contains manifests/policies/KV version numbers only.
4. `check-current` launches a small temporary PostgreSQL client Pod on the
   management cluster. It checks KV=Secret, actual authenticated DB reads and
   server-side dry-run of the candidate VDS manifests. No GPU or DB writes.

```sh
python3 scripts/vault/migrate_backend_rotation.py --mode check-current \
  --gitops /path/to/Gitops --state /secure/gpu446-state.json
```

5. The user approved a first stage on db1 ONLY on 2026-12-27. For that stage:

```sh
python3 scripts/vault/migrate_backend_rotation.py --mode migrate --single-primary \
  --gitops /path/to/Gitops --state /secure/gpu446-state.json
```

This snapshots old state; installs the manager function; adds only TLS/SCRAM HBA
rules for `vault_backend_rotator` from Vault .81/.82/.83; reloads Patroni without
restarting PostgreSQL; orphans the two old VSS resources; creates the Vault static
roles (this immediately rotates the real DB passwords); applies the two VDS
resources; waits for exact Secret equality; restarts Backend and verifies data
reads plus rejection of both old passwords. Account names, DB/VIP/options and
data permissions stay the same. A short authentication gap during initial
handover or subsequent rotations is possible with the current env-var consumers.

6. The two VDS resources use `allowStaticCreds: true` and
   `rolloutRestartTargets: Deployment/backend`. For static DB roles VSO schedules
   its next fetch from Vault's rotation TTL; `refreshAfter:30s` is not a promise
   of polling static-role passwords every 30 seconds. Vault CE has no instant
   event subscriptions. Verify a native scheduled rotation with a temporary
   120-second test period, then restore 604800 seconds in a finally block:

```sh
python3 scripts/vault/migrate_backend_rotation.py --mode scheduled-test \
  --gitops /path/to/Gitops --state /secure/gpu446-state.json
```

Both roles are accelerated together. After the baseline synchronizes, no forced
rotation or VDS edits occur during the measured cycle. The test observes Vault's
native scheduler change both passwords, Secret synchronization, automatic VSO
rollout and old-password rejection, then returns to seven days. It does not
claim seven days of elapsed operation. For a separate manual emergency rotation:

```sh
python3 scripts/vault/migrate_backend_rotation.py --mode rotate-test --target backend-db \
  --gitops /path/to/Gitops --state /secure/gpu446-state.json
python3 scripts/vault/migrate_backend_rotation.py --mode rotate-test --target backend-operator-db \
  --gitops /path/to/Gitops --state /secure/gpu446-state.json
```

Manual early rotations explicitly resync the VDS (a temporary refreshAfter spec
change, restored afterward), because the TTL-derived next read would otherwise
still be in the future. Both test paths require a Backend generation change,
exact Secret data, new DB authentication, old-password rejection and a healthy
rollout. Only scheduled-test proves automatic detection of a scheduled change.
Both syncs can independently restart Backend; overlapping rotations can trigger
more than one rollout. Changes to the VSO restart annotation are ignored by the
Backend Argo application, preventing self-heal from undoing the restart.

7. Log out of the old browser session, sign in again at `https://devoops.site/login`,
   and verify the operator page. Verify data reads as `backend_ro`. No raw
   passwords, tokens, cookies or DSNs belong in Slack, PRs, evidence or logs.

## Recovery

```sh
python3 scripts/vault/migrate_backend_rotation.py --mode rollback \
  --gitops /path/to/Gitops --state /secure/gpu446-state.json
```

The script stops ONLY the two static-role schedules, removes the VDS writers,
restores the REAL DB passwords from the original KV versions, restores the old
ACLs and VSS manifests, waits for Secret equality and restarts Backend. It then
checks DB reads and removes only HBA rules added by this migration. If a migration
or forced-rotation verification fails, it attempts this recovery automatically.
Browser login failure requires explicitly running recovery, then a fresh login.
The database manager and empty engine may remain for investigation; do not use
them as proof that rotation is active. Do not run a second migration over existing
state: inspect the first operation and remove/adopt its resources deliberately.
If the primary moved, set `--db` to the CURRENT primary and ensure SSH/sudo access;
never restore passwords by writing to an old, read-only leader.

## HA limitation and subsequent db2/db3 extension

DB role/function/password changes replicate. Patroni's local `postgresql.pg_hba`
does NOT replicate. With `--single-primary`, no changes are made on db2/db3.
After failover to those nodes, existing app passwords can remain usable, but
Vault cannot connect for the next rotation until their HBA rules are extended.
Do not describe the first stage as HA-validated password rotation.

On each replica, run `patroni_rotation_hba.py` as root with JSON stdin
`{"action":"apply"}`. It preserves all other Patroni settings and file ownership,
atomically updates mode-0600 config and reloads Patroni. It never weakens SSH or
changes replication/rewind/other service credentials. Approved replica SSH access
is required. Then perform a separately authorized planned switchover and verify
Vault rotation, VSO sync and app login/data reads on the new primary. The script's
default full migration mode requires both `--replica USER@172.30.0.51` and
`--replica USER@172.30.0.52`; `--db-key /approved/key` is optional.

## Routine operations

- `backend_rotation.py` default: read-only sanitized status.
- `backend_rotation.py --apply`: configure the isolated engine/roles; reruns do
  not rewrite existing static roles or reset their passwords/rotation timer.
- Vault ACLs grant each VSO identity read access to its own static-creds endpoint
  only; they cannot change rotation schedules or read the other role.
- `vault-kubernetes-auth` uses `vault_api_path` for backend-db, so rerunning the
  common auth playbook does not restore the obsolete KV-only policy.
- Monitor VDS Ready/SecretSynced, last successful rotation/TTL, Backend rollout
  and DB authentication errors. Vault seal/outage delays rotation; the seven-day
  period is not an enforced expiry for these static PostgreSQL accounts.
