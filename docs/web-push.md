# EDGE notification architecture

## Migration Structure Shift (MSS)

MSS is an independent, default-off event type in Alert Settings. Saving MSS on records the start of the current opt-in interval. Disabling clears that boundary and stops MSS delivery and Inbox visibility. Re-enabling starts a new interval. Both existing scope options apply, with membership evaluated against saved groups.

Migration `028_mss_notifications.sql` adds the preference and notification payload fields and records a release boundary. It leaves existing subscriptions and rows in place. The forward CEL publisher projects committed MSS after publication. Application and publisher recovery can resume the same projection after an interruption. Projection accepts the authoritative sealed MSS and its same-seal formed or refreshed opportunity. Its triggering observation must belong to the forward capture. Its event occurrence and source receipt must be at or after both the release and current opt-in, and at or before the seal. Applying the migration, enabling the preference, replaying history and reconciling evidence do not generate a historical Inbox backlog.

The shared queue uses `mss:<stable canonical MSS ID>` for one logical record. Overlapping groups share that record. Each eligible subscription uses the existing bounded retry and delivery-attempt records. Successful attempts are not sent again by recovery. Provider acceptance and operating-system display remain separate outcomes. The notification timestamp is the canonical MSS occurrence. The payload displays the broken LH or HL price, BUY or SELL and historical IPDA when available. The Inbox and installed worker preserve exact MSS identity, instrument and checkpoint when opening Symbol Workspace.

Production release depends on an approved prospective CEL publisher and evidence access in the target workspace, rehearsal of migration 028 against the target data, and rollout of the updated service worker. Existing Web Push uses the existing device subscription, permission and VAPID configuration. The isolated preview leaves external push disabled. Mocked delivery and browser worker tests do not establish physical iPhone PWA delivery.

## Scope and authority boundary

Web Push is an operational output only. It consumes persisted `MRZ_ACTIVATED`
and `MRZ_MIGRATED` events, durable entries into the existing `Current
production near misses` list, and transitions emitted by the existing
Post-Activation State read model:

```text
TradingView observation
  -> unchanged MRZ engine
  -> active_mrz + mrz_events or current near-miss episode commit
  -> shared Post-Activation State classification
  -> notification background task re-reads the persisted source
  -> logical notification deduplication
  -> active Web Push subscriptions
```

The notification subsystem never changes concentration, qualification,
migration eligibility, successor state, route ownership, or structural
authority. Ingestion creates near-miss episodes by calling the same canonical
A-4-1 current-list evaluator used by the operator UI. Pressure reconciliation
calls the same `classify_post_activation_state` path used by the Operator Card;
it does not define another pressure rule. It never notifies for `ROUTE_CHANGED`;
a route transition is included in the corresponding migration notification.
The webhook response and MRZ commit do not depend on push delivery.

Migration `005_web_push_notifications.sql` is additive. It creates:

- `web_push_subscriptions` for endpoint/key material and delivery health;
- `web_push_notifications` for one logical notification per deterministic
  `mrz_events.event_key`;
- `web_push_delivery_attempts` for per-subscription outcomes.

Migration `006_mrz_migration_notifications.sql` adds immutable old-range,
previous-route, sequence, and domain-event timestamp provenance to logical
notifications. It records existing `MRZ_MIGRATED` event keys as non-deliverable
and stores a migration-notification cutover. Recovery accepts migrations only
when the triggering observation was received after that cutover. Together with
the activation baseline from migration 005, this prevents deployment, restart,
or deterministic MRZ replay from sending historical transitions. Neither
migration updates `observations`, `active_mrz`, or `mrz_events`.

Migration `008_operator_promotion_near_miss_notifications.sql` extends the
logical outbox with `MRZ_NEAR_MISS` candidate provenance and creates durable
near-miss episodes. One continuous membership episode produces one logical
notification even when its exact candidate evolves. Exit followed by re-entry
is a new episode. Existing candidates are baselined as non-deliverable on their
first observed post-migration replay, so application startup, recovery,
duplicate webhooks, and deterministic replay do not send historical near
misses.

Migration `009_post_activation_pressure_notifications.sql` adds a downstream
`post_activation_pressure_states` record keyed by symbol and current
`activation_event_id`, extends the logical outbox with
`POST_ACTIVATION_PRESSURE_CHANGED`, and records a pressure-feature cutover.
First evaluation of a lifecycle that predates the cutover persists its current
state without sending. New lifecycles begin with the classifier's neutral
baseline. A later change into `UP` or `DOWN` creates one logical notification;
neutral transitions are persisted without a notification. Neither the table nor
the reconciler writes `active_mrz`, `mrz_events`, or observations.

## Configuration

Configure all three values together in the remote `.env`:

```text
WEB_PUSH_VAPID_PUBLIC_KEY=...
WEB_PUSH_VAPID_PRIVATE_KEY=...
WEB_PUSH_VAPID_SUBJECT=mailto:operator@example.com
```

The private key remains server-side. The config endpoint returns only the
public key. Do not commit generated keys and do not rotate them casually;
rotation invalidates existing browser subscriptions.

After building the application image, generate a new pair with:

```bash
docker compose build edge2-app
docker compose run --rm --no-deps edge2-app python3 scripts/generate_vapid_keys.py
```

Copy the three printed values into `/home/tony/edge2/.env`, replace the example
subject with the operator contact, and retain mode `600` on that file. The
utility prints keys but does not write them into the repository.

## API and browser flow

```text
GET    /api/notifications/config
POST   /api/notifications/subscriptions
DELETE /api/notifications/subscriptions
GET    /api/notifications/events?after=<logical-id>
```

The browser asks for notification permission only after the operator presses
`Enable MRZ Notifications`. It registers `/service-worker.js`, subscribes with
the public VAPID key, and persists the endpoint. The UI detects unsupported,
denied, subscribed, disabled, expired/revoked, and server-unconfigured states.
It does not repeat the permission prompt after denial.

Subscription payloads require an absolute HTTPS endpoint plus bounded
base64url `p256dh` and `auth` values. Duplicate endpoints are updated and
re-enabled. A 404 or 410 response from a push service permanently disables the
subscription; other failures are recorded without changing MRZ authority.
Endpoint/key material is not written to application logs.

V1 allows at most three delivery attempts per logical notification and
subscription. HTTP 404/410 expires the subscription, success is terminal, and
timeouts, network exceptions, HTTP 408/425/429, and HTTP 5xx remain retryable.
Other provider 4xx responses are recorded as non-retryable for that
notification without disabling the subscription. Retries retain the same
logical `source_event_key` and are resumed by a later webhook processing pass
or startup recovery; there is no tight retry loop and push work remains outside
the authoritative webhook transaction.

The in-site toast polls only logical notification records. It does not infer an
activation, migration, or pressure state in the browser. The service worker has no
`fetch` handler and does not cache or intercept operational HTML or MRZ API
responses.

## Payload and deep link contract

Every new payload carries one server-built, machine-readable `destination`.
The worker never infers a route from title or body text. Route construction is
centralized in `build_push_destination`; unsupported or malformed context
falls back to `/`.

| Event type | Destination |
| --- | --- |
| `MRZ_ACTIVATED` | `/diagnostics/mrz-robustness?symbol=<symbol>#active-mrz` |
| `MRZ_MIGRATED` | `/diagnostics/mrz-robustness?symbol=<symbol>#migration-history` |
| `POST_ACTIVATION_PRESSURE_CHANGED` | `/diagnostics/mrz-robustness?symbol=<symbol>#post-activation` |
| `MRZ_NEAR_MISS` | `/diagnostics/activation-feasibility?symbol=<symbol>&candidate=<64-hex-id>#current-production-near-misses` |

`PRODUCTION_CONFIRMATION` is not a Web Push event in the current repository;
this navigation-only change does not introduce a new notification semantic.
The existing `url` key remains as a compatibility field while installed
workers update: activation and migration retain their prior symbol-aware
monitor URL there, while the current worker reads only `destination`. A legacy
payload without `destination` therefore safely opens `/` in the current worker.

The compact JSON payload contains:

```json
{
  "version": 2,
  "event_type": "MRZ_MIGRATED",
  "event_id": "BTCUSDT:2:MRZ_MIGRATED:event-8",
  "source_event_key": "BTCUSDT:2:MRZ_MIGRATED:event-8",
  "source_trigger_event_id": "event-8",
  "event_sequence": 2,
  "title": "BTCUSDT MRZ Migrated",
  "body": "BTD → STR · 77,309.19–77,436.91 → 82,040.41–82,226.01",
  "symbol": "BTCUSDT",
  "previous_route_owner": "BTD",
  "route_owner": "STR",
  "previous_mrz_lower": "77309.19",
  "previous_mrz_upper": "77436.91",
  "mrz_lower": "82040.41",
  "mrz_upper": "82226.01",
  "occurred_at": "2026-08-20T12:00:08Z",
  "migrated_at": "2026-08-20T12:00:08Z",
  "destination": "/diagnostics/mrz-robustness?symbol=BTCUSDT#migration-history",
  "url": "/?symbol=BTCUSDT"
}
```

A near-miss payload uses `event_type: MRZ_NEAR_MISS` and includes the exact
candidate identity, evaluator identity, candidate bounds/midpoint and time,
route/location, required percentage, fixed `1.00` production threshold,
shortfall, and supporting count. Its deep link is:

```text
/diagnostics/activation-feasibility?symbol=<symbol>&candidate=<64-hex-id>#current-production-near-misses
```

The page focuses the exact card. If the candidate changed or the episode
resolved, it says so and shows the latest current state rather than promoting
stale evidence.

A pressure payload uses `event_type: POST_ACTIVATION_PRESSURE_CHANGED` and
includes the lifecycle activation event, previous/current direction, evaluation
time, the current Post-Activation State counts and displacement, plus the
current diagnostic successor status. Its same-origin deep link is:

```text
/diagnostics/mrz-robustness?symbol=<symbol>#post-activation
```

The Operator Card fetches current authoritative state, focuses the exact symbol,
and expands its existing Post-activation observations disclosure. No analytical
state is embedded in the URL.

All MRZ fields are copied from the persisted authoritative event. Migration old
bounds come from `MRZ_MIGRATED` provenance, never from current `active_mrz` UI
state. The service worker accepts only the same-origin `/` monitor route with a
validated symbol query, the exact symbol Operator Card path with one of the
`active-mrz`, `migration-history`, or `post-activation` sections, or the exact
Activation Feasibility candidate path above. It closes the notification and
navigates then focuses an existing EDGE window when possible, or opens one new
window directly at the destination. External or unexpected paths fall back to
`/`.

## Deployment

Normal Git deployment remains unchanged:

```bash
make test
./scripts/deploy-remote.sh
```

Application startup applies migrations `005`, `006`, `008`, and `009` before
Uvicorn starts.
It is also safe to run the existing explicit migration command:

```bash
make migrate
```

The ingress continues to inject the TradingView secret only for the exact
webhook path. It now also proxies the monitor, static/PWA assets, diagnostics,
and `/api/` routes through the existing HTTPS ngrok origin. The fallback route
still returns 404. HTTPS is mandatory for service workers and Web Push.

EDGE has no account/session layer. The notification API therefore follows the
existing single-operator access model. The stable URL must not be treated as a
credential; if wider URL exposure is possible, enforce an operator access
policy at the existing HTTPS edge without changing the app's Web Push origin.

## iPhone Home Screen verification

Use development/test data only; do not manufacture production MRZ authority.

1. Deploy the reviewed commit and VAPID environment values over the existing
   HTTPS origin.
2. On iPhone with iOS 16.4 or later, open the EDGE root URL in Safari or a
   browser that offers Add to Home Screen.
3. Use Share -> Add to Home Screen, then launch `EDGE MRZ` from its icon.
4. Press `Enable MRZ Notifications` and allow notifications.
5. Verify one enabled row exists without selecting private key material:

   ```sql
   SELECT id, enabled, created_at, last_success_at, last_failure_at
   FROM web_push_subscriptions;
   ```

6. In a development/test environment, submit exact observation sequences that
   first produce one current production near miss, then one authoritative
   `MRZ_ACTIVATED` event, one new pressure transition, and one later
   `MRZ_MIGRATED` event.
7. Put EDGE in the background and verify one iOS system notification appears
   for the near-miss episode and for each notifiable transition, with no separate
   `ROUTE_CHANGED` alert.
8. Tap the near-miss notification and verify EDGE focuses the exact candidate;
   tap an activation notification and verify the Active MRZ header is focused;
   tap a migration notification and verify migration history is expanded; tap
   the pressure notification and verify the current symbol Operator Card opens
   with Post-activation observations expanded.
9. Continue a near-miss episode, retry confirming webhooks, run recovery, and
   restart the service. Confirm that no duplicate logical notification or
   system alert is produced.

On iPhone/iPad, Web Push is available to Home Screen web apps on iOS/iPadOS
16.4 or later, and permission must be requested from a direct operator gesture.
Focus modes and per-app notification settings can suppress visible alerts.
Icon badge counts are intentionally deferred: V1 supplies notification badge
artwork but does not invent an unread count.
