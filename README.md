# Habit Goblin

“Was I going to do that today?” is a surprisingly good question for a habit
tracker. Habit Goblin answers it from the habit's schedule, your time zone,
and the observations you've recorded. A blank day stays blank until there's
something to record.

## Ask what's due

Create a habit, give it a cadence, and ask for today's habits in your IANA time
zone. For each one, the service explains the rule that made it due or put it
outside the schedule. For example, a walk scheduled for Monday can already be
due for someone in Tokyo while it's still Sunday in Los Angeles.

HTTP and Model Context Protocol (MCP) clients share those rules. The service
derives the owner from the authenticated token and keeps schedules, events,
reminders, and reviews together in a service-owned SQLite database. See the
[service boundary decision](docs/adr/0001-service-boundary.md).

## Try Habit Goblin with an assistant

Follow the [Workshop connection guide](docs/workshop.md) to connect with a
pilot invite. Try asking, “Create a ten-minute walk every Monday and Thursday.”
You can edit its schedule, record a partial walk, and ask why it is due on a
particular date. Ask to see your dashboard for a card with today's habits and
which ones are done. If you keep habits in Adepthood, the same connector
[can show those](docs/workshop.md#use-your-adepthood-habits).

The local HTTP service also provides interactive documentation at `/docs`. Use
**Authorize** there with an issued owner token.

## Try the scheduling rules

From the repository root, run the recurrence examples against test data:

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
./scripts/python/test.sh
```

The [recurrence tests](tests/test_recurrence.py) show how a local date changes
the answer. To start the authenticated service or connect an MCP client,
follow the [operations runbook](docs/operations.md) for the database, OS
keyring, and health checks.

## License and attribution

MIT. Project scaffold by [Start Green Stay Green](https://github.com/Geoffe-Ga/start_green_stay_green).
