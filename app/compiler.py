"""English rule text -> compiled rule JSON, using an LLM (Rule Language §1, §1.7, §2).

Env vars:
  LLM_PROVIDER  gemini | anthropic | openai   (default gemini)
  LLM_API_KEY   the key
  LLM_MODEL     model name (defaults below)
  RULES_FIXTURE optional path to a JSON file {text: compiled} used before calling the LLM
                (handy for local testing without a key)
"""
import asyncio
import json
import os
import re
import time

import httpx

from .features import FEATURES, BUILTINS

DEFAULT_MODELS = {
    "gemini": "gemini-flash-latest",
    "anthropic": "claude-haiku-5-5",
    "openai": "gpt-4.1-mini",
}
# OpenAI-compatible free-tier providers
COMPAT = {
    "groq": ("https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1/chat/completions", "OPENROUTER_API_KEY"),
    "cerebras": ("https://api.cerebras.ai/v1/chat/completions", "CEREBRAS_API_KEY"),
    "mistral": ("https://api.mistral.ai/v1/chat/completions", "MISTRAL_API_KEY"),
}
KEYS = {
    "gemini": os.getenv("GEMINI_API_KEY") or os.getenv("LLM_API_KEY", ""),
    "anthropic": os.getenv("ANTHROPIC_API_KEY") or os.getenv("LLM_API_KEY", ""),
    "openai": os.getenv("OPENAI_API_KEY") or os.getenv("LLM_API_KEY", ""),
}
# LLM_CHAIN="gemini:gemini-2.5-flash,gemini:gemini-2.5-flash-lite,anthropic:claude-haiku-5-5"
# Each attempt uses the next entry, so a 503/429 on one model falls over to the next.
if os.getenv("LLM_CHAIN"):
    CHAIN = [tuple(x.strip().strip("\"' ").replace('"', "").split(":", 1))
             for x in os.getenv("LLM_CHAIN").strip("\"' ").split(",") if x.strip().strip("\"' ")]
else:
    _p = os.getenv("LLM_PROVIDER", "gemini").lower()
    CHAIN = [(_p, os.getenv("LLM_MODEL", DEFAULT_MODELS.get(_p, "")))]
CHAIN = [(p.lower(), m) for p, m in CHAIN]
# An entry may name its own key variable: "gemini:gemini-2.5-flash@GEMINI_KEY_2"


def _key_for(provider, model):
    if "@" in model:
        model, var = model.split("@", 1)
        return model, os.getenv(var, "")
    if provider in COMPAT:
        return model, os.getenv(COMPAT[provider][1], "")
    return model, KEYS.get(provider, "")

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}

_cache = {}          # normalised text -> compiled {when, then, stop}
_inflight = {}       # normalised text -> asyncio.Future
_client = None

_fixture = {}
if os.getenv("RULES_FIXTURE"):
    with open(os.getenv("RULES_FIXTURE"), encoding="utf-8") as f:
        _fixture = {" ".join(k.split()): v for k, v in json.load(f).items()}


class CompileError(Exception):
    pass


SYSTEM_PROMPT = r"""
You translate ONE fraud rule written in English by a bank's risk desk into an exact JSON rule.
Output ONLY a JSON object of this shape, nothing else:
{"when": <condition>, "decision": "APPROVE"|"HOLD"|"DECLINE",
 "reason": "ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE",
 "freeze": true|false, "stop": true|false}

<condition> is one of:
  {"fact": <keyword>, "op": <operator>, "value": <value>}
  {"all": [<condition>, ...]}      (every child true; empty all = true)
  {"any": [<condition>, ...]}      (at least one child true; empty any = false)
  {"not": <condition>}

OPERATORS
  eq, neq            value has the same JSON type as the fact. Strings exact, case-sensitive.
  gt, gte, lt, lte   integer value.
  in, not_in         value is an array.
  contains_any       value is an array of strings (substring match, case-insensitive).
  is_missing         value null.

HOW THE DESK SPEAKS (always follows these conventions)
- "X or more" / "at least X" -> gte.  "X or less" / "no more than X" -> lte.  "more than X" -> gt.  "less than X" -> lt.
- "is not equal to" / "is something other than" -> neq.  "it is not the case that ..." -> {"not": ...} over the whole group it covers.
- "is missing or null" -> is_missing (value null).
- "is one of" -> in. "is none of" -> not_in (also for a one-element list). "contains any of these, ignoring case" -> contains_any.
- "one of an empty list of values, which is never true" -> in []. "all of an empty list of conditions, which is always true" -> {"all": []}. "any of an empty list ..." -> {"any": []}. "none of an empty list" -> not_in [].
- Grouping: "both A and B" / "all of these" / "three things: ..." -> all. "either A or B" / "any one of these" -> any. Nest exactly as said.
- Numbers are written in digits exactly as in the rule (may be negative). Keep them as JSON integers.
- Quoted text ("Cash", "GROCERY") is a string value, copied EXACTLY (case, spaces, Bangla kept).
- Typed values: true/false are JSON booleans, null is null. "the number 1" -> 1 (integer). "the string \"7000\"" -> "7000" (string). Keep the stated type even if it looks wrong.
- Published enums may be said in words: "sent by RTGS" -> event.rail eq "RTGS"; "elderly customers" -> event.customer.segment eq "ELDERLY"; "aged 60 or more" -> event.customer.age_band eq "60+"; "aged 26 to 35" -> "26-35"; "made online"/"at a point of sale" -> event.entry_mode "ONLINE"/"POS"; "confirmed as fraud" -> "FRAUD".
  Event types said in words -> event.type with values LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, SALARY_CREDIT, REMITTANCE_IN, ANALYST_VERDICT.
  Segments: STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL. Age bands: 18-25, 26-35, 36-45, 46-59, 60+. Rails: NPSB, BEFTN, RTGS, INTERNAL.
- Every part of the condition is said, nothing extra. Do NOT add conditions that are not said (e.g. do not add an event.type check unless the text explicitly states the event type as its own condition; "a transfer to a payee they have never paid before" is just counterparty.is_new eq true).
- If the text mentions something that NO keyword below defines (a risk score, a window the table lacks, e.g. failed logins in 50 minutes), use the fact "undefined.<short_snake_name>" with the operator and value said. Never invent a keyword that looks real.

OUTCOME WORDS
- decision: "approve it" -> APPROVE, "hold it (for the analysts)" -> HOLD, "decline it" -> DECLINE.
- reason: "as an account takeover" ACCOUNT_TAKEOVER, "as mule activity" MULE_ACTIVITY, "as a social engineering scam" SOCIAL_ENGINEERING_SCAM, "as card testing" CARD_TESTING, "as a dormant reactivation" DORMANT_REACTIVATION, "with no fraud reason" NONE.
- freeze: true only if it says "freeze the account".
- stop: "don't check any further rules" -> true; "keep checking the rest" -> false.

KEYWORDS (fact names). Use the exact keyword whose meaning fits.
Event fields (current event):
 event.type, event.amount, event.account_id, event.customer.id, event.customer.segment, event.customer.age_band,
 event.customer.account_age_days (days since account opened), event.customer.last_active_days (days since last activity before tonight),
 event.customer.avg_monthly_out (average monthly outgoing amount), event.customer.home_geo (usual city/district),
 event.geo (where this event was made), event.device_id, event.rail, event.memo (free text the customer wrote),
 event.counterparty.account_id, event.counterparty.bank, event.counterparty.name, event.counterparty.first_seen,
 event.agent_id (MFS agent), event.card_id, event.merchant.id, event.merchant.category, event.merchant.country,
 event.entry_mode, event.biller_category, event.source (who paid the salary), event.source_country (where remittance came from),
 event.success (login worked), event.old_device_id, event.new_device_id, event.method (password reset method),
 event.beneficiary.account_id, event.beneficiary.bank, event.beneficiary.name, event.ref_seq, event.verdict
Built-in facts:
 account.balance = what the customer could still spend from the account just before this event (available balance)
 txn.hour = hour on a Dhaka clock when the event happened, 0-23
 txn.geo_is_home = whether the event's place is exactly the customer's usual city (boolean)
 txn.amount_pct_of_monthly_avg = amount as a whole percentage of the customer's average monthly outgoing amount
 counterparty.is_new = transfer to a payee this customer has never paid before (boolean)
 counterparty.first_seen_days = how many days ago the customer first paid this payee
 counterparty.confirmed_fraud = analysts have confirmed this payee as a fraudster (boolean)
 counterparty.mins_since_beneficiary_add = full minutes since this customer last added this payee as a beneficiary
Features ("outgoing payments" = transfers, MFS cash-outs, card payments or bill payments; "earlier" excludes this event unless noted):
 f.agents_90m = number of different MFS agents among MFS cash-outs of the same account in the 90 min before this event, this one included
 f.bills_20m = number of earlier bill payments of the same account in the 20 min before
 f.card_30m = number of earlier card payments with the same card in the 30 min before
 f.card_cnt_5m = ... same card, 5 min
 f.card_count_10m = ... same card, 10 min
 f.card_txn_15m = ... same card, 15 min
 f.card_max_120m = largest amount among card payments of the same card in the 120 min before, this one included
 f.card_max_30m = largest amount among earlier card payments of the same card in the 30 min before (this one not included)
 f.small_card_10m = number of earlier card payments of the same card of amount 100 or less in the 10 min before
 f.cash_count_60m = number of earlier MFS cash-outs by the same CUSTOMER in the 60 min before
 f.cash_max_45m = largest amount among earlier MFS cash-outs of the same account in the 45 min before
 f.cashouts_10m = number of earlier MFS cash-outs of the same ACCOUNT in the 10 min before
 f.cp_senders_30m = number of different sending accounts among transfers to the same payee account in the 30 min before, this one included
 f.senders_15m = ... same payee, 15 min, this one included
 f.senders_to_cp_60m = ... same payee, 60 min, this one included
 f.payers_60m = number of different sending accounts among EARLIER transfers to the same payee in the 60 min before (this one not included)
 f.cust_amt_60m = sum of amounts over earlier transfers or logins of the same customer in the 60 min before
 f.dev_big_60m = number of earlier transfers or MFS cash-outs from the same device with amount at least 10000 in the 60 min before
 f.dev_fail_30m = number of earlier failed logins on the same device in the 30 min before
 f.dev_people_60m = number of different customers among earlier logins or transfers on the same device in the 60 min before
 f.devices_60m = number of different devices among earlier logins of the same customer in the 60 min before
 f.failed_25m = number of earlier failed logins of the same customer in the 25 min before
 f.failed_logins_20m / f.failed_logins_30m / f.failed_logins_45m / f.failed_logins_60m = number of earlier failed logins of the same customer in the N min before (only N = 20, 30, 45, 60 exist)
 f.last_memo = memo of the customer's latest earlier transfer from the same account
 f.last_out_memo = memo of the latest earlier transfer or MFS cash-out from the same account
 f.last_reset_method = method of the customer's latest earlier password reset
 f.mins_since_device_change = whole minutes since the customer's latest device change
 f.mins_since_fail = whole minutes since the customer's latest failed login
 f.mins_since_login = whole minutes since the customer's latest successful login
 f.mins_since_out = whole minutes since the account's latest outgoing payment
 f.mins_since_reset = whole minutes since the customer's latest password reset
 f.mins_since_sim_swap = whole minutes since the customer's latest SIM swap ("SIM was swapped 60 minutes ago or less" -> f.mins_since_sim_swap lte 60)
 f.new_device = the new device of the customer's latest device change
 f.out_cnt_60m = number of earlier outgoing payments of the same account in the 60 min before
 f.out_count_10m / f.out_count_15m / f.out_count_20m / f.out_count_25m / f.out_count_30m = number of earlier outgoing payments of the same account in the N min before (only these N exist)
 f.out_sum_15m / f.out_sum_30m / f.out_sum_60m / f.out_sum_90m = sum of amounts of earlier outgoing payments of the same account in the N min before (only these N exist)
 f.out_sum_30m_inc = sum of amounts of outgoing payments of the same account in the 30 min before, this one included
 f.out_new_sum_90m = sum of amounts of earlier transfers of the same account to payees never paid before, in the 90 min before
 f.tr_max_60m = largest amount among earlier transfers of the same account in the 60 min before
Be careful to distinguish "same account" vs "same customer" vs "same card" vs "same device" vs "same payee", "this one included" vs not, count vs different-values count vs sum vs largest.

EXAMPLE
Text: "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules."
Output: {"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true,"stop":true}
Text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
Output: {"when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false,"stop":false}
""".strip()


def _norm(text):
    return " ".join(text.split())


def _check_cond(c, depth=0):
    if depth > 12 or not isinstance(c, dict):
        raise CompileError("bad condition")
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        if not isinstance(c[k], list):
            raise CompileError("all/any needs a list")
        for x in c[k]:
            _check_cond(x, depth + 1)
        return
    if "not" in c:
        _check_cond(c["not"], depth + 1)
        return
    if not isinstance(c.get("fact"), str) or c.get("op") not in OPS:
        raise CompileError("bad leaf")
    if "value" not in c:
        c["value"] = None
    op, v = c["op"], c["value"]
    if op in ("in", "not_in", "contains_any") and not isinstance(v, list):
        raise CompileError("list op needs list")


def _sanitize(obj):
    if not isinstance(obj, dict):
        raise CompileError("not an object")
    when = obj.get("when")
    _check_cond(when)
    dec = obj.get("decision")
    if dec not in DECISIONS:
        raise CompileError("bad decision")
    reason = obj.get("reason", "NONE")
    if reason not in REASONS:
        raise CompileError("bad reason")
    stop = obj.get("stop")
    if not isinstance(stop, bool):
        raise CompileError("bad stop")
    freeze = bool(obj.get("freeze")) and dec == "DECLINE"
    return {"when": when, "then": {"decision": dec, "reason": reason, "freeze": freeze}, "stop": stop}


def _extract_json(s):
    s = s.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j < 0:
        raise CompileError("no json")
    return json.loads(s[i:j + 1])


def _check(r):
    if r.status_code >= 400:
        raise CompileError(f"HTTP {r.status_code}: {r.text[:300]}")


BATCH_NOTE = (
    "\n\nYou will receive SEVERAL rules as a JSON array of {\"id\", \"text\"}. Translate each one "
    "independently with the rules above. Output ONLY {\"rules\": [{\"id\": <id>, \"when\": ..., "
    "\"decision\": ..., \"reason\": ..., \"freeze\": ..., \"stop\": ...}, ...]} with one entry per input rule."
)


async def _call_llm(provider, model, user, timeout):
    global _client
    if _client is None:
        _client = httpx.AsyncClient()
    system = SYSTEM_PROMPT + BATCH_NOTE
    model, key = _key_for(provider, model)
    if provider in COMPAT:
        r = await _client.post(
            COMPAT[provider][0],
            headers={"Authorization": f"Bearer {key}"},
            json={"model": model, "temperature": 0, "response_format": {"type": "json_object"},
                  "messages": [{"role": "system", "content": system},
                               {"role": "user", "content": user}]},
            timeout=timeout)
        _check(r)
        return _extract_json(r.json()["choices"][0]["message"]["content"])
    if provider == "gemini":
        r = await _client.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": key},
            json={"systemInstruction": {"parts": [{"text": system}]},
                  "contents": [{"role": "user", "parts": [{"text": user}]}],
                  "generationConfig": _gemini_gen_config(model)},
            timeout=timeout)
        _check(r)
        parts = r.json()["candidates"][0]["content"]["parts"]
        out = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    elif provider == "anthropic":
        r = await _client.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
            json={"model": model, "max_tokens": 6000, "temperature": 0, "system": system,
                  "messages": [{"role": "user", "content": user}]},
            timeout=timeout)
        _check(r)
        out = "".join(b.get("text", "") for b in r.json()["content"] if b.get("type") == "text")
    elif provider == "openai":
        r = await _client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": model, "temperature": 0, "response_format": {"type": "json_object"},
                  "messages": [{"role": "system", "content": system},
                               {"role": "user", "content": user}]},
            timeout=timeout)
        _check(r)
        out = r.json()["choices"][0]["message"]["content"]
    else:
        raise CompileError(f"unknown provider {provider}")
    return _extract_json(out)


def _gemini_gen_config(model):
    cfg = {"temperature": 0, "responseMimeType": "application/json"}
    if "2.5-flash" in model:  # turn off "thinking" so the reply comes back in time
        cfg["thinkingConfig"] = {"thinkingBudget": 0}
    return cfg


_attempt_counter = 0


async def _compile_batch(items, deadline):
    """items: list of (id, text) not in cache. Fills _cache. One LLM call per attempt for all of them."""
    global _attempt_counter
    todo = list(items)
    last_err = None
    for attempt in range(4):
        if not todo:
            return
        remaining = deadline - time.monotonic()
        if remaining < 0.5:
            break
        provider, model = CHAIN[_attempt_counter % len(CHAIN)]
        _attempt_counter += 1
        user = json.dumps([{"id": i, "text": t} for i, t in todo], ensure_ascii=False)
        try:
            out = await _call_llm(provider, model, user, timeout=remaining)
            got = out.get("rules") if isinstance(out, dict) else out
            if isinstance(out, dict) and got is None and len(todo) == 1:
                got = [dict(out, id=todo[0][0])]
            by_id = {str(x.get("id")): x for x in (got or []) if isinstance(x, dict)}
            left = []
            for i, t in todo:
                try:
                    _cache[_norm(t)] = _sanitize(by_id[str(i)])
                except Exception as e:
                    last_err = e
                    left.append((i, t))
            todo = left
        except Exception as e:
            last_err = e
            print(f"[compile] attempt {attempt + 1} via {provider}:{model} failed: {e!r}", flush=True)
            if "HTTP 5" in str(e) or "HTTP 429" in str(e):
                await asyncio.sleep(min(0.3, max(0, deadline - time.monotonic() - 0.5)))
    if todo:
        raise CompileError(f"failed for {[i for i, _ in todo]}: {last_err!r}")


async def compile_ruleset(rs, budget_s=6.8):
    """Returns {"default": ..., "rules": [compiled...]} or raises CompileError."""
    deadline = time.monotonic() + budget_s
    enabled = [r for r in rs.get("rules", []) if r.get("enabled", True)]
    for r in enabled:
        k = _norm(r["text"])
        if k not in _cache and k in _fixture:
            _cache[k] = _sanitize(json.loads(json.dumps(_fixture[k])))
    todo, seen = [], set()
    for r in enabled:
        k = _norm(r["text"])
        if k not in _cache and k not in seen:
            seen.add(k)
            todo.append((r["id"], r["text"]))
    if todo:
        # share in-flight work between nights compiling the same texts
        key = tuple(sorted(_norm(t) for _, t in todo))
        fut = _inflight.get(key)
        if fut is None:
            fut = asyncio.ensure_future(_compile_batch(todo, deadline))
            _inflight[key] = fut
            fut.add_done_callback(lambda f, k=key: _inflight.pop(k, None))
        await asyncio.shield(fut)
    rules = []
    for r in enabled:
        res = _cache[_norm(r["text"])]
        rules.append({"id": r["id"], "priority": r["priority"], "enabled": True,
                      "when": json.loads(json.dumps(res["when"])), "then": dict(res["then"]),
                      "stop": res["stop"]})
    return {"version": rs.get("version"), "default": rs.get("default") or
            {"decision": "APPROVE", "reason": "NONE"}, "rules": rules}
