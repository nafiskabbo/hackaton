# Night Watch build plan

This plan is the shared checklist for every agent working in this repository. Read it before changing code. Update the checklist as work lands. Keep the contract in this document in sync with the code.

## Mission

Build one public HTTPS service for the Byte City Night Watch preliminary round. The grader streams many simulated banking nights into it and compares every field of every response.

The service must expose:

- `GET /health` returns HTTP 200 with `{"status":"ok"}`.
- `POST /decide` accepts one event envelope, applies the night state and the live spoken ruleset, and returns one decision synchronously.

Hard limits:

- Each `/decide` call must finish within 8 seconds, including any wait for a missing event.
- The service must stay up for the full 48 hour evaluation window.
- Several nights run at the same time, with bursts of around 30 requests.
- State is isolated by `session_id`. Nothing carries across nights.
- Responses must be deterministic. The same night must always produce the same answers.
- Only the official rules are enforced. Do not add fraud checks of your own.

Full source material:

- `problem_set/Night_Watch_Problem_Statement.pdf`
- `problem_set/Night_Watch_Rule_Language.pdf`
- `problem_set/Night_Watch_Night_0.json`

## Decisions

| Area | Decision |
|------|----------|
| Language | Python 3.12 |
| HTTP | FastAPI on Uvicorn, one worker |
| Hosting | Team VPS behind the existing Caddy reverse proxy |
| Rule reading | Deterministic parser first, LLM fallback second |
| State | In-process per-session state, guarded by asyncio locks |
| Persistence | None required for one process. Restart loses nights, so use a long running container and a restart policy |
| Port | `127.0.0.1:8020` on the host, container port `8000` |
| Isolation | Own Docker Compose project, own container, own Caddy block, no shared volumes or networks |

One Uvicorn worker is deliberate. Multiple workers would split in-memory session state. If multiple workers are ever needed, state must move to Redis first.

## Repository layout

```text
backend/
  app/
    main.py              app factory and router wiring
    api/health.py        GET /health
    api/decide.py        POST /decide (next milestone)
    core/settings.py     environment settings
    core/logging.py      log setup
    core/errors.py       exact error responses (next milestone)
    models/events.py     event envelope and type schemas (next milestone)
    models/responses.py  response schema (next milestone)
    state/session.py     session registry and locking (next milestone)
    state/sequencer.py   out of order and gap handling (next milestone)
    state/ledger.py      balances, holds, freezes (next milestone)
    engine/pipeline.py   decision pipeline (next milestone)
    engine/rules.py      deterministic rule compiler (next milestone)
    engine/features.py   feature and built-in fact computation (next milestone)
    engine/llm.py        LLM fallback compiler (next milestone)
    validation.py        request validation matrix (next milestone)
  tests/
    test_health.py
deploy/
  compose.yaml           isolated Compose project
  Caddyfile.snippet      marker wrapped Caddy template
  deploy.sh              idempotent deploy script, no secrets stored
docs/
  PLAN.md
```

## API contract

### Health

`GET /health`

- Status 200 always.
- Body exactly `{"status":"ok"}`.
- No dependency on sessions, the ledger, or the database.

### Decide

`POST /decide`

Success: HTTP 200 with the body from Problem Statement section 8.

Errors:

| Status | Error | When |
|--------|-------|------|
| 400 | `MALFORMED_JSON` | Body is not valid JSON or not a JSON object |
| 400 | `MISSING_FIELD` | Required field absent or null |
| 400 | `INVALID_FIELD` | Wrong type or impossible value |
| 400 | `UNKNOWN_TYPE` | `type` not in the event type list |
| 400 | `UNKNOWN_SESSION` | No `SESSION_START` for this `session_id` |
| 400 | `UNKNOWN_ACCOUNT` | Money event account, or INTERNAL counterparty, not in `config.accounts` |
| 409 | `PAYLOAD_MISMATCH` | Same `seq` already stored with a different payload |
| 409 | `STALE_SEQ` | Event arrives after the night moved past its `seq` |
| 422 | `COMPILATION_FAILED` | Ruleset text cannot be compiled. Only on `SESSION_START` and `RULES_UPDATE` |

Rules for errors:

- A 400 event changes no state, is not stored, and does not take its `seq` turn.
- A 422 event does take its `seq` turn and is stored, so a duplicate gets the same 422.
- A duplicate with the same payload returns the first stored response, even if rules changed.

## Event types

Money in: `SALARY_CREDIT`, `REMITTANCE_IN`.

Money out: `TRANSFER`, `MFS_CASHOUT`, `CARD_TXN`, `BILL_PAY`.

Non money: `LOGIN`, `DEVICE_CHANGE`, `SIM_SWAP`, `PASSWORD_RESET`, `BENEFICIARY_ADD`, `ANALYST_VERDICT`, `RULES_UPDATE`, `SESSION_START`, `SESSION_END`.

Money events return `APPROVE`, `HOLD` or `DECLINE`. Money in always returns `APPROVE`. Everything else returns `ACK`.

## Session state

```text
Session
  session_id
  config               opening accounts, hold capacity, gap timeout, night bounds
  accounts             account_id -> {opening, available, frozen}
  next_seq             next event to apply
  responses            seq -> stored response body
  payloads             seq -> canonical JSON of the applied event
  buffer               seq -> validated pending event
  given_up             seqs skipped after a gap timeout
  history              applied valid events in seq order
  rules                compiled ruleset or None
  default_outcome      default decision and reason from the ruleset
  holds                seq -> {account_id, amount, receiver_account_id, open}
  holds_by_hour        Dhaka hour -> count of final holds
  confirmed_fraud      set of payee account ids
```

## Ordering and gap handling

The grader sends out of order waves. A missing event must not block the night forever.

Algorithm for a validated new event:

1. Take the session lock.
2. If the same `seq` is already stored, compare canonical payloads. Match returns the stored response. Mismatch returns `PAYLOAD_MISMATCH`.
3. If `seq` is below `next_seq` and was never stored, return `STALE_SEQ`.
4. Put the event in the buffer. If the buffer already has `seq` with the same payload, wait on the existing pending result. A different payload is `PAYLOAD_MISMATCH`.
5. Drain while `next_seq` is in the buffer: apply the event, store the response and payload, resolve its waiter, increment `next_seq`.
6. If a gap blocks the drain, wait until the gap fills or the gap timeout expires. The deadline is `arrival time + config.gap_timeout_ms` (1500 ms in every night).
7. On timeout, add every missing seq below the lowest buffered seq to `given_up`, then drain.
8. A late copy of a given up seq returns `409 STALE_SEQ`. A late copy that was actually stored is a duplicate and gets its stored response.
9. Return the stored response to each waiting HTTP request.

Rules:

- Do not hold the session lock while sleeping. Use an asyncio condition or event so the missing event can arrive and process.
- Never wait past the 8 second request limit. The gap timeout is 1.5 seconds, so one wait is safe.
- Validate envelope, type, required fields, enums and account membership before buffering. Invalid events do not enter the buffer.
- Validate `ts` strict increase only when events are applied in sequence order, because out of order arrivals do not carry order.
- Canonical payload is sorted key JSON with compact separators. Key order and whitespace do not matter. Values do.

## Validation matrix

Check in this order. Each invalid test event has exactly one problem.

1. Body parses to a JSON object. Otherwise `MALFORMED_JSON`.
2. Envelope fields exist and are not null: `session_id`, `seq`, `type`, `ts`, `received_at`.
3. Envelope types are valid. `seq` is an integer above zero and not a boolean. Timestamps match `YYYY-MM-DDTHH:MM:SS+06:00` and are real dates.
4. `type` is known. Otherwise `UNKNOWN_TYPE`.
5. `SESSION_START` initialises the session. For other types the session must exist. Otherwise `UNKNOWN_SESSION`.
6. Type fields exist and have the right type. Every field is required except `memo`.
7. Enum values are exact: rail, entry mode, verdict, segment, age band.
8. `amount` is a positive integer and not a boolean.
9. Money account ids exist in `config.accounts`. INTERNAL transfer counterparties exist too. Otherwise `UNKNOWN_ACCOUNT`.
10. On apply, `ts` must be greater than the previous event's `ts`. Otherwise `INVALID_FIELD`.
11. Compact the payload and check for a stored duplicate or mismatch.
12. Check stale seq.

Customer block fields: `id`, `segment`, `age_band`, `account_age_days`, `last_active_days`, `avg_monthly_out`, `home_geo`.

Counterparty block: `account_id`, `bank`, `name`, `first_seen` (key required, value date or null).

Merchant block: `id`, `category`, `country`.

Beneficiary block: `account_id`, `bank`, `name`.

## Decision pipeline

Every valid new money event runs these steps in order. The first step that produces a response ends the pipeline, except steps 5 to 7 always follow step 4.

1. Money in. Credit the amount. Return `APPROVE` with `["NONE"]`. No rule engine, no facts.
2. Frozen account. Return `DECLINE` with `["ACCOUNT_FROZEN"]`. No rule engine.
3. Insufficient available balance. Return `DECLINE` with `["INSUFFICIENT_FUNDS"]`. No rule engine.
4. Rule engine. Evaluate the live ruleset.
5. Hold capacity. If the decision is `HOLD` and the Dhaka hour already used `hold_capacity_per_hour` holds, change the decision to `APPROVE` and `reason_codes` to `["HOLD_CAPACITY_EXCEEDED"]`. Keep `matched_rules`.
6. Freeze. If the final decision is `DECLINE` and a matched DECLINE rule has `freeze: true`, add one `FREEZE` action for the account and freeze it.
7. Apply and store. Apply the money effect, set `balance_after`, store the response under `seq`.

Ledger rules:

- `available` is the opening balance minus approved debits and open holds, plus credits.
- `APPROVE` on money out subtracts. `HOLD` subtracts and reserves. `DECLINE` changes nothing.
- Money in always credits, even into a frozen account.
- Approved INTERNAL transfer credits the receiver immediately.
- Held INTERNAL transfer credits the receiver only after a `LEGIT` verdict.
- Holds count against capacity once per Dhaka hour of the held event, for the whole night. Capacity never comes back.
- Freeze lasts the rest of the night and cannot be undone.
- `balance_after` is the available balance after the event. Include it on every money event, including step 2 and step 3 declines.
- `explanation` is required on every money event. It is not scored.

## Analyst verdicts

`ANALYST_VERDICT` names an earlier event by `ref_seq`.

- If the stored decision for that event was `HOLD` and the hold is still open:
  - `FRAUD` releases the reservation: add the amount back to the sender.
  - `LEGIT` captures the reservation: keep the debit, and for an INTERNAL transfer credit the receiver.
- In every other case the verdict has no money effect.
- A `FRAUD` verdict on a TRANSFER marks its payee as a confirmed fraudster, whatever the transfer decision was. Later transfers to that payee read `counterparty.confirmed_fraud = true`.
- A repeated verdict changes nothing more.

## Ruleset model

Input:

```text
ruleset: {version, default: {decision, reason}, rules: [{id, priority, enabled, text}]}
```

Compiled rule:

```text
{id, when: condition, then: {decision, reason, freeze}, stop}
```

Condition:

```text
{fact, op, value} | {all: [...]} | {any: [...]} | {not: condition}
```

Evaluation:

- Sort enabled rules by `priority` ascending, then `id` ascending by code point.
- Evaluate each rule. Record every match in `matched_rules`.
- A match with `stop: true` ends evaluation.
- The final outcome comes from the last matching rule. If none match, use the ruleset default.
- `reason_codes` comes from the matched rules. The exact multi-match rule is listed in open questions. Start with the reason of each matched rule in evaluation order, collapsing adjacent duplicates.
- A ruleset that fails to compile returns 422 and leaves the session with the default outcome and no rules for a failed start, or the previous ruleset for a failed update.
- Compilation time counts against the 8 second call limit.

### Deterministic compiler

Build a phrase grammar from the keyword table and the wording conventions. Cover:

- Outcome words: approve, hold, decline, freeze the account, no fraud reason, fraud family phrases, stop and continue phrases.
- Operators: equal, not equal, greater and less forms, at least, at most, is one of, is none of, contains any of these ignoring case, is missing or null.
- Grouping: both, either, all of these, any one of these, spoken lists, not the case that.
- Values: digits, quoted open text with case preserved, enums, booleans, null, empty lists.
- Keyword phrases with their exact windows and event kinds, including the four outgoing payment kinds wherever the desk says "outgoing payments".
- Nested conditions up to 5 levels.

Facts a text names but the table does not define compile to a missing fact. They never match, except under `not`, which turns missing into true. This is required by Rule Language section 1.6 item 5.

The compiler is pure and cached by the SHA-256 of the normalized text plus the keyword table version.

### LLM fallback

Use the deterministic compiler first. If any rule fails, call the fallback for the whole ruleset.

- Send the original rule texts, ids, priorities, defaults, and a compact keyword table.
- Require structured JSON in the compiled rule shape.
- Use temperature 0 and a strict response schema.
- Validate the response: same rule ids, valid operators, valid value types, freeze only on DECLINE, stop boolean, no extra rules, no invented facts that resemble real keywords.
- Time budget: 2.5 seconds. On timeout or invalid output return 422.
- Cache successful and failed compilations in memory by ruleset hash.
- Keep API keys in the local secrets store and the VPS environment. Never commit them.
- Log the model name, latency, and whether the deterministic parser or the fallback compiled the rules. Do not log keys or full customer payloads.

## Facts output

For every money event that reaches the rule engine, return every built-in fact and feature read by any enabled rule of the live ruleset, even if the value is null. Do not include facts from disabled rules. Do not include event fields. Unknown keyword names are not graded, so null is fine.

Rules that read a fact which does not apply to the event get null. Features are computed from history before the current event, unless the feature says the current event also counts. History is every valid, non duplicate event already applied, whatever its decision.

## Feature implementation notes

Use the keyword table as the single source. Each feature definition needs:

- accepted event types
- key field from the current event
- window in minutes, inclusive at both ends
- whether the current event counts
- aggregation: count, distinct count, sum, max, latest
- optional per event filter
- empty value: 0 or missing

Important details:

- Missing key on the current event makes the feature missing, not zero.
- Distinct counts compare `(json type, value)` pairs, so `1` and `"1"` differ.
- Time windows are `[t - W minutes, t]`, both ends included.
- "Minutes since" is whole minutes rounded down.
- `counterparty.first_seen_days` counts calendar days in Dhaka between `first_seen` and the event date.
- `f.last_memo`, `f.last_out_memo`, `f.last_reset_method` and `f.new_device` read the latest matching event, and are missing if that event lacks the field. Do not fall back to an older event.
- Features only compute for money out events that pass frozen and funds checks.

## Open questions to resolve against tests

These need evidence from Night 0 or careful reading before locking behaviour:

- [ ] Multi-match outcome: last matching rule wins? Confirm with a synthetic ruleset.
- [ ] `reason_codes` when two rules match: one code per matched rule, deduplicated, or only the final reason?
- [ ] Are `matched_rules` only those whose outcome contributed, or every rule that matched before a stop?
- [ ] Should a step 5 hold converted to APPROVE include facts? It reached the rule engine, so yes.
- [ ] `balance_after` on rule engine declines and freezes.
- [ ] Duplicate detection happens before or after field validation when the payload differs.
- [ ] SESSION_START arriving with an existing session and a different payload.
- [ ] Whether `ts` strict increase is validated only on apply.

## Edge cases checklist

- [ ] Duplicate with same payload returns the first response, even after a rules update.
- [ ] Duplicate with different payload returns `PAYLOAD_MISMATCH`.
- [ ] Late copy of a lost event returns `STALE_SEQ`.
- [ ] Out of order wave with a gap of up to 100 ms applies in seq order.
- [ ] Missing event waits 1500 ms, then is given up, and the night continues.
- [ ] Invalid event does not advance `next_seq`; a later valid event with the same seq still applies.
- [ ] 422 rules update takes its seq turn and a duplicate returns 422.
- [ ] Frozen account declines out, still credits in.
- [ ] Insufficient funds uses available balance after holds.
- [ ] Hold capacity is global per night, per Dhaka hour, and never returns.
- [ ] Hold converted to APPROVE does not consume capacity.
- [ ] Internal transfer credits receiver on approve and on LEGIT, not on hold.
- [ ] FRAUD releases a hold; repeated verdict does nothing.
- [ ] FRAUD on a non-held transfer still marks the payee.
- [ ] Freeze action only on final DECLINE with a matched freeze rule.
- [ ] Money in into a frozen account succeeds.
- [ ] Amounts above 32 bits are fine.
- [ ] Booleans are not numbers.
- [ ] Missing facts are strict, and `not` turns missing comparisons true.
- [ ] `contains_any` uses Unicode NFC and lower case.
- [ ] Empty all is true, empty any is false, empty in is false, empty not_in is true when the fact is present.
- [ ] Concurrent requests for one account cannot overdraw.
- [ ] Several sessions progress independently.
- [ ] Request completes under 8 seconds even during a gap wait.
- [ ] Ended sessions are kept long enough for late duplicates, then evicted.

## Test plan

### Unit tests

- Health response exact body and status.
- Every validation error code and status.
- Every operator, including missing fact behaviour.
- Every feature with boundary timestamps exactly at the window edge.
- Ledger: approve, hold, release, capture, credit, freeze.
- Hold capacity hour boundaries in Dhaka.
- Freeze action and later declines.
- Duplicate and stale seq.
- Rules compiler: each convention, nesting, unknown facts, failed compile.
- LLM fallback validation rejects malformed model output.

### Night 0 replay

Add `tools/replay_night.py`. It reads `Night_Watch_Night_0.json`, sends deliveries in file order, supports a stagger for the out of order wave, and compares status and body field by field. It must fail loudly on the first mismatch and print the JSON path.

### Concurrency test

Send 30 simultaneous money-out requests for one account with a balance that can fund only some of them. Assert the sum of approved and held amounts never exceeds the opening balance, and every response is valid.

### Load test

Run several sessions at once with bursts of 30. Target p99 under 300 ms for events without a gap wait. Health must stay responsive.

## Deployment

The service runs as its own Compose project on the team VPS. It must not touch the existing API, Redis, Komodo, or Caddy sites.

- Build context: `backend/`.
- Compose project: `nightwatch-backend`.
- Container: `nightwatch-backend-api`.
- Host binding: `127.0.0.1:8020`, never `0.0.0.0`.
- Caddy block is marker wrapped. Replace only the block between `# BEGIN nightwatch` and `# END nightwatch`.
- Back up the Caddyfile, run `caddy validate`, then `systemctl reload caddy`. Restore the backup on failure.
- Do not stop or recreate other Compose projects.
- Do not run global Docker prune commands.
- Do not add a second reverse proxy.
- Keep the container restart policy at `unless-stopped` and the Docker healthcheck enabled.
- Verify the public `/health` before calling the deployment done.
- Verify `api.werent.com.au/health` and the Komodo UI still work after the Caddy reload.

Deployment inputs live in the local secrets store or environment variables, never in this repository:

- VPS host
- VPS user
- SSH password file path
- public hostname for this service
- future LLM API key and model name

## Milestones

### M0. Repository, plan, health, deployment

- [x] Read the problem statement, rule language and Night 0.
- [x] Write this plan with a checklist.
- [x] Write the initial README and declare the OpenCode agents.
- [x] Create the Python FastAPI service with `GET /health`.
- [x] Add Docker image, Compose file and Caddy snippet.
- [x] Add the idempotent deploy script.
- [x] Add health tests.
- [x] Publish the repository to GitHub.
- [x] Deploy to the VPS behind Caddy on an isolated port.
- [x] Confirm the public health URL returns `{"status":"ok"}`.
- [x] Confirm the existing API and Komodo still return 200.

### M1. Request validation and session skeleton

- [x] Add `POST /decide` routing.
- [x] Implement every 400 and 409 error exactly.
- [x] Add SESSION_START initialisation and SESSION_END.
- [x] Store canonical payloads for duplicate detection.
- [x] Unit test the full validation matrix.

### M2. Ledger and decision pipeline

- [x] Implement balances, holds, freezes and hold capacity.
- [x] Implement the seven pipeline steps.
- [x] Implement analyst verdicts and confirmed fraud payees.
- [x] Return `balance_after` and `explanation` on money events.
- [x] Unit test every ledger transition.

### M3. Ordering and idempotency

- [x] Implement the per session sequencer with gap timeout.
- [x] Resolve waiters, stale seqs and payload mismatches.
- [x] Add a concurrency test for one account and many requests.
- [x] Replay the Night 0 out of order wave.

### M4. Deterministic rule compiler

- [x] Parse outcomes, operators, grouping and values.
- [x] Map every keyword table phrase, including windows.
- [x] Compile unknown facts to missing.
- [x] Cache compiled rulesets.
- [x] Test each rule language convention from section 1.7.

### M5. Facts and features

- [x] Implement every built-in fact.
- [x] Implement every feature in the keyword table.
- [x] Collect facts read by enabled rules and return nulls.
- [x] Test window boundaries, missing keys and type strictness.

### M6. LLM fallback

- [x] Add an OpenAI compatible client behind an env configured base URL, key and model.
- [x] Add prompt, strict schema and output validation.
- [x] Add latency limit, cache and metrics.
- [x] Keep deterministic compilation as the default path.
- [x] Test with a mocked model server.

### M7. Verification

- [x] Pass a full Night 0 replay with zero mismatches.
- [x] Pass synthetic nights for every fraud family.
- [x] Pass validation and concurrency suites.
- [x] Run a burst load test and confirm the 8 second limit with margin.

### M8. Production hardening

- [x] Add structured logs without secrets or full payloads.
- [x] Add basic request metrics.
- [ ] Add a long running health check from outside the VPS.
- [x] Confirm restart recovery and document that state is in memory.
- [ ] Freeze the deployment before submissions lock.
