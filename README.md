# Personal AI Assistant

A single-user workspace for turning personal notes into answers and tasks. Upload a text file, ask a question about it, and follow the answer back to the passage it came from. The chat can list tasks and projects and search the knowledge base. Use the owner web app or API to edit records.

**Stack:** Python 3.12, FastAPI, SQLAlchemy, Alembic, PostgreSQL 16 with pgvector, React, TypeScript, and Docker Compose. The web interface is in Russian. You can ask questions in English.

![The knowledge base editor showing a garden note and its search index status](frontend/knowledge-preview.jpg)

## Run locally

**Upgrading an existing installation?** If the database is on `0018_learning_records`, follow the [Phase 6 upgrade and recovery runbook](docs/lifeos/migration-phase6.md) before launching the new API. For earlier revisions, start with the runbook for your current database and work forward through each phase. The API applies migrations automatically at startup.

- `0015_owner_action_proposals` · [Phase 5 upgrade](docs/lifeos/migration-phase5.md)
- `0012_plan_proposals` · [Phase 4 upgrade](docs/lifeos/migration-phase4.md)
- `0009_proposal_snapshot` · [Phase 3 upgrade](docs/lifeos/migration-phase3.md)
- `0006_lifeos_core` · [Phase 2 upgrade](docs/lifeos/migration-phase2.md)
- `0005_chat` · [Phase 1 upgrade](docs/lifeos/migration.md)

### Fresh install

From the repository root, copy [.env.example](.env.example) to `.env` and set `LIFEOS_OWNER_TOKEN` to a new random password in that file. Use a password manager or a URL-safe token generated from 32 random bytes. Keep `.env` private.

With Docker Compose v2 and Linux containers available, run:

```sh
docker compose up --build -d --wait
```

Open the [web app](http://127.0.0.1:8000/), the [knowledge base](http://127.0.0.1:8000/#knowledge/notes), or the [interactive API reference](http://127.0.0.1:8000/docs). Compose serves the built frontend and the API on the same loopback address. PostgreSQL runs on the internal Compose network. On startup the API applies the migrations, including the pgvector extension.

**Without an API key**, you can create and link records, upload documents, use the scheduling, daily planning and tracker APIs, and run the integration suite. **With an OpenRouter key**, you can index documents, search by meaning, generate answers with sources, and use tools in chat. When the browser prompts for credentials, enter `owner` as the username and your owner token as the password. API clients can send `Authorization: Bearer <owner-token>`. Basic-authenticated writes require a same-origin request. Only the two health checks are public.

### Try it with a sample document

1. Open [Documents](http://127.0.0.1:8000/#knowledge/documents), choose **Загрузить документ** (Upload document), and upload [garden-notes.txt](examples/garden-notes.txt). Open the saved document to read it. On a fresh install its index status is **В очереди** (pending).
2. To enable AI features, set `OPENROUTER_API_KEY` there and rerun the startup command. **The indexer sends existing and newly added notes and document text to OpenRouter for embedding.** Questions and selected passages are also sent to the provider when generating an answer.
3. Once the document shows **Доступно для поиска** (ready), open `POST /api/rag/ask` in Swagger UI and send the request below. The sample says the orchard team waters the trees **every Wednesday morning**. Inspect `sources[0].text` and open `sources[0].url` to check the answer against the uploaded file. The generated wording can vary.

```json
{
  "question": "When does the orchard team water the apple trees?",
  "kind": "documents",
  "limit": 1
}
```

Open [Tasks](http://127.0.0.1:8000/#knowledge/tasks) to create a high-priority task called *Water the apple trees*. Then open [Chat](http://127.0.0.1:8000/) and ask *Show my tasks with their due dates*.

Press Enter to send a message or Shift + Enter to add a line. New messages and replies appear in the current view and disappear when you reload or reopen the conversation. Resolving a legacy deletion request also reloads the conversation, so it clears new messages from the view. The sidebar still lists conversation records, and any turns saved before this release remain available.

<details>
<summary>Historical chat screenshot</summary>

![A chat in Russian recalling the project name from the previous turn](frontend/chat-preview.jpg)

</details>

## How it works

```mermaid
flowchart LR
    UI[React] --> API[FastAPI]
    API --> KB[Knowledge base]
    API --> Chat[Streaming chat]
    Chat --> Agent[Tool calls]
    Agent --> KB
    API --> RAG[Retrieval and answers]
    Agent --> RAG
    KB --> DB[(PostgreSQL + pgvector)]
    Chat --> DB
    RAG --> DB
    Worker[Indexing worker] --> DB
    Worker --> Emb[Embedding provider]
    RAG --> Emb
    RAG --> LLM[Chat model]
    Agent --> LLM
```

| Design decision | Behavior to look for |
| --- | --- |
| Revision-aware indexing | Editing a note or replacing a file immediately excludes its old passages from search. The worker embeds overlapping chunks in batches, then checks the source revision before replacing its vectors in one transaction. Each hit carries a character offset and source URL. |
| Legacy read-only turns | Legacy chat and agent turns expose `get_tasks`, `get_projects`, and `search_knowledge`. The app streams or returns the result without saving or indexing the prompt, reply, or tool results. The chat creation endpoint still saves an empty conversation record. |
| Legacy replay and decisions | Previously saved turns remain readable. Send the original message and `request_id` to replay a saved turn without calling the model. An owner may still resolve an existing legacy task deletion request. It expires ten minutes after creation, and approval checks the task version. |
| Scoped task workflows | Trusted backend callers can submit task commands under area policy and explicit grants. The owner reviews pending proposals through the API. Assistant tool turns can read or prepare previews. The owner executes structured writes separately. |
| Daily planning | The calendar computes known free time from explicit availability and events in the owner's chosen zone. The deterministic planner ranks existing tasks and creates editable drafts. The owner can approve a revision through the same proposal system used for tasks. |
| Separate provider interfaces | Embeddings, answer generation, and tool calling have separate Python protocols. A different chat adapter can reuse the existing embeddings. The index profile includes the embedding provider, model, dimensions, and chunking version. |

The worker splits text into chunks of up to 1,200 characters with a 160-character overlap. Search ranks eligible passages by cosine distance and can filter by category or source type. Chat history lives outside the vector index. In legacy chat, the streaming model can receive up to eight previously saved turns from the selected conversation, with text length limits. New legacy turns are independent of one another. The configured AI provider receives the current prompt and relevant tool results. Task results carry IDs, titles, statuses and deadlines. Project results carry IDs, titles and statuses. See [the owner core API](docs/lifeos/core.md) for confirmation requirements on direct operations.

## API guide

The [Swagger UI](http://127.0.0.1:8000/docs) includes request schemas and lets you run each endpoint locally.

| Workflow | Endpoints and examples |
| --- | --- |
| Manage records | `/api/categories`, `/api/projects`, `/api/goals`, `/api/tasks`, `/api/notes`. Use `POST` to create and `GET` to list. Append `/{id}` to read, patch, or delete one record. Lists use `offset` and `limit` (default 50, maximum 200). |
| Link a task | Set `project_id`, `goal_id`, or `category_id`. Send `null` in a patch to clear a link or date. Deleting a linked project, goal, or category preserves the task. |
| Store a document | `POST /api/documents` accepts a UTF-8 `.txt` file up to 1 MiB, including UTF-8 with BOM. `PUT /api/documents/{id}` replaces the file under the same ID. `GET /api/documents/{id}/content` returns the original text. |
| Inspect the index | `GET /api/index/{kind}/{id}` reports `pending`, `ready`, or `failed` for `notes` or `documents`. On failure, inspect `error`, fix the cause, and `POST` to the same URL to requeue. With no key, records stay pending. |
| Search and answer | `POST /api/rag/search` returns matching passages. `POST /api/rag/ask` returns an answer and sources. Both accept `question`, `limit`, and optional `kind` and `category_id`. |
| Stream legacy chat | `POST /api/chats` creates an empty conversation. List conversations with `GET /api/chats` or read one at `GET /api/chats/{id}`. Send a `message` and UUID `request_id` to `POST /api/chats/{id}/messages`. Each NDJSON line contains a `delta`, `tool`, `done`, or `error` event. `tool` reports a supported tool. New `done` events carry a transient reply with an empty `confirmations` array. A request ID for a saved turn replays only with the original message. Retrying a new turn runs it again. |
| Run one legacy agent turn | `POST /api/agent/run` accepts `{"message":"Show my tasks"}` and returns the reply and tool results, with an empty `confirmations` array. Use `POST /api/agent/confirmations/{action_id}` with `{"confirm":true}` or `{"confirm":false}` only to resolve an existing legacy request. |
| Use the Phase 4 assistant | Select an explicit mode on the API, review typed previews, and send owner-selected actions to the structured command endpoint. See the [API contract and examples](docs/lifeos/phase4.md). |
| Record actual work and learning | Use `/api/activities`, `/api/activity-timer`, and `/api/learning` for time, evidence, and review tasks. See the [Phase 5 API contract and examples](docs/lifeos/phase5.md). |
| Schedule personal reviews and export data | Configure the optional worker in `/api/automation/settings`, read the inbox at `/api/notifications`, and use `/api/analytics` or `/api/export/{dataset}` for reports. See the [Phase 6 API and worker guide](docs/lifeos/phase6.md). |
| Use LifeOS in Telegram | Start the optional `telegram` profile for owner-only commands, approvals, notifications, and local voice input. See the [Telegram setup guide](docs/lifeos/phase7.md). |
| Manage schedules and plans | Choose an IANA zone at `/api/schedule/settings`. Record commitments at `/api/events` and availability at `/api/availability`. Read `/api/schedule` and draft, revise and review plans at `/api/plans/{local_date}`. See the [Phase 3 API contract and example](docs/lifeos/phase3.md). |
| Review and decide on proposals | `GET /api/proposals` lists task, plan, and reviewed owner-action proposals. `GET /api/proposals/{id}` reads one. After review, the owner can `POST` to `/{id}/approve` or `/{id}/reject` under `/api/proposals`. See the [Phase 2 policy and API contract](docs/lifeos/phase2.md). |

For example, send `{"title":"Water the apple trees","priority":"high"}` to `POST /api/tasks`. The task starts in `todo`. Send `{"status":"done"}` to `PATCH /api/tasks/{id}` using the returned ID. The intermediate status is `in_progress`.

## Configuration and data

| Setting | Purpose |
| --- | --- |
| `LIFEOS_OWNER_TOKEN` | Required for personal API routes, API docs, and the web app. Only the API service receives it. An empty value denies access. |
| `API_PORT` | Host port for the web app and API, default `8000`. |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | Initial database settings. PostgreSQL applies them when it creates a new data volume. |
| `OPENROUTER_API_KEY` | Enables the AI provider for both the API and the indexing worker. |
| `OPENROUTER_CHAT_MODEL` | Defaults to `openrouter/free`. Chat needs streaming and tool calling support. |
| `OPENROUTER_EMBEDDING_MODEL` | Defaults to `nvidia/nemotron-3.5-embed-1b:free`. The adapter takes the first 1,536 components of its 2,048-dimensional output. Other models must return 1,536 dimensions for the current schema. |

Run `docker compose logs api indexer db` to inspect the services. Stop them with `docker compose down`. Documents, vectors, conversation metadata, and previously saved chat history persist in the project's `postgres_data` named volume.

## Tests

The [CI workflow](.github/workflows/ci.yml) builds the TypeScript frontend and Python service, starts PostgreSQL from an empty volume on the runner, applies migrations, and runs the integration suite against the running app. The tests exercise real database constraints and pgvector ordering. Scripted models, deterministic vectors, and mocked provider HTTP responses keep the suite independent of model availability and paid API calls.

For an end-to-end example, see `test_chat_search_links_back_to_uploaded_text` in [the agent tests](backend/tests/test_agent.py). It uploads a document, indexes it, streams a chat turn that calls search, and follows the returned source URL back to the original text. The test also checks that the model receives the passage and that the conversation history stays empty.

To reproduce CI locally alongside your personal instance, run these commands from the project root in a fresh shell. The example configuration supplies an empty provider key. The distinct Compose project has its own database volume.

Set an ephemeral owner token and request an available loopback port. The suite runs inside the API container and uses its internal port. The examples below use Python 3 on the host to generate the token.

PowerShell

```powershell
$env:OPENROUTER_API_KEY = ''
$env:API_PORT = '0'
$env:LIFEOS_OWNER_TOKEN = python -c "from secrets import token_urlsafe; print(token_urlsafe(32))"
```

Bash

```sh
export OPENROUTER_API_KEY=
export API_PORT=0
export LIFEOS_OWNER_TOKEN="$(python3 -c 'from secrets import token_urlsafe; print(token_urlsafe(32))')"
```

Then run:

```sh
docker compose --env-file .env.example -p assistant-test up --build -d --wait
docker compose --env-file .env.example -p assistant-test exec -T api python -m unittest discover -s tests -v
docker compose --env-file .env.example -p assistant-test down
```

The liveness endpoint at `GET /health/live` checks that the API can handle requests. Readiness at `GET /health/ready` additionally verifies database access and the vector extension. Inspect the active migration with `docker compose exec api alembic current`.

## Code map

| Location | Responsibility |
| --- | --- |
| [backend/app/knowledge](backend/app/knowledge) | Resource routes and Pydantic schemas |
| [backend/app/approvals](backend/app/approvals) | Scoped task workflows and owner decisions for task and plan proposals |
| [backend/app/scheduling](backend/app/scheduling) | Owner calendar, zone and availability |
| [backend/app/planning](backend/app/planning) | Deterministic ranking and placement, daily revision storage and conflict validation |
| [backend/app/db](backend/app/db) | ORM models, repositories, vector search, and confirmation state |
| [backend/app/rag](backend/app/rag) | Chunking, indexing worker, retrieval, and provider implementations |
| [backend/app/rag/wiring.py](backend/app/rag/wiring.py) | Adapter selection for embeddings, generation, and tool calling |
| [backend/app/agent](backend/app/agent) | Validated tool registry and agent execution loop |
| [backend/app/chat](backend/app/chat) | Streaming conversations and request replay |
| [backend/migrations](backend/migrations) | Alembic schema revisions |
| [backend/tests](backend/tests) | HTTP integration tests, database tests, and provider adapter tests |
| [frontend/src](frontend/src) | React chat and knowledge base UI |

See the [LifeOS roadmap](docs/ROADMAP.md) for the next planned phase and [AGENTS.md](AGENTS.md) for the development workflow on `dev`.
