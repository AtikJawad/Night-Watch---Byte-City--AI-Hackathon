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

PROVIDER = os.getenv("LLM_PROVIDER", "gemini").lower()
API_KEY = os.getenv("LLM_API_KEY", "")
DEFAULT_MODELS = {
    "gemini": "gemini-flash-latest",
    "anthropic": "claude-haiku-5-5",
    "openai": "gpt-4.1-mini",
}
MODEL = os.getenv("LLM_MODEL", DEFAULT_MODELS.get(PROVIDER, ""))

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


async def _call_llm(text, timeout):
    global _client
    if _client is None:
        _client = httpx.AsyncClient()
    user = f"Text: {json.dumps(text, ensure_ascii=False)}\nOutput:"
    if PROVIDER == "gemini":
        r = await _client.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
            headers={"x-goog-api-key": API_KEY},
            json={"systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                  "contents": [{"role": "user", "parts": [{"text": user}]}],
                  "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}},
            timeout=timeout)
        r.raise_for_status()
        parts = r.json()["candidates"][0]["content"]["parts"]
        out = "".join(p.get("text", "") for p in parts)
    elif PROVIDER == "anthropic":
        r = await _client.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01"},
            json={"model": MODEL, "max_tokens": 1500, "temperature": 0, "system": SYSTEM_PROMPT,
                  "messages": [{"role": "user", "content": user}]},
            timeout=timeout)
        r.raise_for_status()
        out = "".join(b.get("text", "") for b in r.json()["content"])
    elif PROVIDER == "openai":
        r = await _client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {API_KEY}"},
            json={"model": MODEL, "temperature": 0, "response_format": {"type": "json_object"},
                  "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                               {"role": "user", "content": user}]},
            timeout=timeout)
        r.raise_for_status()
        out = r.json()["choices"][0]["message"]["content"]
    else:
        raise CompileError("unknown provider")
    return _extract_json(out)


async def compile_text(text, deadline):
    key = _norm(text)
    if key in _cache:
        return _cache[key]
    if key in _fixture:
        _cache[key] = _sanitize(json.loads(json.dumps(_fixture[key])))
        return _cache[key]
    if key in _inflight:
        return await asyncio.shield(_inflight[key])
    fut = asyncio.get_running_loop().create_future()
    _inflight[key] = fut
    try:
        last_err = None
        for attempt in range(3):
            remaining = deadline - time.monotonic()
            if remaining < 0.5:
                break
            try:
                res = _sanitize(await _call_llm(text, timeout=remaining))
                _cache[key] = res
                fut.set_result(res)
                return res
            except Exception as e:  # network, quota, bad JSON -> retry while time remains
                last_err = e
                print(f"[compile] attempt {attempt + 1} failed: {e!r}", flush=True)
        err = CompileError(f"failed: {last_err!r}")
        fut.set_exception(err)
        fut.exception()  # mark retrieved
        raise err
    finally:
        _inflight.pop(key, None)


async def compile_ruleset(rs, budget_s=6.5):
    """Returns {"default": ..., "rules": [compiled...]} or raises CompileError."""
    deadline = time.monotonic() + budget_s
    enabled = [r for r in rs.get("rules", []) if r.get("enabled", True)]
    results = await asyncio.gather(*(compile_text(r["text"], deadline) for r in enabled),
                                   return_exceptions=True)
    rules = []
    for r, res in zip(enabled, results):
        if isinstance(res, Exception):
            raise CompileError(str(res))
        rules.append({"id": r["id"], "priority": r["priority"], "enabled": True,
                      "when": res["when"], "then": dict(res["then"]), "stop": res["stop"]})
    return {"version": rs.get("version"), "default": rs.get("default") or
            {"decision": "APPROVE", "reason": "NONE"}, "rules": rules}
