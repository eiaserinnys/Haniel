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
