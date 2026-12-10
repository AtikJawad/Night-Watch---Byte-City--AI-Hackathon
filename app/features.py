"""Built-in facts and features (Rule Language §1.5, §1.6, §2).

history: list of {"seq", "t" (epoch seconds), "ev" (event dict)} for every valid, non-duplicate
event already processed in this night, in seq order (whatever decision it got).
"""
import math
import unicodedata
from datetime import datetime, timedelta, timezone

DHAKA = timezone(timedelta(hours=6))
MISSING = object()

OUT_TYPES = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
MONEY_OUT = set(OUT_TYPES)


def get_path(ev, path):
    """Dotted path into an event dict. Missing / null -> MISSING."""
    cur = ev
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
    return MISSING if cur is None else cur


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _tkey(v):
    # "values of different types differ"
    return (type(v).__name__, v) if not isinstance(v, (dict, list)) else (type(v).__name__, repr(v))


# ---------------------------------------------------------------- feature specs
# kind: count | distinct | sum | max | latest_field | mins_since
# types: event types that count; key: path shared with current event
# window: minutes (None = whole night); inc: current event counts if it qualifies
# flt: extra filter on the past event; field: value path for distinct/sum/max/latest


def _failed(e):
    return get_path(e, "success") is False


def _succeeded(e):
    return get_path(e, "success") is True


def _new_payee(e):
    return get_path(e, "counterparty.first_seen") is MISSING


def _big(e):
    a = get_path(e, "amount")
    return _num(a) and a >= 10000


def _small(e):
    a = get_path(e, "amount")
    return _num(a) and a <= 100


def F(kind, types, key, window=None, inc=False, flt=None, field=None, zero=True):
    return dict(kind=kind, types=set(types), key=key, window=window, inc=inc, flt=flt, field=field)


FEATURES = {
    "f.agents_90m": F("distinct", ["MFS_CASHOUT"], "account_id", 90, inc=True, field="agent_id"),
    "f.bills_20m": F("count", ["BILL_PAY"], "account_id", 20),
    "f.card_30m": F("count", ["CARD_TXN"], "card_id", 30),
    "f.card_cnt_5m": F("count", ["CARD_TXN"], "card_id", 5),
    "f.card_count_10m": F("count", ["CARD_TXN"], "card_id", 10),
    "f.card_max_120m": F("max", ["CARD_TXN"], "card_id", 120, inc=True, field="amount"),
    "f.card_max_30m": F("max", ["CARD_TXN"], "card_id", 30, field="amount"),
    "f.card_txn_15m": F("count", ["CARD_TXN"], "card_id", 15),
    "f.cash_count_60m": F("count", ["MFS_CASHOUT"], "customer.id", 60),
    "f.cash_max_45m": F("max", ["MFS_CASHOUT"], "account_id", 45, field="amount"),
    "f.cashouts_10m": F("count", ["MFS_CASHOUT"], "account_id", 10),
    "f.cp_senders_30m": F("distinct", ["TRANSFER"], "counterparty.account_id", 30, inc=True, field="account_id"),
    "f.cust_amt_60m": F("sum", ["TRANSFER", "LOGIN"], "customer.id", 60, field="amount"),
    "f.dev_big_60m": F("count", ["TRANSFER", "MFS_CASHOUT"], "device_id", 60, flt=_big),
    "f.dev_fail_30m": F("count", ["LOGIN"], "device_id", 30, flt=_failed),
    "f.dev_people_60m": F("distinct", ["LOGIN", "TRANSFER"], "device_id", 60, field="customer.id"),
    "f.devices_60m": F("distinct", ["LOGIN"], "customer.id", 60, field="device_id"),
    "f.failed_25m": F("count", ["LOGIN"], "customer.id", 25, flt=_failed),
    "f.last_memo": F("latest_field", ["TRANSFER"], "account_id", field="memo"),
    "f.last_out_memo": F("latest_field", ["TRANSFER", "MFS_CASHOUT"], "account_id", field="memo"),
    "f.last_reset_method": F("latest_field", ["PASSWORD_RESET"], "customer.id", field="method"),
    "f.mins_since_device_change": F("mins_since", ["DEVICE_CHANGE"], "customer.id"),
    "f.mins_since_fail": F("mins_since", ["LOGIN"], "customer.id", flt=_failed),
    "f.mins_since_login": F("mins_since", ["LOGIN"], "customer.id", flt=_succeeded),
    "f.mins_since_out": F("mins_since", OUT_TYPES, "account_id"),
    "f.mins_since_reset": F("mins_since", ["PASSWORD_RESET"], "customer.id"),
    "f.mins_since_sim_swap": F("mins_since", ["SIM_SWAP"], "customer.id"),
    "f.new_device": F("latest_field", ["DEVICE_CHANGE"], "customer.id", field="new_device_id"),
    "f.out_cnt_60m": F("count", OUT_TYPES, "account_id", 60),
    "f.out_new_sum_90m": F("sum", ["TRANSFER"], "account_id", 90, flt=_new_payee, field="amount"),
    "f.out_sum_30m_inc": F("sum", OUT_TYPES, "account_id", 30, inc=True, field="amount"),
    "f.payers_60m": F("distinct", ["TRANSFER"], "counterparty.account_id", 60, field="account_id"),
    "f.senders_15m": F("distinct", ["TRANSFER"], "counterparty.account_id", 15, inc=True, field="account_id"),
    "f.senders_to_cp_60m": F("distinct", ["TRANSFER"], "counterparty.account_id", 60, inc=True, field="account_id"),
    "f.small_card_10m": F("count", ["CARD_TXN"], "card_id", 10, flt=_small),
    "f.tr_max_60m": F("max", ["TRANSFER"], "account_id", 60, field="amount"),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = F("count", ["LOGIN"], "customer.id", _n, flt=_failed)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = F("count", OUT_TYPES, "account_id", _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = F("sum", OUT_TYPES, "account_id", _n, field="amount")


def compute_feature(spec, ev, t, history):
    key_val = get_path(ev, spec["key"])
    if key_val is MISSING:
        return MISSING
    kk = _tkey(key_val)
    W = spec["window"]
    lo = None if W is None else t - W * 60

    def qualifies(e, et):
        if e.get("type") not in spec["types"]:
            return False
        if lo is not None and not (lo <= et <= t):
            return False
        kv = get_path(e, spec["key"])
        if kv is MISSING or _tkey(kv) != kk:
            return False
        if spec["flt"] is not None and not spec["flt"](e):
            return False
        return True

    items = [(h["ev"], h["t"]) for h in history if qualifies(h["ev"], h["t"])]
    if spec["inc"] and qualifies(ev, t):
        items.append((ev, t))

    kind = spec["kind"]
    if kind == "count":
        return len(items)
    if kind == "distinct":
        vals = {_tkey(v) for v in (get_path(e, spec["field"]) for e, _ in items) if v is not MISSING}
        return len(vals)
    if kind == "sum":
        return sum(v for v in (get_path(e, spec["field"]) for e, _ in items) if _num(v))
    if kind == "max":
        vals = [v for v in (get_path(e, spec["field"]) for e, _ in items) if _num(v)]
        return max(vals) if vals else MISSING
    if kind == "latest_field":
        if not items:
            return MISSING
        return get_path(items[-1][0], spec["field"])
    if kind == "mins_since":
        if not items:
            return MISSING
        return int((t - items[-1][1]) // 60)
    return MISSING


# ---------------------------------------------------------------- built-in facts
def builtin_fact(name, ev, t, ctx):
    """ctx: dict with 'balance_before', 'fraud_payees', 'history'."""
    typ = ev.get("type")
    out = typ in MONEY_OUT
    if name == "account.balance":
        return ctx["balance_before"] if out else MISSING
    if name == "txn.hour":
        return datetime.fromtimestamp(t, DHAKA).hour if out else MISSING
    if name == "txn.geo_is_home":
        g = get_path(ev, "geo")
        if not out or g is MISSING:
            return MISSING
        return g == get_path(ev, "customer.home_geo")
    if name == "txn.amount_pct_of_monthly_avg":
        if not out:
            return MISSING
        avg = get_path(ev, "customer.avg_monthly_out")
        avg = avg if _num(avg) else 0
        return (ev["amount"] * 100) // max(1, avg)
    if typ != "TRANSFER":
        return MISSING if name.startswith("counterparty.") else MISSING
    cp_id = get_path(ev, "counterparty.account_id")
    if name == "counterparty.is_new":
        return get_path(ev, "counterparty.first_seen") is MISSING
    if name == "counterparty.first_seen_days":
        fs = get_path(ev, "counterparty.first_seen")
        if fs is MISSING:
            return MISSING
        d0 = datetime.strptime(fs, "%Y-%m-%d").date()
        d1 = datetime.fromtimestamp(t, DHAKA).date()
        return (d1 - d0).days
    if name == "counterparty.confirmed_fraud":
        return cp_id in ctx["fraud_payees"]
    if name == "counterparty.mins_since_beneficiary_add":
        cust = get_path(ev, "customer.id")
        last = None
        for h in ctx["history"]:
            e = h["ev"]
            if (e.get("type") == "BENEFICIARY_ADD" and get_path(e, "customer.id") == cust
                    and get_path(e, "beneficiary.account_id") == cp_id):
                last = h["t"]
        if last is None:
            return MISSING
        return int((t - last) // 60)
    return MISSING


BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}


def get_fact(name, ev, t, ctx, cache):
    if name in cache:
        return cache[name]
    if not isinstance(name, str):
        v = MISSING
    elif name.startswith("event."):
        v = get_path(ev, name[6:])
    elif name in BUILTINS:
        v = builtin_fact(name, ev, t, ctx)
    elif name in FEATURES:
        v = compute_feature(FEATURES[name], ev, t, ctx["history"])
    else:
        v = MISSING  # not in the keyword table -> missing, never computed
    cache[name] = v
    return v


def nfc_lower(s):
    return unicodedata.normalize("NFC", s).lower()
