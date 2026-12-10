# Night Watch

Built with Cursor Grok 4.6, OpenCode DeepSeek V4.1 Flash (`opencode/deepseek-v4.1-flash-free`), and Antigravity Gemini 4 Hydrogen.

Night Watch is a complete real-time fraud rule engine for the Byte City hackathon. It isolates bank state per `session_id`, orders out-of-order deliveries, compiles English rulesets into exact rules, computes historical features, and returns synchronous HTTP decisions.

## Endpoints

- `GET /health` returns HTTP 200 with `{"status":"ok"}`.
- `POST /decide` validates one event, sequences it within its night, updates balances, holds, and freezes, evaluates the live ruleset, and returns the decision JSON.

## How it works

The service runs as one Python 3.12 FastAPI process on Uvicorn with a single worker so session state stays consistent in memory. Each session owns an `asyncio.Lock` and a gap wait buffer bounded by `gap_timeout_ms` (1500 ms).

Rule compilation runs the deterministic English parser first and caches compiled rulesets by SHA-256 hash. If any rule text fails deterministic parsing, the compiler falls back across a shared 5.0-second deadline with temperature 0 and strict AST/keyword validation:

1. Google Gemini OpenAI-compatible API (across configured API keys in order):
   1. `gemini-3.5-flash-lite`
   2. `gemini-4-hydrogen`
2. OpenRouter API (immediate fallback if Google fails or rate-limits, ordered fastest-first):
   1. `meta/muse-ember-1.1:free`
   2. `nvidia/nemotron-3.5-super-vl:free`
   3. `nvidia/nemotron-3-ultra-550b-a55b:free`
   4. `nvidia/nemotron-3.5-lightning:free`

All API keys, base URLs, and model lists live in environment variables (`NIGHTWATCH_LLM_*` and `NIGHTWATCH_OPENROUTER_*`) on the host and in `.local-secrets/`, never in git.

## Run locally

```bash
cd backend
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
pytest
ruff check .
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Replay Night 0 against the in-process app or a live URL:

```bash
backend/.venv/bin/python tools/replay_night.py
```

Check health:

```bash
curl -sS http://127.0.0.1:8000/health
```

Expected output:

```json
{"status":"ok"}
```

## Deploy

Read [deploy/README.md](deploy/README.md). The deploy script reads host details, the SSH password file path, and LLM credentials from the environment and `.local-secrets/`.

```bash
VPS_HOST=... NIGHTWATCH_HOST=... deploy/deploy.sh
```

The deploy builds only `nightwatch-backend`, binds the API to `127.0.0.1:8020`, validates the Caddyfile before reload, and leaves other services untouched. See [docs/PLAN.md](docs/PLAN.md) for the full contract and milestone record.

## Layout

```text
backend/     FastAPI service, compiler, feature engine, ledger, and tests
deploy/      Compose file, Caddy snippet, and deploy script
docs/        Plan, handoff prompt, and milestone checklist
tools/       Night replay verifier
problem_set/ Problem statement, rule language spec, and Night 0 data (gitignored)
```
