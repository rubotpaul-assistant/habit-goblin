# ADR 0001: Habit Goblin owns the habit domain

Status: Accepted by the product owner on 2026-12-09.

Superseded in part by [ADR 0002](0002-adepthood-accounts-use-adepthood-records.md),
proposed on 2026-12-18: for a person who signs in with an Adepthood account,
Adepthood holds the habits. Everything below still applies to Workshop accounts.

## Context

Orange Habit Goblin needs an agent-facing MCP interface and independent delivery
cadence. Implementing those concerns inside Adepthood couples every Habit change
to Adepthood's large CI suite and internal SQLModel, authentication, encryption,
and APTITUDE presentation types.

## Decision

Habit Goblin is an independently deployable service and the system of record for
Habit identities, lifecycle state, schedules, schedule revisions, completion
events, reminders, and agent operations.

The core uses opaque string owner identifiers and service-owned UUIDs. HTTP and
MCP are adapters over the same application service. Neither adapter imports
Adepthood code or accesses Adepthood tables.

Adepthood retains its UI, journal-specific behavior, and APTITUDE presentation.
Its integration is a thin authenticated client that maps an Adepthood account to
an opaque Habit Goblin owner identifier. Cross-system correlation uses the Habit
Goblin UUID; the services never share a database.

## Consequences

- Habit Goblin can test and deploy independently.
- MCP and reminder workers do not expand Adepthood's trusted code base.
- Owner authentication must be verified at the service edge; callers cannot
  choose an arbitrary owner identifier.
- Migrating existing Adepthood habits requires an explicit, idempotent import
  operation and a compatibility period. It is not a direct table migration.
- APTITUDE stage labels are optional integration metadata, not core lifecycle
  state or a dependency of the Habit Goblin domain.
