# Agent guide

Night Watch is a Python FastAPI service built for the Byte City hackathon. Read [docs/PLAN.md](docs/PLAN.md) before changing code. It holds the protocol summary, the edge case list, the open questions and the milestone checklist.

## Current state

- M0 is done. The health service is deployed behind Caddy and returns `{"status":"ok"}` over HTTPS.
- The repository is at [github.com/nafiskabbo/hackaton](https://github.com/nafiskabbo/hackaton).
- M1 is next. Add `POST /decide`, the validation matrix and the per-session state skeleton.
- The rule engine, ledger, ordering buffer and LLM fallback are planned but not implemented.

## Commands

```bash
cd backend
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
pytest
ruff check .
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

```bash
curl -sS http://127.0.0.1:8000/health
```

Deploy after the change:

```bash
VPS_HOST=... VPS_USER=ubuntu SSH_PASSWORD_FILE=... NIGHTWATCH_HOST=... deploy/deploy.sh
```

## Invariants

- Python 3.12 and FastAPI on Uvicorn.
- One Uvicorn worker until session state moves to Redis. Multiple workers split in-memory state.
- Session state is isolated by `session_id`. Nothing carries across nights.
- The deterministic rule compiler runs first. The LLM is a fallback and must validate its output.
- Enforce the official rules only. Do not add fraud checks of your own.
- Every `/decide` call must finish within 8 seconds, including gap waits.
- Duplicate events return the first stored response. A late copy of a lost event gets `409 STALE_SEQ`.
- Keep the service isolated on `127.0.0.1:8020`. Do not touch other Compose projects or Caddy sites.
- Never commit a host, SSH password, API key or model key. Read them from the environment or the local secrets store.
- Run `pytest` and `ruff check .` before you finish.

## Reference material

The two PDFs and the Night 0 JSON live in `problem_set/`. That directory is gitignored. If it is missing in your checkout, ask the operator for the files or work from the protocol summary in the plan.

## Takeover prompt

Use [docs/HANDOFF_PROMPT.md](docs/HANDOFF_PROMPT.md) when you start a fresh agent session.
