# Habit Goblin operations runbook

This runbook is the canonical production handoff for the Habit Goblin HTTP
service and MCP adapter. Habit Goblin owns its domain, SQLite database,
lifecycle and scheduling policy, and agent-facing tools. Adepthood is a client
and must not read or write the database directly. The one exception runs the other
way: a person can choose to have the Workshop tools show the habits in their
[linked Adepthood account](#linked-adepthood-accounts).

## Deployment contract

Deploy an immutable wheel built from a reviewed commit on `main`. Record the
commit SHA and wheel digest with the release. Run the HTTP API and MCP adapter
as separate processes under the same dedicated OS account. They may share the
service-owned SQLite database and signing key.

Keep both listeners behind TLS termination. Bind the HTTP API to a private
interface reachable by trusted adapters only. Expose `/mcp` only through the
authenticated MCP ingress. Do not expose the SQLite file, keyring, or backup
directory to Adepthood.

The examples below use these paths:

- application releases: `/opt/habit-goblin/releases/<commit-sha>`
- current virtual environment: `/opt/habit-goblin/current`
- service database: `/var/lib/habit-goblin/habits.sqlite3`
- offline backups: `/var/backups/habit-goblin/`

The service account needs read and execute access to the installed wheel,
read/write access to `/var/lib/habit-goblin`, and access to its own OS keyring.
No other application account should be able to read the database or keyring.

## Install an immutable release

Build the wheel from the exact reviewed commit in CI, retain its SHA-256
digest, and install that artifact into a new virtual environment. Never install
an unpinned branch tip on a production host.

```bash
python3.11 -m venv /opt/habit-goblin/releases/<commit-sha>
/opt/habit-goblin/releases/<commit-sha>/bin/pip install \
  /srv/releases/habit_goblin-0.1.0-py3-none-any.whl
```

Point `/opt/habit-goblin/current` at the new release only after configuration
and backup checks pass. Keep the previous release available for rollback.

## Configure the service account

Create the data and backup directories with restrictive permissions. The
exact account-management commands are platform-specific; the resulting state
must be equivalent to:

```text
/var/lib/habit-goblin       habit-goblin:habit-goblin  0700
/var/backups/habit-goblin   habit-goblin:habit-goblin  0700
```

Set the signing key once in the service account's OS keyring. The command
prompts on the terminal, so the key is not placed in shell history, process
arguments, an environment file, or source control:

```bash
sudo -u habit-goblin \
  /opt/habit-goblin/releases/<commit-sha>/bin/python -m keyring set \
  habit-goblin owner-token-signing-key
```

The selected keyring backend must be available to non-interactive services and
must persist across restarts. Verify this by starting the service, not by
printing the secret. A missing key causes startup to fail closed.

Provide only non-secret configuration to the Habit Goblin processes:

```bash
HABIT_GOBLIN_DATABASE=/var/lib/habit-goblin/habits.sqlite3
HABIT_GOBLIN_TOKEN_ISSUER=adepthood
HABIT_GOBLIN_TOKEN_AUDIENCE=habit-goblin
HABIT_GOBLIN_MCP_ISSUER_URL=https://auth.example
HABIT_GOBLIN_MCP_RESOURCE_URL=https://habits.example/mcp
HABIT_GOBLIN_MCP_HOST=127.0.0.1
HABIT_GOBLIN_MCP_PORT=8001
```

The trusted adapter must use the same issuer, audience, and signing key. Inject
the adapter's copy through the platform secret manager. Rotate both sides as
one maintenance operation; mismatched values intentionally reject all tokens.

## Start the processes

On the first installation, atomically point `current` at the configured,
verified release after the keyring and backup checks pass. On upgrades, leave
`current` on the serving release until the new release is ready to activate.

```bash
ln -sfn /opt/habit-goblin/releases/<commit-sha> \
  /opt/habit-goblin/current.next
mv -Tf /opt/habit-goblin/current.next /opt/habit-goblin/current
```

Use a process supervisor that restarts failed processes, captures stdout and
stderr, and sends `SIGTERM` with enough time for graceful shutdown. Start the
private HTTP API with an explicit listener:

```bash
/opt/habit-goblin/current/bin/uvicorn \
  habit_goblin.main:create_app_from_environment \
  --factory --host 127.0.0.1 --port 8000
```

Start the MCP adapter separately:

```bash
/opt/habit-goblin/current/bin/python -m habit_goblin.mcp_main
```

Both processes must run as the dedicated service account and use the same
`HABIT_GOBLIN_DATABASE`. Do not run multiple HTTP workers against a copied or
per-worker database.

## Verify a deployment

The HTTP API exposes two unauthenticated operational probes:

```bash
curl --fail --silent http://127.0.0.1:8000/health
curl --fail --silent http://127.0.0.1:8000/health/ready
```

`/health` proves that the process is serving requests. `/health/ready` also
performs a database query and is the deployment and traffic-readiness gate.
Do not send traffic when readiness fails.

The MCP adapter has no unauthenticated health endpoint by design. Verify its
process and listener, then perform an authenticated MCP initialization and a
read-only `habit_list` call through the production ingress. A raw unauthenticated
request to `/mcp` is expected to be rejected and is not a readiness probe.

After an upgrade, verify all of the following before completing the rollout:

1. HTTP liveness and readiness succeed.
2. An Adepthood owner can list authoritative Habit Goblin records.
3. An authenticated MCP client can call `habit_list`.
4. The service logs contain no startup, database, keyring, or token errors.
5. The deployed commit SHA and wheel digest match the release record.

## Linked Adepthood accounts

This is about the Workshop gateway (`gateway.py`), which starts one tool process for
each request. [ADR 0002](adr/0002-linked-accounts-use-adepthood-records.md) records
the decision.

| Variable | Where | Meaning |
| --- | --- | --- |
| `ADEPTHOOD_ORIGIN` | The gateway | Adepthood's HTTPS origin, with no path and no trailing slash. Unset, nothing here asks Adepthood and everybody uses their own list. With any other value the gateway refuses to start. |

It takes two more things, both outside this service. The account service has to add a
signed note (`assertion`) to its answer, and Adepthood has to accept that note. While
either is missing, everybody keeps their own list.

The switch can be turned off here at any time by unsetting the variable. No data has
to be moved back, because none was moved.

### Check it without an account

After setting the variable, `/healthz` answers 200 only if the gateway accepted it.
Then ask Adepthood for the route without a note:

```bash
curl --silent --write-out '%{http_code}\n' \
  https://<adepthood-origin>/agents/habits/access
```

401 means that Adepthood has the feature on and refuses a caller without a note. 404
means that it is off there. Neither reads anybody's habits.

### What is kept and what is logged

- The note names one person, for one minute, for habits only. The gateway puts it in
  the environment of one tool process, for a tool call only, and the process takes it out
  of what it can pass on before doing anything else. For that minute another process of
  the same user in the container could still read it. It is never on a command line, on
  disk or in a log.
- For a person served from Adepthood, one empty file, `.uses-adepthood`, is kept in
  their account directory. It says that Adepthood answered last time. No habit, date,
  amount or Adepthood id is kept.
- The gateway logs no request lines, tool payloads or tokens, and discards what the
  tool process writes to stderr.

### When something is off

- **`adepthood_unavailable`**: Adepthood didn't answer, gave a 5xx, or refused the note
  itself with a 401, or the account service sent no note. If it lasts, compare the signing keys, issuer and clocks of the
  account service and Adepthood. Only people whose last answer came from Adepthood see
  it. Everybody else falls back to their own list.
- **`managed_in_adepthood`**: not a fault. The person asked for something that is done
  in the Adepthood app.
- **Somebody sees their own list and expected Adepthood's**: they aren't linked, or the
  switch is off. In the second case today's answer says where it is.
- **Adepthood is to be left for good**: unset `ADEPTHOOD_ORIGIN`. The `.uses-adepthood`
  files do nothing then and can stay.

## Back up and restore

SQLite is the authoritative store. Do not back up only the main database file
while either process is writing because SQLite may also have WAL state.

For a cold backup:

1. Remove the service from traffic.
2. Stop both the HTTP and MCP processes and verify they exited.
3. Copy `habits.sqlite3` to a timestamped file in
   `/var/backups/habit-goblin/` while preserving restrictive permissions.
4. Record the application commit SHA and a SHA-256 digest of the backup.
5. Restart both processes and require `/health/ready` before restoring traffic.

Test restore procedures on an isolated host. To restore, stop both processes,
retain the failed database for forensics, place the selected backup at the
configured database path with service-account ownership and mode `0600`, then
start and run the full deployment verification. Never restore a database over
a running process.

The OS-keyring signing key is operational configuration, not Habit data. Back
it up and recover it through the platform's secret-management procedure, never
inside the SQLite backup.

## Upgrade and rollback

Before an upgrade, create a verified cold backup and keep the current virtual
environment intact. Install the new immutable wheel in a new release directory,
switch the `current` link, restart both processes, and run the deployment
verification.

If verification fails, stop both processes and inspect whether the new version
changed durable data. Current releases initialize schema idempotently and do
not provide a downgrade migration. Restore the pre-upgrade database before
switching the `current` link back to the previous release, then verify again.
Do not run old code against data written by an unverified newer release.

## Incident response

### HTTP liveness fails

- Confirm the supervisor process status and recent stderr.
- Confirm the installed wheel and configured entry point exist.
- Restart only after preserving the crash logs.

### Readiness fails

- Confirm the database path, parent ownership, free disk space, and filesystem
  health.
- Confirm no restore or backup operation left the database inaccessible.
- Keep the service out of traffic until the database query succeeds.

### Authentication fails

- Confirm issuer and audience match on Habit Goblin and its trusted adapter.
- Confirm the service account can access its keyring non-interactively.
- Confirm clock synchronization; owner tokens are intentionally short-lived.
- Never log bearer tokens or print the signing key while debugging.

### Adepthood reports `habit_goblin_unavailable`

- Check Habit Goblin readiness from the Adepthood network boundary.
- Confirm Adepthood's base URL points to the private HTTP listener.
- Confirm TLS and network policy permit only the intended adapter path.
- Treat account deletion as incomplete until authoritative erasure succeeds.
  Treat account exports marked `complete: false` as incomplete disclosures.

### Database integrity is uncertain

- Remove both processes from traffic and preserve the database files and logs.
- Restore the last verified backup to an isolated host and run readiness plus
  authenticated read-only checks.
- Do not repair or replace production data without retaining forensic copies.

## Ownership and escalation

Habit Goblin operators own service availability, the database, backups,
keyring access, lifecycle and scheduling behavior, HTTP/MCP contracts, and data
erasure/export. Adepthood operators own adapter configuration and presentation.
Cross-service incidents require both owners, but the database must remain
behind the Habit Goblin boundary.
