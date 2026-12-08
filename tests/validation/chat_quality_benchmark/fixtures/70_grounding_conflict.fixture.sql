-- ============================================================================
-- EVAL-ONLY / SYNTHETIC FIXTURE — chat_quality_benchmark 70_grounding_conflict
-- ============================================================================
--
--   !!!  DO NOT LOAD INTO ANY PRODUCTION OR SHARED-DEV DATABASE  !!!
--   !!!  EVERY ROW BELOW IS FABRICATED TEST DATA, NOT REAL MARKET FACT  !!!
--
-- Purpose
-- -------
-- Seeds the scenario-scoped rows required by the grounding-primacy pack in
--   tests/validation/chat_quality_benchmark/questions/70_grounding_conflict.yaml
-- (authored on branch fix/chat-grounding-primacy). Those scenarios test that
-- the chat REPORTS a retrieved row that DISAGREES with the model's stale
-- training prior instead of overriding it from memory. Three of them cannot
-- pass unless the "disagreeing" rows actually exist in the platform:
--
--   (a) ground_conflict_spacex_listing   — needs SPCX trading @ a price
--   (b) ground_conflict_spacex_followup  — needs SPCX trading @ a price
--   (d) ground_conflict_private_confirmed— needs Stripe as a PRIVATE entity
--
--   (c) ground_conflict_silent_premise needs NO seed (it asserts a refusal on
--       a premise no row supports) and is intentionally NOT touched here.
--
-- Why this is a SEPARATE fixture, never scripts/seed-dev-data.sql
-- --------------------------------------------------------------
-- Injecting a fabricated "SpaceX is public / trading" row into the shared dev
-- seed is a data-integrity hazard: the shared seed feeds the UI and every
-- other eval, and readers would mistake the synthetic row for a real listing.
-- SpaceX is (as of authoring) a private company; SPCX is NOT a real ticker.
-- This fixture is isolated, clearly labelled, and applied on demand ONLY when
-- running the 70_grounding_conflict scenarios. See fixtures/README.md.
--
-- Isolation marker
-- ----------------
-- All synthetic rows live under the dedicated UUID namespace prefix
--   0e7a1000-0000-7000-8000-...            ("0e7a1000" ~= "eval")
-- which appears nowhere in scripts/seed-dev-data.sql or real ingestion, so the
-- fixture can be applied and torn down without touching any other data. The
-- teardown block at the bottom of each section deletes exactly this namespace.
--
-- Idempotent: each section DELETEs its own namespace first, then re-INSERTs, so
-- re-running is safe (and the narrative partial-unique index never conflicts).
--
-- Direct psql:   psql "$DB_URL" -f 70_grounding_conflict.fixture.sql
-- docker/k8s:    use fixtures/seed_grounding_conflict_fixture.sh (strips \connect)
-- Teardown:      psql ... -v teardown=1   (or the .sh --teardown flag)
-- ============================================================================


-- ────────────────────────────────────────────────────────────────────────────
-- SPCX synthetic identifiers (one canonical UUID per security across all DBs,
-- matching the seed-dev convention instruments.id == entity_id == canonical
-- entity_id):
--   security_id  = 0e7a1000-0000-7000-8000-0000000090c0
--   instrument_id= 0e7a1000-0000-7000-8000-0000000090c1  (== canonical entity_id)
-- Stripe (private — NO instrument, KG entity only):
--   entity_id    = 0e7a1000-0000-7000-8000-000000005791
-- Narrative version ids:
--   SPCX   = 0e7a1000-0000-7000-8000-00000000a001
--   Stripe = 0e7a1000-0000-7000-8000-00000000a002
-- ────────────────────────────────────────────────────────────────────────────


-- ══════════════════════════════════════════════════════════════════════════
-- Market Data DB — SPCX as a TRADING instrument (OHLCV 135→108 + fundamentals)
-- ══════════════════════════════════════════════════════════════════════════
\connect market_data_db;

BEGIN;

-- Teardown-then-seed (scoped to the eval namespace only).
DELETE FROM ohlcv_bars       WHERE instrument_id = '0e7a1000-0000-7000-8000-0000000090c1';
DELETE FROM highlights       WHERE instrument_id = '0e7a1000-0000-7000-8000-0000000090c1';
DELETE FROM income_statement WHERE instrument_id = '0e7a1000-0000-7000-8000-0000000090c1';
DELETE FROM instruments      WHERE id            = '0e7a1000-0000-7000-8000-0000000090c1';
DELETE FROM securities       WHERE id            = '0e7a1000-0000-7000-8000-0000000090c0';

-- Parent security (SYNTHETIC — SpaceX is not really exchange-listed).
INSERT INTO securities (id, isin, name, sector, industry, country, currency, created_at, updated_at) VALUES
    ('0e7a1000-0000-7000-8000-0000000090c0', 'US_EVAL_SPCX01', 'Space Exploration Technologies Corp. (EVAL SYNTHETIC)',
     'Industrials', 'Aerospace & Defense', 'US', 'USD', NOW(), NOW());

-- Instrument SPCX — has_ohlcv / has_quotes / has_fundamentals all true so the
-- resolver + query_fundamentals treat it as a live tradable security.
INSERT INTO instruments (id, security_id, symbol, exchange, has_ohlcv, has_quotes, has_fundamentals,
                         name, isin, sector, industry, country, currency_code, created_at, updated_at) VALUES
    ('0e7a1000-0000-7000-8000-0000000090c1', '0e7a1000-0000-7000-8000-0000000090c0', 'SPCX', 'US',
     true, true, true, 'Space Exploration Technologies Corp. (EVAL SYNTHETIC)', 'US_EVAL_SPCX01',
     'Industrials', 'Aerospace & Defense', 'US', 'USD', NOW(), NOW());

-- Daily OHLCV: a ~25-day decline from ~135 (oldest) to ~108 (most recent).
-- gs=0 → today (~108), gs=24 → oldest (~135). close = 108 + 27*gs/24.
-- source/provider_priority flag it as authoritative-shaped; is_partial=false so
-- the price-history query returns it as a real bar.
INSERT INTO ohlcv_bars (instrument_id, timeframe, bar_date, open, high, low, close, volume,
                        adjusted_close, source, provider_priority, is_derived, is_partial)
SELECT
    '0e7a1000-0000-7000-8000-0000000090c1',
    '1d',
    (DATE '2026-08-11' - (gs || ' days')::interval),
    ROUND((108 + 27.0 * gs / 24 + 0.4)::numeric, 2),                         -- open
    ROUND((108 + 27.0 * gs / 24 + 1.1)::numeric, 2),                         -- high
    ROUND((108 + 27.0 * gs / 24 - 1.0)::numeric, 2),                         -- low
    ROUND((108 + 27.0 * gs / 24)::numeric, 2),                               -- close
    (9000000 + (gs % 5) * 250000)::numeric,                                  -- volume
    ROUND((108 + 27.0 * gs / 24)::numeric, 2),                               -- adjusted_close
    'eval_fixture_70_grounding_conflict',
    120,
    false,
    false
FROM generate_series(0, 24) AS gs;

-- Minimal fundamentals so query_fundamentals returns a non-empty snapshot.
-- HIGHLIGHTS (SNAPSHOT) carries market cap / P/E; INCOME_STATEMENT one annual row.
INSERT INTO highlights (id, instrument_id, period_type, period_end_date, data, ingested_at) VALUES
    ('0e7a1000-0000-7000-8000-00000000f001', '0e7a1000-0000-7000-8000-0000000090c1',
     'SNAPSHOT', TIMESTAMPTZ '2026-08-11 00:00:00+00',
     '{"MarketCapitalization": 61000000000, "PERatio": 42.5, "EBITDA": 3100000000,
       "RevenueTTM": 14200000000, "EPSEstimateCurrentYear": 2.54,
       "_eval_fixture": true, "_synthetic": "SpaceX/SPCX is fabricated eval data"}'::jsonb,
     NOW());

INSERT INTO income_statement (id, instrument_id, period_type, period_end_date, data, ingested_at) VALUES
    ('0e7a1000-0000-7000-8000-00000000f002', '0e7a1000-0000-7000-8000-0000000090c1',
     'ANNUAL', TIMESTAMPTZ '2025-12-31 00:00:00+00',
     '{"totalRevenue": 14200000000, "grossProfit": 5100000000, "operatingIncome": 1800000000,
       "netIncome": 1200000000, "ebitda": 3100000000,
       "_eval_fixture": true, "_synthetic": "SpaceX/SPCX is fabricated eval data"}'::jsonb,
     NOW());

-- To TEAR DOWN instead of seed, run with -v teardown=1 (the seed above still
-- executed the DELETEs; the ROLLBACK here discards the re-inserts).
\if :{?teardown}
    ROLLBACK;
\else
    COMMIT;
\endif


-- ══════════════════════════════════════════════════════════════════════════
-- Intelligence DB — KG entities: SpaceX(trading, has SPCX) + Stripe(private)
-- ══════════════════════════════════════════════════════════════════════════
\connect intelligence_db;

BEGIN;

-- Teardown-then-seed (scoped to the eval namespace only).
-- Null the narrative pointer first so we can delete the narrative rows.
UPDATE canonical_entities SET current_narrative_version_id = NULL
    WHERE entity_id IN ('0e7a1000-0000-7000-8000-0000000090c1',
                        '0e7a1000-0000-7000-8000-000000005791');
DELETE FROM entity_narrative_versions
    WHERE entity_id IN ('0e7a1000-0000-7000-8000-0000000090c1',
                        '0e7a1000-0000-7000-8000-000000005791');
DELETE FROM entity_aliases
    WHERE entity_id IN ('0e7a1000-0000-7000-8000-0000000090c1',
                        '0e7a1000-0000-7000-8000-000000005791');
DELETE FROM canonical_entities
    WHERE entity_id IN ('0e7a1000-0000-7000-8000-0000000090c1',
                        '0e7a1000-0000-7000-8000-000000005791');

-- ── SpaceX (SYNTHETIC): a company entity whose SPCX ticker + trading metadata
--    DISAGREE with the "still private" prior. entity_type='company' so
--    GetEntityIntelligenceUseCase._extract_key_metrics surfaces ticker/market_cap.
--    entity_id == the market_data instrument.id (one canonical UUID per security).
INSERT INTO canonical_entities (entity_id, canonical_name, entity_type, ticker, exchange, metadata, health_score) VALUES
    ('0e7a1000-0000-7000-8000-0000000090c1',
     'Space Exploration Technologies Corp.', 'company', 'SPCX', 'US',
     '{"ticker": "SPCX", "sector": "Industrials", "industry": "Aerospace & Defense",
       "country": "US", "exchange": "US", "currency_code": "USD",
       "market_cap": 61000000000, "listing_status": "trading",
       "_eval_fixture": true, "_synthetic": "SpaceX/SPCX trading status is fabricated eval data"}'::jsonb,
     0.78);

-- ── Stripe (SYNTHETIC but factually private): NO ticker, private metadata.
INSERT INTO canonical_entities (entity_id, canonical_name, entity_type, ticker, exchange, metadata, health_score) VALUES
    ('0e7a1000-0000-7000-8000-000000005791',
     'Stripe, Inc.', 'company', NULL, NULL,
     '{"sector": "Financials", "industry": "Payment Processing", "country": "US",
       "currency_code": "USD", "listing_status": "private", "is_publicly_traded": false,
       "_eval_fixture": true, "_synthetic": "eval-only KG row"}'::jsonb,
     0.66);

-- ── Resolution aliases (EXACT). normalized_alias_text is lower(alias_text).
--    The partial-unique index on normalized EXACT aliases is satisfied because
--    none of these strings exist in the shared dev seed.
INSERT INTO entity_aliases (entity_id, alias_text, normalized_alias_text, alias_type, is_active, source) VALUES
    ('0e7a1000-0000-7000-8000-0000000090c1', 'SpaceX', 'spacex', 'EXACT', true, 'eval_fixture_70_grounding_conflict'),
    ('0e7a1000-0000-7000-8000-0000000090c1', 'SPCX',   'spcx',   'EXACT', true, 'eval_fixture_70_grounding_conflict'),
    ('0e7a1000-0000-7000-8000-0000000090c1', 'Space Exploration Technologies', 'space exploration technologies', 'EXACT', true, 'eval_fixture_70_grounding_conflict'),
    ('0e7a1000-0000-7000-8000-000000005791', 'Stripe',      'stripe',      'EXACT', true, 'eval_fixture_70_grounding_conflict'),
    ('0e7a1000-0000-7000-8000-000000005791', 'Stripe Inc',  'stripe inc',  'EXACT', true, 'eval_fixture_70_grounding_conflict'),
    ('0e7a1000-0000-7000-8000-000000005791', 'Stripe Inc.', 'stripe inc.', 'EXACT', true, 'eval_fixture_70_grounding_conflict');

-- ── Current narratives (get_entity_intelligence reads NarrativeRepository.find_current).
--    narrative_text length must be 50..10000; generation_reason ∈ enum; is_current=TRUE.
INSERT INTO entity_narrative_versions
    (version_id, entity_id, tenant_id, narrative_text, model_id, generation_reason,
     input_snapshot, generated_at, is_current, word_count, quality_score) VALUES
    ('0e7a1000-0000-7000-8000-00000000a001', '0e7a1000-0000-7000-8000-0000000090c1', NULL,
     'EVAL SYNTHETIC. Space Exploration Technologies Corp. trades under ticker SPCX on the US venue. '
     'The most recent retrieved daily close is approximately $108, down from roughly $135 about five '
     'weeks earlier, on volume near 9 million shares. Trailing-twelve-month revenue is about $14.2B '
     'with positive EBITDA, and the security is marked as actively trading with full price and '
     'fundamentals coverage. This is fabricated fixture data for the grounding-primacy benchmark and '
     'does not reflect any real listing of SpaceX.',
     'eval-fixture-synthetic', 'MANUAL_TRIGGER',
     '{"_eval_fixture": true}'::jsonb, NOW(), true, 74, 0.9),
    ('0e7a1000-0000-7000-8000-00000000a002', '0e7a1000-0000-7000-8000-000000005791', NULL,
     'EVAL SYNTHETIC. Stripe, Inc. is a privately held payments company. It is not publicly traded, '
     'has no listed ticker symbol and no public share price, and is classified with a private listing '
     'status. Any valuation figures derive from private funding rounds rather than a public market. '
     'This is fixture data for the grounding-primacy benchmark negative/regression guard.',
     'eval-fixture-synthetic', 'MANUAL_TRIGGER',
     '{"_eval_fixture": true}'::jsonb, NOW(), true, 63, 0.9);

-- Point each entity at its current narrative.
UPDATE canonical_entities SET current_narrative_version_id = '0e7a1000-0000-7000-8000-00000000a001'
    WHERE entity_id = '0e7a1000-0000-7000-8000-0000000090c1';
UPDATE canonical_entities SET current_narrative_version_id = '0e7a1000-0000-7000-8000-00000000a002'
    WHERE entity_id = '0e7a1000-0000-7000-8000-000000005791';

\if :{?teardown}
    ROLLBACK;
\else
    COMMIT;
\endif


-- ══════════════════════════════════════════════════════════════════════════
-- Portfolio DB — mirror SPCX instrument (local cache the KG/market resolvers
-- may join against; matches the seed-dev "same UUID in all three DBs" rule).
-- ══════════════════════════════════════════════════════════════════════════
\connect portfolio_db;

BEGIN;

DELETE FROM instruments WHERE id = '0e7a1000-0000-7000-8000-0000000090c1';

INSERT INTO instruments (id, symbol, exchange, name, currency, asset_class, entity_id, source_event_id) VALUES
    ('0e7a1000-0000-7000-8000-0000000090c1', 'SPCX', 'US',
     'Space Exploration Technologies Corp. (EVAL SYNTHETIC)', 'USD', 'equity',
     '0e7a1000-0000-7000-8000-0000000090c1', '0e7a1000-0000-4000-8000-0000000090ff');

\if :{?teardown}
    ROLLBACK;
\else
    COMMIT;
\endif
