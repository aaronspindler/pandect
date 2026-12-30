# Request activity

Pandect can retain one audit record for each HTTP request that reaches its ASGI
application, including anonymous requests, static files, errors and event
streams. Capture saves the request to PostgreSQL at arrival and adds the outcome
when the response ends or the connection is interrupted. **Completion unrecorded**
means the request is still running or its worker stopped before saving the
outcome. On graceful shutdown the writer closes admission and drains accepted
completions before retiring the producer. Requests served entirely by an upstream cache or rejected before ASGI
are outside its coverage. Collection is off by default.

## Review requests

Active Django superusers with admin access can open **Request activity** in
Django administration. History remains accessible when capture is turned off.
Browse newest first or search by Pandect username, account UUID or exact
client IP. Open **Filter by date or fingerprint** to add inclusive UTC dates
or a complete versioned browser fingerprint. The section stays open after
you search by date or fingerprint, and when a field needs correction.

The account UUID continues to work after a rename or account deletion.
Account searches include activity across signed-in sessions. History is
installation-wide, including searches and uploads from every case.

Check capture warnings above the results before interpreting gaps. Expand
**Fingerprint** in a result to inspect its full value, or select the UTC
timestamp to open the request. Select an account, IP or fingerprint in the
request details to find matching activity. **Back to filtered requests**
restores the previous filters and page. Search criteria travel by POST to
keep them out of the address bar. Deletion requires a separate confirmation
showing the request, UTC timestamp and request ID.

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
sender placed it. Audit access includes that data. When collection is on,
the [evidence intake](evidence.md#investigator-workflow) file notice warns
about this separate copy. Preview restrictions do not redact the upload.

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
file parts. The 16 MiB in-memory processing limit applies to JSON bodies,
URL-encoded forms and individual multipart fields. Incomplete forms, malformed
multipart, ambiguous JSON or unsupported encodings can be withheld. JSON
redaction preserves the original bytes of unrelated values, including the exact
spelling of numbers. URL-encoded and multipart forms support UTF-8, including
when the charset is omitted. Limits on concurrent writers, queued bytes and
completion time protect the web process. PostgreSQL stores the body metadata.
Private files hold the retained bytes.

## Enable request history

1. Run the normal Pandect migrations during deployment. They create the
   `request_activity` schema in Pandect's PostgreSQL database.
2. Keep the existing persistent `/app/data` mount on web and maintenance
   containers. On first use Pandect creates `/app/data/request-bodies` with
   mode `0700`. Host installations use `data/request-bodies` in the checkout.
3. Set `PANDECT_REQUEST_ACTIVITY_ENABLED=true` on the web service and restart
   it. For Compose, set the flag in `.env` and recreate web. Update the
   installation's public notice to describe the collection and indefinite
   retention. Make a request and open **Request activity** in Django admin as
   a superuser to verify capture.

These defaults use the existing PostgreSQL credentials and derive a dedicated
fingerprint key from `DJANGO_SECRET_KEY`. Replacing the web container preserves
committed history, fingerprints and body downloads when it reconnects to the
same database and data volume. The web process writes the records itself.
Plan capacity and backups for the indefinite history and body files.

### Optional settings

- Behind a trusted reverse proxy, set `PANDECT_REQUEST_ACTIVITY_TRUSTED_PROXIES`
  to trusted peer addresses or CIDRs. The last hop must overwrite
  `PANDECT_REQUEST_ACTIVITY_CLIENT_IP_HEADER` (default `CF-Connecting-IP`) with
  one verified client address. An untrusted peer or ambiguous value in proxy
  mode leaves the client IP unknown. With direct connections the socket peer
  supplies the client IP. IPv4-mapped IPv6 peers match their IPv4 equivalents.
- To use a dedicated persistent body mount, set
  `PANDECT_REQUEST_ACTIVITY_BODY_DIR` to its absolute path. Provision it on
  every web and maintenance container with mode `0700`, owned by the service
  UID, outside all publicly served paths. Use the same storage across instances.
- A dedicated `PANDECT_REQUEST_ACTIVITY_KEY` of at least 32 bytes keeps
  fingerprints independent of Django secret rotation. Keep the key stable.
  Increment `PANDECT_REQUEST_ACTIVITY_KEY_VERSION` (1–9999) when changing
  the effective fingerprint key.

### Separate PostgreSQL database or roles

For a separate audit database, set `PANDECT_REQUEST_ACTIVITY_DSN` to its
PostgreSQL connection string, including database name and user. Run
`python manage.py request_activity init` there before starting capture, and on
subsequent audit schema upgrades. A single DSN can serve every audit operation.
Use a session-capable PostgreSQL connection for web producers so each worker's
heartbeat follows its own database session.

Installations using separate roles can override the common DSN with
`PANDECT_REQUEST_ACTIVITY_WRITER_DSN`, `PANDECT_REQUEST_ACTIVITY_READER_DSN`,
`PANDECT_REQUEST_ACTIVITY_DELETION_DSN` and `PANDECT_REQUEST_ACTIVITY_MIGRATION_DSN`.
Set writer, reader and deletion credentials on web and give the migration
credential only to the initialization command. Point every role at the same
PostgreSQL primary. Use matching database, host, port, service and host-selection
settings, including the same spelling for host aliases. Pandect selects the
primary for readers and a writable session for writers and maintenance. A
multi-primary endpoint can select a different history.
A missing role in an external configuration
requires a common DSN or its own role DSN. For a Compose override, pass the
role-specific variables through to the relevant service or one-off command.

Where the runtime roles differ from the schema owner, grant the following
privileges in the selected database. Substitute the actual role names and
grant database `CONNECT` as needed.

```sql
GRANT USAGE ON SCHEMA request_activity TO audit_writer, audit_reader, audit_deleter;

GRANT INSERT, SELECT (event_id, capture_pending),
    UPDATE (status, route, public_html, account_id, details, body_stored, capture_pending)
    ON request_activity.events TO audit_writer;
GRANT SELECT (event_id, capture_pending), UPDATE (body_pending, capture_pending)
    ON request_activity.deletions TO audit_writer;
GRANT INSERT, UPDATE (last_at), SELECT (started_at, last_at)
    ON request_activity.capture_gaps TO audit_writer;
GRANT SELECT, INSERT, UPDATE, DELETE ON request_activity.producers TO audit_writer;

GRANT SELECT ON request_activity.events, request_activity.capture_gaps,
    request_activity.producers TO audit_reader;

GRANT DELETE, SELECT (event_id, body_stored, capture_pending)
    ON request_activity.events TO audit_deleter;
GRANT INSERT, SELECT, UPDATE (body_pending, capture_pending)
    ON request_activity.deletions TO audit_deleter;
GRANT SELECT, UPDATE ON request_activity.cleanup_position TO audit_deleter;
```

### Upgrade an existing collector

Stop the old web producers. Let the old ingester drain its queue, then stop it
and back up the audit database, private bodies, fingerprint key and old spool
together. Retire any older scheduled prune job. Keep the existing audit database
selected, the original body directory mounted and the original fingerprint key
and version configured. Changing the destination to an empty database would
start a separate history.

Run the new migrations and, for a separate database, run
`python manage.py request_activity init` and apply the runtime grants above.
Give the web service the writer credentials previously used by the ingester.
The upgrade preserves stored records and removes any legacy million-record
limit. If the old ingester could not drain, replay a consistent, private copy
of the stopped collector's spool into that same database before reopening
history or running orphan cleanup.

```sh
python manage.py request_activity import-spool --spool /private/backup/requests.sqlite
```

The import is read-only on the source and safe to repeat. It preserves
deletion markers and imports known gaps. On success check an older request,
a new request and a retained body. Remove the retired
`PANDECT_REQUEST_ACTIVITY_SPOOL` setting. The web process now writes directly
to PostgreSQL.

## Monitor and recover

Run `python manage.py request_activity check` while capture is enabled. It
reports stale producer heartbeats, writes queued for over 60 seconds and known gaps
within five minutes. Run it every 30 seconds for alerting. Superusers can page
through known gap intervals in request history. Queue age for a long-lived
request's completion starts when the completion enters the queue.

If PostgreSQL is slow or unavailable, Pandect keeps serving traffic. A worker
waits up to half a second for the initial audit commit. Uncommitted observations
can be retried from its bounded memory queue. A full queue or process loss
during a database outage can leave requests missing. The web console reports
degradation and workers record known gaps when PostgreSQL is available. A
worker lost before its first successful registration can go undetected. A
pending request can lack its final account, response or body details.
PostgreSQL connections use TCP keepalives and, on supported systems, a timeout
on unacknowledged writes to detect a lost network path. Explicit libpq TCP
settings in the audit DSN override these defaults.

If the body mount changes underneath a running producer, it marks new body
captures unavailable. Restore the intended mount and restart web before
resuming capture there. A superuser can explicitly delete a request after
confirming its UUID. Its PostgreSQL deletion marker fences off later writes or
imports for that UUID. Private file removal follows the database commit.
`python manage.py request_activity cleanup` retries up to 250 pending body
deletions per run. A missing or busy body stays pending while cleanup advances
past it. For a request deleted before completion, cleanup removes any staging
or completed file it can verify. If the worker died before confirming whether
a body existed and cleanup finds no file or deletion receipt, it continues to
report that deletion as unresolved.

To pause collection, turn off the web opt-in and restart web. Superusers can
continue to inspect committed history.

### Restore request history

Recover the audit database and private body volume from matching backups. To
continue the same fingerprints, restore the dedicated key and version, or the
original `DJANGO_SECRET_KEY` if it supplied the derived key. Keep web and all
audit producers stopped throughout recovery. A restore drill can leave capture
off and use a fresh Django secret.

Obtain the complete deletion ledger through the last confirmed deletion. Use
the authoritative primary with deletions paused at the recovery cutoff, or a
verified copy from that point. For default Compose storage, export the ledger
from that source into a new private directory. With a revision 3 source,
select `false AS capture_pending` for the fourth column.

```sh
(
  set -eu
  umask 077
  ledger_dir=$(mktemp -d "$HOME/pandect-audit-ledger.XXXXXXXX")
  docker compose exec -T db sh -c 'exec psql -Xq -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"' sh \
    -c 'COPY (SELECT event_id, deleted_at, body_pending, capture_pending FROM request_activity.deletions) TO STDOUT WITH (FORMAT csv, HEADER)' \
    > "$ledger_dir/deletions.partial"
  mv "$ledger_dir/deletions.partial" "$ledger_dir/deletions.csv"
  printf 'Deletion ledger directory: %s\n' "$ledger_dir"
)
```

After the [Compose archive restore](operations.md#restore-in-a-separate-compose-project),
merge this ledger into the migrated recovery database. For a dedicated audit
database, point `audit_sql` and the maintenance container at its isolated
recovery primary. Restore its grants and mount its recovered private body
volume. The default installation uses the same `recovery` helper as the archive restore.

```sh
audit_sql() {
  recovery exec -T db sh -c 'exec psql -Xq -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"' sh "$@"
}

latest_ledger=/absolute/private/path/to/deletions.csv
test -s "$latest_ledger" && audit_sql --single-transaction \
  -c 'CREATE TEMP TABLE recovered_markers (LIKE request_activity.deletions)' \
  -c 'COPY recovered_markers (event_id, deleted_at, body_pending, capture_pending) FROM STDIN WITH (FORMAT csv, HEADER MATCH)' \
  -c 'INSERT INTO request_activity.deletions (event_id, deleted_at, body_pending, capture_pending)
      SELECT event_id, deleted_at, body_pending, capture_pending FROM recovered_markers
      ON CONFLICT (event_id) DO UPDATE SET body_pending = excluded.body_pending, capture_pending = excluded.capture_pending' \
  < "$latest_ledger"
```

After the merge succeeds, import any outstanding stopped legacy spool and
remove its retired setting. Run offline cleanup. It removes restored requests
with a deletion marker, unreferenced files, and abandoned `.part` files.
It preserves a finalized body for a request whose completion is still unknown.
A bodyless history can initialize the missing default directory after PostgreSQL
confirms there are no possible body references. A dedicated mount must exist.

```sh
recovery run --rm --no-deps -T web python manage.py request_activity cleanup --orphans
audit_sql -c 'SELECT count(*) AS pending_file_deletions FROM request_activity.deletions WHERE body_pending OR capture_pending'
audit_sql -c 'SELECT count(*) AS visible_deleted_requests FROM request_activity.events JOIN request_activity.deletions USING (event_id)'
```

Repeat `request_activity cleanup` for remaining batches. A pending deletion
from after the snapshot can refer to a file that never existed on the recovered
volume. Verify the volume and carry any unconfirmed file erasures forward for
retry. Before reopening history, verify that the latest ledger was merged,
`visible_deleted_requests` is zero, a known deleted UUID stays absent, and a
retained body, if present, opens from the recovered volume.
