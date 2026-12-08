# Retrieval eval corpus

`documents.jsonl` lists the 536 chunks referenced by the retrieval golden set
(`tests/eval/golden/`).

| Rows | Origin | Published content |
|---|---|---|
| 138 (UUIDv5 IDs) | Synthetic chunks written for this project (also in `scripts/seed-eval-corpus.py`) | Full text |
| 29 (UUIDv7, `tenant_upload`) | Previously uploaded material | IDs and metadata only (`text_redacted: true`) |
| 369 (UUIDv7, `eodhd_news` / `finnhub_news`) | News articles fetched from data providers (EODHD, Finnhub) in April-May 2026 | **IDs, source and timestamp only** (`text_redacted: true`) |

The news text is not redistributed because it belongs to the publishers and is
licensed through the data providers. `scripts/seed-eval-corpus.py` skips the
redacted rows. To re-run the full retrieval eval, ingest the same period of news
with your own provider keys, or run on the synthetic subset
(`queries_eval_stack.jsonl`).
