# Hub access

Keep the existing `AUTH_BEARER_TOKEN` value when upgrading. This approval key
allows every `/api/` request, including approve, reject, approve-all and service
commands, and the live dashboard at `/ws/dashboard?token=…`. Google sign-in
and the iPhone app continue to use the approval key.

For monitoring, set a separate optional `AUTH_READ_TOKEN`. It allows only
GET on `/api/orch/pending`, `/api/orch/nodes` and `/api/orch/history`.
Other API requests return 403 with this key. It cannot open the live dashboard.
The hub refuses a read key without a distinct approval key.

1. Give scripts their keys first. Send `Authorization: Bearer <key>` over
   HTTPS. Keep keys out of logs, including proxy query logs.
2. Set the matching environment variables on the hub and restart it.
3. Request `GET /api/orch/pending` without credentials and verify HTTP 401.
   Repeat with each configured key and verify HTTP 200.

With both keys unset, anyone who can reach the hub can issue commands.
The hub warns at startup, the dashboard shows a warning, and the nodes
response includes `"keyless": true` (false when protected).

See [the multi-admin design](../docs/design/multi-admin.md).

## Change history

Upgrade the hub before the machines. Older machines can keep using their
existing approval and automatic permit messages. An old hub ignores the new
records message and cannot acknowledge delivery.

Set `ORCH_HISTORY_RETENTION_DAYS` to a positive integer (default 365). The
hub removes older entries at startup and hourly. There is no operation to
edit or remove an individual entry. A failed write is logged and the action
continues. Repeated authentication refusals for the same action, target,
machine, method and actor kind are grouped for an hour. Unauthenticated
`/api/*` refusals group unknown paths under `/api/*` (and non-standard methods
under `OTHER`), `/ws/node` refusals record `node_id` only for known machines,
and `GET /auth/logout` records sign-out only when a valid session exists.

Use the approval key for `GET /api/orch/records`. The read key cannot open
it. The `records` array is newest first. Set `limit` (1–500, default 50),
filter by `node_id`, and pass the last row's URL-encoded `cursor` as `before`
for the next page. A timestamp with a UTC offset also works as an exclusive
cutoff. Each row identifies its source (`hub` or `machine`).

For hub approvals the hub checks the key and the signed Google session.
A valid session identifies the email. Otherwise the actor is the approval
key, or “No key” on an unprotected hub. A cookie alone grants no access.
The optional `approved_by` on approve is saved as `reported_approved_by`.
Approve, reject, approve-all and service commands also accept a `reported_by`
object with string fields `agent`, `session` and `person`. These claims are
limited to 256 characters each and never determine the actor.

### Machine reports

Send up to 100 records on the authenticated node socket. Use the connected
machine's name, a stable entry ID unique on that machine, and timestamps
with a UTC offset. The machine supplies the actor for these rows. Keep
credentials out of all fields. Use null for an absent actor ID or detail.

```json
{"type":"change_records","node_id":"worker-1","records":[{"entry_id":"evt-1","at":"2026-12-18T10:00:00Z","actor_kind":"local","actor_name":"Local page","actor_id":null,"action":"restart","target":"web","outcome":"sent","detail":null}]}
```

The hub replies only on the sending connection. Retry unacknowledged IDs.
Replays are acknowledged again and stored once per machine.

```json
{"type":"change_records_ack","entry_ids":["evt-1"]}
```

## Copy hub history to Soulstream

Set `ORCH_AUDIT_COPY_URL` to the Soulstream base URL and set
`ORCH_AUDIT_COPY_CLIENT_ID` and `ORCH_AUDIT_COPY_CLIENT_SECRET` to the
hub's registered OIDC web client credentials. Enable audit ingest for that
client in Soulstream. The hub trims surrounding whitespace from all three
settings and logs a warning for incomplete configuration or an HTTP
destination outside loopback. Copying starts only when all three settings are set.

When copying and hub API authentication are enabled, an approve bearer token
can read `pending` and `last_success_at` at `GET /api/orch/audit-copy/status`.
The timestamp records the last acknowledged batch. The hub retries failed
requests and logs the ID and reason for entries Soulstream rejects.
Existing hub and Soulstream retention still
apply, so an outage longer than the retention window can leave expired
records unavailable for copying.
