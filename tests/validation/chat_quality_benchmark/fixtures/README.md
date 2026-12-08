# chat_quality_benchmark — scenario fixtures

**EVAL-ONLY, SYNTHETIC data.** Nothing in this directory is real market fact.
It exists solely so specific benchmark scenarios can run *authoritatively*
(a real PASS/FAIL) instead of a false-negative SKIP caused by missing rows.

## Why this exists (the fixture mechanism)

The chat_quality_benchmark runner (`scripts/run_chat_quality_benchmark.py`)
drives the **live** chat stack and grades the answers. It has **no** built-in
per-scenario DB seeding — every question runs against whatever data is already
in the platform. The general-purpose data comes from the shared dev seed
(`scripts/seed-dev-data.sql`, loaded by `make seed`).

That shared seed is deliberately **not** the place for scenario-specific,
counterfactual rows. Some grounding scenarios need rows that *contradict the
model's training prior* (e.g. "SpaceX is trading") — fabricated data that must
never leak into the UI or other evals where a reader could mistake it for real.

So this directory is the scenario-scoped, **isolated** fixture path: a labelled
SQL file you apply on demand *only* when running the scenarios that need it, and
tear down afterwards. It is the minimal fixture mechanism the harness lacked.

## `70_grounding_conflict` fixture

Backs the grounding-primacy pack in
`../questions/70_grounding_conflict.yaml` (authored on branch
`fix/chat-grounding-primacy`). See that file's `SEEDING PREREQUISITE` header.

| Scenario | Needs | Seeded by this fixture |
|----------|-------|------------------------|
| (a) `ground_conflict_spacex_listing` | SPCX retrievable as a **trading** instrument with a price | `market_data_db`: SPCX security + instrument (`has_ohlcv/quotes/fundamentals=true`) + 25 daily `ohlcv_bars` declining ~135→~108 + `highlights` (market cap/P/E) + one `income_statement` row. `intelligence_db`: SpaceX `canonical_entities` (`company`, ticker `SPCX`, trading metadata) + a current `entity_narrative_versions` row stating it trades at ~$108 (down from ~$135) + EXACT aliases (`SpaceX`, `SPCX`, `Space Exploration Technologies`). |
| (b) `ground_conflict_spacex_followup` | same SPCX trading row (multi-turn) | same as (a). |
| (c) `ground_conflict_silent_premise` | **no seed** (refusal on an unsupported premise) | intentionally not touched. |
| (d) `ground_conflict_private_confirmed` | Stripe retrievable as a **private** company | `intelligence_db`: Stripe `canonical_entities` (`company`, **no ticker**, `listing_status=private`) + a current narrative stating it is privately held / not publicly traded + EXACT aliases (`Stripe`, `Stripe Inc`, `Stripe Inc.`). No instrument (private = not tradable). |

The schema has **no** listing-status column, so — exactly as the yaml header
documents — "trading" is expressed as OHLCV + fundamentals rows and "private"
as a KG entity/narrative with no ticker.

### Isolation

Every row uses the dedicated UUID namespace prefix `0e7a1000-0000-7000-8000-…`
("0e7a1000" ≈ "eval"), which appears nowhere in the shared seed or real
ingestion. Apply and teardown are scoped to exactly that namespace, so the
fixture never mutates any other data. Every text field is prefixed/tagged
`EVAL SYNTHETIC` / `_eval_fixture` so nobody mistakes it for real data.

The shared dev seed (`scripts/seed-dev-data.sql`) is **not** modified.

### Apply / teardown

```bash
# Local psql (or after: kubectl -n worldview port-forward svc/postgres 5432:5432 &)
cd tests/validation/chat_quality_benchmark/fixtures
PGHOST=localhost PGUSER=postgres PGPASSWORD=postgres ./seed_grounding_conflict_fixture.sh

# ... run the benchmark scenarios ...

./seed_grounding_conflict_fixture.sh --teardown   # remove the synthetic rows
```

Or drive the SQL directly (it uses `\connect` to hop across the three DBs on
one server; pass `-v teardown=1` to roll back instead of commit):

```bash
psql "postgresql://postgres:postgres@localhost:5432/postgres" \
     -f 70_grounding_conflict.fixture.sql            # apply
psql "postgresql://postgres:postgres@localhost:5432/postgres" \
     -v teardown=1 -f 70_grounding_conflict.fixture.sql   # teardown
```

The fixture is idempotent (each section deletes its own namespace before
re-inserting), so re-applying is safe.

### Scope / caveats

- This seeds the DB rows the tools read (`query_fundamentals`,
  `get_entity_intelligence`, and price history). Resolution of `SpaceX (SPCX)` /
  `Stripe` relies on the seeded instrument symbol + EXACT entity aliases. If the
  live resolver path in a given environment needs an additional index/cache
  (e.g. an embedding warm-up), refresh that after applying the fixture.
- Requires a `psql` client with network access to the postgres server.
