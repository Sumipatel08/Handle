import asyncio
import logging
import os

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

from .bot import build_application, owner_from_env
from .instance import poller_lock
from .store import Store

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)


def main():
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    with poller_lock(token):
        mongo = AsyncIOMotorClient(os.environ["MONGO_URL"])
        try:
            store = Store(mongo[os.environ["DB_NAME"]], os.environ["SESSION_SECRET"])
            asyncio.get_event_loop().run_until_complete(store.ensure_indexes())
            app = build_application(token, store, owner_from_env())
            app.run_polling(drop_pending_updates=True)
        finally:
            mongo.close()


if __name__ == "__main__":
    main()
