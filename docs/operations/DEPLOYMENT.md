# Deployment

## 1. Target environment

- Ubuntu Linux VPS;
- single-node k3s, managed by Flux from the private repository `quenzvezda/vps-gitops`;
- Docker, still used by other services on the host;
- existing domain;
- existing reverse proxy/Certbot automatic TLS renewal.

Production Lajur runs as a container in k3s, namespace `lajur`. It ran in Docker
Compose until 2026-12-26; that setup is kept for a few days as a
[way back](BACKEND_RELEASE.md#returning-to-docker).

## 2. Network shape

```text
Internet
   │
 :443 HTTPS
   ▼
Host Nginx / existing reverse proxy
   │
   │ http://127.0.0.1:30080 (NodePort, loopback only)
   ▼
k3s: Service and Pod lajur, namespace lajur
```

The API port should not be publicly exposed.

HTTP/80 may redirect to HTTPS.

Suggested host:

`lajur.solusi-program.online` (Cloudflare proxied). The first deployment on
2026-10-10 used `lajur.solusi-program.site`; that domain was intentionally
allowed to expire in November 2026 and its Nginx site and certificate were
removed from the VPS. The `.site` bootstrap templates in `services/api/deploy/`
are historical.

Actual domain remains deployment configuration. The Docker setup used the
configuration under `services/api/deploy/` and loopback port `18080`; see
[the VPS runbook](VPS_BOOTSTRAP.md) for that setup, Nginx and TLS.

## 3. Persistence

The Pod mounts these host directories, the same ones the Docker container used:

```text
/srv/lajur/data
/srv/lajur/backups
/srv/lajur/templates
/srv/lajur/auth
/srv/lajur/keys
/srv/lajur/staging
```

Two instances must never use `/srv/lajur` at the same time: SQLite and the workbooks
are written directly to disk. The Deployment therefore has at most one replica and
stops the old Pod before starting the new one, and the Docker container must stay
stopped while k3s runs Lajur.

Container replacement must not remove data/session keys. Every mounted directory except
`templates` must be writable by the container user (`APP_UID`, 1654 in the .NET images);
`/health/ready` fails when one is not.

## 3a. Reverse proxy and forwarded headers

The API trusts `X-Forwarded-For`/`X-Forwarded-Proto` only from loopback and from the networks in
`Lajur:ReverseProxy:TrustedNetworks`. The development compose uses
`LAJUR_TRUSTED_PROXY_NETWORK`. In production the chart sets it to `10.42.0.1/32`, the
address NodePort traffic from the host arrives from, rather than the whole Pod range.
This gives per-client login rate limits instead of one shared limit for everyone behind the proxy,
and the `https` scheme the browser cookie (`__Host-`, `Secure`) requires.

Minimal host Nginx location (TLS/Certbot config stays as already managed on the VPS):

```nginx
location / {
    proxy_pass http://127.0.0.1:30080;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto $scheme;
    client_max_body_size 30m;   # workbook uploads
}
```

Browser login to the web viewer requires HTTPS; plain `http://localhost` works only on the
machine itself.
The original `.site` configuration uses DNS-only access to Nginx. The additional
`.online` site uses Cloudflare proxying with scoped, trusted real-IP handling.
See [the domain rollout record](VPS_BOOTSTRAP.md#additional-online-domains-2026-10-25)
for the active host configuration, certificates and rollback backup.

## 4. GitHub Actions

Recommended pipeline:

```text
push/merge to main
  ↓
dotnet restore/build
  ↓
unit tests
  ↓
integration/workbook tests
  ↓
docker build
  ↓
push image to registry (GHCR)
  ↓
record its digest on branch deploy/production
  ↓
Flux on the VPS pulls the branch
  ↓
snapshot → new Pod → readiness (automatic rollback on failure)
```

Android CI can be separate:

```text
Gradle lint/test/build debug/release candidate
```

The current CI builds a verified signed APK after checks pass on `main`.
Successful main builds are automatically published to public GitHub Releases.
The Android app checks these releases and supports verified download/install
from Login and Settings. See [Android release operations](ANDROID_RELEASE.md).
Native ARM64 registry publication and recording the production digest have
dedicated CI jobs; see [backend release operations](BACKEND_RELEASE.md).

Do not require emulator UI E2E for ordinary deployment.

### 4a. GitOps deployment on k3s

Deployment is pull-based: CI has no access to the VPS or to `vps-gitops`.

```text
publish-backend (image digest)
  └─ deploy-production → commit to branch deploy/production in this repository
                           → Flux on the VPS pulls it → k3s namespace lajur
```

The orphan branch `deploy/production` holds only `image.yaml`, a ConfigMap with the
image `digest`, its source `revision` and the CI `run` number. `deploy-production`
runs `.github/scripts/update_gitops_digest.py`, which changes only those three values
and fails if the file has another shape:

- a run older than the recorded one is rejected;
- the recorded run with the same image makes no commit; with another image it fails.

When a push is rejected, the script fetches the new tip and applies these rules again,
at most five attempts in total. It never force-pushes, and fails if the branch is
missing instead of recreating it.

**A green CI run means the digest was recorded, not that the Pod is healthy.** Check the
result in Discord or on the VPS, and see
[backend release operations](BACKEND_RELEASE.md) for snapshots, rollback and holding a
version.

CI stores no credential for this path. The job uses its short-lived `GITHUB_TOKEN` with
`contents: write`. That permission covers this whole repository, so the job must contain
only checkout and the script. In the cluster, Flux applies the branch with an account that
can only get and patch that one ConfigMap, and the chart fixes the image repository and
rejects anything but `sha256:<64 hex>`. Anyone who can write the branch can therefore run
any published `lajur-api` image in production, with access to production data, but cannot
change other cluster objects. The branch has no protection rule.

The trial in namespace `lajur-trial` reads branch `deploy/k3s-trial`, which CI no longer
updates. It stays on the last digest recorded there.

## 5. Deployment safety

A backend deployment must not mutate workbooks just because the application starts.

Schema/workbook migration must be an explicit controlled operation with backup and validation.

Never store workbooks inside the Docker image.

## 6. Secrets

Use GitHub Actions secrets and/or host-only environment/secrets.

Do not commit:

- JWT/signing keys;
- production passwords;
- SSH keys;
- real workbooks;
- receipts;
- refresh tokens.

## 7. Logs

Prefer structured stdout logs and container log rotation.

Suggested logging bounds:

- max size around 10 MB/file;
- a small retained file count such as 5.

Exact values may be adjusted.

Financial payloads should not be logged at info level.

## 8. Health checks

CI checks both endpoints on the image before publishing it. In k3s the chart's probes use
`/health/live` (startup and liveness) and `/health/ready` (readiness).

A version that does not become ready is rolled back automatically to the previous image.
Data directories remain version-independent.

## 9. Development environments

Use sanitized workbook fixtures in repository tests.

Do not use the owner's real financial workbook as a committed test fixture.

## 10. Agent-assisted first bootstrap and routine releases

This section records the reasoning for the original Docker deployment. Routine releases
now follow section 4a and need no deploy identity on the VPS.

The recommended first deployment is a supervised, one-time bootstrap. The agent
prepares a reviewable host configuration and executes it through temporary SSH
access after the owner grants that access. Inspect the host first, keep the
owner's emergency access available, verify the new service and TLS, then revoke
the temporary bootstrap key. An MCP SSH tool can provide the interface, but
server-side SSH and Linux permissions determine its actual authority.

Routine deployment should use a separate CI key restricted on the VPS to a
root-owned Lajur deploy operation. It should accept only a validated image
digest, update only the API service, check health, and support rollback. Do not
give the deploy identity unrestricted shell, sudo, or Docker daemon access;
membership in the `docker` group grants root-level privileges. Keep the
production Compose configuration distinct from the current local `build:`
configuration, which uses `lajur-api:local`.

The proposed CI sequence is: test on merge to `main`, build and push an image
to the chosen registry, invoke the restricted deploy operation with its digest,
then check readiness. Ordinary image releases should require no interactive
VPS session. Host administration, secret rotation, recovery, and explicit
workbook migrations remain separate operations.

See [the VPS agent access research](../reference/VPS_AGENT_DEPLOYMENT_RESEARCH.md)
for the security reasoning, implementation options, and source references.
