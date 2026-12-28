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

## Use your Adepthood habits

If you keep habits in Adepthood, the same connector can show those instead. There
is no second address and no second sign-in.

1. In Adepthood, open Settings, Workshop account, and link the account you use here.
2. In the same place, turn on Habit Goblin.
3. Ask “Which habits are due today?” or “Show me my habit dashboard.”

From then on the assistant reads your Adepthood habits, in the app's order, and a
check-off lands in Adepthood and counts toward the streak there. Turn the switch off
and your own Habit Goblin list is back, just as you left it.

| Ask for | What happens |
| --- | --- |
| What's due today, the dashboard, its history | Answered from Adepthood |
| Checking a habit off | Counts as the day's goal, once a day however often it is sent |
| Logging an amount, such as five minutes | Added to the day, in the unit of the habit's goal |
| Listing habits, or what was recorded in the last year | Answered from Adepthood |
| Creating, editing, pausing, correcting or deleting | Done in the Adepthood app |
| Reviews, reminders, rest days, skips, misses and notes | Done in the Adepthood app, or not kept there |
| Exporting your data | Exports what Habit Goblin itself holds |

The day is the Adepthood account's own, in its own time zone, wherever you are.
Adepthood keeps the day of a record and not the time. A habit with a limit to stay
under is never offered as something to check off, and the history leaves it out.

When Adepthood can't be reached, the assistant says so. It doesn't show or change
your other list in the meantime.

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

To serve linked people their Adepthood habits, set `ADEPTHOOD_ORIGIN`. The
[operations runbook](operations.md#linked-adepthood-accounts) says how, and what is
kept and logged.
