# Rogers RAG System

A Retrieval-Augmented Generation (RAG) system that:

1. **Ingests** data from **Confluence**, **Jira** and **GitHub** into a searchable knowledge base.
2. **Listens to Jira** for new requests, so Jira acts as the input prompt.
3. **Validates** each request against Confluence documentation and existing GitHub code.
4. **Creates a Jira ticket** for the validated requirement, with links to the evidence it used.

The project is a **modular monolith**: one deployable app with clear internal boundaries. New
data sources, workflows, LLMs or vector databases can be added without rewriting existing code.

---

## Table of Contents

- [High-Level Flow](#high-level-flow)
- [Folder Structure](#folder-structure)
- [Root Files](#root-files)
- [Application Code: `src/rogers_rag/`](#application-code-srcrogers_rag)
  - [core/](#core)
  - [domain/](#domain)
  - [connectors/](#connectors)
  - [ingestion/](#ingestion)
  - [embeddings/](#embeddings)
  - [vectorstore/](#vectorstore)
  - [retrieval/](#retrieval)
  - [llm/](#llm)
  - [workflows/](#workflows)
  - [actions/](#actions)
  - [triggers/](#triggers)
  - [api/](#api)
  - [workers/](#workers)
  - [storage/](#storage)
  - [observability/](#observability)
- [evaluation/](#evaluation)
- [tests/](#tests)
- [configs/](#configs)
- [infrastructure/](#infrastructure)
- [scripts/](#scripts)
- [docs/](#docs)
- [.github/workflows/](#githubworkflows)
- [About `__init__.py` and `.gitkeep`](#about-__init__py-and-gitkeep)
- [How to Extend the System](#how-to-extend-the-system)
- [Production Safety Principles](#production-safety-principles)
- [Setup](#setup)

---

## High-Level Flow

```mermaid
flowchart LR
    subgraph Ingestion["1. Ingestion (data dump)"]
        C[Confluence] --> P[ingestion pipeline]
        J1[Jira issues] --> P
        G[GitHub repos] --> P
        P --> E[embeddings] --> V[(Vector store)]
    end
    subgraph Workflow["2. Jira-driven workflow"]
        T[Jira webhook / poller] --> R[workflow registry]
        R --> W[requirement_validation]
        W --> RT[retrieval] --> V
        W --> L[LLM]
        W --> D[dedupe check]
        W --> A[action: create Jira ticket]
        A --> J2[New Jira ticket]
    end
    W --> S[(storage: audit log)]
```

**In one line:** connectors read the data → ingestion prepares it → embeddings and the vector store
save it → a trigger receives a Jira request → a workflow uses retrieval and the LLM to validate it →
an action creates the Jira ticket → storage and observability record everything.

---

## Folder Structure

```text
Rogers-RAG-System/
├── src/rogers_rag/
│   ├── core/              # Config, logging, errors, security helpers
│   ├── domain/            # Shared data models (no I/O)
│   ├── connectors/        # Talk to Confluence, Jira, GitHub
│   │   ├── confluence/
│   │   ├── jira/
│   │   └── github/
│   ├── ingestion/         # Fetch → parse → chunk → embed → store
│   │   └── chunking/
│   ├── embeddings/        # Text → vectors
│   │   └── providers/
│   ├── vectorstore/       # Store and search vectors
│   │   └── adapters/
│   ├── retrieval/         # Find the most relevant chunks
│   ├── llm/               # LLM clients, prompts, output schemas
│   │   ├── providers/
│   │   └── prompts/
│   ├── workflows/         # Business use cases
│   │   ├── requirement_validation/
│   │   └── qa/
│   ├── actions/           # Side effects (create ticket, comment)
│   ├── triggers/          # What starts a workflow
│   ├── api/               # FastAPI app and routes
│   │   └── routes/
│   ├── workers/           # Background jobs
│   ├── storage/           # Relational DB: runs, sync state, audit
│   │   ├── repositories/
│   │   └── migrations/
│   └── observability/     # Tracing and metrics
├── evaluation/            # RAG quality evaluation
├── tests/                 # Unit and integration tests
├── configs/               # YAML configuration
├── infrastructure/        # Docker, Kubernetes, Terraform
├── scripts/               # One-off CLI utilities
├── docs/                  # Architecture docs, ADRs, runbooks
└── .github/workflows/     # CI pipelines
```

---

## Root Files

| File | Purpose | What it contains |
|---|---|---|
| `pyproject.toml` | Project definition and tooling config. | Package name and version, dependencies, `pytest`/`ruff`/`mypy` settings, and the `src` layout setting. |
| `.env.example` | Template listing every required environment variable. | Variable names for Jira, Confluence, GitHub, LLM, vector store, DB and Redis, with **no real secrets**. Copy it to `.env` locally. |
| `.gitignore` | Stops unwanted files from being committed. | `.env`, virtual environments, caches and build outputs. |
| `README.md` | This document. | Overview, folder guide and setup instructions. |

---

## Application Code: `src/rogers_rag/`

**Why a `src/` layout?** Your code is only importable after the package is installed
(`pip install -e .`). This avoids "it works on my machine" import bugs and matches how the code
runs in production.

---

### `core/`

**Why it exists:** Every part of the system needs config, logging and error handling. Keeping
these in one place avoids duplicate code and keeps behaviour consistent.

| File | What code it should have |
|---|---|
| `config.py` | A typed `Settings` class (for example `pydantic-settings`) that loads values from environment variables and `configs/environments/*.yaml`, and validates them at startup. Exposes a single cached `get_settings()` function. |
| `logging.py` | Structured (JSON) logging setup. Adds a request or run ID to every log line and **masks secrets** such as tokens and emails. |
| `exceptions.py` | Custom exception classes, such as `ConnectorError`, `RateLimitError`, `ValidationFailedError` and `ActionNotAllowedError`, so errors can be handled consistently. |
| `security.py` | Helpers to verify **Jira webhook signatures** (HMAC), load secrets from a vault or env, and sanitise untrusted text. |

---

### `domain/`

**Why it exists:** It defines the **common vocabulary** of the system. All sources (Confluence,
Jira, GitHub) are converted into these shapes, so the rest of the code handles them the same way.
This folder must contain **no network or database calls**, only plain data models.

| File | What code it should have |
|---|---|
| `document.py` | `SourceDocument` (id, source type, title, content, URL, author, `updated_at`, permissions, metadata) and `Chunk` (text, `document_id`, position, metadata, optional embedding). |
| `requirement.py` | `Requirement`: the structured version of a Jira request (title, description, acceptance criteria, components, the Jira key it came from). |
| `validation.py` | `ValidationResult`, `Finding` (for example *conflict*, *already implemented*, *missing info*, *supported*) and `Evidence` (a link to the Confluence page, Jira issue or GitHub file that supports a finding). |
| `ticket.py` | `TicketDraft`: everything needed to create a Jira ticket (project, issue type, summary, description, labels, linked issues, cited evidence). |

---

### `connectors/`

**Why it exists:** Each external tool has its own API, auth, pagination and rate limits. A
connector hides those details and returns standard `SourceDocument` objects.

| File | What code it should have |
|---|---|
| `base.py` | An abstract `SourceConnector` interface with methods such as `fetch_all()`, `fetch_changed(since)` and `fetch_by_id(id)`. Every connector implements it. |

#### `connectors/confluence/`

| File | What code it should have |
|---|---|
| `client.py` | A low-level HTTP client for the Confluence REST API: auth, retries with backoff, pagination and rate-limit handling. |
| `loader.py` | Uses the client to load pages (and optionally attachments) from configured spaces and converts them to `SourceDocument`. Implements `SourceConnector`. |
| `parser.py` | Converts Confluence storage format (XHTML) into clean text or Markdown, keeping headings, tables and code blocks. |

#### `connectors/jira/`

Jira has **two roles**:

- **As a knowledge source:** `loader.py` reads existing issues into the knowledge base.
- **As the input and output channel:** `writer.py` creates tickets and comments. Incoming requests
  are handled by `triggers/` and `workflows/`, not here.

| File | What code it should have |
|---|---|
| `client.py` | A low-level HTTP client for the Jira REST API: auth, retries, pagination and JQL search. |
| `loader.py` | Loads issues and comments from configured projects (via JQL) and converts them to `SourceDocument`. Implements `SourceConnector`. |
| `parser.py` | Converts Atlassian Document Format (ADF) JSON into plain text and back (ADF is needed when creating tickets). |
| `writer.py` | Low-level functions to create issues, add comments, add labels and link issues. **Only `actions/` should call this.** |

#### `connectors/github/`

| File | What code it should have |
|---|---|
| `client.py` | A GitHub REST or GraphQL client: token auth, rate-limit handling, GitHub Enterprise base URL support. |
| `loader.py` | Loads repository files, READMEs and optionally PRs and issues from configured repos and branches, and converts them to `SourceDocument` with file path, language and commit SHA. |
| `filters.py` | Rules for skipping files that shouldn't be indexed: binaries, images, `node_modules`, lock files, generated code, and files over a size limit. |

> **Adding a new source later** (such as SharePoint or Slack): create `connectors/<name>/` with the
> same `client.py` / `loader.py` / `parser.py` pattern and register it in `configs/sources.yaml`.

---

### `ingestion/`

**Why it exists:** This is the **data dump pipeline**. It turns raw documents into searchable
chunks and keeps the knowledge base up to date.

| File | What code it should have |
|---|---|
| `pipeline.py` | The orchestrator: `connector → parser → chunker → embedder → vectorstore upsert`. Supports full and incremental runs, batching, and per-document error handling (one bad page must not stop the run). |
| `sync_state.py` | Tracks the last sync time or cursor per source and a **content hash** per document, so unchanged documents are skipped. Reads and writes through `storage/`. |
| `deletion.py` | Detects documents deleted or moved at the source and removes their chunks from the vector store, so the system never cites deleted content. |

#### `ingestion/chunking/`

**Why it exists:** LLMs and embeddings work best on small, meaningful pieces of text, and code and
prose need different splitting rules.

| File | What code it should have |
|---|---|
| `text_chunker.py` | Splits prose (Confluence, Jira) by headings or paragraphs with a token limit and overlap. Keeps the section title as chunk metadata. |
| `code_chunker.py` | Splits code at **function and class boundaries** (for example with `tree-sitter`), with a fallback to line-based splitting. Keeps the file path, language and symbol name as metadata. |

---

### `embeddings/`

**Why it exists:** Converts text into vectors (lists of numbers) so the system can search by
**meaning**, not just keywords. The provider is hidden behind an interface so it can be swapped.

| File | What code it should have |
|---|---|
| `base.py` | An abstract `EmbeddingProvider` with `embed_documents(texts)` and `embed_query(text)`, plus batching and retry rules. |
| `providers/` | One file per provider, such as `openai.py`, `azure_openai.py`, `bedrock.py` or `local.py` (sentence-transformers). The provider is chosen from config. |

---

### `vectorstore/`

**Why it exists:** Stores the vectors and their metadata, and returns the most similar chunks for
a query. It's hidden behind an interface so the database can be changed later.

| File | What code it should have |
|---|---|
| `base.py` | An abstract `VectorStore` with `upsert(chunks)`, `delete(document_ids)`, `search(vector, filters, top_k)` and `keyword_search(text, filters)` (for hybrid search). |
| `adapters/` | One file per database, such as `pgvector.py`, `qdrant.py`, `azure_search.py` or `opensearch.py`. Each handles collection or index creation and metadata filtering. |

---

### `retrieval/`

**Why it exists:** Finds the **best evidence** for a question. Good retrieval matters more for
answer quality than the choice of LLM.

| File | What code it should have |
|---|---|
| `retriever.py` | Hybrid search: combines vector search and keyword search (for example with Reciprocal Rank Fusion) and returns ranked chunks with sources. |
| `reranker.py` | Optionally re-scores the top results with a cross-encoder or a reranking API to improve precision. |
| `filters.py` | Builds metadata filters, such as "only Confluence space ENG", "only repo X" or "updated after date Y". |
| `access_control.py` | Removes chunks the requesting user isn't allowed to see (restricted Confluence spaces, private repos, restricted Jira projects). **This must run on every retrieval.** |

---

### `llm/`

**Why it exists:** All communication with the large language model goes through here: one place
for prompts, retries, token limits and output validation.

| File / Folder | What code it should have |
|---|---|
| `base.py` | An abstract `LLMProvider` with `generate(messages)` and `generate_structured(messages, schema)`, plus timeout, retry and token-limit handling. |
| `providers/` | One file per provider, such as `openai.py`, `azure_openai.py`, `bedrock.py` or `ollama.py`. |
| `prompts/` | **Versioned prompt templates** (`.jinja` or `.yaml`), such as `extract_requirement.v1.jinja`, `validate_requirement.v1.jinja` and `draft_ticket.v1.jinja`. Keeping prompts out of Python code makes them easy to review and improve. |
| `output_schemas.py` | Pydantic schemas the LLM's response must match (for example the structure of a `ValidationResult`). Responses that don't match are rejected or retried. |

---

### `workflows/`

**Why it exists:** Each workflow is **one complete business task**. This is where future use cases
are added without touching ingestion or connectors.

| File | What code it should have |
|---|---|
| `base.py` | An abstract `Workflow` with `can_handle(event)` and `run(event) -> WorkflowResult`, plus a shared step contract (input, output, errors). |
| `registry.py` | Maps incoming Jira events to the right workflow using rules from `configs/workflows.yaml` (for example label `ai-validate` → `requirement_validation`). |

#### `workflows/requirement_validation/` (current main use case)

| File | What code it should have |
|---|---|
| `workflow.py` | Runs the steps in order: extract → validate → dedupe → draft ticket → action. Saves each step's result to `storage/` for auditing. |
| `extract.py` | Uses the LLM to turn the free-text Jira request into a structured `Requirement`. |
| `validate.py` | Retrieves related Confluence docs and GitHub code, then asks the LLM to check the requirement: does it conflict with documentation, is it already implemented, what information is missing? Returns a `ValidationResult` with evidence. |
| `dedupe.py` | Searches existing Jira tickets (vector search and JQL) for similar requirements, to avoid creating duplicates. |
| `draft_ticket.py` | Builds a `TicketDraft` with summary, description, acceptance criteria, labels, links to similar issues, and **citations** to the sources used. |

#### `workflows/qa/` (future use case)

A placeholder for a simple question-answering workflow: a user asks a question in Jira and the
system replies with a comment containing an answer and sources.

> **Other future workflows** (for example `test_case_generation/`, `impact_analysis/`,
> `release_notes/`) each get their own subfolder and a rule in `configs/workflows.yaml`.

---

### `actions/`

**Why it exists:** Anything that **changes an external system** is isolated here so it can be
tightly controlled. The LLM never calls these directly; it only proposes, and this code decides.

| File | What code it should have |
|---|---|
| `base.py` | An abstract `Action` with `execute(payload)` and built-in support for **dry-run** mode, **human approval** and **idempotency keys**. |
| `jira_create_ticket.py` | Validates a `TicketDraft` (required fields, allowed projects and issue types) and creates the ticket through `connectors/jira/writer.py`. Uses the workflow run ID as an idempotency key so retries never create duplicates. Respects `TICKET_CREATION_DRY_RUN`. |
| `jira_comment.py` | Posts a reply comment on the original Jira issue (for example "Validated, created ABC-123" or "Needs more info: …"). |

---

### `triggers/`

**Why it exists:** Defines **what starts the system**. Separating triggers from workflows means the
same workflow can be started by a webhook, a poller or a manual call.

| File | What code it should have |
|---|---|
| `jira_webhook.py` | Parses and validates incoming Jira webhook payloads (after signature verification), **ignores events created by the bot itself**, and queues a workflow job. |
| `jira_poller.py` | A fallback when webhooks aren't available: periodically runs a JQL query for new requests and queues the same workflow jobs. |
| `scheduler.py` | Scheduled jobs, such as nightly incremental ingestion for each source and periodic cleanup. |

---

### `api/`

**Why it exists:** An HTTP entry point for Jira webhooks, health checks for deployment, and admin
or query endpoints.

| File / Folder | What code it should have |
|---|---|
| `main.py` | Creates the FastAPI app, registers routes, middleware (request ID, CORS if needed), and startup and shutdown hooks. |
| `dependencies.py` | Shared FastAPI dependencies: settings, DB sessions, authentication and authorisation for admin endpoints. |
| `routes/webhooks.py` | `POST /webhooks/jira`: verifies the signature, hands off to `triggers/jira_webhook.py`, and returns quickly (the work happens in `workers/`). |
| `routes/health.py` | `GET /health` (liveness) and `GET /ready` (readiness: DB, vector store and queue reachable). |
| `routes/admin.py` | Protected endpoints to trigger a re-sync, view workflow runs, and approve or reject pending ticket drafts. |
| `routes/query.py` | `POST /query`: ask a question directly and get an answer with sources (useful for testing and future UIs). |

---

### `workers/`

**Why it exists:** Ingestion and LLM workflows are **slow**. Running them in the background keeps
the API fast and allows retries and horizontal scaling.

| File | What code it should have |
|---|---|
| `app.py` | Background job framework setup (for example Celery, RQ or Arq with Redis): queues, retry policy, concurrency. |
| `ingestion_tasks.py` | Tasks such as `sync_source(source_name, mode="incremental")` that call `ingestion/pipeline.py`. |
| `workflow_tasks.py` | Tasks such as `run_workflow(event)` that call the matching workflow from `workflows/registry.py`. |

---

### `storage/`

**Why it exists:** The vector store only holds searchable chunks. The system also needs a normal
relational database (for example PostgreSQL) to record **what happened** and **sync progress**.

| File / Folder | What code it should have |
|---|---|
| `models.py` | ORM tables (for example SQLAlchemy): `workflow_runs`, `workflow_steps`, `sync_state`, `documents` (id and content hash), `ticket_drafts` (pending, approved, created), `audit_log`. |
| `repositories/` | One repository class per table group, such as `WorkflowRunRepository` and `SyncStateRepository`, so the rest of the code never writes raw SQL. |
| `migrations/` | Alembic migration scripts for safe, versioned database schema changes. |

---

### `observability/`

**Why it exists:** In production you must be able to see what the system did, why, and how well.
This matters even more for AI systems.

| File | What code it should have |
|---|---|
| `tracing.py` | OpenTelemetry and/or LLM tracing (for example Langfuse or LangSmith) setup, and helpers to trace each workflow step, retrieval and LLM call (with secrets masked). |
| `metrics.py` | Counters and histograms: documents ingested, sync failures, workflow runs, tickets created, LLM latency, token usage and cost. |

---

## `evaluation/`

**Why it exists:** Unit tests check that the code works. Evaluation checks that **the AI gives good
results**. Run it before changing prompts, models or chunking.

| File / Folder | What code it should have |
|---|---|
| `datasets/` | Golden test sets (JSON or YAML): sample Jira requests with expected findings, expected source documents and expected ticket fields. |
| `metrics/` | Scoring functions: retrieval recall and precision, faithfulness (no made-up facts), citation accuracy and duplicate-detection accuracy. |
| `run_eval.py` | A CLI that runs the pipeline on the datasets, computes the metrics and prints or saves a report. It can be used as a CI quality gate. |

---

## `tests/`

**Why it exists:** It catches bugs early and makes changes safe.

| File / Folder | What code it should have |
|---|---|
| `conftest.py` | Shared pytest fixtures: test settings, fake connectors, fake LLM and embedding providers, an in-memory vector store, sample documents and Jira events. |
| `unit/` | Fast tests for single functions and classes (parsers, chunkers, filters, registry rules, action guards), with no network access. |
| `integration/` | Tests against real or sandbox Jira, Confluence and GitHub and a real DB or vector store (for example via Docker). Run separately from unit tests. |
| `fixtures/` | Recorded API responses and sample files (Confluence XHTML, Jira ADF JSON, code files) used by tests. |

---

## `configs/`

**Why it exists:** Behaviour that changes often lives in configuration, not code, so it can be
changed without a new release.

| File / Folder | What it should contain |
|---|---|
| `sources.yaml` | Which sources to ingest and how: Confluence spaces, Jira projects and JQL, GitHub repos, branches, include and exclude paths, and sync schedule. |
| `workflows.yaml` | Workflow trigger rules (labels, issue types, projects), target project and issue type for created tickets, approval mode (auto, manual or dry-run), and confidence thresholds. |
| `environments/` | Per-environment overrides: `dev.yaml`, `staging.yaml`, `prod.yaml`. **No secrets here**; secrets come from env variables or a vault. |

---

## `infrastructure/`

**Why it exists:** Keeps everything needed to build and run the system in a reproducible way.

| Folder | What it should contain |
|---|---|
| `docker/` | `Dockerfile.api` and `Dockerfile.worker` (multi-stage, non-root user), and later a `docker-compose.yml` to run API, worker, Postgres, Redis and the vector DB locally. |
| `k8s/` | Kubernetes manifests or Helm chart: deployments for API and workers, services, config maps, secrets references, autoscaling. |
| `terraform/` | Cloud infrastructure as code: databases, vector DB, secrets vault, networking. |

> Keep only the deployment option you use (`k8s/` or `terraform/`, or both) and delete the other.

---

## `scripts/`

**Why it exists:** For one-off or manual operations that aren't part of the running app.

Examples of what it should contain:

- `full_reindex.py`: rebuild the whole knowledge base for one or all sources.
- `backfill_source.py`: ingest historical data for a new source.
- `create_vector_index.py`: create collections or indexes in the vector DB.
- `replay_jira_event.py`: re-run a workflow for a specific Jira issue (for debugging).

---

## `docs/`

**Why it exists:** Knowledge for the team that doesn't belong in code.

It should contain:

- **Architecture overview** and diagrams.
- **ADRs (Architecture Decision Records)**: short notes on *why* key choices were made (for
  example "why pgvector", "why a modular monolith").
- **Runbooks**: what to do when sync fails, tokens expire or duplicate tickets appear.
- **Onboarding guide** for new developers.

---

## `.github/workflows/`

**Why it exists:** Automated checks on every push and pull request.

It should contain GitHub Actions pipelines that:

- Lint and format-check (`ruff`), type-check (`mypy`).
- Run unit tests (`pytest tests/unit`).
- Optionally run `evaluation/run_eval.py` as a quality gate.
- Build and push Docker images on merge to the main branch.

---

## About `__init__.py` and `.gitkeep`

- **`__init__.py`** marks a folder as a Python package so its code can be imported (for example
  `from rogers_rag.connectors.jira.client import JiraClient`). It is usually empty. `pyproject.toml`
  only packages folders that contain it, so **every Python code folder must have one**.
- **`.gitkeep`** is an empty file that lets Git track an otherwise empty folder. It's used in folders
  that hold non-Python content (prompts, migrations, datasets, fixtures, infrastructure, docs).
  Delete it once real files are added.

---

## How to Extend the System

| You want to… | Do this |
|---|---|
| Add a new data source | Create `connectors/<source>/` implementing `SourceConnector`, then add it to `configs/sources.yaml`. |
| Add a new workflow | Create `workflows/<name>/` implementing `Workflow`, then add a trigger rule in `configs/workflows.yaml`. |
| Add a new side effect | Create a class in `actions/` implementing `Action` (with dry-run and idempotency support). |
| Switch LLM provider | Add a file in `llm/providers/`, then change config. |
| Switch embedding model | Add a file in `embeddings/providers/`, change config, and re-index. |
| Switch vector database | Add a file in `vectorstore/adapters/`, change config, and re-index. |
| Change prompt behaviour | Add a new version in `llm/prompts/`, then run `evaluation/` before switching. |

---

## Production Safety Principles

1. **The LLM proposes, code decides.** Only `actions/` changes external systems, after schema
   validation, allow-list checks and (optionally) human approval.
2. **Treat Jira input as untrusted.** Request text may contain prompt-injection attempts. Keep
   instructions and user content clearly separated in prompts, and validate all LLM output.
3. **Dry-run by default.** `TICKET_CREATION_DRY_RUN=true` until the workflow has been evaluated.
4. **Idempotency.** Each workflow run has a unique ID, so retried webhooks never create duplicate
   tickets.
5. **Ignore the bot's own events**, to prevent infinite loops.
6. **Respect permissions.** Retrieval must never expose restricted content in tickets visible to a
   wider audience.
7. **Always cite sources.** Every finding links to a Confluence page, Jira issue or GitHub file.
8. **Audit everything.** Every run stores its input, retrieved evidence, LLM output and action
   result.
9. **No secrets in code or config files.** Use environment variables or a secrets vault.

---

## Setup

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
Copy-Item .env.example .env
```

Fill in `.env` with your Jira, Confluence, GitHub, LLM and database settings.

## Confluence ingestion (up to chunking)

Implements [docs/confluence-ingestion-and-chunking.md](docs/confluence-ingestion-and-chunking.md):
tree walk → raw layer → storage-XHTML parser → canonical Markdown → structure-aware chunks, with
the four zero-data-loss checks. Chunks are stored in the local SQLite DB (`data/rogers_rag.db`)
with `embedding_status = PENDING`; embedding and vector upload are a later stage.

It is generic: any page of any space goes through the same parser/chunker (POM-664 in the design
doc is only the worked example). What is ingested and how pages are classified is configuration
in `configs/sources.yaml`:

| Setting | Purpose |
| ------- | ------- |
| `spaces: all` / `[ABC, XYZ]` | Every space the service account can see, or a fixed list |
| `exclude_spaces` | Deny-list (e.g. `HR`, `LEGAL`) |
| `space_defaults` | Rules for every space (ACL groups, blog posts, page rules) |
| `space_overrides` | Per-space conventions – only the listed keys change |
| `root_page_ids` / `exclude_page_ids` | Ingest only some sub-trees / skip sub-trees |
| `page_rules` | Epic title pattern (or `null`), template / dashboard / exclude rules by exact title, regex or label |

```powershell
# Needs CONFLUENCE_BASE_URL + CONFLUENCE_PAT in .env
rogers-rag confluence check-connection            # lists the spaces that will be ingested
rogers-rag confluence sync --mode full            # first run / weekly (all spaces)
rogers-rag confluence sync --mode full --space ABC
rogers-rag confluence sync --mode incremental     # changed pages since the last run
rogers-rag confluence reparse                     # rebuild chunks from the raw layer, no API calls
rogers-rag confluence report                      # latest run + pages that FAILED / PARTIAL
rogers-rag confluence export-chunks --pending-only --out chunks.jsonl

# Offline: try the parser/chunker on one storage-format file (no Confluence, no DB)
rogers-rag confluence parse-file page.xml --title "My page" --out out/
```

## Run tests

```powershell
pytest
```
