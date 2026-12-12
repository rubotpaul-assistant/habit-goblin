# Habit Goblin

Habit Goblin helps an assistant track daily and weekly habits. It records each
owner’s explicit observations and explains why a habit is due on a local date.
A skipped check-in leaves the day blank. Adepthood owns its own user interface.
This repository serves MCP clients and a private HTTP API.

## Try the Workshop connector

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

## Local HTTP and MCP services

Habit Goblin requires a service-owned SQLite path and a token signing key in
the OS keyring. Store a randomly generated key once; the keyring command
prompts for the value without placing it in shell history or the process
environment. The issuer and audience default to `habit-goblin` and may be
overridden for a trusted adapter deployment.

```bash
python -m keyring set habit-goblin owner-token-signing-key
export HABIT_GOBLIN_DATABASE=/var/lib/habit-goblin/habits.sqlite3
export HABIT_GOBLIN_TOKEN_ISSUER=adepthood
export HABIT_GOBLIN_TOKEN_AUDIENCE=habit-goblin
python -m habit_goblin.main
```

The ASGI factory is
`habit_goblin.main:create_app_from_environment`. Liveness is available at
`/health`; readiness, including a database query, is available at
`/health/ready`.

Production installation, process supervision, health verification,
backup/restore, upgrade/rollback, and incident response are documented in the
canonical [operations runbook](docs/operations.md). The local API documentation at
`/docs` can exercise the routes with an issued owner token via **Authorize**.

The independently deployable MCP adapter uses the same service-owned database
and signing key. Its streamable-HTTP endpoint is `/mcp`; authenticated owner
identity comes exclusively from the bearer token and is never accepted as a
tool argument.

```bash
export HABIT_GOBLIN_MCP_ISSUER_URL=https://auth.example
export HABIT_GOBLIN_MCP_RESOURCE_URL=https://habits.example/mcp
export HABIT_GOBLIN_MCP_HOST=127.0.0.1
export HABIT_GOBLIN_MCP_PORT=8001
python -m habit_goblin.mcp_main
```

Authenticated callers can evaluate their Habits with
`GET /v1/habits/today?timezone=America/Los_Angeles`. The caller must provide a
case-sensitive IANA timezone; the service derives the local date from its UTC
clock without using the host timezone. A validated `local_date=YYYY-MM-DD`
override supports deterministic historical evaluation. Each result includes
the effective cadence, a stable due-rule code and explanation, and only the
explicit observations whose effective instants fall on that local date. The
service never fabricates a miss for an absent observation.

`GET /v1/habits` lists every Habit owned by the authenticated caller. Habit
creation accepts an optional `Idempotency-Key` header (up to 200 characters);
retries with the same owner, key, and payload return the original Habit, while
changed payload reuse returns `habit_idempotency_conflict`. The `habit_list`
and `habit_create` MCP tools expose the same contract without accepting an
owner identifier from tool input.

`DELETE /v1/account` irreversibly erases the authenticated token subject's
complete Habit graph, including lifecycle history, events, reminders, reviews,
private reflection prose, and idempotency receipts. The operation is
owner-scoped and idempotent; its content-free receipt reports only the number
of rows erased.

## Workshop deployment

Deploy the root Dockerfile in the same Railway environment as `creekmasons-auth`.
Mount a persistent volume at `/data` and run one replica. Set `CLERK_ISSUER`
to the Creekmasons Clerk issuer and `WORKSHOP_SERVICE_KEY` to the product's
matching private authorization credential. The gateway listens on Railway's
`PORT`, checks the product grant for each MCP request, and opens a SQLite store
in the verified account's directory.

Cloudflare routes the connector at
`https://geoffe-gallinger.com/workshop/habit-goblin/mcp` and its
OAuth protected-resource metadata to the service. Railway probes `/healthz`.

## Development

### Running Quality Checks

```bash
# Run all quality checks (recommended before commit)
pre-commit run --all-files

# Or run individual checks:
./scripts/python/test.sh          # Run tests
./scripts/python/lint.sh          # Run linting
./scripts/python/format.sh --fix  # Auto-format code
./scripts/python/typecheck.sh     # Run type checking
./scripts/python/check-all.sh     # Run all checks
```

### Quality Tools

This project includes:

- **pytest**: Testing framework with 90%+ coverage requirement
- **ruff**: Fast Python linter (replaces flake8, isort, and more)
- **black**: Code formatter
- **isort**: Import sorting
- **mypy**: Static type checker
- **bandit**: Security linter
- **pip-audit**: Dependency vulnerability scanner
- **radon/xenon**: Code complexity analysis (≤10 cyclomatic complexity)
- **pre-commit**: Git hooks framework (32 quality checks)

### Project Structure

```
habit-goblin/
├── habit_goblin/     # Main package
│   ├── __init__.py
│   └── main.py
├── tests/                # Test suite
│   ├── __init__.py
│   └── test_main.py
├── scripts/              # Quality control scripts
│   ├── check-all.sh
│   ├── test.sh
│   ├── lint.sh
│   ├── format.sh
│   ├── typecheck.sh
│   ├── coverage.sh
│   ├── security.sh
│   ├── complexity.sh
├── .github/workflows/    # CI/CD pipelines
├── .claude/              # AI subagents and skills
├── requirements.txt      # Runtime dependencies
├── requirements-dev.txt  # Development dependencies
├── pyproject.toml        # Tool configurations
└── .pre-commit-config.yaml  # Pre-commit hooks
```

### Testing

```bash
# Run tests
./scripts/python/test.sh

# Run tests with coverage report
./scripts/python/coverage.sh

# Run tests with HTML coverage report
./scripts/python/coverage.sh --html
# View htmlcov/index.html in browser
```

### Code Quality

This project maintains MAXIMUM QUALITY standards:

- **Test Coverage**: ≥90% required
- **Cyclomatic Complexity**: ≤10 per function
- **All Linters**: Must pass with zero violations
- **Type Coverage**: 100% type hints

## License

MIT License

## Attribution

Generated with [Start Green Stay Green](https://github.com/Geoffe-Ga/start_green_stay_green)
- Maximum quality Python projects from day one.
