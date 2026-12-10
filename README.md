# Night Watch — Byte City AI Hackathon (Mission 01)

Real-time fraud rule engine for Byte City Bank. `GET /health`, `POST /decide`.

## How it works
- **Validation** (`app/validate.py`): exact 400 error codes; invalid events change no state.
- **Sequencer** (`app/main.py`, `Session.submit/_drain/_gap_wait`): per-session ordering by `seq`.
  Out-of-order events are buffered; a missing seq is given up after `gap_timeout_ms`;
  late copies get `409 STALE_SEQ`; duplicates replay the stored response; a changed payload gets
  `409 PAYLOAD_MISMATCH`. One asyncio lock per session; sessions are fully isolated.
- **Ledger / pipeline** (`Session.process`, `_money_out`, `_verdict`): money in, frozen, funds, rules,
  hold capacity per Dhaka hour, freeze, apply. Holds reserve funds; analyst verdicts release/capture.
- **Rule engine** (`app/engine.py`): all/any/not, strict typing, missing facts → false, priority + id order, stop flags.
- **Facts & features** (`app/features.py`): every keyword of the table, computed from the night's history.
- **AI rule compiler** (`app/compiler.py`): an LLM turns each English rule into the exact JSON rule,
  prompted with the keyword table and the desk's conventions; output is schema-checked, retried, and cached by text.
  Rules of a ruleset compile in parallel; failure → `422 COMPILATION_FAILED`.

## Run
```
pip install -r requirements.txt
set LLM_PROVIDER=gemini   # or anthropic / openai
set LLM_API_KEY=...
set LLM_MODEL=...         # optional
python -m uvicorn app.main:app --port 8000 --workers 1
```
Test: `python tests/replay.py tests/Night_Watch_Night_0.json http://localhost:8000`
(offline: set `RULES_FIXTURE=tests/fixture_p03.json` to skip the LLM for Night 0 texts).

## Tech stack
Python, FastAPI, uvicorn, httpx. State in memory (single worker). Hosted on Railway.

## AI tools used
- Rule compilation at runtime: Google Gemini (gemini-3.5-flash-lite) via the Gemini API
- AI coding assistant: Claude (Anthropic) helped write and test the code.

## Credits
FastAPI, uvicorn, httpx (open source).
