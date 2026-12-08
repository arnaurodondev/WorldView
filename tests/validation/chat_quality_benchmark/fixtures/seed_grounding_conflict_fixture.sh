#!/usr/bin/env bash
# ============================================================================
# seed_grounding_conflict_fixture.sh — apply / tear down the EVAL-ONLY fixture
# for the chat_quality_benchmark 70_grounding_conflict grounding-primacy pack.
#
#   !!!  SYNTHETIC EVAL DATA — never point this at production/shared-dev.  !!!
#
# It loads 70_grounding_conflict.fixture.sql, which seeds:
#   * market_data_db : SPCX security + instrument + OHLCV (135->108) + minimal
#                      fundamentals  (SpaceX shown as TRADING)
#   * intelligence_db: SpaceX(company, ticker SPCX, trading narrative) and
#                      Stripe(company, no ticker, PRIVATE narrative) + aliases
#   * portfolio_db   : SPCX instrument mirror (same canonical UUID)
#
# All rows live under the isolated UUID namespace 0e7a1000-0000-7000-8000-...
# so apply/teardown never touch any other data.
#
# Usage:
#   ./seed_grounding_conflict_fixture.sh                 # apply (local psql)
#   ./seed_grounding_conflict_fixture.sh --teardown      # remove the fixture
#   PGHOST=... PGPORT=... PGUSER=... PGPASSWORD=... ./seed_grounding_conflict_fixture.sh
#
#   # Against a k3s/docker cluster, port-forward postgres first, e.g.:
#   #   kubectl -n worldview port-forward svc/postgres 5432:5432 &
#   # then run this script with PGHOST=localhost.
#
# Requires a local `psql` client with network access to the postgres server.
# The SQL uses \connect to switch databases, so we connect to a maintenance DB
# (default: postgres) and let the script hop to each target DB itself.
# ============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SQL_FILE="$HERE/70_grounding_conflict.fixture.sql"

PGHOST="${PGHOST:-localhost}"
PGPORT="${PGPORT:-5432}"
PGUSER="${PGUSER:-postgres}"
PGDATABASE="${PGDATABASE:-postgres}"   # entry DB; \connect hops from here
export PGHOST PGPORT PGUSER PGDATABASE
[ -n "${PGPASSWORD:-}" ] && export PGPASSWORD

TEARDOWN=0
if [ "${1:-}" = "--teardown" ]; then
    TEARDOWN=1
fi

if ! command -v psql >/dev/null 2>&1; then
    echo "ERROR: psql client not found on PATH." >&2
    exit 1
fi

if [ "$TEARDOWN" -eq 1 ]; then
    echo ">> Tearing down EVAL fixture (70_grounding_conflict) from $PGHOST:$PGPORT ..."
    psql -v ON_ERROR_STOP=1 -v teardown=1 -f "$SQL_FILE"
    echo ">> Fixture rows removed (eval namespace 0e7a1000-...)."
else
    echo ">> Seeding EVAL-ONLY / SYNTHETIC fixture (70_grounding_conflict) into $PGHOST:$PGPORT ..."
    echo ">> WARNING: this writes fabricated 'SpaceX/SPCX trading' + 'Stripe private' rows."
    echo ">>          Intended for the eval cluster ONLY — never shared-dev/prod."
    psql -v ON_ERROR_STOP=1 -f "$SQL_FILE"
    echo ">> Done. Now run the 70_grounding_conflict scenarios (a/b/d run authoritatively)."
fi
