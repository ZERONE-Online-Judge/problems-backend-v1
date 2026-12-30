# Problems API/web blue-green deployment

`release.sh` is the production entry point. It archives exact, clean main commits,
starts HTTP-only standby processes, verifies their release IDs and the frontend
update manifest, then reloads Nginx. The current and previous releases stay live for rollback. After a successful
deploy, the controller also attempts `park-retired`. It checks both gateways,
the retained static files, release identities and established connections,
then gracefully stops obsolete HTTP processes. It never removes containers,
worker data, images or archived assets. A failed check defers retirement.
Run `deploy/release.sh park-retired` again after old connections drain. The shared SQLite database, packages, queue rows and Core
job IDs are never reset, copied to a fresh database, or deleted.

## First installation

For a **new** bridge, load `deploy/bluegreen/compose.edge.yaml` after the API's
`compose.yaml` and the frontend's `deploy/compose.web.yml` during initial setup.
It pins the public anchor's **Docker** IPv4 address to `172.18.255.254` outside
the dynamic pool. If the subnet overlaps another network, set
`PROBLEMS_BRIDGE_SUBNET`, `PROBLEMS_BRIDGE_POOL` and `PROBLEMS_EDGE_IPV4` together.
Keep the anchor inside the subnet and outside the pool. The LAN binding and
NPM allowlist remain independent of this address.

The public anchor forwards catalogue searches directly to the API. Install
the matching controller and edge template together. The API trusts the
forwarded client IP only from the pinned anchor. Search limits default to
monitoring. Set `PROBLEMS_SEARCH_DRY_RUN=off` in the controller environment
to enforce them on the next route switch. Keep the setting across releases.

Never apply that overlay to an existing installation. Recreating the bridge or
anchor would disrupt retained slots. An existing dynamic anchor needs an in-place
Docker network reattachment with a fixed IPv4, preserving its aliases and ports.
Coordinate that change with the stored edge IP and each retained web slot's
trusted /32 in both the running Nginx configuration and its startup template.
The controller checks Docker's configured and live addresses against the recorded
IP. Deployments and rollbacks also fetch the target release from the anchor
before switching routes or draining the worker.

The current public Nginx container owns the same private IP and port 80 used by
NPM. It has a writable root filesystem and no configuration mounts. Bootstrap
keeps that exact container as the public anchor and reloads its configuration;
NPM and public ports do not change. Both the generated configuration and image
entrypoint template are persisted in its writable layer. Canonical configuration,
legacy backups, protected environment and all retained assets are also saved
under `/opt/zoj/.deploy/problems-bluegreen` on the host.

The existing API owns private port 8073 and also runs dispatch/recovery. It cannot
share that host port with a proxy. Bootstrap first switches public browser traffic
to a healthy HTTP-only standby, gracefully drains the old API (including current
requests and validation/dispatch threads), then starts a dedicated worker and a
fixed private proxy at the **same existing private IP:8073**. Private Core/Editor
clients can see a short connection gap during that first handoff. This is not a
claim of zero downtime for the initial migration. No alternative NPM port or
public upstream change is needed. Existing requests get time to finish; there is
no forced kill or lease reset. Future releases use reloads behind the fixed ports.

Before installation, recheck live container IDs, port bindings, volumes, rootfs,
network and the initial cutover plan. Example (replace both full IDs and SHAs):

```sh
./deploy/release.sh bootstrap API_SHA WEB_SHA \
  --expected-api-id FULL_LIVE_API_ID \
  --expected-edge-id FULL_LIVE_WEB_ID \
  --accept-private-port-handoff
```

This is an explicit one-time operation. Ordinary `deploy` refuses to bootstrap
implicitly. The original legacy API is also retained stopped. If the first installation must
be reversed, `release.sh rollback-bootstrap --accept-private-port-handoff` explicitly
restores that original API and public configuration, with the same one-time
private-port handoff limitation. Ordinary `rollback` only switches between
qualified blue/green releases and does not silently reverse the infrastructure.

The first new API commit must include the API-only/worker roles. A pinned source
capability marker and the built image contract label reject older revisions before
any HTTP container can start; the health response also verifies the HTTP-only role.
The web commit must produce `version.json` with matching revision and version.

## Routine releases

```sh
./deploy/release.sh status
./deploy/release.sh deploy API_SHA WEB_SHA
./deploy/release.sh rollback
```

Both revisions must be full lowercase SHAs contained in a verified local main
ref, and both source checkouts must be clean. The roots default to
`/opt/zoj/problems_backend_v1` and `/opt/zoj/problems_frontend_v1`; use
`release.sh --root /other/root ...` to change the deployment root.

Production keeps `--root /opt/zoj`, including its existing global deployment lock.
If the existing checkouts contain another history, create clean detached worktrees
under `/opt/zoj/problems-bluegreen/{problems_backend_v1,problems_frontend_v1}` and
pass `--source-root /opt/zoj/problems-bluegreen` before the action. This changes
only source lookup; state, releases and both locks remain under `/opt/zoj`.
The selected source root is recorded at bootstrap and reused by later releases
unless explicitly overridden. Existing checkout files need no reset or checkout.

```sh
CONTROLLER=/opt/zoj/controllers/problems-bluegreen/API_SHA/deploy/release.sh
"$CONTROLLER" --root /opt/zoj --source-root /opt/zoj/problems-bluegreen \
  bootstrap API_SHA WEB_SHA --expected-api-id FULL_LIVE_API_ID \
  --expected-edge-id FULL_LIVE_WEB_ID --accept-private-port-handoff
```

- A web-only release starts no API or worker, drains no worker, and leaves login
  sessions and in-flight judging intact. `/version.json` is never cached. The
  shared update banner waits for drafts, transfers and judge polling to be safe.
- API standby startup uses SQLite `mode=ro`; it does not initialize/migrate,
  recover temporary workspaces or run any dispatcher. Its schema signature must
  match the existing database. A change to `problems_service/db.py` is blocked
  until a separate compatible migration has been reviewed. Rollback does not
  downgrade a database.
- Only the dedicated worker initializes the database, recovers workspaces and dispatches. A shared-volume
  `flock` prevents two new workers from owning dispatch concurrently. SIGTERM
  awaits in-flight jobs and validation threads before releasing the lock. A
  300-second drain deadline stops the controller, **never** kills the worker.
  The old worker must exit before a new worker can start. The original legacy
  worker has no lock, so bootstrap explicitly waits for it to exit first.
- Gateway configuration is tested before reload. A failed routine transition
  restores the previous routes and worker where it can do so safely. Interrupted
  or uncertain transitions retain a protected journal and block further deploys.
- Old hashed assets are copied into the anchor and retained on the host for old
  browser tabs. Recursive error pages allow both upstream 404s to reach the
  retained local fallback. Missing assets return 404; they never become SPA HTML. Active and
  previous web slots are tried before the retained asset fallback.
- No `compose down`, data-volume removal, database write for deployment, live
  job cancellation, public authentication restart or Core policy change is used.

## Recovery and operational boundaries

```sh
./deploy/release.sh recover
```

After inspecting the protected pending journal, this explicit command drains any
candidate worker without a forced kill and restores the recorded former owner and
routes. For an interrupted bootstrap it removes only the owned stateless private
proxy, restarts the exact legacy API container, and restores the legacy public
configuration. If a drain remains unfinished, recovery also stops with its
journal intact. Keep the healthy staged public route while investigating rather
than pointing users back at an API which is about to exit.

Do not run the old archived Compose replacement script or recreate the anchor.
Docker restart preserves its writable configuration; Docker recreation does not.
The helper pins anchor ID/image/IP and refuses a replaced anchor. Recreating that
anchor requires an explicit repair plan using the saved canonical config and
asset directories, with a separately reviewed port-80 handoff. The anchor and
private proxy are stable infrastructure, not release slots.

No release containers or old assets are pruned automatically. Operators must
monitor disk usage and separately review cleanup only after all required rollback
and old-browser retention windows have elapsed. Staging requires at least 2 GiB
available memory and 4 GiB free disk; it keeps the actual API CPU, memory, PID,
shared-memory and open-file limits. The first live capacity snapshot on this task
reported 8 vCPUs, 15.6 GiB total / 14.6 GiB available RAM. Recheck fresh capacity
before executing; this historical measurement is not a reservation.

Private state and snapshots contain credentials or internal routing details and
must remain mode 0600 under the private deployment directory. CLI output contains
only revisions, color, rollback availability and retained release count. Public
verification fetches only the unauthenticated health and frontend manifest; no
user submissions or testcases are created by deployment.

Unit tests exercise source pinning, read-only standby startup, worker exclusivity
and graceful in-flight drain, web-only preservation, failed transition rollback,
uncertain drain recovery, trusted-proxy/cookie separation, and retained asset 404
behavior. A live pre-switch Nginx syntax test, frontend manifest/release checks and
post-switch HTTPS checks remain mandatory; these are run by the helper on the VM.


## Optional frontend language-service variant

The language service stays disabled by default. After its separate gateway and
ticket issuers are provisioned, an operator can explicitly build the enabled
frontend with the same source commits:

```sh
/opt/zoj/deploy-problems --frontend-lsp-enabled true deploy API_SHA WEB_SHA
/opt/zoj/deploy-problems --frontend-lsp-enabled false deploy API_SHA WEB_SHA
```

Install the qualified controller from this source revision and update the stable
operator entry before using the new option; an older pinned controller rejects
it. The option is global and goes before the action. When omitted, a routine release
preserves the active release setting; installations without a recorded setting
start with false. The chosen boolean is part of the retained release record.
A flag-only change stages a new web container without starting or draining API
or worker containers. Its image and frontend update version use `WEB_SHA-lsp`
when enabled, while `revision` and `release.txt` remain `WEB_SHA`. The disabled
variant uses the original `WEB_SHA` version. Health checks require the exact
variant, so an older frontend that ignores the build flag cannot be activated.

Hashed assets are archived separately for both variants. Rollback restores the
retained web image and flag together. This frontend option does not create a VM,
configure credentials or enable backend authorization by itself. New source and
configuration must still pass the normal pinned-source and schema safeguards.
