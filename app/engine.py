"""Rule evaluation (Rule Language §1.2–1.4)."""
from .features import MISSING, get_fact, nfc_lower

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def jtype(v):
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "num"
    if isinstance(v, str):
        return "str"
    if v is None:
        return "null"
    if isinstance(v, list):
        return "arr"
    if isinstance(v, dict):
        return "obj"
    return "other"


def same(a, b):
    return jtype(a) == jtype(b) and a == b


def eval_leaf(fv, op, val):
    if op == "is_missing":
        return fv is MISSING or fv is None
    if fv is MISSING or fv is None:
        return False
    if op in ("eq", "neq"):
        if jtype(fv) != jtype(val):
            return False
        return (fv == val) if op == "eq" else (fv != val)
    if op in ("gt", "gte", "lt", "lte"):
        if jtype(fv) != "num" or jtype(val) != "num":
            return False
        return {"gt": fv > val, "gte": fv >= val, "lt": fv < val, "lte": fv <= val}[op]
    if op in ("in", "not_in"):
        if not isinstance(val, list):
            return False
        hit = any(same(fv, x) for x in val)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(fv, str) or not isinstance(val, list):
            return False
        s = nfc_lower(fv)
        return any(isinstance(x, str) and nfc_lower(x) in s for x in val)
    return False


def eval_cond(c, getf):
    if not isinstance(c, dict):
        return False
    if "all" in c:
        return all(eval_cond(x, getf) for x in (c["all"] or []))  # evaluate lazily is fine
    if "any" in c:
        return any(eval_cond(x, getf) for x in (c["any"] or []))
    if "not" in c:
        return not eval_cond(c["not"], getf)
    if "fact" in c:
        return eval_leaf(getf(c["fact"]), c.get("op"), c.get("value"))
    return False


def collect_facts(c, out):
    """All fact names read by a condition, in first-seen order."""
    if not isinstance(c, dict):
        return
    for k in ("all", "any"):
        if k in c and isinstance(c[k], list):
            for x in c[k]:
                collect_facts(x, out)
            return
    if "not" in c:
        collect_facts(c["not"], out)
        return
    f = c.get("fact")
    if isinstance(f, str) and f not in out:
        out.append(f)


def run_rules(ruleset, ev, t, ctx):
    """ruleset: {"default": {...}, "rules": [compiled rule ...]} or None (no rules).
    compiled rule: {id, priority, enabled, when, then:{decision, reason, freeze}, stop}
    Returns (decision, reason_codes, matched_ids, freeze, facts_dict)."""
    cache = {}
    getf = lambda name: get_fact(name, ev, t, ctx, cache)

    if ruleset is None:
        return "APPROVE", ["NONE"], [], False, {}

    rules = [r for r in ruleset["rules"] if r.get("enabled", True)]
    rules.sort(key=lambda r: (r["priority"], r["id"]))

    # facts: every built-in fact / feature read by an enabled rule, computed regardless of stops
    names = []
    for r in rules:
        collect_facts(r["when"], names)
    facts = {}
    for n in names:
        if n.startswith("event."):
            continue
        v = getf(n)
        facts[n] = None if v is MISSING else v

    matched = []
    for r in rules:
        if eval_cond(r["when"], getf):
            matched.append(r)
            if r.get("stop"):
                break

    if not matched:
        d = ruleset["default"]
        return d.get("decision", "APPROVE"), [d.get("reason", "NONE")], [], False, facts

    decision = max((r["then"]["decision"] for r in matched), key=lambda d: SEVERITY.get(d, 0))
    reasons = []
    for r in matched:
        rc = r["then"].get("reason", "NONE")
        if rc != "NONE" and rc not in reasons:
            reasons.append(rc)
    if not reasons:
        reasons = ["NONE"]
    freeze = decision == "DECLINE" and any(
        r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") for r in matched)
    return decision, reasons, [r["id"] for r in matched], freeze, facts
