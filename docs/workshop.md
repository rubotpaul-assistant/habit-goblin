# Try the Workshop connector

Use the invite and connector instructions on the
[Habit Goblin Workshop page](https://geoffe-gallinger.com/workshop/habit-goblin/).
The connector URL is `https://geoffe-gallinger.com/workshop/habit-goblin/mcp`.
Use sample habits when trying it.

With a connected assistant, try these requests in order.

1. “Create a ten-minute walk every Monday and Thursday, starting today.”
2. “Which habits are due today in America/Los_Angeles? Explain why.”
3. “Log a five-minute partial walk today at 8 a.m. Pacific.”
4. “Rename that habit to Neighborhood walk and schedule a reminder for 8 a.m. Pacific.”

The assistant can create and edit habits, pause or resume them, record and correct
observations, review an experiment, manage reminder schedules and export your
records. Supply an IANA time zone for calendar and reminder queries. Event times
include a UTC offset, so backfilled observations appear on their local day.
Future cadence changes preserve earlier dates.

A reminder schedules a wall-clock occurrence. An integration must poll
`reminders_due` during the scheduled minute and deliver any notification.
The connector itself sends no messages. A nonexistent spring-forward time has
no occurrence. A repeated fall-back time has one, at its first occurrence.

## Workshop deployment

Deploy the root Dockerfile on Railway. Mount a persistent volume at `/data` and
run one replica. Set `CLERK_ISSUER` to the Creekmasons Clerk issuer and
`WORKSHOP_SERVICE_KEY` to the product's matching private authorization
credential. Left alone, the gateway calls `creekmasons-auth` on the private
network of its own Railway environment. When the account service runs
elsewhere, set `CREEKMASONS_PRIVATE_ORIGIN` to its HTTPS origin. Plain HTTP is
accepted only for a `*.railway.internal` address, because the token and the
service key travel on that connection. The gateway listens on Railway's
`PORT`, checks the product grant for each MCP request, and opens a SQLite store
in the verified account's directory.

Cloudflare routes the connector at
`https://geoffe-gallinger.com/workshop/habit-goblin/mcp` and its
OAuth protected-resource metadata to the service. Railway probes `/healthz`.

## Signing in with an Adepthood account

The gateway can serve a second connector address, where a person signs in with
their Adepthood account. It is off until both of these variables are set.

- `ADEPTHOOD_ORIGIN` is Adepthood's HTTPS origin, with no path and no trailing
  slash.
- `ADEPTHOOD_RESOURCE_URL` is the second connector address. It is an HTTPS URL
  whose path ends in `/mcp`, such as
  `https://geoffe-gallinger.com/workshop/habit-goblin/adepthood/mcp`.

With both unset, the gateway serves only the Workshop address and nothing
changes for Workshop testers. With only one set, or with a value it cannot use,
the gateway refuses to start.

Adepthood signs the person in and holds their habits. The gateway cannot read
an Adepthood token, so it asks Adepthood about the token on every request.
Habit Goblin stores nothing for that person. It keeps no SQLite file and no
account directory, and it writes no token to disk or to a log.

Two tools exist at that address.

- `habits_today` lists today's habits as Adepthood shows them. It needs the
  `habits:read` scope.
- `habit_event_record` records a completion or a partial. It needs the
  `habits:write` scope. The day recorded is the date of `occurred_at` in the
  offset the caller sent. It takes no note and no unit, and it does not record
  a miss, a rest or a skip: Adepthood has no agreed record for those yet.

The address also asks for `offline_access`, so that an assistant can stay
signed in. The person chooses that on Adepthood's page.

The other Workshop tools are not offered there. The address must be routed to
this service before an assistant can reach it.
[ADR 0002](adr/0002-adepthood-accounts-use-adepthood-records.md) records the
decision.
