# Takeover prompt

Copy this prompt into a fresh agent session.

```text
You are taking over the Night Watch hackathon service in this repository.

Before you write code, read these files in order:
1. AGENTS.md
2. docs/PLAN.md
3. README.md
4. deploy/README.md
5. problem_set/Night_Watch_Problem_Statement.pdf
6. problem_set/Night_Watch_Rule_Language.pdf
7. problem_set/Night_Watch_Night_0.json

The problem_set directory is gitignored. If it is missing in your checkout, ask the operator for the files. Do not invent protocol details that are not in the plan or the PDFs.

Current state:
- The stack is Python 3.12, FastAPI and Uvicorn, one worker.
- Only GET /health exists. It is deployed behind Caddy and returns {"status":"ok"} over HTTPS.
- The repository is public at github.com/nafiskabbo/hackaton.
- M0 in docs/PLAN.md is complete. M1 is the next milestone.

Your first task is M1:
- Add POST /decide.
- Implement the full 400 and 409 validation matrix exactly as written in the plan.
- Add SESSION_START initialisation, SESSION_END handling and the session registry.
- Store canonical payloads so duplicate detection and PAYLOAD_MISMATCH work.
- Add unit tests for every error code and for valid non-money events.
- Keep GET /health working and keep its exact body.

Then continue in milestone order in docs/PLAN.md. Do not skip M2 and M3 to start the rule compiler. The ledger, sequencing and idempotency are worth more marks than an untested parser.

Engineering rules:
- Read docs/PLAN.md and keep its checklist current as work lands.
- Use deterministic logic first. Use the LLM only as a fallback for rule text the deterministic compiler cannot parse, and validate the model output strictly.
- Enforce only the rules the desk sends. Adding fraud checks of your own loses marks.
- Never wait longer than the 8 second request limit. The gap timeout is 1500 ms.
- Keep session state in memory in one process. Do not add multiple Uvicorn workers.
- Do not change the host port, the Compose project name or the Caddy marker block without a reason.
- Do not touch other services on the host.
- Never commit a host, SSH password, API key or model key.
- Run `cd backend && .venv/bin/pytest && .venv/bin/ruff check .` before you report done.
- Replay Night 0 once the pipeline and rule compiler exist. Compare status and every response field.

Definition of done for M1:
- POST /decide accepts a valid SESSION_START and returns the exact ACK.
- A valid non-money event after a start returns the exact ACK.
- Every invalid event returns the specified status and error code.
- A duplicate of an applied event returns the stored response.
- A different payload for an applied seq returns 409 PAYLOAD_MISMATCH.
- Tests cover the success paths and the full error matrix.
- The health endpoint still returns exactly {"status":"ok"}.
```
