# Backend release and deployment

## Pipeline

On a trusted push to `main` affecting backend/web, or a manual CI run on `main`
with `target: backend` or `all`:

1. Backend unit/integration/workbook tests and the existing container smoke pass.
2. A GitHub-hosted `ubuntu-24.04-arm` runner builds the production ARM64 image.
3. The same image passes the synthetic container import/auth/readiness smoke.
4. A job with `packages: write` publishes `ghcr.io/quenzvezda/lajur-api:sha-<commit>`.
5. The `deploy-production` job, with only `contents: write`, records the immutable
   digest, commit and run number on branch `deploy/production`.
6. Flux on the VPS reads that branch every minute. The Helm chart in the private
   repository `quenzvezda/vps-gitops` stops the old Pod, takes a snapshot, starts the new
   image and waits for readiness. A version that is not ready is rolled back.

**A green CI run means the digest was recorded. It does not mean the new version is
running or healthy**, because CI finishes before Flux deploys. Flux sends each result to
Discord: deployed, failed or rolled back. To check on the VPS:

```bash
sudo flux get all -A
sudo k3s kubectl -n lajur get pods -o custom-columns=NAME:.metadata.name,READY:.status.containerStatuses[0].ready,IMAGE:.spec.containers[0].image
```

The Pod must be ready and its image digest must match `image.yaml` on `deploy/production`.
A healthy public endpoint alone is not proof of a new version: after a rollback the
previous version answers.

PRs and other branches cannot publish/deploy. Main workflow runs are not automatically
cancelled; the production job also has a non-cancelling concurrency group. The job rejects
stale run numbers and conflicting retries; see [Deployment §4a](DEPLOYMENT.md#4a-gitops-deployment-on-k3s)
for these rules and for what write access to the branch allows.

Android-only and ordinary documentation changes skip backend tests, image builds,
publication and deployment. Web Razor Pages and static assets are part of the API
image, so web changes still rebuild/deploy that image. Android signing/publication
continues independently after its own checks. See [CI component selection](CI.md)
for path rules, manual dispatch and required checks.
Backend deployment does not rebuild or replace workbook templates.

## Snapshot, downtime and rollback

The old Pod stops before the new one starts, so each version change has a brief
maintenance window. Android offline entry remains available and sync can retry.

Before a different image starts, `data`, `auth`, `keys`, `templates` and protected
`backups` are archived to `/srv/lajur/snapshots`, outside the application's mounts. The ten
latest archives are kept. If the snapshot fails, the new version does not start. Protected
workbook mutation backups are not pruned by this retention.

If the new version is not ready, Helm restores the previous image, normally within 60–90
seconds. **This does not restore data**, because that could discard transactions. Restoring
a snapshot is an explicit operator decision. The failed digest stays recorded on
`deploy/production` and is not retried by itself; publish a fix through `main`.

These snapshots protect against local deployment failures, not total VPS loss. The daily
off-host backup at 21:00 UTC is separate and unchanged; see
[backup and recovery](BACKUP_RECOVERY.md).

## Holding or rolling back a version

Do not re-run an old CI run: it is rejected as stale. Do not edit the Deployment with
`kubectl` either, because Flux reverts it. Instead:

1. Choose the digest from the history of `deploy/production`.
2. In `vps-gitops`, set `image:` under `spec.values` in `apps/lajur/helmrelease.yaml` and
   commit to `main`:

   ```yaml
   values:
     image: ghcr.io/quenzvezda/lajur-api@sha256:<64 hex>
   ```

3. Check the result in Discord or with `sudo flux get all -A`.

While `image:` is set, CI keeps recording digests but production ignores them. Removing it
deploys the latest recorded digest. Going back to an older version keeps the current data,
so check first that the older version can read it.

## Credentials

CI needs no SSH key or stored secret to deploy: `deploy-production` uses its job's
short-lived `GITHUB_TOKEN`. k3s pulls the image anonymously, so the GHCR package must stay
public. No owner key, template, ledger or receipt enters Actions or the image.

GitHub environment `backend-production` and its SSH key and variables are no longer used by
CI. They are removed together with the rest of the Docker setup.

## Returning to Docker

For a few days after the move, the stopped container, `/etc/lajur` and the files in
`services/api/deploy/` are kept as a way back. The SSH deploy gate is disabled on the VPS.

Both setups use `/srv/lajur`, so stop one completely before starting the other:

1. Suspend HelmRelease `lajur` in namespace `lajur`, scale its Deployment to zero and wait
   until the Pod is gone. Without the suspend, Flux starts it again.
2. Start the Docker container and wait for readiness on `127.0.0.1:18080`.
3. Point the Lajur Nginx site back to port `18080`, then run `nginx -t` and reload.

The container runs the image from before the move, with the current data. New releases do
not reach it, because CI only records digests for Flux.

## Previous SSH deployment

This describes the gate that deployed to Docker before Flux. CI no longer uses it, and it
is kept only while the way back exists. `backup-lajur.py` and `verify_lajur_backup.py` in the
same folder remain in use for the daily backup.

GitHub environment `backend-production` contains:

| Name | Kind | Purpose |
| --- | --- | --- |
| `BACKEND_SSH_PRIVATE_KEY` | Secret | Dedicated CI identity, separate from owner SSH key |
| `BACKEND_SSH_HOST` | Variable | Production SSH address |
| `BACKEND_SSH_KNOWN_HOSTS` | Variable | Host Ed25519 public key pinned through trusted owner SSH |

The deploy identity `lajur-deploy` has no Docker membership and no general sudo.
Its home and authorized keys are root-owned. The key uses `restrict` plus a
forced root-owned gate at `/usr/local/sbin/lajur-deploy`, installed from
`services/api/deploy/deploy-gate.py`. Sudo allows this gate without arguments
and preserves only the additional `SSH_ORIGINAL_COMMAND` variable.
The gate accepts exactly `deploy sha256:<64 hex> <40-hex commit> <positive run>`.
It fixes all paths, image repository and Compose arguments itself.
`production.env` must contain exactly `LAJUR_IMAGE` and
`LAJUR_TRUSTED_PROXY_CIDR`, plus optionally `LAJUR_OTLP_ENDPOINT` (bare
`http(s)://host[:port]`, no credentials or query; [ADR 0013](../adr/0013-opt-in-opentelemetry-export.md)),
which each deploy preserves. Reinstall the gate from this repository before
adding that key: an older installed gate rejects the file as unexpected.

Post-deploy health checks call `https://lajur.solusi-program.online/health/{live,ready}`
pinned to `127.0.0.1` (`curl --resolve`), so they exercise the host's own Nginx,
certificate and API without depending on public DNS or Cloudflare. The `.site`
domain was intentionally allowed to expire in November 2026; gates installed
before that change still check `.site` and roll back every deploy until the
gate is reinstalled.

The deployment client's private key stays in a temporary directory on the
GitHub runner and is removed after use. Registry authentication uses this job's
short-lived `GITHUB_TOKEN`, sent through encrypted SSH stdin; passwords/tokens
are never shell arguments or printed. The root gate uses a temporary root-only
Docker auth directory for the pull and removes it before stopping the service.

Gate changes require a deliberate operator install; ordinary CI could not replace
the root-owned gate, Nginx, Compose file, host configuration, or other services.

The gate stored its snapshots under `/srv/lajur/deploy-backups`, keeping the five latest,
and its record, including the previous image, in `/etc/lajur/deployment.json`.

## Validation

`python -m unittest discover -s .github/scripts` tests the digest update, including stale
and conflicting runs, lost races and real pushes to a local bare repository.

`python services/api/deploy/test_deploy_gate.py` tests rejected commands/input,
stale/conflicting deploys, image identity, credential cleanup, pull failure,
snapshot failure, successful ordering/state and health-triggered image rollback.
CI runs these before building. Host acceptance also checks that the dedicated
key authenticates but cannot execute arbitrary `id`, and that a real digest
deploy retains owner login and service readiness. No deliberate broken image is
deployed to production to test rollback.

First production acceptance of the SSH deployment passed on 2026-10-11 in
[CI run 38106909234](https://github.com/quenzvezda/lajur/actions/runs/38106909234):
source `d1957ac68123c7bed49970230c12afbe4fc2a1d1`, run number `8`, image digest
`sha256:b0e061a162d619c4fccf2eb596d5ed48ecc823ac02ebf10ab0e7aec183881835`.
The host deployment record matches that revision/digest; the API is healthy and
still bound only to loopback. Both external HTTPS health checks pass, owner
browser login still succeeds with a secure session, Nginx validates, and the
unrelated Oracle container remains healthy. The snapshot is mode `0600` and
contains the persistent infrastructure/template directories. The dedicated
SSH key still rejects arbitrary shell commands. This checks backup presence and
archive structure, not an off-host restore exercise or physical-phone session
retention after deployment.

Sources: [GitHub runner labels](https://docs.github.com/en/actions/reference/runners/github-hosted-runners),
[GHCR authentication](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry),
[package permissions](https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility).
