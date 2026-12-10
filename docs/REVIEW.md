# Night Watch review — second pass

The working tree changed between my first review and this pass: `decide.py`,
`session.py`, `sequencer.py`, `llm.py`, `validation.py`, `settings.py` and
`compose.yaml` all carry fixes now. The deployed container does **not** — it still runs
commit `595ee06`.

Verification: `50 passed`, `ruff check .` clean, on the current tree.

## Status per finding

| # | Finding | At HEAD (`595ee06`, deployed) | In the working tree |
| --- | --- | --- | --- |
| 1 | LLM fallback unreliable | Real | Partly fixed, **but see A** |
| 2 | Unbounded session creation | Real | Fixed, verified cap at 2000 |
| 3 | Body buffered before size check | Real | Fixed, `_read_bounded_body` |
| 4 | Empty strings rejected | Ambiguous | Now accepted — a decision, see C |
| 5 | Ended sessions forgotten after 300 s | Real | Fixed, 3600 s |
| 6 | `_collapse_reasons` dedupes globally | Fine | Unchanged, still fine |
| 7 | ts-order failure in `_drain` | Real, latency only | Improved, `ApiError` as result |
| 8 | No catch-all exception handler | Real | Fixed |
| 9 | Night 0 oracle circular | **Wrong — retracted** | — |
| 10 | Unknown facts map to real facts | Real | **Still open** |
| 11 | No global 8 s deadline | Real | **Still open, see B** |

## Fixes I verified

* **Body limit.** `Content-Length` precheck plus a running cap while streaming
  (`decide.py:29`). Correct, and the 2 MB rejection test still passes.
* **Catch-all.** `except Exception` returns `500 {"error":"INTERNAL_ERROR"}` and logs
  it. `INTERNAL_ERROR` is not a contract code, but it is JSON, counted and logged.
* **Session cap.** `SessionRegistry(max_sessions=2000)` with an `OrderedDict`, LRU touch
  on `get` and on start, and eviction that prefers ended sessions before live ones.
  Verified: 2500 `SESSION_START` calls leave 2000 sessions. A live night can still be
  evicted at the cap, which is the right trade against an OOM, and unreachable at
  realistic night counts.
* **Sequencer futures.** Errors now travel as future *results* and every one of the five
  consumption sites unwraps with `_unwrap_future_result`. No path returns an `ApiError`
  object where `decide` expects an outcome. Correct.
* **LLM path.** Model order flipped, shared deadline, one retry on 5xx, LRU cache, and no
  negative caching after a transient failure. The deadline arithmetic holds: `remaining`
  is recomputed before each attempt and each attempt's timeout is `min(remaining, …)`, so
  total wall time stays at `llm_timeout_seconds` plus overhead. The new tests cover the
  retry and the cache-poisoning case.

## A. The LLM fix will not reach production as-is

`deploy/compose.yaml` now defaults to

```
NIGHTWATCH_LLM_MODELS: ${NIGHTWATCH_LLM_MODELS:-gemini-3.5-flash-lite,gemini-4-hydrogen}
NIGHTWATCH_LLM_TIMEOUT_SECONDS: ${NIGHTWATCH_LLM_TIMEOUT_SECONDS:-6.0}
```

but `/etc/komodo/stacks/nightwatch-backend/.env` on the VPS pins

```
NIGHTWATCH_LLM_MODELS=gemini-4-hydrogen,gemini-3.5-flash-lite
NIGHTWATCH_LLM_TIMEOUT_SECONDS=3.0
```

Compose interpolation means the `.env` values win over the new defaults. Redeploying
today ships the new code with the old model order and the old 3 s timeout. Edit the
stack env file (or the Komodo variables) to `gemini-3.5-flash-lite,gemini-4-hydrogen`
and `6.0` before the next deploy, then confirm with

```
docker exec nightwatch-backend-api sh -c 'echo $NIGHTWATCH_LLM_MODELS $NIGHTWATCH_LLM_TIMEOUT_SECONDS'
```

## B. 6.0 s model deadline plus a gap wait exceeds the 8 s cap

`wait_limit = min(7.5, gap_timeout_ms / 1000 + 1.0)` is 2.5 s for the standard 1500 ms
gap. The model compile happens **before** sequencing, so a `RULES_UPDATE` that needs the
LLM and also lands behind a missing seq can take 6.0 + 2.5 = **8.5 s**.

Only reachable for an out-of-order `RULES_UPDATE` whose text misses the deterministic
compiler, so it is unlikely on the grader's well-formed corpus, but it is a real breach.
Either lower the default to 5.0 (5.0 + 2.5 = 7.5 s) or make the gap wait
deadline-aware. The deterministic path is unaffected either way.

## C. Empty strings are now accepted everywhere

`validation.py` replaced `_is_nonempty_str` with `isinstance(..., str)` for `geo`,
`customer.id`, `home_geo`, `device_id`, `counterparty.account_id`, `counterparty.bank`,
merchant fields and the source fields. Verified on the current tree:

| payload | before | now |
| --- | --- | --- |
| `"geo": ""` | 400 INVALID_FIELD | 200, approved |
| `"customer": {"id": ""}` | 400 INVALID_FIELD | 200 |
| `"device_id": ""` | 400 INVALID_FIELD | 200 |
| `"account_id": ""` | 400 INVALID_FIELD | **400 UNKNOWN_ACCOUNT** |
| `"counterparty": {"account_id": ""}` | 400 INVALID_FIELD | 200 |

This is the opposite of what I recommended last round, so to be explicit: it is a
**judgement call, not a fix**. The argument for accepting is Rule Language §1.7 ("An
empty string `""` is present"). The argument against is Problem Statement §7.4, which
describes these fields as real values, and §8.4, which calls `INVALID_FIELD` "an
impossible value". The Night 0 capture contains no empty strings, so there is no
evidence either way.

Two things to be aware of if you keep it:

* `account_id: ""` now answers `UNKNOWN_ACCOUNT` while `geo: ""` answers `200`. That is
  defensible (an empty id is not in `config.accounts`) but it is inconsistent with the
  other fields, and status *and* code are graded.
* Rules that compare `event.customer.home_geo` or `event.geo` will now be evaluated
  against `""`, which can make a "geo is not the customer's home city" rule match. That
  is the behaviour the spec describes, so it is fine — just not what you had before.

## D. Still open: the deterministic compiler, not touched by the fixes

Rule Language §1.1 guarantees rules follow §1.7, and §1.1 also says a rule "may, on
purpose, mention something the keyword table does not define". Two consequences.

**§1.7-legal phrasings that fall through to the LLM** (measured on the current tree):

| phrase | result |
| --- | --- |
| `the card was used with entry mode POS` | 422 → LLM |
| `how the card was used is POS` | 422 → LLM |
| `the entry mode is POS` | compiles |
| `the remittance came from "AE"` | 422 → LLM |
| `the salary was paid by "ACME Ltd"` | 422 → LLM |

`entry_mode` is the clear bug: the keyword table calls it "How the card was used: ONLINE
or POS", the parser has an explicit branch for `"how the card was used"`, but value
extraction then fails. A shorthand next to the existing rail/segment ones in
`rules.py:1163` would close it.

**Undefined facts sometimes map to real ones instead of missing:**

| text | compiled to |
| --- | --- |
| `the merchant's reputation is "BAD"` | `event.merchant.id eq "BAD"` |
| `the number of transfers from this account to the merchant in the 10 minutes before this one is 3 or more` | `event.merchant.id gte 3` |
| `the transaction amount in USD is 500 or more` | `event.amount gte 500` |

Most degrade to "never matches" because the type is wrong, which coincides with the
required "missing fact" answer. The `event.amount` case can genuinely fire. Several other
undefined phrasings raise `CompilationError` and 422 the ruleset (`the device age is less
than 30 days`, `the number of incoming remittances in the 30 minutes before this one`),
which the spec says should be a missing fact.

## Unchanged, lower priority

* `given_up` and `history` grow for the whole night.
* Rule text is interpolated into the prompt; output is validated against known keywords
  and rule ids, and text is capped at 10 000 characters.
* `deploy/deploy.sh` uses password SSH plus `sudo`, no digest pinning, rewrites the live
  Caddyfile.
* `PLAN.md` M8 still has no external health check and no deployment freeze.

## What is worth doing before the freeze

1. Update the stack `.env` and redeploy, then re-run `tools/measure_fallback.py` — the
   expected result is 8-10 of 10 instead of 4.
2. Decide on the empty-string question one way and keep it consistent.
3. Add the `entry_mode` shorthand; it is a small, safe win.
4. Lower the LLM default to 5.0 s, or add a request deadline.
