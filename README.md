# Night Watch: Byte City AI Hackathon (Mission 01)

Team: Hack_Verse
Live API: https://night-watch-byte-city-ai-hackathon-production.up.railway.app
Endpoints: `GET /health`, `POST /decide`

A real-time fraud rule engine for the fictional Byte City Bank. The bank's rules arrive as plain English;
an LLM turns each rule into an exact JSON rule, and deterministic code does everything else.

## How it works

- **Validation** (`app/validate.py`): the exact 400 error codes. Invalid events change no state and do not take their seq's turn.
- **Sequencer** (`app/main.py`, `Session.submit / _drain / _gap_wait`): per-session ordering by `seq`.
  Early events are buffered; a missing seq is given up after `gap_timeout_ms`; late copies get
  `409 STALE_SEQ`; exact duplicates replay the stored response (`received_at` is ignored when comparing);
  a changed payload gets `409 PAYLOAD_MISMATCH`. One asyncio lock per session, and sessions are fully isolated.
- **Ledger and pipeline** (`Session.process`, `_money_out`, `_verdict`): money in, frozen account, funds,
  rule engine, hold capacity per Dhaka hour, freeze, apply. Holds reserve funds; analyst verdicts release or
  capture them, credit internal transfers, and mark confirmed-fraud payees.
- **Rule engine** (`app/engine.py`): all / any / not, strict typing, a missing fact makes a condition false,
  priority then id order, stop flags. When several rules match, the most severe decision wins
  (DECLINE over HOLD over APPROVE).
- **Facts and features** (`app/features.py`): every keyword of the table, defined in one specification table
  (event types, key, window, filter, aggregate) and computed from the night's history.
- **AI rule compiler** (`app/compiler.py`): all rules of a ruleset are translated in one LLM call. The prompt holds
  the keyword table and the desk's wording conventions. The output is checked against the rule grammar, retried,
  and cached by rule text. A configurable model chain (`LLM_CHAIN`) falls over to the next model or API key
  on 429 / 503 / timeouts. If compilation fails completely, the service returns `422 COMPILATION_FAILED`.

## Setup and run

```
python -m venv .venv
.venv\Scripts\activate          # Windows (use source .venv/bin/activate on Linux/macOS)
pip install -r requirements.txt
copy .env.example .env          # then fill in your keys
python -m uvicorn app.main:app --port 8000 --workers 1
```

Run a single worker only: all state is in memory.

### Configuration (`.env`, loaded automatically; on a host, set the same names as environment variables)

| Variable | Meaning |
|---|---|
| `GEMINI_KEY_1`, `GEMINI_KEY_2`, ... | Gemini API keys (any names; referenced from the chain with `@NAME`) |
| `GROQ_API_KEY` | optional extra fallback |
| `LLM_CHAIN` | models to try in order, as `provider:model@KEY_NAME`, comma-separated |

Example: `LLM_CHAIN=gemini:gemini-3.5-flash-lite@GEMINI_KEY_1,gemini:gemini-3.5-flash-lite@GEMINI_KEY_2`

### Test

```
python tests\replay.py tests\Night_Watch_Night_0.json http://localhost:8000
```

This replays the practice night (out-of-order wave sent concurrently) and diffs every response field.
Offline, without an LLM key, set `RULES_FIXTURE=tests/fixture_p03.json`.

## Tech stack

Python, FastAPI, uvicorn, httpx. State is held in memory (one asyncio lock per session). Hosted on Railway.

## AI tools used

- **At runtime:** Google Gemini (`gemini-3.5-flash-lite`) through the Gemini API, to compile English rule text into JSON rules.
- **During development:** Claude (Anthropic) was used as an AI coding assistant to help write and test the code.

## Credits

Open-source libraries: FastAPI, uvicorn, httpx.