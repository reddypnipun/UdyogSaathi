# Azure for Students single-VM preparation (5.11) and restricted staging activation (5.12)

Owner: Nipun (infrastructure), with Tarang's hosted security boundary and Priyanshu's same-origin web proxy.
This extends the Docker packaging without changing `compose.yaml`. **The staging activation gate is now implemented**
in `api/staging_activation.py` + `api/staging_main.py` and only a separately built, release-marked staging image runs
it; the normal `api.main:app` image still refuses hosted mode (`HOSTED_ACTIVATION_ENABLED = False`). The VM is
prepared. No application container has been deployed and no HTTP/HTTPS port is open, so every remaining item in
[Remaining deployment gates](#remaining-deployment-gates-512) is still an operator action.

## Provisioned VM (operator-reported, 2026-12-15)

Azure for Students has its spending limit **On** and reported spend $0 against an initial $100 allocation.
The VM is in Malaysia West: Standard_B2als_v2, 2 vCPU, 4 GiB RAM, Ubuntu 24.04.5 LTS amd64. It has two
64 GiB Premium SSD P6 disks: one Ubuntu OS disk and one persistent managed data disk. The operator mounted
the ext4 data disk at `/srv/udyog` by UUID and verified `/etc/fstab`. There is no third or dedicated backup disk.
Docker Engine 29.10.2 and Compose 5.8.1 passed `hello-world`. Baseline host RAM was 585 MiB used, 3.2 GiB
available. SSH keys work, and the NSG allows SSH only from the operator's IP. No application container or
public HTTP/HTTPS/database port is deployed/open. Remaining credit and the free-billing eligibility of **both**
P6 disks require portal verification before application deployment. The operator has created `/etc/udyog`
(root:root 0700), `/opt/udyogsaathi` (root:root 0755), and `/srv/udyog/backups` (root:root 0700).

## Budget and sizing gate

The only allowed subscription is **Azure for Students** with **Spending limit: On** and no payment method, Pay-As-You-Go
upgrade or Marketplace purchase. The owner must confirm remaining credit and a complete estimate for the **existing**
VM and disks before deploying the application. Estimate the exact hours planned, not just the VM's headline rate:

`credit needed = VM compute hours × regional rate + OS disk + managed application data disk +
Standard public IPv4 + backup-export outbound GB + any snapshot/monitoring charges`.

Include **both** P6 disks in this formula, then subtract only verified subscription allowances. Check free allowances
for the chosen subscription and region; do not assume that every line is free. Set budget
alerts at conservative portions of the remaining credit; alerts supplement, never replace, the hard spending limit.
Stop and export backups **before** credit exhaustion because Azure can deallocate the VM. The included B1s,
B2ats v2 and B2pts v2 shapes each have 1 GiB RAM and were not defensible for staging under the accepted
hosted cgroup benchmark.
The genuine hosted local-container benchmark is recorded in `deploy/azure/BENCHMARK_5_11.md`. The smallest
**defensible staging candidate** is 2 vCPU / 4 GiB (B2s or B2als v2), provided the owner's regional quota and
complete credit estimate permit it. This is a candidate, not an Azure VM measurement or a claim of availability.
[Student offer](https://azure.microsoft.com/en-us/pricing/offers/ms-azr-0170p/),
[VM sizes](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/bv1-series),
[spending limit](https://learn.microsoft.com/en-us/azure/billing/billing-spending-limit).

| Aggregate RAM scenario | Hosted cgroup peak sum (non-simultaneous upper bound) | Separate Ubuntu/Docker planning reserve (unmeasured) | Remaining nominal RAM |
|---|---:|---:|---:|
| 1 GiB | 377 MiB | 512 MiB | ~135 MiB; **not defensible** |
| 2 GiB | 404 MiB | 512 MiB | ~1,132 MiB, but one-vCPU B1ms was not CPU-qualified |
| 4 GiB | 392 MiB | 512 MiB | ~3,192 MiB; two-vCPU staging candidate |

The 512 MiB host reserve was a **planning allowance**; the now-provisioned idle VM reports 585 MiB used and
3.2 GiB available before application containers. App memory/CPU limits were
per container, not one shared host cgroup; PostgreSQL/PgBouncer were the accepted uncapped harness. The proxy
was a test Python HTTPS server, not Caddy. The 1-core scenarios throttled significantly; the two-core 4 GiB
scenario reduced API/web throttling. Measure B-series CPU-credit depletion, actual host overhead, Caddy memory,
managed-disk behavior and backup I/O on a disposable Azure VM before making an availability claim.

## Network and persistent layout

```text
Internet :80/:443 -> Caddy (trusted ACME certificate) -> Next.js web
                                                web /api/* -> FastAPI :8000
                                                FastAPI -> PgBouncer :6432 -> PostgreSQL 16 :5432
                                                FastAPI provisioning owner ---------> PostgreSQL 16 :5432
```

Only Caddy publishes ports. The NSG allows TCP 80/443 from the internet and TCP 22 **only from the operator's current
IP**. Deny public 3000, 8000, 5432 and 6432. Repeat the same host-firewall boundary; never use the VM's public
address for internal URLs. Caddy alone uses outbound `edge`; Caddy and Next.js share internal `front`;
Next.js and FastAPI share internal `app`; API, PgBouncer and PostgreSQL share internal `data`. Exactly one API
instance is supported. Only Caddy has outbound connectivity, needed for ACME certificate issuance. The web
and API have only internal networks and intentionally have no Internet egress during FakeLLM staging. A future
real-LLM release needs
a separately reviewed outbound network policy, never an accidental network change. The web proxy keeps
`UDYOG_TRUST_EDGE_FORWARDED_FOR=0`, so it discards client-supplied forwarding chains and shares a conservative
API throttle bucket. Change that flag only after verifying the exact Azure/Caddy forwarding chain and spoof
resistance; it is not needed for functional staging. The browser Origin must equal the exact HTTPS Azure DNS name.

The provisioned Ubuntu **LTS** image is amd64. Verify UTC synchronization with `timedatectl`.
Use SSH keys, disable password SSH after verifying key access, and reserve VM root access for operators. The VM OS
disk must be persistent (never an ephemeral OS disk). Attach an **Azure managed data disk mounted at `/srv/udyog`**
for PostgreSQL, Caddy's certificate state and short-retention local backups. Mount by
filesystem UUID in `/etc/fstab` and verify the mount with `findmnt` **before every Compose start**. The Compose
file's `create_host_path: false` refuses absent paths, but an unmounted `/srv/udyog` directory could still live on
the OS disk. A read-only `.managed-disk-sentinel` bind in both PostgreSQL and Caddy makes an individual container
restart refuse an absent disk. The `docker.service` drop-in below additionally orders **daemon startup** after
the data mount and checks its exact UUID, filesystem and sentinel before Docker can auto-restart any container.
Create the sentinel **only after** verifying the real disk mount, never on the underlying OS directory. Keep an
encrypted off-VM copy of every backup, such as on the
operator's local drive. The two P6 disks are the OS disk and this data disk; there is **no dedicated backup disk**.
Do not format, remount or delete either. If an off-VM copy cannot be made and restore-tested, do not deploy. Disk and transfer
usage consumes credit unless explicitly included. [Azure data-disk procedure](https://learn.microsoft.com/en-us/azure/virtual-machines/linux/attach-disk-portal).

Azure Public IP supports a DNS label under `*.cloudapp.azure.com`; confirm the actual label and its cost in the
portal. Set `UDYOG_HOSTNAME` to that exact DNS name and `UDYOG_PUBLIC_ORIGINS` to its exact `https://` origin. Caddy
obtains and renews a publicly trusted certificate when DNS resolves and ports 80/443 reach it. Persist `/data` so
certificates survive restarts. Do not use an IP address or an untrusted/self-signed certificate for hosted browser
sessions. [Azure public-IP DNS](https://learn.microsoft.com/en-us/azure/virtual-network/ip-services/public-ip-addresses/),
[Caddy HTTPS](https://caddyserver.com/docs/automatic-https).

## Operator sequence (cost gate first; application startup requires separate activation approval)

1. Verify the existing Azure for Students subscription, **Spending limit: On**, remaining credit, both P6 disk
   billing lines, VM/public-IP/egress estimate and budget alerts. The VM and Docker are already provisioned;
   do not recreate them. No cloud credentials enter Git or a frontend build.
2. SSH as the operator. Docker Engine and Compose are already installed; keep Docker socket
   access root-only (`sudo docker`), because Docker access can read runtime environment variables and database
   files. Configure bounded Docker log retention and check `timedatectl status` for NTP/UTC.
3. The ext4 data disk is already mounted by UUID. Verify its expected UUID and `findmnt --mountpoint /srv/udyog`
   before every Compose start; do not format anything. Use `findmnt --target /srv/udyog/postgres` and
   `findmnt --target /srv/udyog/backups` to prove both are on the managed data disk. Create `/srv/udyog/postgres`,
   `/srv/udyog/caddy-data`, `/srv/udyog/caddy-config`, `/srv/udyog/backups` and `/etc/udyog` with restricted owner
   permissions. After confirming the disk UUID, create `/srv/udyog/.managed-disk-sentinel` on that mounted disk;
   keep it absent from the underlying OS directory. Do not format a disk merely because a device name changed.
4. From a **clean, verified Git checkpoint** on the build machine, build the existing API image and the hosted web
   image for the VM architecture. For AMD64, use `docker buildx build --platform linux/amd64 --load` with
   `docker/api.Dockerfile` and `docker/web.Dockerfile`; the web build args are only
   `NEXT_PUBLIC_HOSTED_MODE=1`, `NEXT_PUBLIC_USE_MOCKS=0`, `NEXT_PUBLIC_API_URL=/api`. Tag both with the Git SHA,
   `docker save` them, hash the tar files with SHA-256, transfer over SSH, verify hashes on the VM, and `docker load`.
   Pin the exact image references in the root-only Compose interpolation file. Also pin reviewed PostgreSQL 16 and
   Caddy image digests for the VM architecture; the PgBouncer digest is already fixed in Compose. The VM does
   **not** compile Next.js.
   Build provenance, the SHA, image IDs and tar checksums belong in the release record. No credential or internal URL
   is a `NEXT_PUBLIC_*` variable.
5. Place `compose.yaml`, `staging.compose.yaml`, `Caddyfile` and `pgbouncer.ini` from this directory at the same
   verified checkpoint on the VM. Create root-protected files `/etc/udyog/postgres_password`, `/etc/udyog/api.env`,
   `/etc/udyog/pgbouncer_userlist.txt`, and `/etc/udyog/compose.env`; never put real values in the repository,
   shell history, chat or logs. `compose.env` contains only `UDYOG_HOSTNAME`, `UDYOG_OPERATOR_CIDR`,
   `UDYOG_TESTER_CIDRS`, the four verified image references
   (`UDYOG_API_IMAGE`, `UDYOG_WEB_IMAGE`, `UDYOG_POSTGRES_IMAGE`, `UDYOG_CADDY_IMAGE`), the staging image reference
   and release (`UDYOG_API_STAGING_IMAGE`, `UDYOG_STAGING_RELEASE`), and paths
   `UDYOG_API_ENV_FILE=/etc/udyog/api.env`, `UDYOG_PG_PASSWORD_FILE=/etc/udyog/postgres_password`.
   `UDYOG_OPERATOR_CIDR` is the operator's single public `/32`; `UDYOG_TESTER_CIDRS` is the bounded tester allowlist
   (space- or comma-separated public `/32` hosts, or an empty value for operator-only). Both are runtime
   interpolation only, so changing them never rebuilds an API or web image.
   `api.env` needs three **distinct** URLs: `CONTROL_ADMIN_DATABASE_URL` uses the non-superuser owner directly at
   `postgres:5432`; `CONTROL_RUNTIME_DATABASE_URL` and `WORKSPACE_RUNTIME_DATABASE_URL` use separate restricted
   roles at `pgbouncer:6432`. Use the internal database name `udyog`. Also set exact
   `UDYOG_PUBLIC_ORIGINS=https://<Azure-DNS-name>`, explicit `REGISTRATION_KINDS` and all three registration caps,
   `AGENT_EXECUTION_ENABLED=1` and every required `AGENT_*_BUDGET_*`, concurrency and queue cap.
   Staging ceilings enforced at startup (api/staging_activation.py): provider budget ≤1000 units/day (global
   hard cap, reserve % held back), business workspace ≤500/day, trial workspace ≤100/day, ≤25 units per job.
   For team testing/judging, setting a workspace to its ceiling does not raise total provider spend: the
   global 1000/day budget (minus reserve) still binds, and unused units from other workspaces are not lent
   across tenants — each workspace/day budget is accounted independently and resets daily. Keep these values
   in mind against free-tier provider quotas (~1000 LLM calls/day global is the operative limit). Keep
   `USE_FAKE_LLM=1`, `WHATSAPP_DRY_RUN=1`, manual outbound, no simulation/media, fake STT and market off. Never put a
   provider credential (`GEMINI_API_KEY`, `GROQ_API_KEY`, `WHATSAPP_*` token/secret/id) in `api.env`: the staging gate
   refuses startup if any of them is set. Review
   `api/hosted_execution.py::ExecutionPolicy.from_env` for the exact current variable list before filling the file.
   Protect `/etc/udyog` with root-only permissions. The PgBouncer userlist is a narrow exception: its file must be
   readable by the pinned image's non-root `postgres` UID (mode 0400, owned by that UID), while its parent stays
   root-only on the host. A root-owned 0600 userlist would prevent PgBouncer from starting. Docker administrators
   are trusted operators.
6. Bring up **PostgreSQL alone** — nothing else yet:
   `sudo docker compose --env-file /etc/udyog/compose.env -f deploy/azure/compose.yaml up -d postgres`.
   PostgreSQL initializes its cluster and the bootstrap `udyog_operator` login with `POSTGRES_DB=udyog`
   (`pg_isready` healthy) before any role exists. As the database operator loading **only** `api.env`'s password
   variables into that shell, verify `password_encryption=scram-sha-256`, revoke
   `CONNECT,TEMPORARY` on `udyog` from PUBLIC and `CREATE` on `public` from PUBLIC. Create three distinct login
   roles: a non-superuser owner with database CREATE, a restricted control role and a restricted workspace role.
   Each has `NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT` and empty search path;
   grant CONNECT explicitly and no role membership. Use interactive `psql \password` prompts; never place
   passwords in SQL statements. Export **only the two restricted roles' exact SCRAM verifiers** from `pg_authid`
   into the root-protected PgBouncer userlist, without printing them. The owner and operator must never appear
   there. Follow the identity/grant checks in `docs/deploy/RUNBOOK.md`. The intended SQL shape, run in `psql` as
   `udyog_operator` on `udyog`, is:

   ```sql
   REVOKE CONNECT, TEMPORARY ON DATABASE udyog FROM PUBLIC;
   REVOKE CREATE ON SCHEMA public FROM PUBLIC;
   CREATE ROLE udyog_owner LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
   CREATE ROLE udyog_control LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
   CREATE ROLE udyog_workspace LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
   ALTER ROLE udyog_owner SET search_path = '';
   ALTER ROLE udyog_control SET search_path = '';
   ALTER ROLE udyog_workspace SET search_path = '';
   GRANT CONNECT ON DATABASE udyog TO udyog_owner, udyog_control, udyog_workspace;
   GRANT CREATE ON DATABASE udyog TO udyog_owner;
   ```

   Then use `\password udyog_owner`, `\password udyog_control`, `\password udyog_workspace` **interactively**.
   Write the exact SCRAM verifiers for `udyog_control` and `udyog_workspace` to the protected userlist via a
   root-owned output redirect, never to terminal output. **Checkpoint:** do not start PgBouncer before this step is
   finished — its userlist bind uses `create_host_path: false` and it authenticates every runtime login against that
   file, so a missing, root-owned-0600 or one-line userlist is a hard failure. Check `pg_authid` access, role flags,
   memberships, effective TEMP and PgBouncer login before proceeding. Never grant the application the
   `udyog_operator` role.
7. Now bring up PgBouncer: `sudo docker compose --env-file /etc/udyog/compose.env -f deploy/azure/compose.yaml up -d
   pgbouncer`. Then, from the verified API image, run `python -m api.auth_admin migrate` (control schema v3),
   `grant-control-role --role <control-role>`, `install-authorization --runtime-role <workspace-role>`, and
   `check-privileges` using the protected API environment. Run `verify_authorization` through the restricted
   workspace URL. Use `provision-workspace --kind trial|business --runtime-role <workspace-role>` for fictional
   staging data; use `migrate-workspace` for any existing workspace schema needing v2. The privileged operator
   credential never enters the API environment. These commands are **operator steps**, never startup hooks. The
   Compose invocation for each CLI command is `sudo docker compose --env-file /etc/udyog/compose.env -f
   deploy/azure/compose.yaml run --rm --no-deps api python -m api.auth_admin <command>`. It runs the CLI directly,
   without starting the application API. Use `docker compose config --quiet` with the same `--env-file` before it.
   The full order is therefore: **PostgreSQL init → runtime role creation (with interactive passwords) → SCRAM
   userlist → PgBouncer → control `migrate`/`grant-control-role`/`install-authorization` → workspace
   `provision-workspace`/`migrate-workspace` → API/web/proxy**. Never run migrations as a startup hook.
8. Start the release-marked staging stack. First run the ingress preflight (no database, no provider, no
   application startup) and the Compose validation with **both** files:

   ```bash
   cd /opt/udyogsaathi/release
   sudo docker compose --env-file /etc/udyog/compose.env \
     -f deploy/azure/compose.yaml -f deploy/azure/staging.compose.yaml \
     run --rm --no-deps api python -m api.staging_activation --check-ingress
   sudo docker compose --env-file /etc/udyog/compose.env \
     -f deploy/azure/compose.yaml -f deploy/azure/staging.compose.yaml config --quiet
   sudo docker compose --env-file /etc/udyog/compose.env \
     -f deploy/azure/compose.yaml -f deploy/azure/staging.compose.yaml up -d --no-build
   ```

   The staging overlay is the only place `UDYOG_STAGING_ONLY=1` and `UDYOG_STAGING_RELEASE=<full Git SHA>` are
   supplied; the image's root-owned `/opt/udyog/staging-release` marker must carry the same SHA. Verify mounts and
   private ports, then check Caddy's trusted certificate, `/api/health`, exact Origin refusal, Secure `__Host-`
   cookie, CSRF, workspace header, quotas, role restrictions and browser acceptance. The normal production target
   (`FROM runtime AS production`, `api.main:app`) keeps `HOSTED_ACTIVATION_ENABLED = False`; an image started
   without the marker must fail startup, and that refusal must never be bypassed.

## Backup, restore, monitoring and shutdown

- Before each migration and at an operator-defined interval, capture a **pair**: `pg_dumpall --globals-only
  --no-role-passwords` for cluster roles/flags/memberships and `pg_dump -Fc --create` for the `udyog` database,
  schema, data, functions, comments, grants, database ownership and ACL. Use one timestamp and checksums for
  both. The globals file intentionally omits password verifiers; re-establish passwords from the operator's
  password manager during recovery. Hash and encrypt the pair off-VM, and test recovery in a **fresh disposable
  PostgreSQL 16 cluster**, not only a second database on the existing cluster. A VM snapshot alone does not
  replace a database-consistent backup. Keep retention within remaining credit and disk capacity.
- Restore is an operator maintenance operation: stop web/API traffic, take a final backup if possible, recreate
  and verify the three application roles from the globals record before restoring the database with `pg_restore
  --create` into a fresh cluster. The bootstrap `udyog_operator` already exists in the Compose-initialized
  cluster, so do not blindly replay its `CREATE ROLE` line from globals. Restore role passwords securely,
  regenerate the two-role PgBouncer userlist, then run control/workspace version, no-TEMP, restricted-grant and
  atomic-authorization checks before starting the matching image checkpoint. Never roll a schema back by merely
  downgrading images.
- Monitor credit and budget alerts, `docker compose ps`, `/api/health`, cgroup/container memory and CPU, free disk,
  backup age and certificate expiry. Compose uses bounded local logs. Mask database URLs and phone numbers in any
  support evidence; never enable request-body/cookie access logs. Keep UTC synchronized.
- On stop/redeploy, stop **web ingress first**, allow bounded HTTP draining, then stop API workers before PgBouncer
  and PostgreSQL. The API image gives Uvicorn 20 seconds to drain and the hosted runtime up to 30 seconds to join
  workers; Compose grants API 60 seconds. Verify leases recover after a forced interruption in staging. Do not
  dispose engines prematurely or use `down -v` on the persistent deployment.

## Local measurement boundary

`deploy/azure/BENCHMARK_5_11.md` records the accepted disposable PostgreSQL 16/PgBouncer hosted benchmark and
its limits. `bench_local.py` remains a guarded, offline lower-bound probe. The accepted production image omits
`api.tests.hosted_test_server`; the separate local benchmark image includes it and requires its explicit
loopback/FakeLLM/dry-run gate. The production activation constant stays False. Run the eventual Azure staging
check with the actual Caddy proxy and managed disk, real Ubuntu/Docker host overhead, bounded browser load,
cgroup `memory.peak`, OOM events, CPU throttling, job recovery, shutdown and backup/restore. Do not widen
production activation to obtain a benchmark.

## Exact preparation commands for the existing VM

These commands are for the operator **after** checking the remaining credit and both P6 billing lines. They do
not create a credential or start hosted mode. Replace angle-bracket placeholders locally; never send their values
to chat. Run from the verified release directory on the VM where noted. Keep ports 80/443 closed for this phase.

### Disk identity, sentinel and ownership (VM)

```bash
# Use the UUID already verified in fstab; do not derive it from a changing /dev/sdX name.
expected_uuid='<recorded-ext4-data-disk-UUID>'
test "$(findmnt -n -o UUID --mountpoint /srv/udyog)" = "$expected_uuid" || exit 1
test "$(findmnt -n -o FSTYPE --mountpoint /srv/udyog)" = ext4 || exit 1
mountpoint -q /srv/udyog || exit 1
findmnt --mountpoint /srv/udyog -o TARGET,SOURCE,FSTYPE,UUID
sudo install -d -m 0700 -o root -g root /srv/udyog/backups /etc/udyog
sudo install -m 0444 -o root -g root /dev/null /srv/udyog/.managed-disk-sentinel
test -f /srv/udyog/.managed-disk-sentinel || exit 1
```

Never create that sentinel before the UUID check or in a boot script that runs before the mount. The Compose
binds have `create_host_path: false`; if the disk is absent, PostgreSQL and Caddy must refuse startup. Check the
mount again before **every** Compose start or restart. The other P6 is the OS disk, not a backup target. Short-retention dumps
can live on the verified data disk, but encrypted off-VM copies and a restore test remain mandatory.

### Docker daemon and automatic-restart gate (VM)

Install this **after** the verified release archive is transferred, the recorded disk UUID is confirmed and the
sentinel exists. The Docker daemon must depend on the mount, not merely a manual Compose command. The drop-in
uses systemd `RequiresMountsFor=/srv/udyog` and an `ExecStartPre` script that refuses a missing mount, wrong UUID,
wrong filesystem or missing/altered sentinel. It applies to daemon starts caused by a reboot, an operator restart
or socket activation. Keep the UUID file root-owned mode 0600; it is an integrity setting, not a credential.

```bash
expected_uuid='<recorded-ext4-data-disk-UUID>'
test "$(findmnt -n -o UUID --mountpoint /srv/udyog)" = "$expected_uuid" || exit 1
sudo install -d -m 0755 -o root -g root /usr/local/libexec /etc/systemd/system/docker.service.d
printf '%s\n' "$expected_uuid" | sudo tee /etc/udyog/managed-disk.uuid >/dev/null
sudo chown root:root /etc/udyog/managed-disk.uuid
sudo chmod 0600 /etc/udyog/managed-disk.uuid
sudo install -m 0755 -o root -g root \
  /opt/udyogsaathi/release/deploy/azure/verify-managed-disk.sh \
  /usr/local/libexec/udyog-verify-managed-disk
sudo install -m 0644 -o root -g root \
  /opt/udyogsaathi/release/deploy/azure/docker.service.d/udyog-managed-disk.conf \
  /etc/systemd/system/docker.service.d/udyog-managed-disk.conf
sudo /usr/local/libexec/udyog-verify-managed-disk
sudo systemctl daemon-reload
sudo systemd-analyze verify docker.service
sudo systemctl cat docker.service
sudo docker info --format '{{.LiveRestoreEnabled}}'  # require false; otherwise stop and review
```

Inspect the final `systemctl cat` output for the one mount dependency and one pre-start check. A `daemon-reload`
does **not** restart Docker. Before application deployment, during a maintenance window with no containers to
preserve on this VM, `sudo systemctl restart docker` and `sudo systemctl is-active docker` are the positive
integration check. Do not unmount the live data disk to test refusal. A local disposable negative test of the
script is described below; actual reboot/auto-restart evidence is a 5.12 gate. If Docker's unit or rootless/userns
configuration differs, stop and review the override before starting the app. The two Compose sentinel binds remain
necessary for an individual container restart while the daemon is already running. This design assumes Docker
is started by `docker.service`, not a manually launched `dockerd`, and live-restore is disabled. A disk loss
*after* containers are running requires monitoring and ingress shutdown; the pre-start check cannot retroactively
stop a running process. Test an automatic restart and a reboot with disposable staging data in 5.12; neither
has been performed on the provisioned VM by this preparation.

After loading the **pinned** PostgreSQL, Caddy and PgBouncer images, inspect their users and create only the
directories they need. The pinned PgBouncer Dockerfile declares `USER postgres`; do not assume its numeric UID
or Caddy's user from a different tag. Stop if Docker uses user-namespace remapping, rootless mode, or an image
user differs from the reviewed image; map permissions explicitly before proceeding.

```bash
sudo -i  # enter a root-only operator shell; exit it after this block
cd /opt/udyogsaathi/release
set -a; . /etc/udyog/compose.env; set +a
sudo docker image inspect "$UDYOG_POSTGRES_IMAGE" "$UDYOG_CADDY_IMAGE" \
  'edoburu/pgbouncer@sha256:488422e38cff912895d0d65d8963fcd306e6ac589a724398b6eb8e294e94d624' >/dev/null || exit 1
pg_uid=$(sudo docker run --rm --network none --entrypoint id "$UDYOG_POSTGRES_IMAGE" -u postgres)
pg_gid=$(sudo docker run --rm --network none --entrypoint id "$UDYOG_POSTGRES_IMAGE" -g postgres)
caddy_uid=$(sudo docker run --rm --network none --entrypoint id "$UDYOG_CADDY_IMAGE" -u)
caddy_gid=$(sudo docker run --rm --network none --entrypoint id "$UDYOG_CADDY_IMAGE" -g)
pgb_image='edoburu/pgbouncer@sha256:488422e38cff912895d0d65d8963fcd306e6ac589a724398b6eb8e294e94d624'
pgb_uid=$(sudo docker run --rm --network none --entrypoint id "$pgb_image" -u)
pgb_gid=$(sudo docker run --rm --network none --entrypoint id "$pgb_image" -g)
sudo install -d -m 0700 -o "$pg_uid" -g "$pg_gid" /srv/udyog/postgres
sudo install -d -m 0700 -o "$caddy_uid" -g "$caddy_gid" /srv/udyog/caddy-data /srv/udyog/caddy-config
sudo stat -c '%a %u:%g %n' /srv/udyog/postgres /srv/udyog/caddy-data \
  /srv/udyog/caddy-config
exit
```

Do **not** use `sudo source` or run `docker compose config` without `--quiet`: resolved environment values can
contain database URLs. The shell above must be root-only because sourcing `compose.env` exposes its interpolation
values in that shell. Keep `postgres_password`, `api.env` and `compose.env` root-owned mode 0600, and the
`/etc/udyog` directory root-owned mode 0700. PgBouncer reads its bind-mounted file as its own UID despite the
root-only host parent directory; the userlist export below sets its mode and image-specific owner after the
roles exist. The PostgreSQL image starts as root to initialize the data directory and then
drops to its `postgres` UID; verify its actual image identity before any data init.

### Reproducible local image build and SSH transfer (operator workstation)

Run only after the Azure deployment files are accepted in a **clean Git checkpoint**. These commands build the
application images for the VM's amd64 architecture. They contain no runtime secrets and need no paid registry.
The base images and pinned PostgreSQL/Caddy/PgBouncer images still require reviewed digest acquisition before
the release. Never use `NEXT_PUBLIC_*` for private addresses or credentials.

```powershell
$FullSha = (git rev-parse HEAD).Trim()
$Release = $FullSha.Substring(0, 12)
if (git status --porcelain) { throw 'Build only from a clean accepted checkpoint' }
# Fill these only with reviewed upstream amd64 image digests; record them in the release manifest.
$PythonImage = 'python@sha256:<reviewed-python-3.13-slim-digest>'
$NodeImage = 'node@sha256:<reviewed-node-26-alpine-digest>'
docker buildx build --platform linux/amd64 --load -f docker/api.Dockerfile `
  --build-arg PYTHON_IMAGE=$PythonImage -t "udyogsaathi-api:$Release" .
docker buildx build --platform linux/amd64 --load -f docker/web.Dockerfile `
  --build-arg NODE_IMAGE=$NodeImage `
  --build-arg NEXT_PUBLIC_HOSTED_MODE=1 --build-arg NEXT_PUBLIC_USE_MOCKS=0 `
  --build-arg NEXT_PUBLIC_API_URL=/api -t "udyogsaathi-web:$Release" web
$Images = "udyog-images-$Release.tar"
$Config = "udyog-config-$Release.tar"
docker save -o $Images "udyogsaathi-api:$Release" "udyogsaathi-web:$Release"
tar -cf $Config deploy/azure/compose.yaml deploy/azure/Caddyfile deploy/azure/pgbouncer.ini `
  deploy/azure/verify-managed-disk.sh deploy/azure/docker.service.d/udyog-managed-disk.conf
$HashLines = @($Images, $Config) | ForEach-Object {
  '{0}  {1}' -f (Get-FileHash -Algorithm SHA256 $_).Hash.ToLowerInvariant(), $_
}
# Use LF on the manifest so Linux sha256sum -c parses the exact filenames.
[System.IO.File]::WriteAllText((Join-Path (Get-Location) "udyog-$Release.sha256"),
  (($HashLines -join "`n") + "`n"), [System.Text.Encoding]::ASCII)
scp $Images $Config "udyog-$Release.sha256" '<operator>@<VM-SSH-host>:/home/<operator>/incoming/'
```

Before transfer, create the operator-owned `~/incoming` directory over the already restricted SSH connection.
On the VM, verify the hashes **before** loading/extracting and retain the manifest in the release record:

```bash
cd /home/<operator>/incoming
sha256sum -c udyog-<release-sha>.sha256 || exit 1
sudo install -d -m 0755 -o root -g root /opt/udyogsaathi/release
sudo tar --no-same-owner --no-same-permissions -xf udyog-config-<release-sha>.tar -C /opt/udyogsaathi/release
sudo chown root:root /opt/udyogsaathi/release/deploy/azure/{compose.yaml,Caddyfile,pgbouncer.ini,verify-managed-disk.sh} \
  /opt/udyogsaathi/release/deploy/azure/docker.service.d/udyog-managed-disk.conf
sudo chmod 0644 /opt/udyogsaathi/release/deploy/azure/{compose.yaml,Caddyfile,pgbouncer.ini,verify-managed-disk.sh} \
  /opt/udyogsaathi/release/deploy/azure/docker.service.d/udyog-managed-disk.conf
sudo docker load -i udyog-images-<release-sha>.tar
sudo docker image inspect udyogsaathi-api:<release-sha> udyogsaathi-web:<release-sha> \
  --format '{{.Id}} {{.Architecture}}'
```

Record the full Git SHA, tar hashes and loaded image IDs. Pin the exact local application tags and external
image digests in root-only `/etc/udyog/compose.env`. Do not give the VM Git, registry or cloud credentials merely
to fetch application images. Remove the transferred tar files only after verification and a rollback copy exists.

### Terminal 1: local Docker inspection without touching the original PoC

If an agent sandbox cannot access Docker Desktop, the operator can run these **read-only** commands in a local
PowerShell Terminal 1 from the repository root. They neither start nor delete a container, network or volume. The accepted 5.2 PoC must
remain untouched. `config --no-env-resolution --quiet` checks the Compose shape with fictional placeholders;
it is not a runtime/permission test and should not print resolved secret values.

```powershell
$Docker = 'C:\Users\hiimt\AppData\Local\Programs\DockerDesktop\resources\bin\docker.exe'
if (-not (Test-Path -LiteralPath $Docker)) { throw 'Docker executable unavailable in Terminal 1' }
& $Docker version
& $Docker compose version
& $Docker ps --filter 'name=udyogsaathi-pg-poc' --filter 'name=udyogsaathi-pgbouncer-poc' `
  --format 'table {{.Names}}\t{{.Status}}'
& $Docker image ls --format 'table {{.Repository}}:{{.Tag}}\t{{.ID}}'
$vars = @('UDYOG_CADDY_IMAGE','UDYOG_POSTGRES_IMAGE','UDYOG_WEB_IMAGE','UDYOG_API_IMAGE',
  'UDYOG_HOSTNAME','UDYOG_API_ENV_FILE','UDYOG_PG_PASSWORD_FILE')
$previous = @{}
$vars | ForEach-Object {
  $item = Get-Item -Path "Env:$_" -ErrorAction SilentlyContinue
  if ($null -ne $item) { $previous[$_] = $item.Value }
}
try {
  $env:UDYOG_CADDY_IMAGE='caddy:placeholder'
  $env:UDYOG_POSTGRES_IMAGE='postgres:16-placeholder'
  $env:UDYOG_WEB_IMAGE='udyogsaathi-web:placeholder'
  $env:UDYOG_API_IMAGE='udyogsaathi-api:placeholder'
  $env:UDYOG_HOSTNAME='staging.example.invalid'
  $env:UDYOG_API_ENV_FILE='C:\placeholder\api.env'
  $env:UDYOG_PG_PASSWORD_FILE='C:\placeholder\postgres_password'
  & $Docker compose -f deploy/azure/compose.yaml config --no-env-resolution --quiet
  if ($LASTEXITCODE -ne 0) { throw 'Azure Compose config failed' }
} finally {
  $vars | ForEach-Object {
    if ($previous.ContainsKey($_)) { Set-Item -Path "Env:$_" -Value $previous[$_] }
    else { Remove-Item -Path "Env:$_" -ErrorAction SilentlyContinue }
  }
}
```

Run the build/transfer commands above only after the accepted checkpoint is clean. Do not run `docker compose
up`, `down -v`, prune, or a cleanup command against the PoC to validate this preparation.

### Database, backup and release hold points

Use the SQL and `api.auth_admin` sequence in steps 6-7 above **as explicit operator actions**. The root-only
`/etc/udyog/api.env` contains a non-superuser direct owner URL and distinct restricted control/workspace URLs.
The PgBouncer userlist contains exactly those two runtime roles' SCRAM verifiers, never the owner or operator.
Start **PostgreSQL alone** only after the daemon disk guard, the root-protected configuration and password file,
and the container-specific data-directory ownership are ready:

```bash
sudo /usr/local/libexec/udyog-verify-managed-disk || exit 1
cd /opt/udyogsaathi/release
sudo docker compose --env-file /etc/udyog/compose.env -f deploy/azure/compose.yaml config --quiet
sudo docker compose --env-file /etc/udyog/compose.env -f deploy/azure/compose.yaml up -d postgres
# Stop here until the operator has completed role initialization and explicit migrations.
```

After creating the two roles and setting their passwords interactively with `psql \password`, the operator can
export only their SCRAM verifiers directly into the protected bind file. This example assumes the fixed role
names used in step 6 and the image's existing local-socket operator authentication. It prints no verifier;
stop if the local connection or two-line assertions fail. Run on the VM:

```bash
sudo bash <<'SH'
set -euo pipefail
umask 077
cd /opt/udyogsaathi/release
pgb_image='edoburu/pgbouncer@sha256:488422e38cff912895d0d65d8963fcd306e6ac589a724398b6eb8e294e94d624'
pgb_uid=$(docker run --rm --network none --entrypoint id "$pgb_image" -u)
pgb_gid=$(docker run --rm --network none --entrypoint id "$pgb_image" -g)
tmp=$(mktemp /etc/udyog/pgbouncer_userlist.XXXXXX)
trap 'rm -f "$tmp"' EXIT
docker compose --env-file /etc/udyog/compose.env -f deploy/azure/compose.yaml \
  exec -T -u postgres postgres psql -X -q -A -t -v ON_ERROR_STOP=1 \
  -U udyog_operator -d udyog > "$tmp" <<'SQL'
SELECT '"' || rolname || '" "' || rolpassword || '"'
FROM pg_authid
WHERE rolname IN ('udyog_control', 'udyog_workspace')
  AND rolpassword LIKE 'SCRAM-SHA-256$%'
ORDER BY rolname;
SQL
test "$(wc -l < "$tmp")" -eq 2
grep -q '^"udyog_control" "SCRAM-SHA-256' "$tmp"
grep -q '^"udyog_workspace" "SCRAM-SHA-256' "$tmp"
chown "$pgb_uid:$pgb_gid" "$tmp"
chmod 0400 "$tmp"
mv -f "$tmp" /etc/udyog/pgbouncer_userlist.txt
SH
```

The operator and provisioning-owner roles must not appear in that file. The exact runtime role names must
match the SQL and runtime URLs. A password rotation requires a new protected verifier file and a PgBouncer
restart under a maintenance window; never expose the verifier via `docker compose config` or logs.

After creating the roles and userlist, start PgBouncer. Run `migrate` (control v3), `grant-control-role`,
`install-authorization`, `check-privileges`, restricted `verify_authorization`, and any
`provision-workspace`/`migrate-workspace` (workspace v2) as the explicit operator steps above. Verify the
effective no-TEMP and grant assertions. No migration is a startup hook.

Run the paired backup as the database operator while PostgreSQL is healthy. The two commands do not share one
database snapshot; quiesce schema/role changes during the short backup window and record both files as one set.
Keep the shell under `sudo` with `pipefail`. Test a **fresh-cluster recovery**, then copy the verified pair to
an encrypted off-VM location. The OS disk is not a backup target.

```bash
sudo bash -c 'set -euo pipefail; umask 077; cd /opt/udyogsaathi/release; \
  base=/srv/udyog/backups/udyog-$(date -u +%Y%m%dT%H%M%SZ); \
  docker compose --env-file /etc/udyog/compose.env -f deploy/azure/compose.yaml \
    exec -T -u postgres postgres pg_dumpall -U udyog_operator \
    --globals-only --no-role-passwords > "$base.globals.sql.tmp"; \
  docker compose --env-file /etc/udyog/compose.env -f deploy/azure/compose.yaml \
    exec -T -u postgres postgres pg_dump -U udyog_operator -d udyog -Fc --create > "$base.dump.tmp"; \
  docker compose --env-file /etc/udyog/compose.env -f deploy/azure/compose.yaml \
    exec -T postgres pg_restore -l < "$base.dump.tmp" >/dev/null; \
  test -s "$base.globals.sql.tmp" && test -s "$base.dump.tmp"; \
  mv "$base.globals.sql.tmp" "$base.globals.sql"; mv "$base.dump.tmp" "$base.dump"; \
  sha256sum "$base.globals.sql" "$base.dump" > "$base.sha256"'
```

The `pg_dump` command relies on the image's local-socket operator authentication; verify this in staging and
stop if it fails. Do not weaken `pg_hba.conf` or place a password in argv to make it pass. The following
same-cluster check proves only that the archive is readable; it **does not** test globals, database-level ACL,
role restoration or password reset. Use it only as a quick inspection, then run the required fresh-cluster test
with a distinct identity and disposable volume. The fresh-cluster test must verify control v3, every workspace
v2 stamp, role separation and no-TEMP, exact grants, authorization function ownership/definition/EXECUTE and
PgBouncer login before the backup is considered restorable. Use a maintenance window if the VM cannot sustain
the test alongside live work:

```bash
sudo bash <<'SH'
set -euo pipefail
cd /opt/udyogsaathi/release
dump='<absolute-path-to-one-verified-udyog-dump>'
test -f "$dump" && test "$dump" != /srv/udyog/postgres || exit 1
db=udyog_restore_$(date -u +%Y%m%d%H%M%S)
dc=(docker compose --env-file /etc/udyog/compose.env -f deploy/azure/compose.yaml)
"${dc[@]}" exec -T -u postgres postgres createdb -U udyog_operator "$db"
trap '"${dc[@]}" exec -T -u postgres postgres dropdb -U udyog_operator "$db"' EXIT
"${dc[@]}" exec -T -u postgres postgres pg_restore -U udyog_operator \
  -d "$db" --no-owner < "$dump"
test "$("${dc[@]}" exec -T -u postgres postgres psql -X -A -t -v ON_ERROR_STOP=1 \
  -U udyog_operator -d "$db" -c "SELECT count(*) FROM pg_namespace WHERE nspname = 'udyog_control'")" = 1
# Inspect version stamps, grants and fictional rows in this disposable database before the EXIT cleanup.
SH
```

The required recovery rehearsal uses a **separate disposable PG16 cluster/volume** with its own identity and
no public database port. Initialize that rehearsal with a **different** bootstrap superuser and
`POSTGRES_DB=postgres`, so replaying the globals file can create `udyog_operator` and `pg_restore --create`
can create `udyog`. Check the identity/ownership gate before teardown; do not touch the original 5.2 PoC
containers or volumes. For recovery into the normal Compose layout, its bootstrap `udyog_operator` and empty
`udyog` database already exist: review/recreate only missing application roles and verify that any target database
is newly initialized and empty before replacing it. Never blindly replay the bootstrap role or drop an existing
database. Set fresh role passwords through protected prompts, then restore with
`pg_restore --create` against the fresh cluster's maintenance database **without** `--no-owner` or `--no-acl`.
That preserves database ownership, database-level `CONNECT`/`TEMP` ACL and function ownership. The paired
backup covers the following, subject to this rehearsal:

| State | Backup source | Recovery proof |
|---|---|---|
| Role flags, memberships and role settings | `*.globals.sql` (`--no-role-passwords`) | Compare recreated roles to globals; operator resets passwords; runtime roles have no powerful membership. |
| Database owner, `CONNECT`/`TEMP` ACL, schemas, table grants | `*.dump` (`--create`, ACL/owner retained) | Query effective TEMP and ownership; run `auth_admin check-privileges`. |
| Control v3 and workspace v2 data/stamps | `*.dump` | Run released schema verifiers and inspect every workspace directory/stamp, including suspended workspaces. |
| Atomic authorization functions and grants | `*.dump` | Run restricted `verify_authorization`; check owner, definition marker and EXECUTE boundary. |
| Durable jobs, quotas and audit rows | `*.dump` | Confirm row counts and lease recovery with FakeLLM after restart; never replay real effects. |

The `--no-role-passwords` globals file cannot recreate login secrets. Keep the operator's password-manager
record and root-only PgBouncer userlist procedure available; otherwise the restore is incomplete. Archive
checksums and a same-cluster `pg_restore --no-owner` test **do not** prove this recovery matrix. Treat the
database as unavailable until every row passes on a fresh disposable cluster. PostgreSQL documents that
`pg_dump` does not include cluster-global roles and that `pg_dumpall --globals-only` is needed for them.
[PostgreSQL 16 backup documentation](https://www.postgresql.org/docs/16/backup-dump.html).

Take a second, off-VM encrypted copy on the operator's encrypted workstation and verify its SHA-256. Keep backup
age, available disk, Azure credit, UTC sync, container health and bounded local logs under observation.

Do not run `up -d` for API/web/proxy until the separately approved staging gate exists and the exact DNS name,
trusted TLS certificate path, Origin, costs and backup/restore are proven. During staging, open only 80/443 in
the NSG after the release check; never publish 3000/8000/5432/6432. To stop, disable ingress first, let web
and API drain under their grace periods, then stop PgBouncer and PostgreSQL; never use `down -v`.

### Staging activation gate — implemented, image-scoped

The reviewed staging-only release is `api/staging_activation.py` (preflight + lifespan) and `api/staging_main.py`
(entry point). Both modules ship in every image but can only open hosted mode from a **release-marked staging
artifact**: `docker/api.Dockerfile`'s `staging` target writes the full Git SHA to a root-owned `0444`
`/opt/udyog/staging-release` marker and runs `uvicorn api.staging_main:app --lifespan on --workers 1`. The default
(and last) `production` target keeps `api.main:app`, `HOSTED_ACTIVATION_ENABLED = False` and no marker, so
environment variables alone can never activate it. A second open gate in one process is refused.

Startup order in the staging artifact (each step refuses startup, leaving no listener and no worker):

1. `image_release()` — marker must be a root-owned, read-only, 41-byte lowercase SHA line, then
   `validate_staging` checks `STORAGE_MODE=hosted`, `UDYOG_STAGING_ONLY=1`, `UDYOG_STAGING_RELEASE` equal to the
   marker, one exact `https://<UDYOG_HOSTNAME>` origin, the ingress allowlist, three distinct `udyog` database URLs
   (`owner@postgres:5432`, `control`/`workspace@pgbouncer:6432`, no `postgres`/`udyog_operator` login), the disabled
   live providers, the registration caps and the agent bounds.
2. `wc.HOSTED_ACTIVATION_ENABLED` is opened for this process only, and `hosted_lifespan` builds the runtime:
   control schema v3, exact control-role privileges, workspace-role exclusion, the provisioning boundary and the
   atomic authorization functions (`az.ensure_ready`), **with the worker pool not started**.
3. The workspace runtime role is re-checked and every workspace directory entry is resolved (version, layout and
   stamp), so an incompatible schema is found before any request or job.
4. Exactly one bounded worker starts (`runtime.execution.start(1)`); any earlier failure closes everything,
   including the engines and any started worker. On shutdown the runtime closes before disposal and the activation
   flag is reset.

Affected files: `api/staging_activation.py`, `api/staging_main.py`, `api/hosted_bootstrap.py`
(`build_from_environment(*, start_workers: bool = True)`), `docker/api.Dockerfile`, `deploy/azure/compose.yaml`,
`deploy/azure/staging.compose.yaml`, `deploy/azure/Caddyfile`, `api/tests/test_staging_activation.py`.

#### Activation contract

The normal image retains `HOSTED_ACTIVATION_ENABLED = False` and cannot be opened by environment settings. The
distinct staging image carries a code-reviewed, release-specific staging marker that is absent from normal builds;
a startup flag must name the **same** release marker, and unknown or empty values refuse startup. The marker is a
deployment identity, not a secret or an authentication bypass.

Before the API socket is bound, the staging image checks all of the following and fails startup on any deviation:

| Boundary | Required staging value or verification |
|---|---|
| Runtime identity | One API instance; `STORAGE_MODE=hosted`; reviewed staging marker equals explicit runtime marker; normal production guard remains False. |
| Browser boundary | One exact HTTPS `UDYOG_PUBLIC_ORIGINS` matching `UDYOG_HOSTNAME`; no wildcard/IP/HTTP origin; secure host-only cookie, CSRF and intended-workspace header policies unchanged. |
| Database | Three distinct owner/control/workspace URLs; owner connects directly; restricted roles use transaction PgBouncer; startup control-v3, workspace-v2, effective no-TEMP, grants and atomic-authorization checks pass. No startup migration. |
| Execution | Explicit finite registration and agent budgets, one bounded worker pool, FakeLLM only, no external LLM key, `WHATSAPP_DRY_RUN=1`, manual outbound, simulation/assisted/media/live market disabled. |
| Deployment | Verified managed-disk daemon gate and sentinel, pinned images, exact network topology, trusted TLS, UTC sync, restorable paired backup and bounded shutdown. |

The activation patch is covered by this negative test matrix. The suite asserts **startup refusal**, not just a
warning, for rows 1-10; rows 11-13 are the runtime policy asserted by the accepted hosted suites:

| # | Negative or boundary case | Expected result |
|---:|---|---|
| 1 | Normal image with any staging flag, or staging image with flag absent | Refuse hosted startup. |
| 2 | Empty, wrong or stale release marker | Refuse; no API listener. |
| 3 | HTTP, wildcard, IP, multiple unexpected origins, or hostname mismatch | Refuse. |
| 4 | Missing/duplicate DB URLs, owner through pooler, restricted role with TEMP or extra grants | Refuse. |
| 5 | Control/workspace version mismatch, missing or altered SECURITY DEFINER function/EXECUTE grant | Refuse. |
| 6 | Missing, zero-as-unlimited or over-cap registration/job budget | Refuse. |
| 7 | FakeLLM off, real provider key present, live market/STT/media/simulation/assisted enabled | Refuse. |
| 8 | Dry-run off or automatic/provider outbound mode | Refuse. |
| 9 | Disk gate fails, wrong UUID, sentinel absent, or Docker restart before mount | Docker refuses startup; no container auto-restart. |
| 10 | Second API instance or a deployment topology with a published internal port | Release validation refuses; no public start. |
| 11 | Trial workspace requests outbound action | Deny; no link or delivery. |
| 12 | Stale approval revision, absent permission, or member delivery attempt | Deny without side effect. |
| 13 | Process death during a durable job, then restart | Lease/fencing recovery; no duplicate admitted job or unsafe effect. |
| 14 | Proxy allowlist empty/malformed, wider than `/32`, wildcard, duplicated or containing the operator address; spoofed forwarding header | Preflight and API startup refuse; Caddy config fails or answers 403; the direct peer address is the only match. |

#### Staging rollback contract

1. Close public ingress at the NSG first; keep SSH restricted. Stop Caddy/web, drain API within its bounded grace
   period, then stop workers/API before PgBouncer/PostgreSQL. From `/opt/udyogsaathi/release`, with the mount
   guard passing, run `sudo docker compose --env-file /etc/udyog/compose.env -f deploy/azure/compose.yaml
   stop -t 30 proxy web`, then the same prefix with `stop -t 60 api`, then `stop -t 60 pgbouncer postgres`.
   Do not use `down -v`.
2. Preserve the data mount, paired backup, image tar/hash manifest, job/audit records and bounded logs. Do not
   reset a database to an older schema merely by downgrading an image.
3. Remove the staging runtime flag and return the Compose image references to the last verified **closed**
   checkpoint. That image must refuse hosted startup. Keep 80/443 closed until a new review.
4. If data rollback is required, restore the paired globals/database backup into a fresh cluster, re-establish
   role passwords and PgBouncer verifiers, and rerun control/workspace version, privilege and authorization
   verification before any API restart. Record which admitted jobs are pending, cancelled or fenced.
5. Verify Docker/systemd disk guard, shutdown and resource cleanup. Reopening ingress is a separate release
   decision after genuine browser acceptance; a rollback does not silently reactivate staging.

### Team tester access (5.12)

Caddy admits the direct peer only, and only when its address is either the operator `/32` or an entry in the
bounded tester allowlist. Nothing else changes: SSH stays operator-only, application login, workspace isolation,
Origin/CSRF checks, quotas and the route allowlist all still apply to an admitted tester. A tester reaches the same
login page as the operator and needs their own fictional staging account; proxy admission is not authentication.

- `UDYOG_OPERATOR_CIDR` — exactly one public `/32`. Retained unchanged.
- `UDYOG_TESTER_CIDRS` — `0..20` public `/32` hosts, space- or comma-separated, present but empty for operator-only.
  `api.staging_activation.ingress_allowlist` refuses a missing value, a range (`/0`, `/8`, `/16`, `/24`), a
  wildcard, IPv6, a loopback/private/link-local/CGNAT address, a duplicate, or the operator address repeated in the
  list. The same validation runs at API startup, so an unsafe list fails closed.

Grant access (all commands as the operator on the VM, from `/opt/udyogsaathi/release`). Collect each tester's
current public IPv4 address, confirm with the person that it is stable for the test session, and edit the root-only
file with `sudoedit /etc/udyog/compose.env`:

```bash
# /etc/udyog/compose.env (root-owned 0600) — restart is not needed for a value-only change
UDYOG_OPERATOR_CIDR=<operator-public-IPv4>/32
UDYOG_TESTER_CIDRS='<tester-1-public-IPv4>/32 <tester-2-public-IPv4>/32'
```

Then re-run the preflight and recreate only the proxy and API containers from the **same** images; no image is
rebuilt and PostgreSQL/PgBouncer/web are untouched:

```bash
cd /opt/udyogsaathi/release
dc=(sudo docker compose --env-file /etc/udyog/compose.env \
  -f deploy/azure/compose.yaml -f deploy/azure/staging.compose.yaml)
"${dc[@]}" run --rm --no-deps api python -m api.staging_activation --check-ingress || exit 1
"${dc[@]}" up -d --no-build proxy api
"${dc[@]}" ps
curl -fsS -o /dev/null -w '%{http_code}\n' "https://$UDYOG_HOSTNAME/api/health"   # from the operator's address
```

Revoke one tester by deleting that address from `UDYOG_TESTER_CIDRS` and repeating the three commands. Revoke
everyone with `UDYOG_TESTER_CIDRS=''`; the proxy then admits only the operator. Treat the file as an access boundary:
never commit it, never paste real addresses into chat or logs, and remove a tester's address when the test session
ends. A tester's ISP may change their address mid-session; the failure mode is a 403 from Caddy, never wider access.

### Staging account recovery and cooldown clearing (5.13)

There is **no** self-service password recovery in this build: no email, SMS, recovery code, security question or
username-only reset route. The hosted login form says so and points a person at the operator. Two operator commands
cover every real case, and neither is a startup hook or a route.

Run both exactly like the other CLI commands (from `/opt/udyogsaathi/release`, both Compose files, the same
root-only env file). `CONTROL_ADMIN_DATABASE_URL` is the only credential involved and it is never printed.

```bash
dc=(sudo docker compose --env-file /etc/udyog/compose.env \
  -f deploy/azure/compose.yaml -f deploy/azure/staging.compose.yaml)
"${dc[@]}" config --quiet || exit 1

# A forgotten password: prompts twice via getpass, revokes every session of the account in the same transaction.
"${dc[@]}" run --rm --no-deps api python -m api.auth_admin reset-password --username <account>

# A stuck temporary cooldown (429): deletes throttle counters only, never a password or a session.
"${dc[@]}" run --rm --no-deps api python -m api.auth_admin clear-throttle --username <account>
"${dc[@]}" run --rm --no-deps api python -m api.auth_admin clear-throttle --address <tester-public-IPv4>
```

Procedure:

1. Confirm the request out of band (the person, a known channel). Never reset on an unverified message, and never
   ask for the old password.
2. Prefer the interactive prompt. `--password-stdin` exists only for a manager or a test script; it reads exactly
   one line. A password never goes in argv, a shell variable that is echoed, an issue, a commit, a log or a chat.
3. The replacement must pass `check_new_password`: 8-128 code points, not in `api/password_blocklist.txt`, not
   derived from the username, NFC-normalised, at most 512 bytes. A rejection names the rule, never the value.
4. Hand the new password over through the same private channel as the request. Every existing session of that
   account is already revoked, so all devices must sign in again.
5. If the person also sees `429 Too many sign-in attempts`, clear the bucket that is actually blocked: the
   **username** bucket for repeated guessing of one account, the **address** bucket for repeated attempts from one
   tester address (several accounts behind one NAT share it). Clearing an address affects every account using it,
   so clear one, not both, unless the evidence needs both.
6. Verify from an allowlisted address: sign in once. A `429` now carries `Retry-After` in whole seconds and the login
   screen shows the wait; a `503` ("busy") no longer consumes an attempt.
7. Record the account, the time, the reason and which command was used. Do not record the password. Local sign-in
   throttle defaults are 10 per username and 50 per address per 15-minute window; the registration throttle is 10
   per address and 100 globally per 30-minute window with a 10-minute block.

### Remaining deployment gates (5.12)

1. **Credit and continuity.** Confirm remaining Azure for Students credit, both P6 billing lines and the full
   duration estimate (section "Budget and sizing gate"). Spending limit stays **On**.
2. **Release record.** Build the staging API target and the hosted web image from a clean, commit-pinned context;
   record the full Git SHA, tar SHA-256 hashes and loaded image IDs. `UDYOG_STAGING_RELEASE` must equal the marker.
3. **Host guards.** Install and restart-verify the `docker.service` drop-in and sentinel; produce actual reboot /
   auto-restart evidence on this VM.
4. **Database.** PostgreSQL init, three roles, SCRAM userlist **before** PgBouncer, then control v3 and workspace v2
   migrations plus `check-privileges` and restricted `verify_authorization`.
5. **Backup proof.** Paired globals/database backup, fresh-cluster recovery and an encrypted off-VM copy, all
   checksummed, before 80/443 opens.
6. **Ingress proof.** Trusted ACME certificate, exact DNS name, NSG 80/443 only, SSH operator-only, Caddy 403 for a
   non-approved peer, and no internal port published.
7. **Acceptance.** The section 7 hosted acceptance table in `docs/deploy/STAGING_5_11_5_12.md` on the real VM, then
   granted/revoked tester access evidence.
8. **UI.** The hosted voice/market-unavailable notice and the 5.12 UI/UX redesign are **out of scope** for this
   checkpoint and are the next milestone.
