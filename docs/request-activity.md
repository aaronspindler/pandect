# Request activity

Pandect can retain one audit record for each HTTP request that reaches its ASGI
application, including anonymous requests, static files, errors and event
streams. A record is finalized when the response ends or the connection is
interrupted. Requests served entirely by an upstream cache or rejected before
ASGI are outside its coverage. Collection is off by default.

## Review requests

Active Django superusers with admin access can open **Request activity** in
Django administration. History remains accessible when capture is turned off.
Browse newest first or filter by a Pandect username or account UUID, exact
client IP, complete versioned browser fingerprint, and inclusive UTC dates.
The account UUID continues to work after a rename or account deletion.
Account searches include activity across signed-in sessions. History is
installation-wide, including searches and uploads from every case.

Open a request for its timestamp, method, endpoint and query, named route when
resolved, protocol, incoming header pairs, authentication state and account UUID
when known, peer and client IP, IP source, browser and device signals, elapsed
time, response status and size, outcome, and request-body details. Browser
family, version, operating system and device type are estimates from available
User-Agent and client hints. The versioned browser HMAC uses normalized
User-Agent and Accept-Language. Similar browsers can share it and a changed
configuration or key can produce a new value. Early responses can have unknown
authentication. Older records only contain fields their collector recorded.

### Headers, search terms and bodies

Header names, values, order and duplicates are retained as presented by ASGI.
Unfamiliar header values remain inspectable. Protection is applied to the
audit copy before it enters private storage. Recognized authorization tokens,
session/CSRF cookies, API keys and similar named credentials use a versioned,
keyed HMAC. Password fields are redacted. The policy also covers recognized
URL userinfo, token-bearing paths, query parameters, referring URLs and
credential fields in supported structured bodies, including SigV4 credentials
in signed S3 and R2 links. To classify an additional header as a credential,
add its name to the comma-separated `PANDECT_REQUEST_ACTIVITY_CREDENTIAL_HEADERS`
setting and reload the web service. Previous values remain available as captured.

Case-search terms, submitted form fields and uploaded file bytes can be retained
in the request target or body. A body belongs to the HTTP request UUID and has
its own lifetime, independent of the case and any saved evidence item. Opaque
payloads and uploaded file contents may contain sensitive data wherever the
sender placed it. Audit access includes that data.

The collector observes only bytes read through Pandect's request admission
controls. It never drains a rejected or unread upload to complete the log.
The detail shows the observed byte count, retained byte count and the reason for
any omission. Redaction can change the retained length.

| Body state | Meaning |
| --- | --- |
| Complete | All admitted bytes were observed to the end and their audit copy was saved. |
| Partial | A prefix of an opaque payload was saved before the transfer stopped. |
| Empty | The application read a complete, zero-byte body. |
| Unread | The application did not read any bytes or observe an end of body. |
| Withheld | The structured or encoded content could not be protected safely. |
| Unavailable | Private storage, the writer or its queue could not accept the body. |

Complete and partial bodies with retained bytes are available as private binary
downloads. A download reports a storage error if the saved file length differs
from the retained byte count. The collector streams opaque bodies and multipart
file parts. The 4 MiB in-memory processing limit applies to JSON bodies,
URL-encoded forms and individual multipart fields. Incomplete forms, malformed
multipart, ambiguous JSON or unsupported encodings can be withheld. JSON
redaction preserves the original bytes of unrelated values, including the exact
spelling of numbers. URL-encoded and multipart forms support UTF-8, including
when the charset is omitted. Limits on concurrent writers, queued bytes and
completion time protect the web process. The PostgreSQL record and SQLite
spool contain body metadata only.

## Set up the hosted service

These steps also apply to self-hosting. Run the standalone commands from the
release image with a nonempty `DJANGO_SECRET_KEY`. The audit commands can use
their own secret and run independently of the case database.
For a Compose installation, add the web environment settings and private
mounts in a local Compose override. Give the ingester its own service using
the same image, its writer credentials and the shared spool.

1. Provision a separate private PostgreSQL database with separate schema owner,
   writer, reader and deletion roles. Give each role a DSN with an explicit
   database name and user. Use `PANDECT_REQUEST_ACTIVITY_MIGRATION_DSN` only for
   `python manage.py request_activity init`. The owner must be able to create
   and upgrade the `request_activity` schema. Apply the runtime grants below
   after initialization.
2. Provision a persistent local SQLite spool and private body directory on the
   storage-owning node. Set `PANDECT_REQUEST_ACTIVITY_SPOOL` to an absolute
   file path and `PANDECT_REQUEST_ACTIVITY_BODY_DIR` to an absolute directory.
   Create their parent spool directory and body directory with mode `0700`,
   owned by the service UID. Mount the same spool for capture, ingestion,
   checks and cleanup. Mount the same body directory for every web process
   serving history or capturing requests and for cleanup. Keep both outside
   paths served by the media server. Budget separate capacity for audit bodies,
   PostgreSQL and its indexes, the spool and journal, and backups, so audit
   growth cannot exhaust storage for evidence or the case database.
3. Run `python manage.py request_activity ingest` as a supervised service with
   `PANDECT_REQUEST_ACTIVITY_WRITER_DSN` and the spool. It acknowledges records
   and gap intervals after commit and retries outages with bounded backoff.
   `ingest --once` processes at most one batch of each. Ingestion can drain the
   spool while web capture is disabled.
4. Configure `PANDECT_REQUEST_ACTIVITY_READER_DSN` and
   `PANDECT_REQUEST_ACTIVITY_DELETION_DSN` on the web service for admin history
   and confirmed deletions. Keep the writer and schema-owner credentials off
   the web service. Supply the deletion DSN to the cleanup command.
5. Set a stable, dedicated `PANDECT_REQUEST_ACTIVITY_KEY` of at least 32 bytes
   and a `PANDECT_REQUEST_ACTIVITY_KEY_VERSION` from 1 to 9999. Increase the
   version when replacing the key. The version distinguishes fingerprints
   across rotations. Supply any custom credential header names before capture.
6. For a directly reachable server, leave
   `PANDECT_REQUEST_ACTIVITY_TRUSTED_PROXIES` empty to record the socket peer
   as the client IP. Behind ingress, set it to exact trusted peer addresses or
   CIDRs. An IPv4-mapped IPv6 address or subnet matches its equivalent IPv4
   peer. The trusted last hop must overwrite the configured header
   (`PANDECT_REQUEST_ACTIVITY_CLIENT_IP_HEADER`, default `CF-Connecting-IP`)
   with one verified address and prevent clients supplying it. In proxy mode
   an untrusted peer, malformed value or ambiguous header leaves the client IP
   unknown. Block unintended direct routes and test the proxy chain with
   synthetic requests.
7. Update the deployment's public notice to describe its collection and
   indefinite retention. Set `PANDECT_REQUEST_ACTIVITY_ENABLED=true` on the
   web service and run the release's ASGI application. Verify an authenticated
   and an anonymous canary in history, retained and protected header values,
   body download, deletion, and denied access for ordinary staff. Check that
   the runtime, SQL and ingress logs do not include the synthetic secrets.
   The [operational console](operations.md#application-logs) uses route,
   status and timing summaries independently of private capture.

### PostgreSQL grants

Connect to the private audit database as its administrator. Substitute the
actual database and role names. The migration role owns the schema and tables.
These are the privileges the runtime roles need for schema revision 3.

```sql
GRANT CONNECT ON DATABASE pandect_audit TO audit_writer, audit_reader, audit_deleter;
GRANT USAGE ON SCHEMA request_activity TO audit_writer, audit_reader, audit_deleter;

GRANT INSERT ON request_activity.events TO audit_writer;
GRANT SELECT (event_id) ON request_activity.deletions TO audit_writer;
GRANT INSERT, UPDATE (last_at), SELECT (started_at, last_at)
    ON request_activity.capture_gaps TO audit_writer;

GRANT SELECT ON request_activity.events, request_activity.capture_gaps TO audit_reader;

GRANT DELETE, SELECT (event_id, body_stored) ON request_activity.events TO audit_deleter;
GRANT INSERT, SELECT, UPDATE (body_pending) ON request_activity.deletions TO audit_deleter;
```

### Upgrade an existing collector

Stop the scheduled `request_activity prune` job and retire its retention role
and credentials. Revoke its delete privileges. Disable old capture, let its
ingester drain normally, and stop it. Back up the private database and spool.
With the new release, run `python manage.py request_activity init` before
starting the new ingester or enabling capture. It preserves existing events,
removes the million-row capacity enforcement and creates the account index,
gap history and deletion ledger. Allow time for index creation on a large store.
The new ingester also accepts buffered records in the earlier format.
Apply the new grants, configure the volumes and secrets, and verify a legacy
lookup and a new canary. There is no age or permanent row limit on history.

## Recover and roll back

Run `python manage.py request_activity check` against the shared spool every
30 seconds while capture is enabled and alert on nonzero exit. It checks
individual web capture heartbeats, the ingest heartbeat, events buffered for
over 60 seconds and known capture gaps within the past five minutes.
The web process keeps serving during audit failures. Its bounded in-memory
queue and 64 MiB SQLite spool absorb short interruptions. A full queue, process
crash or unavailable disk can leave missing requests. Choose **Show
older capture gaps** to continue through intervals within the selected dates.

A crashed or stalled web worker can leave a gap even while other workers are
healthy. The interval starts at that worker's last recorded heartbeat. A crash
before a worker registers can go undetected. Each web worker holds a reusable
lock file beside the spool. Keep these files in place while capture is running.
If worker monitoring fails, a watchdog warns in the web console and capture
continues while the spool accepts events. Ingestion accepts buffered gap
intervals recorded across a backward clock adjustment.
Restore capacity or connectivity and verify that ingestion drains the backlog.
If the audit body volume is replaced while a web process is running, that
process marks new body captures unavailable. Verify the intended volume and
restart the web processes before resuming capture there.

A superuser can delete a single record from its detail page after confirming
the request UUID. PostgreSQL atomically removes its metadata and records a
minimal UUID deletion marker. This prevents delayed spool replay from reviving
the request. Private body removal follows commit. Use
`python manage.py request_activity cleanup` to retry up to 250 pending body
deletions per run. A missing or busy body stays pending. Cleanup reports the
unresolved count and saves its place in a private `.cleanup-position` file
beside the request spool so later records can still be processed. On the
original volume a per-request receipt makes interrupted removal safe to retry.
Restore the volume and repeat cleanup until it succeeds
with zero pending deletions completed. Keep the deletion ledger for as long as
older queues or backups exist.

Back up the audit database including the deletion ledger, the body directory
and a consistent SQLite spool together. Protect and back up the fingerprint
key separately. Keep an up-to-date recoverable copy of deletion markers so an
older snapshot cannot undo a subsequent operator deletion. Test restoration
with synthetic records, including a deleted UUID and an old buffered copy.

For restoration, stop web producers and the ingester and keep admin history
offline. Restore matching data, permissions and volumes. Bring the schema to
the current revision and merge any newer deletion markers before replay or
access. Run `python manage.py request_activity cleanup --orphans` with the
deletion DSN, the restored body directory and its corresponding spool. It
reconciles stored rows against the ledger and removes abandoned bodies while
preserving bodies referenced by buffered or retained events. This offline
command requires the restored request spool and an exclusive directory lock.
Run ordinary cleanup until all pending removals have finished. Restart
ingestion, drain the spool, verify
deleted requests stay absent, and verify retained bodies before reopening
history and capture.

To stop new collection, remove the web opt-in and restart web processes.
Leave the compatible ingester running to drain the private spool. History
continues to use the reader DSN. For an application rollback, keep the current
audit storage and compatible maintenance tools. Withhold audit credentials
from an older web release whose access controls differ, and leave its old
pruner disabled. Preserve the new schema, body volume, spool and ledger.
