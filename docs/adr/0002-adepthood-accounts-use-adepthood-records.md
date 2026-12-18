# ADR 0002: Adepthood accounts use Adepthood's records

Status: Proposed on 2026-12-18. It needs the product owner's yes.

Epic: [#33](https://github.com/rubotpaul-assistant/habit-goblin/issues/33).
The same decision from Adepthood's side, with the full comparison of options:
[Adepthood ADR 0015](https://github.com/Geoffe-Ga/adepthood/blob/main/docs/adr/0015-habit-goblin-fronts-adepthood-habits.md)
and its epic [#4024](https://github.com/Geoffe-Ga/adepthood/issues/4024).

## Context

[ADR 0001](0001-service-boundary.md) made Habit Goblin the system of record for
every habit, with Adepthood as a thin client. The owner now wants the opposite
for his Adepthood habits: sign in to Habit Goblin with the Adepthood account,
and have a completion land in the records the Adepthood app shows, streak
included. Adepthood's habits carry meaning Habit Goblin does not model: three
tiered goals, a course stage, energy cost and return, and "brought along"
habits.

Two facts shape the answer:

- Adepthood already runs an OAuth 2.1 authorization server for its vault
  agents. Gumroad is a purchase check when an Adepthood account is created, and
  is not a way to sign in.
- An assistant uses the first authorization server a resource names. One
  address cannot offer both the Workshop sign-in and the Adepthood sign-in
  without changing what Workshop testers see.

## Decision

1. **The token decides whose records are used.** A request with a Workshop
   token keeps using the SQLite file for that account, exactly as today. A
   request with an Adepthood token reads and writes Adepthood through its API.
   Habit Goblin stores nothing for an Adepthood account. This supersedes
   ADR 0001 for Adepthood accounts only. The services still never share a
   database.
2. **Adepthood mode has its own address.** The gateway serves a second
   protected resource, read from `ADEPTHOOD_RESOURCE_URL`, whose metadata names
   Adepthood (`ADEPTHOOD_ORIGIN`) as the authorization server. With either
   variable unset the gateway serves only the Workshop address and behaves as
   it does today.
3. **Adepthood checks the token.** The gateway cannot read an Adepthood token
   and holds no key for it. It presents the token to Adepthood on every call.
   No Adepthood token is written to disk or to a log.
4. **Adepthood mode has its own tools.** They keep Habit Goblin's names where
   the meaning matches (`habits_today`, `habit_event_record`) and return
   Adepthood's fields as they are. A tool whose meaning Adepthood cannot hold
   yet is not listed: reviews, reminders, rest days, skips, notes, and creating
   or editing a habit.
5. **The day is the caller's local date.** The date of `occurred_at` in the
   offset the caller sent is the day a completion belongs to. Adepthood applies
   its own window in the account's time zone and may refuse the date.
6. **A retry never logs twice.** `idempotency_key` travels to Adepthood as the
   `Idempotency-Key` header, and Adepthood's receipt makes a replay a read.

## Consequences

- Workshop testers see no change: same address, same sign-in, same data.
- `gateway.py` is no longer identical to the copy the other goblins share.
  The Adepthood parts are inert until both variables are set.
- A tool call in Adepthood mode is one HTTPS request to Adepthood. When
  Adepthood is unavailable that mode answers 503 and Workshop mode is
  unaffected.
- The new address must be routed by the personal site's worker and the
  Workshop ingress before an assistant can reach it. Both are outside this
  repository.
- `httpx2` becomes a declared dependency (it is already installed as a
  dependency of the MCP SDK).
