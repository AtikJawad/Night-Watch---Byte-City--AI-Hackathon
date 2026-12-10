"""Replay a Night file against a running service and diff every response.
Usage: python tests/replay.py tests/Night_Watch_Night_0.json [base_url] [session_suffix]
"""
import asyncio, json, sys, httpx

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts", "error")


async def main():
    path = sys.argv[1]
    base = sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8000"
    suffix = sys.argv[3] if len(sys.argv) > 3 else ""
    night = json.load(open(path, encoding="utf-8"))
    dels = night["deliveries"]
    for d in dels:
        d["event"]["session_id"] += suffix
    fails = 0
    async with httpx.AsyncClient(base_url=base, timeout=10) as c:
        async def send(d):
            r = await c.post("/decide", content=json.dumps(d["event"], ensure_ascii=False).encode())
            return d, r
        i = 0
        while i < len(dels):
            if dels[i].get("wave", "seq") == "seq":
                group = [dels[i]]; i += 1
            else:
                key = (dels[i]["wave"], dels[i].get("block"))
                group = []
                while i < len(dels) and (dels[i]["wave"], dels[i].get("block")) == key:
                    group.append(dels[i]); i += 1
            tasks = []
            for d in group:
                tasks.append(asyncio.create_task(send(d)))
                await asyncio.sleep(0.03)
            for d, r in await asyncio.gather(*tasks):
                exp, got = d["body"], (r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text)
                bad = [] if r.status_code == d["status"] else [f"status {r.status_code} != {d['status']}"]
                if isinstance(got, dict):
                    for k in GRADED:
                        if k in exp and exp.get(k) != got.get(k):
                            bad.append(f"{k}: got {got.get(k)!r} expected {exp.get(k)!r}")
                seq = d["event"]["seq"]
                if bad:
                    fails += 1
                    print(f"FAIL seq {seq} {d['event']['type']}: " + "; ".join(bad))
                else:
                    print(f"ok   seq {seq} {d['event']['type']}")
    print(f"\n{len(dels) - fails}/{len(dels)} deliveries match")

asyncio.run(main())
