"""Night Watch: real-time rule engine. GET /health, POST /decide."""
import asyncio
import json
import time
from datetime import datetime

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .compiler import CompileError, compile_ruleset
from .engine import run_rules
from .features import DHAKA
from .validate import MONEY_IN, MONEY_OUT, parse_ts, validate_accounts, validate_shape

app = FastAPI()
SESSIONS = {}
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def err(status, code):
    return status, {"error": code}


def canonical(ev):
    e = {k: v for k, v in ev.items() if k != "received_at"}
    return json.dumps(e, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class Session:
    def __init__(self, ev):
        cfg = ev["config"]
        self.id = ev["session_id"]
        self.cfg = cfg
        self.avail = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.frozen = set()
        self.holds = {}            # seq -> {"acct", "amount", "to", "open"}
        self.hold_used = {}        # "YYYY-MM-DD HH" -> count of final HOLDs
        self.cap = cfg["hold_capacity_per_hour"]
        self.gap_s = cfg["gap_timeout_ms"] / 1000.0
        self.fraud_payees = set()
        self.ruleset = None        # compiled ruleset or None
        self.history = []          # [{"seq", "t", "ev"}]
        self.events = {}           # seq -> event (processed)
        self.responses = {}        # seq -> (status, body)
        self.canon = {}            # seq -> canonical payload
        self.pending = {}          # seq -> (canon, future, event)
        self.given_up = set()
        self.next_seq = 1
        self.lock = asyncio.Lock()
        self.gap_task = None
        self.gap_for = None

    # ------------------------------------------------------------ sequencing
    async def submit(self, ev, canon):
        seq = ev["seq"]
        if seq in self.responses:
            return self.responses[seq] if self.canon[seq] == canon else err(409, "PAYLOAD_MISMATCH")
        if seq in self.pending:
            pc, fut, _ = self.pending[seq]
            if pc != canon:
                return err(409, "PAYLOAD_MISMATCH")
            return await asyncio.shield(fut)
        if seq < self.next_seq:
            return err(409, "STALE_SEQ")
        fut = asyncio.get_running_loop().create_future()
        self.pending[seq] = (canon, fut, ev)
        async with self.lock:
            await self._drain()
        return await asyncio.shield(fut)

    async def _drain(self):
        """Must hold self.lock."""
        while self.next_seq in self.pending:
            seq = self.next_seq
            canon, fut, ev = self.pending[seq]
            try:
                res = await self.process(ev)
            except Exception as e:  # never leave a request hanging
                print(f"[process] {self.id} seq {seq} crashed: {e!r}", flush=True)
                res = (200, dict(ACK))
            self.responses[seq] = res
            self.canon[seq] = canon
            del self.pending[seq]
            self.next_seq += 1
            if not fut.done():
                fut.set_result(res)
        if self.pending:
            if self.gap_task is None or self.gap_task.done() or self.gap_for != self.next_seq:
                if self.gap_task is not None and not self.gap_task.done():
                    self.gap_task.cancel()
                self.gap_for = self.next_seq
                self.gap_task = asyncio.create_task(self._gap_wait(self.next_seq))

    async def _gap_wait(self, missing):
        await asyncio.sleep(self.gap_s)
        async with self.lock:
            if self.gap_for != missing:
                return
            self.gap_task = None
            self.gap_for = None
            if self.next_seq == missing and missing not in self.pending and self.pending:
                self.given_up.add(missing)
                self.next_seq += 1
            await self._drain()

    # ------------------------------------------------------------ pipeline
    async def process(self, ev):
        t = parse_ts(ev["ts"])
        typ = ev["type"]
        seq = ev["seq"]

        if typ in ("SESSION_START", "RULES_UPDATE"):
            rs = ev["config"]["rules"] if typ == "SESSION_START" else ev["rules"]
            self._remember(ev, t)
            try:
                self.ruleset = await compile_ruleset(rs)
            except CompileError as e:
                print(f"[compile] {self.id} seq {seq}: {e}", flush=True)
                if typ == "SESSION_START":  # night exists with no rules: everything gets the default
                    self.ruleset = {"default": rs.get("default") or
                                    {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
                return err(422, "COMPILATION_FAILED")
            return 200, dict(ACK)

        if typ == "ANALYST_VERDICT":
            self._verdict(ev)
            self._remember(ev, t)
            return 200, dict(ACK)

        if typ in MONEY_IN:
            acct = ev["account_id"]
            self.avail[acct] += ev["amount"]
            self._remember(ev, t)
            return 200, {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [],
                         "actions": [], "balance_after": self.avail[acct],
                         "explanation": f"Money in: credited {ev['amount']} Taka."}

        if typ in MONEY_OUT:
            res = self._money_out(ev, t)
            self._remember(ev, t)
            return 200, res

        self._remember(ev, t)
        return 200, dict(ACK)

    def _remember(self, ev, t):
        self.history.append({"seq": ev["seq"], "t": t, "ev": ev})
        self.events[ev["seq"]] = ev

    def _money_out(self, ev, t):
        acct, amt = ev["account_id"], ev["amount"]
        before = self.avail[acct]
        if acct in self.frozen:
            return {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [],
                    "actions": [], "balance_after": before,
                    "explanation": f"DECLINE: account {acct} is frozen."}
        if before < amt:
            return {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [],
                    "actions": [], "balance_after": before,
                    "explanation": f"DECLINE: available balance {before} is lower than {amt}."}

        ctx = {"balance_before": before, "fraud_payees": self.fraud_payees, "history": self.history}
        decision, reasons, matched, freeze, facts = run_rules(self.ruleset, ev, t, ctx)

        hour = datetime.fromtimestamp(t, DHAKA).strftime("%Y-%m-%d %H")
        if decision == "HOLD":
            if self.hold_used.get(hour, 0) >= self.cap:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.hold_used[hour] = self.hold_used.get(hour, 0) + 1

        actions = []
        if decision == "DECLINE" and freeze:
            actions = [{"type": "FREEZE", "account_id": acct}]
            self.frozen.add(acct)

        internal_to = None
        if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL":
            internal_to = ev["counterparty"]["account_id"]
        if decision == "APPROVE":
            self.avail[acct] -= amt
            if internal_to is not None:
                self.avail[internal_to] += amt
        elif decision == "HOLD":
            self.avail[acct] -= amt
            self.holds[ev["seq"]] = {"acct": acct, "amount": amt, "to": internal_to, "open": True}

        fact_txt = ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
        who = ", ".join(matched) if matched else "default"
        return {"decision": decision, "reason_codes": reasons, "matched_rules": matched,
                "actions": actions, "balance_after": self.avail[acct], "facts": facts,
                "explanation": f"{decision} by {who} ({', '.join(reasons)})"
                               + (f"; facts: {fact_txt}." if fact_txt else ".")}

    def _verdict(self, ev):
        ref = ev["ref_seq"]
        h = self.holds.get(ref)
        if h and h["open"]:
            h["open"] = False
            if ev["verdict"] == "FRAUD":
                self.avail[h["acct"]] += h["amount"]          # released
            elif h["to"] is not None:
                self.avail[h["to"]] += h["amount"]            # captured, credit receiver
        refev = self.events.get(ref)
        if ev["verdict"] == "FRAUD" and refev is not None and refev.get("type") == "TRANSFER":
            self.fraud_payees.add(refev["counterparty"]["account_id"])


# ---------------------------------------------------------------- HTTP
@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except Exception:
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)
    if not isinstance(ev, dict):
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)

    code = validate_shape(ev)
    if code:
        return JSONResponse({"error": code}, status_code=400)

    sid = ev["session_id"]
    s = SESSIONS.get(sid)
    if s is None:
        if ev["type"] != "SESSION_START":
            return JSONResponse({"error": "UNKNOWN_SESSION"}, status_code=400)
        s = SESSIONS.setdefault(sid, Session(ev))

    code = validate_accounts(ev, s.avail)
    if code:
        return JSONResponse({"error": code}, status_code=400)

    status, body = await s.submit(ev, canonical(ev))
    return JSONResponse(body, status_code=status)
