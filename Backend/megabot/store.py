import json
import uuid
from datetime import datetime, timezone

from cryptography.fernet import Fernet, InvalidToken



def now_iso():
    return datetime.now(timezone.utc).isoformat()


class Store:
    """MongoDB persistence for per-user settings, jobs and logs. Passwords are never stored; MEGA sessions are Fernet-encrypted."""

    def __init__(self, db, secret):
        self.db = db
        self.fernet = Fernet(secret.encode())

    async def ensure_indexes(self):
        await self.db.bot_users.create_index("tg_id", unique=True)
        await self.db.mega_accounts.create_index("email", name="email", unique=True)
        await self.db.mega_accounts.create_index("id", name="id", unique=True)
        await self.db.mega_accounts.create_index("created_at", name="created_at")
        await self.db.share_keys.create_index([("acc", 1), ("h", 1)], name="acc_h", unique=True)
        await self.db.rename_jobs.create_index([("created_at", -1)])
        await self.db.rename_jobs.create_index([("tg_id", 1), ("created_at", -1)])
        await self.db.bot_logs.create_index([("ts", -1)])

    async def get_user(self, tg_id):
        return await self.db.bot_users.find_one({"tg_id": tg_id}, {"_id": 0})

    async def update_user(self, tg_id, **fields):
        fields["updated_at"] = now_iso()
        await self.db.bot_users.update_one(
            {"tg_id": tg_id}, {"$set": fields, "$setOnInsert": {"created_at": now_iso()}}, upsert=True
        )

    def encode_session(self, client):
        blob = json.dumps({"sid": client.sid, "mk": client.master_key, "uh": client.user_handle})
        return self.fernet.encrypt(blob.encode()).decode()

    async def save_session(self, tg_id, email, client):
        await self.update_user(tg_id, email=email, session=self.encode_session(client))

    def decode_session(self, user):
        try:
            return json.loads(self.fernet.decrypt(user["session"].encode()))
        except (InvalidToken, KeyError, TypeError, AttributeError):
            return None

    async def logout(self, tg_id):
        await self.db.bot_users.update_one({"tg_id": tg_id}, {"$unset": {"session": "", "email": ""}})

    async def add_job(self, doc):
        doc = dict(doc, id=str(uuid.uuid4()), created_at=now_iso())
        await self.db.rename_jobs.insert_one(dict(doc))
        return doc

    async def authorized_users(self):
        return await self.db.bot_users.find({"authorized": True}, {"_id": 0, "session": 0}).sort("updated_at", -1).to_list(1000)

    async def stats(self):
        agg = await self.db.rename_jobs.aggregate([
            {"$group": {"_id": None, "jobs": {"$sum": 1}, "renamed": {"$sum": "$ok"}, "failed": {"$sum": "$failed"},
                        "avg_speed": {"$avg": "$speed"}, "max_speed": {"$max": "$speed"}}},
        ]).to_list(1)
        a = agg[0] if agg else {}
        return {
            "users": await self.db.bot_users.count_documents({}),
            "authorized": await self.db.bot_users.count_documents({"authorized": True}),
            "jobs": a.get("jobs", 0), "renamed": a.get("renamed", 0), "failed": a.get("failed", 0),
            "avg_speed": round(a.get("avg_speed") or 0, 1), "max_speed": round(a.get("max_speed") or 0, 1),
        }

    async def log(self, level, msg):
        await self.db.bot_logs.insert_one({"id": str(uuid.uuid4()), "ts": now_iso(), "level": level, "msg": msg})
