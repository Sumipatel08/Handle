import logging
import os
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, Query
from motor.motor_asyncio import AsyncIOMotorClient
from starlette.middleware.cors import CORSMiddleware

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

from megabot.bot import OWNER_COMMANDS, build_application, owner_from_env  # noqa: E402
from megabot.instance import poller_lock
from megabot.store import Store  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)

client = AsyncIOMotorClient(os.environ["MONGO_URL"])
db = client[os.environ["DB_NAME"]]
store = Store(db, os.environ["SESSION_SECRET"])
state = {"running": False, "username": None, "started_at": None, "error": None}


@asynccontextmanager
async def start_bot():
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token or os.environ.get("RUN_BOT", "true").lower() != "true":
        state["error"] = "TELEGRAM_BOT_TOKEN not configured" if not token else "RUN_BOT disabled"
        yield
        return
    tg = None
    with ExitStack() as stack:
        try:
            stack.enter_context(poller_lock(token))
            tg = build_application(token, store, owner_from_env())
            await tg.initialize()
            await tg.post_init(tg)
            await tg.start()
            await tg.updater.start_polling(drop_pending_updates=True)
            me = await tg.bot.get_me()
            await store.log("INFO", f"Bot @{me.username} started polling")
            state.update(running=True, username=me.username, started_at=datetime.now(timezone.utc).isoformat(), error=None)
        except Exception as e:
            state.update(running=False, error=type(e).__name__)
            logger.exception("bot failed to start")
            if tg is not None:
                await stop_bot(tg)
                tg = None
            stack.close()
        try:
            yield
        finally:
            if tg is not None:
                await stop_bot(tg)
            state["running"] = False


async def stop_bot(tg):
    try:
        if tg.updater.running:
            await tg.updater.stop()
        if tg.running:
            await tg.stop()
        await tg.shutdown()
    finally:
        await tg.post_shutdown(tg)


@asynccontextmanager
async def lifespan(_app):
    await store.ensure_indexes()
    try:
        async with start_bot():
            yield
    finally:
        client.close()


app = FastAPI(lifespan=lifespan)
api = APIRouter(prefix="/api")


@api.get("/")
async def root():
    return {"message": "MEGA Bulk Renamer Bot API"}


@api.get("/status")
async def status():
    return dict(state, token_configured=bool(os.environ.get("TELEGRAM_BOT_TOKEN")))


@api.get("/stats")
async def stats():
    return await store.stats()


@api.get("/jobs")
async def jobs(limit: int = Query(50, ge=1, le=200)):
    return await db.rename_jobs.find({}, {"_id": 0, "undo": 0}).sort("created_at", -1).to_list(limit)


@api.get("/logs")
async def logs(limit: int = Query(100, ge=1, le=500)):
    return await db.bot_logs.find({}, {"_id": 0}).sort("ts", -1).to_list(limit)


@api.get("/commands")
async def commands():
    return [{"command": c, "description": d} for c, d in OWNER_COMMANDS]


app.include_router(api)
app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get("CORS_ORIGINS", "*").split(","),
    allow_methods=["*"],
    allow_headers=["*"],
)
