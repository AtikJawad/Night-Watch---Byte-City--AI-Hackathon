from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI()

@app.get("/health")
async def health():
    return {"status": "ok"}

@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()          # raw body, so FastAPI never sends its own 422
    return JSONResponse({"decision": "ACK", "reason_codes": ["NONE"],
                         "matched_rules": [], "actions": []})