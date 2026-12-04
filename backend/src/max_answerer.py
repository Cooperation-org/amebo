"""amebo-max entry point: `python -m src.max_answerer`.

Listens on 127.0.0.1 only. A POST carries {channel, ts, thread_ts}; the text is
read back from Slack (see src/services/max_answerer.py), so a forged POST can at
most make amebo answer a message that already addresses it.
"""
import asyncio
import logging
import os
import re

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

load_dotenv()

from src.services.max_answerer import MaxAnswerer  # noqa: E402

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("amebo-max")

app = FastAPI()
answerer = MaxAnswerer(
    workdir=os.environ["AMEBO_MAX_WORKDIR"],
    claude_bin=os.getenv("AMEBO_MAX_CLAUDE", "claude"),
    timeout_seconds=int(os.getenv("AMEBO_MAX_TIMEOUT_SECONDS", "600")),
    concurrency=int(os.getenv("AMEBO_MAX_CONCURRENCY", "1")),
    per_hour=int(os.getenv("AMEBO_MAX_PER_HOUR", "120")),
    sleep_window=os.getenv("AMEBO_MAX_SLEEP", "00:00-06:00"),
    tz=os.getenv("AMEBO_MAX_TZ", "America/Phoenix"),
    quiet_hours=float(os.getenv("AMEBO_MAX_QUIET_HOURS", "6")),
)
_SLACK_TS = re.compile(r"^\d+\.\d+$")
_SLACK_ID = re.compile(r"^[A-Z0-9]+$")


@app.post("/mention")
async def mention(request: Request):
    body = await request.json()
    channel, ts = body.get("channel", ""), body.get("ts", "")
    thread_ts = body.get("thread_ts") or ts
    team = body.get("team")
    if not (_SLACK_ID.match(channel) and _SLACK_TS.match(ts) and _SLACK_TS.match(thread_ts)):
        raise HTTPException(status_code=400, detail="channel, ts, thread_ts required")
    if team is not None and not _SLACK_ID.match(team):
        raise HTTPException(status_code=400, detail="team must be a Slack team id")

    async def run():
        try:
            outcome = await answerer.handle(channel, ts, thread_ts, team)
        except Exception:
            logger.exception("amebo-max failed on %s/%s", channel, ts)
            return
        logger.info("amebo-max %s/%s: %s", channel, ts, outcome)

    asyncio.create_task(run())
    return JSONResponse(status_code=202, content={"accepted": True})


@app.post("/card")
async def card(request: Request):
    lead_id = (await request.json()).get("lead_id")
    if not isinstance(lead_id, int) or lead_id <= 0:
        raise HTTPException(status_code=400, detail="lead_id required")

    async def run():
        logger.info("amebo-max card %s: %s", lead_id, await answerer.handle_card(lead_id))

    asyncio.create_task(run())
    return JSONResponse(status_code=202, content={"accepted": True})


@app.post("/think")
async def think(request: Request):
    lead_id = (await request.json()).get("lead_id")
    if not isinstance(lead_id, int) or lead_id <= 0:
        raise HTTPException(status_code=400, detail="lead_id required")

    async def run():
        logger.info("amebo-max thinking on card %s: %s", lead_id, await answerer.handle_think(lead_id))

    asyncio.create_task(run())
    return JSONResponse(status_code=202, content={"accepted": True})


@app.post("/campaign")
async def campaign(request: Request):
    body = await request.json()
    lead_id, campaign_id = body.get("lead_id"), body.get("campaign_id")
    if not all(isinstance(x, int) and x > 0 for x in (lead_id, campaign_id)):
        raise HTTPException(status_code=400, detail="lead_id and campaign_id required")

    async def run():
        logger.info("amebo-max campaign %s: %s", campaign_id, await answerer.handle_campaign(lead_id, campaign_id))

    asyncio.create_task(run())
    return JSONResponse(status_code=202, content={"accepted": True})


@app.post("/rescore")
async def rescore(request: Request):
    campaign_id = (await request.json()).get("campaign_id")
    if not isinstance(campaign_id, int) or campaign_id <= 0:
        raise HTTPException(status_code=400, detail="campaign_id required")

    async def run():
        try:
            logger.info("amebo-max rescore %s: %s", campaign_id, await answerer.handle_rescore(campaign_id))
        except Exception:
            logger.exception("amebo-max: rescore %s failed", campaign_id)

    asyncio.create_task(run())
    return JSONResponse(status_code=202, content={"accepted": True})


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ["AMEBO_MAX_PORT"]))
