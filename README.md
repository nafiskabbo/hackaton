# Night Watch

Night Watch is a real time fraud rule engine for the Byte City hackathon. It keeps one simulated banking night per `session_id`, applies the live fraud ruleset that arrives as English text, and returns one decision for every event.

The service exposes two endpoints:

- `GET /health` returns `{"status":"ok"}` with HTTP 200.
- `POST /decide` accepts one event and returns one decision.

The health endpoint is deployed and returns 200 over HTTPS. The rule engine is in progress. [docs/PLAN.md](docs/PLAN.md) holds the design, the edge case list and the milestone checklist. New agents start at [AGENTS.md](AGENTS.md) and [docs/HANDOFF_PROMPT.md](docs/HANDOFF_PROMPT.md).

## AI agents

This repository is built with OpenCode agents:

- DeepSeek V4.1 Flash, model `opencode/deepseek-v4.1-flash-free`.
- Antigravity Hydrogen model.

The agents wrote the service, tests, deployment files and this document. A human reviewed the result.

## Stack

- Python 3.12 and FastAPI on Uvicorn.
- One worker, so session state stays in one process.
- Deterministic rule compiler first, LLM fallback second.
- Docker Compose on the team VPS, behind the existing Caddy reverse proxy.
- The service binds to `127.0.0.1:8020` on the host and owns its own Compose project and Caddy block.

## Run locally

```bash
cd backend
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
pytest
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

```bash
curl -sS http://127.0.0.1:8000/health
```

Expected output:

```json
{"status":"ok"}
```

## Deploy

Read [deploy/README.md](deploy/README.md). The script reads deployment values from the environment and the local secrets store. No host, password or key is stored in this repository.

```bash
VPS_HOST=... NIGHTWATCH_HOST=... deploy/deploy.sh
```

The deploy is isolated. It builds only `nightwatch-backend`, binds the API to loopback, validates the Caddyfile before reload, and leaves the other sites alone.

## Layout

```text
backend/     FastAPI service and tests
deploy/      Compose file, Caddy snippet and deploy script
docs/        Plan, handoff prompt and agent checklist
problem_set/ Problem statement and Night 0 data
```
