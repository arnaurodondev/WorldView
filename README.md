# Worldview

Worldview is a financial intelligence platform that brings together market data, news and filings to help answer questions about companies and markets. It combines a temporal knowledge graph, text retrieval and structured data with an agent that can trace answers back to evidence.

I built Worldview as my bachelor's thesis at Universitat Pompeu Fabra and used it as the basis for two EMNLP 2026 workshop papers. The hosted deployment was shut down in August 2026. This repository contains the application and research code.

## What it does

- Ingests financial news, filings and market data through event-driven services.
- Extracts entities and relationships into a knowledge graph that tracks sources, validity and conflicting evidence.
- Combines graph traversal, text search and structured lookups through a tool-using agent.
- Evaluates answers using deterministic checks and an LLM judge calibrated against human annotations.
- Provides a web interface for exploring market information and portfolio data.

## Papers

- **Continuous Financial Knowledge Graph Construction with Citation-Grounded Agentic Question Answering** — FinNLP at EMNLP 2026. [Paper](https://aclanthology.org/2026.finnlp-1.31/) · [Evaluation](#evaluation)
- **Cross-Modal Tool Chaining in a Deployed Agentic Retrieval System** — REALM at EMNLP 2026, non-archival. [Paper](https://arnaurodondev.github.io/files/realm-2026.pdf)

## Architecture

Worldview is a Python and TypeScript monorepo. A Next.js frontend connects to an API gateway; domain services communicate using Kafka events and internal APIs. PostgreSQL, Apache AGE, vector search and object storage support the data and retrieval layers.

The repository is organised around:

| Directory | Contents |
| --- | --- |
| `apps/worldview-web/` | Web application |
| `services/` | Ingestion, processing, knowledge graph, agent and other services |
| `libs/` | Shared Python libraries |
| `infra/` | Development infrastructure and Kafka schemas |
| `tests/` | Cross-service tests and evaluation assets |
| `docs/` | Architecture, service and development documentation |

See the [architecture diagrams](docs/architecture/diagrams.md) and [service documentation](docs/services/) for more detail.

## Getting started

The development stack uses Docker Compose, Python 3.12 and pnpm. The setup and test stack are currently being updated: the previously referenced MinIO container images are no longer available from Docker Hub. The local quick start will be documented here once it has been validated from a fresh checkout.

The hosted application is no longer running, and a full data pipeline requires external providers and credentials. Do not use production credentials in local examples.

## Evaluation

The FinNLP paper's evaluation assets are under `tests/validation/chat_quality_benchmark/`, with runners and judging scripts in `scripts/`. The human-labelled calibration set has one annotator, so agreement measures judge-versus-annotator agreement. Source news text is not redistributed; rebuilding the retrieval corpus requires access to appropriate data providers. Results can differ from the paper as source data and models change.

## Licence and citation

The code is available under the [Apache License 2.0](LICENSE). See [CITATION.cff](CITATION.cff) for citation details.

Questions or ideas? Reach me at [arnaurodondev@gmail.com](mailto:arnaurodondev@gmail.com).
