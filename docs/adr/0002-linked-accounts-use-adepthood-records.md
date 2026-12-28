# ADR 0002: A linked person's habits are Adepthood's, at the same address

Status: The product owner chose one address and approved building it on 2026-12-28
(UTC). Switching it on waits for his yes.

Epic: [Geoffe-Ga/adepthood#4024](https://github.com/Geoffe-Ga/adepthood/issues/4024).
Decision: [Geoffe-Ga/adepthood#4069](https://github.com/Geoffe-Ga/adepthood/issues/4069).
Built in #54 and #55.

## Context

[ADR 0001](0001-service-boundary.md) made Habit Goblin the system of record for
every habit. Someone who already keeps habits in the Adepthood app wants those
to be the ones an assistant reads and checks off, streak included.

An earlier draft of this decision (#33, draft #44) gave Adepthood its own second
address, because an address can name only one sign-in. Since 2026-12-26 an
Adepthood account can be linked to a Workshop account, so the sign-in people
already have is enough to know whose Adepthood habits to ask for.

## Decision

1. **There is one address.** Tool names, arguments and answer shapes stay as they
   are. This replaces the second address: no `ADEPTHOOD_RESOURCE_URL`, no second
   sign-in, no second set of tools.
2. **Adepthood decides whose list answers, on every tool call.** The account
   service signs a note that names one person, for one minute, for habits only. The
   gateway hands it to that one tool process, which shows it to Adepthood. A person
   who linked their account and turned Habit Goblin on in Adepthood gets their
   Adepthood habits. Everybody else gets their own Habit Goblin list, as before.
   This supersedes ADR 0001 for those people only. The services still never share a
   database.
3. **The two lists are never mixed or copied.** A person's own list stays as it was
   and is there again when the switch is off. An id from one list is not found on
   the other.
4. **One fact is kept: whether Adepthood answered last time.** It is an empty file in
   the account's directory. During an outage it tells "try again in a moment" from "this
   person has never used Adepthood". Without it an outage would show, or write to,
   the wrong list.
5. **Adepthood decides the day, what is due and what is done.** The day of a record is
   `occurred_at` read in the Adepthood account's time zone, because the card sends
   UTC. The caller's time zone and offset don't change it.
6. **What Adepthood can't hold is refused, never dropped.** Creating, editing, pausing,
   correcting, deleting, reviews, reminders, rest, skip, miss and notes answer
   `managed_in_adepthood`. A tool added later is refused too, until it is put on the
   list of tools that Adepthood answers.
7. **A retry never logs twice.** `idempotency_key` travels as the `Idempotency-Key`
   header, and Adepthood keeps the receipt.

## Consequences

- With `ADEPTHOOD_ORIGIN` unset nothing here asks Adepthood, and everything works as
  it did. With no note from the account service nothing asks either: a person whose
  last answer came from Adepthood is told that it is unavailable, and everybody else
  has their own list.
- For a linked person each tool call is two or three requests to Adepthood, which
  have to fit in the gateway's 20 seconds. Asking stops after 15.
- For somebody who never linked, a tool call takes one more short request. If
  Adepthood is down, that costs them about three seconds, or six when
  something is written, and nothing else.
- Adepthood keeps the day of a record and not its time, so a record read back
  carries midday of that day, and `local_day` beside it.
- A habit with a limit to stay under is never offered as something to check off,
  and the history leaves it out.
- `httpx2`, which the MCP SDK already installs, becomes a declared dependency.
