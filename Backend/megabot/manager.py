"""Owner's account and file manager, adapted from Sumipatel08/Mega_handler."""
import asyncio
import random
import time
import uuid
from datetime import datetime, timezone
from functools import wraps

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters
from telegram.helpers import escape_markdown

from . import manager_service as ms
from .client import MegaClient, MegaError


def em(text):
    return escape_markdown(str(text), version=1)


def sb(text: str) -> str:
    out = []
    for c in text:
        if "A" <= c <= "Z":
            out.append(chr(0x1D5D4 + ord(c) - 65))
        elif "a" <= c <= "z":
            out.append(chr(0x1D5EE + ord(c) - 97))
        elif "0" <= c <= "9":
            out.append(chr(0x1D7EC + ord(c) - 48))
        else:
            out.append(c)
    return "".join(out)


CREDIT = "\n\n━━━━━━━━━━━━━━\n⚡ " + sb("Made by DD FREE DISH")

WALLPAPERS = [
    "https://static.prod-images.emergentagent.com/jobs/73ca01de-7b97-454b-a19b-b49039c92a31/images/3c6c4aa77545256565a30c79546da7e74b09f7016c3b69d685f95450be112427.jpeg",
    "https://static.prod-images.emergentagent.com/jobs/73ca01de-7b97-454b-a19b-b49039c92a31/images/cda39dc1146be090b1b2c726dc44c33af2aa0e72d1b4c05701c5094549415f5c.jpeg",
    "https://static.prod-images.emergentagent.com/jobs/73ca01de-7b97-454b-a19b-b49039c92a31/images/e1c8bfcdbe14f935f045b9e8f082e2b173abcc488c0883a2c84ab7c55fc4504d.jpeg",
    "https://static.prod-images.emergentagent.com/jobs/73ca01de-7b97-454b-a19b-b49039c92a31/images/518bcfda9b1287e1b388f38ef28aae5195c6b041aaf1688515adef129d50d2a6.jpeg",
]

HELP = (
    "☁️ " + sb("MEGA MANAGER BOT") + " ☁️\n"
    "🔒 " + sb("Sirf aapke liye") + "\n\n"
    "🆕 /newjob ➥ naya account + folder copy aur rename\n"
    "🔐 /newaccount `email password` ➥ apne email se account banao\n"
    "✅ /verified ➥ email verify hone par process shuru karo\n"
    "🔑 /addaccount `email password`\n   ➥ pehle se bana account jodo\n"
    "👥 /accounts ➥ accounts, khali jagah, switch\n"
    "📂 /folders ➥ kholo, rename, move, delete, share\n"
    "➕ /newfolder `naam` ➥ naya folder\n"
    "🔁 /auto ➥ auto switch ON/OFF\n"
    "🔎 /search `naam` ➥ saare accounts mein dhoondo\n"
    "🏷 /saveprefix `text` ➥ saved folders ke naam ke aage prefix (/saveprefix off)\n"
    "✏️ /renameactive ➥ selected account mein bulk rename\n"
    "📊 /status ➥ abhi ka account\n"
    "🖼 /wallpaper ➥ anime wallpaper\n\n"
    "🔗 " + sb("MEGA link bhejo") + " ➥ cloud mein save + aapka share link + rename button"
    + CREDIT
)

START_KB = K([
    [B("👥 Accounts", callback_data="accs"), B("📂 Folders", callback_data="fo")],
    [B("🖼 Wallpaper", callback_data="wp")],
])


def gb(n: int) -> str:
    return f"{n / 1073741824:.2f} GB"


class MissingSession(Exception):
    pass


def describe(error):
    if isinstance(error, MissingSession):
        return "No valid session. Reconnect with /addaccount email password [2fa]."
    if isinstance(error, MegaError):
        if error.code == -15:
            return "Session expired. Reconnect with /addaccount email password [2fa]."
        return str(error)
    return "The operation could not be completed"


class Manager:
    def __init__(self, renamer):
        self.renamer = renamer
        self.db = renamer.store.db
        self.lock = asyncio.Lock()
        self.pending_signup = None
        self.signup_timer = None
        self.signup_after = 0
        self.folder_job = None
        self.folder_job_timer = None

    def clear_signup(self):
        if self.signup_timer:
            self.signup_timer.cancel()
            self.signup_timer = None
        self.pending_signup = None

    def clear_folder_job(self):
        if self.folder_job_timer:
            self.folder_job_timer.cancel()
            self.folder_job_timer = None
        self.folder_job = None

    def guard(self, handler):
        @wraps(handler)
        async def guarded(update, ctx):
            chat = update.effective_chat
            if not update.effective_user or not self.renamer.is_owner(update) or not chat or chat.type != "private":
                if update.callback_query:
                    await update.callback_query.answer("Owner's private chat only.", show_alert=True)
                elif handler.__name__ != "on_text" and update.effective_message:
                    if handler.__name__ in ("cmd_addaccount", "cmd_newaccount"):
                        await self.delete_credentials(update)
                    await update.effective_message.reply_text("Use this command in the owner's private chat.")
                return
            if handler.__name__ in ("cmd_addaccount", "cmd_newaccount"):
                await self.delete_credentials(update)
            if self.lock.locked():
                return await self.busy(update)
            async with self.lock:
                # A single command may touch multiple accounts (search, auto selection).
                # Reserve all managed emails through the existing Renamer guard.
                emails = {email.strip().lower() for email in await self.db.mega_accounts.distinct("email")}
                if handler.__name__ in ("cmd_addaccount", "cmd_newaccount") and ctx.args:
                    emails.add(ctx.args[0].strip().lower())
                if handler.__name__ == "cmd_verified" and self.pending_signup:
                    emails.add(self.pending_signup[0])
                busy_accounts = self.renamer.busy_accounts
                if emails & busy_accounts:
                    return await self.busy(update)
                busy_accounts.update(emails)
                try:
                    await handler(update, ctx)
                except (MissingSession, MegaError) as error:
                    await chat.send_message(describe(error))
                finally:
                    busy_accounts.difference_update(emails)
        return guarded

    @staticmethod
    async def delete_credentials(update):
        try:
            await update.effective_message.delete()
        except Exception:
            pass

    @staticmethod
    async def busy(update):
        msg = "A MEGA operation is already running. Wait for it to finish."
        if update.callback_query:
            await update.callback_query.answer(msg, show_alert=True)
        else:
            await update.effective_chat.send_message(msg)

    async def account_client(self, acc):
        data = self.renamer.store.decode_session(acc)
        if not data:
            owner = await self.renamer.store.get_user(self.renamer.owner_id) or {}
            if owner.get("email") == acc["email"]:
                data = self.renamer.store.decode_session(owner)
        if not data:
            raise MissingSession()
        return MegaClient(self.renamer.http, data["sid"], data["mk"], data["uh"])

    async def expire_account(self, acc):
        if acc.get("session"):
            await self.db.mega_accounts.update_one({"id": acc["id"]}, {"$unset": {"session": ""}})
        else:
            owner = await self.renamer.store.get_user(self.renamer.owner_id) or {}
            if owner.get("email") == acc["email"]:
                await self.renamer.store.logout(self.renamer.owner_id)

    async def run(self, acc, op, *args):
        client = await self.account_client(acc)
        try:
            return await ms.run(client, op, *args)
        except MegaError as error:
            if error.code == -15:
                await self.expire_account(acc)
            raise

    async def get_state(self) -> dict:
        return await self.db.bot_state.find_one({"_id": "owner"}) or {}

    async def set_state(self, **kw):
        await self.db.bot_state.update_one({"_id": "owner"}, {"$set": kw}, upsert=True)

    async def get_account(self, acc_id):
        return await self.db.mega_accounts.find_one({"id": acc_id}, {"_id": 0})

    async def active_account(self):
        s = await self.get_state()
        acc = await self.get_account(s.get("active_account_id")) if s.get("active_account_id") else None
        return acc or await self.db.mega_accounts.find_one({}, {"_id": 0}, sort=[("created_at", 1)])

    async def get_share_link(self, acc, handle):
        q = {"acc": acc["id"], "h": handle}
        doc = await self.db.share_keys.find_one(q)
        link = await self.run(acc, ms.share_link, handle, doc["key"] if doc else None)
        if "/folder/" in link and not doc:
            await self.db.share_keys.update_one(q, {"$set": {**q, "key": link.split("#", 1)[1]}}, upsert=True)
        return link

    async def refresh_storage(self, acc):
        st = await self.run(acc, ms.storage)
        await self.db.mega_accounts.update_one({"id": acc["id"]}, {"$set": {**st, "checked_at": datetime.now(timezone.utc).isoformat()}})
        return st

    async def cmd_start(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_photo(random.choice(WALLPAPERS), caption=HELP, parse_mode="Markdown", reply_markup=START_KB)

    async def cmd_wallpaper(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_photo(random.choice(WALLPAPERS), caption="🖼 " + sb("Anime Wallpaper") + CREDIT)

    async def cmd_addaccount(self, update, ctx):
        if len(ctx.args) not in (2, 3) or "@" not in ctx.args[0]:
            await update.effective_chat.send_message("Use /addaccount email password [2fa] in this private chat.")
            return
        email = ctx.args[0].strip().lower()
        account = await self.db.mega_accounts.find_one({"email": email}, {"_id": 0})
        owner = await self.renamer.user(update)
        if account and self.renamer.store.decode_session(account):
            await update.effective_chat.send_message("This account already has a saved session. Use /accounts.")
            return

        if owner.get("email") == email and self.renamer.store.decode_session(owner):
            await self.save_account(email, None)
        elif not await self.renamer.authenticate(update.effective_user.id, ctx.args, save=self.save_account):
            await update.effective_chat.send_message("MEGA login cooldown is active. Wait two minutes before trying again.")
            return
        await update.effective_chat.send_message("Account connected. Use /accounts to select it.")
        if self.folder_job and self.folder_job.get("url") and self.folder_job.get("email") == email:
            account = await self.db.mega_accounts.find_one({"email": email}, {"_id": 0})
            await self.prepare_signup_and_finish(update, account, await self.account_client(account))

    async def prepare_signup_and_finish(self, update, account, client):
        try:
            await ms.ensure_signup_keys(client)
        except Exception:
            await update.effective_chat.send_message(
                "Account connected, but MEGA account keys could not be prepared. "
                "Check the account, then use /resumejob if a folder job is pending."
            )
            return
        if self.folder_job and self.folder_job.get("url") and self.folder_job.get("email") == account["email"]:
            await self.finish_folder_job(update, account)

    async def finish_folder_job(self, update, account):
        await self.set_state(active_account_id=account["id"])
        job = self.folder_job
        self.clear_folder_job()
        await self.save_link(update, job["url"], account=account, job_prefix=job["prefix"], job_scope=job["scope"])

    async def save_account(self, email, client):
        count = await self.db.mega_accounts.count_documents({})
        defaults = {
            "id": uuid.uuid4().hex[:12], "label": f"Account {count + 1}",
            "save_folder": None, "save_folder_name": "Cloud Drive",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        fields = {"$set": {"email": email}, "$setOnInsert": defaults, "$unset": {"password_enc": ""}}
        if client:
            fields["$set"]["session"] = self.renamer.store.encode_session(client)
        else:
            fields["$unset"]["session"] = ""
        await self.db.mega_accounts.update_one({"email": email}, fields, upsert=True)

    async def cmd_newaccount(self, update, ctx):
        if len(ctx.args) != 2 or "@" not in ctx.args[0] or len(ctx.args[1]) < 8:
            await update.effective_chat.send_message(
                "Use /newaccount your@email.com password (at least 8 characters). "
                "Use an email address you own and can verify."
            )
            return
        email, password = ctx.args[0].strip().lower(), ctx.args[1]
        if self.pending_signup:
            await update.effective_chat.send_message("A signup is already waiting for verification. Use /cancelnewaccount first.")
            return
        if await self.db.mega_accounts.find_one({"email": email}):
            await update.effective_chat.send_message("This account is already listed. Use /addaccount if it needs reconnecting.")
            return
        if time.time() < max(self.signup_after, self.renamer.fail_until.get(update.effective_user.id, 0),
                             self.renamer.fail_until.get(email, 0)):
            await update.effective_chat.send_message("Wait two minutes before another MEGA login or signup attempt.")
            return
        self.signup_after = time.time() + 120
        client = MegaClient(self.renamer.http)
        try:
            await ms.begin_signup(client, email, password, email.split("@", 1)[0])
        except Exception:
            self.renamer.fail_until[email] = self.renamer.fail_until[update.effective_user.id] = time.time() + 120
            self.clear_folder_job()
            await update.effective_chat.send_message(
                "MEGA signup request could not be confirmed. Check your email and account before retrying. "
                "The folder job was cleared. No retry was sent automatically; wait at least two minutes."
            )
            return
        self.pending_signup = (email, password)
        if self.folder_job and self.folder_job.get("url"):
            self.folder_job["email"] = email
        self.signup_timer = asyncio.get_running_loop().call_later(1800, self.clear_signup)
        await update.effective_chat.send_message(
            "MEGA ko signup request bheji. Apne email par MEGA ka verification link khol kar "
            "verification complete karo, phir yahan /verified bhejo. Password sirf memory mein "
            "30 minute tak rahega; restart hone par /addaccount se connect karna hoga."
        )

    async def cmd_verified(self, update, ctx):
        if not self.pending_signup:
            await update.effective_chat.send_message("No signup is waiting. Verify your email and use /addaccount.")
            return
        email, password = self.pending_signup
        self.clear_signup()
        client = await self.renamer.authenticate(
            update.effective_user.id, [email, password], save=self.save_account,
        )
        if not client:
            await update.effective_chat.send_message("Login cooldown active. Wait, then use /addaccount.")
            return
        account = await self.db.mega_accounts.find_one({"email": email}, {"_id": 0})
        await self.set_state(active_account_id=account["id"])
        await update.effective_chat.send_message("Verified account connected and selected.")
        await self.prepare_signup_and_finish(update, account, client)

    async def cmd_resumejob(self, update, ctx):
        if not self.folder_job or not self.folder_job.get("email") or not self.folder_job.get("url"):
            await update.effective_chat.send_message("No folder job is waiting to be resumed.")
            return
        account = await self.db.mega_accounts.find_one({"email": self.folder_job["email"]}, {"_id": 0})
        if not account:
            await update.effective_chat.send_message("Verify your email and use /addaccount first.")
            return
        await self.prepare_signup_and_finish(update, account, await self.account_client(account))

    async def cmd_cancelnewaccount(self, update, ctx):
        self.clear_signup()
        self.clear_folder_job()
        await update.effective_chat.send_message("Pending signup and folder job cleared. Existing MEGA accounts were not changed.")

    async def cmd_newjob(self, update, ctx):
        if self.pending_signup:
            await update.effective_chat.send_message("Finish or cancel the current signup before starting a new job.")
            return
        scope = ctx.args[0].lower() if ctx.args else "all"
        if len(ctx.args) > 1 or scope not in ("all", "files", "root"):
            await update.effective_chat.send_message("Use /newjob [all|files|root].")
            return
        user = await self.renamer.user(update)
        prefix = user.get("prefix")
        if not prefix:
            await update.effective_chat.send_message("Set a prefix first with /prefix, then send /newjob.")
            return
        self.clear_folder_job()
        self.folder_job = {"prefix": prefix, "scope": scope}
        self.folder_job_timer = asyncio.get_running_loop().call_later(3600, self.clear_folder_job)
        await update.effective_chat.send_message(
            "Send one MEGA folder link. Then create an account with /newaccount email password "
            "and verify your email. The pending job expires after one hour or if the bot restarts."
        )

    async def cmd_renameactive(self, update, ctx):
        u = await self.renamer.user(update)
        if not u.get("prefix"):
            await update.message.reply_text("Set a bulk rename prefix first with /prefix.")
            return
        acc = await self.active_account()
        if not acc:
            await update.message.reply_text("Add and select an account first with /addaccount and /accounts.")
            return
        client = await self.account_client(acc)

        async def selected_client():
            return client

        await self.renamer.run_rename(
            update, ctx, u, update.effective_user,
            get_client=selected_client, expire_session=lambda: self.expire_account(acc),
        )

    async def accounts_view(self):
        accs = await self.db.mega_accounts.find({}, {"_id": 0}).sort("created_at", 1).to_list(100)
        s = await self.get_state()
        if not accs:
            return "Koi account nahi juda. /addaccount email password se jodo.", None
        active = (await self.active_account())["id"]
        lines, rows = ["👥 " + sb("AAPKE MEGA ACCOUNTS") + "\n"], []
        for a in accs:
            available = gb(a["total"] - a["used"]) + " / " + gb(a["total"]) if "total" in a and "used" in a else "not checked yet"
            mark = " (active)" if a["id"] == active else ""
            lines.append(f"*{em(a['label'])}*{mark}\n{em(a['email'])}\nKhali: {available}\n")
            rows.append([B(f"Use {a['label']}", callback_data=f"ua:{a['id']}"), B(f"Hatao {a['label']}", callback_data=f"rc:{a['id']}")])
        auto = s.get("auto_switch", False)
        rows.append([B(f"Auto switch: {'ON' if auto else 'OFF'}", callback_data="auto")])
        return "\n".join(lines) + CREDIT, K(rows)

    async def cmd_accounts(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        msg = await update.message.reply_text("Accounts check ho rahe hain...")
        try:
            acc = await self.active_account()
            if acc:
                await self.refresh_storage(acc)
        except MissingSession:
            pass
        except MegaError as error:
            if error.code != -15:
                await msg.edit_text(describe(error))
                return
        text, kb = await self.accounts_view()
        await msg.edit_text(text, parse_mode="Markdown", reply_markup=kb)

    async def folder_view(self, acc, handle=None):
        f = await self.run(acc, ms.list_folder, handle)
        selected = acc.get("save_folder") == f["handle"] or (f["is_root"] and not acc.get("save_folder"))
        text = (
            f"📂 *{em(acc['label'])}* ➥ {em(f['name'])}\n"
            f"{len(f['folders'])} folders, {f['file_count']} files\n"
            f"Save folder: {em(acc.get('save_folder_name') or 'Cloud Drive')}{' (yahi)' if selected else ''}"
        )
        moving = (await self.get_state()).get("moving")
        moving = moving if moving and moving["acc"] == acc["id"] else None
        if moving:
            text += f"\n\n*Move:* {em(moving['name'])}\nJis folder mein le jaana hai wahan jao aur 'Yaha move karo' dabao."
        a = acc["id"]
        rows = [[B(f"📁 {name}", callback_data=f"o:{a}:{h}")] for h, name in f["folders"][:35]]
        if not moving:
            rows += [[B(f"📄 {name}", callback_data=f"i:{a}:{h}")] for h, name in f["files"][:35]]
        nav = []
        if not f["is_root"]:
            nav.append(B("⬆️ Upar", callback_data=f"o:{a}:{f['parent']}"))
            if not moving:
                nav.append(B("⚙️ Is folder ke options", callback_data=f"i:{a}:{f['handle']}"))
        rows.append(nav) if nav else None
        if moving:
            rows.append([B("📥 Yaha move karo", callback_data=f"mv:{a}:{f['handle']}"), B("❌ Cancel", callback_data=f"mc:{a}:{f['handle']}")])
        else:
            rows.append([B("✅ Yaha save karo", callback_data=f"s:{a}:{f['handle']}"), B("➕ Naya folder", callback_data=f"n:{a}:{f['handle']}")])
        rows.append([B("🔁 Account badlo", callback_data="accs")])
        return text, K(rows)

    async def item_menu(self, q, acc, handle):
        n = await self.run(acc, ms.node_info, handle)
        a = acc["id"]
        kind = "File" if n["is_file"] else "Folder"
        size = f"\nSize: {gb(n['size'])}" if n["is_file"] else ""
        kb = K([
            [B("🔗 Share link", callback_data=f"sh:{a}:{handle}"), B("✏️ Rename", callback_data=f"r:{a}:{handle}")],
            [B("📦 Move", callback_data=f"m:{a}:{handle}"), B("🗑 Delete", callback_data=f"d:{a}:{handle}")],
            [B("⬅️ Wapas", callback_data=f"o:{a}:{n['parent']}")] if n["is_file"] else [B("📂 Kholo", callback_data=f"o:{a}:{handle}"), B("⬅️ Wapas", callback_data=f"o:{a}:{n['parent']}")],
        ])
        await q.edit_message_text(f"*{kind}:* {em(n['name'])}{size}", parse_mode="Markdown", reply_markup=kb)

    async def cmd_folders(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        acc = await self.active_account()
        if not acc:
            await update.message.reply_text("Pehle /addaccount se account jodo.")
            return
        await self.set_state(moving=None, pending=None)
        msg = await update.message.reply_text("Folders load ho rahe hain...")
        try:
            text, kb = await self.folder_view(acc, acc.get("save_folder"))
            await msg.edit_text(text, parse_mode="Markdown", reply_markup=kb)
        except Exception as e:
            await msg.edit_text(f"Error: {describe(e)}")

    async def make_folder(self, acc, name, parent):
        h = await self.run(acc, ms.mkdir, name, parent)
        return h

    async def cmd_newfolder(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        name = " ".join(ctx.args).strip()
        acc = await self.active_account()
        if not acc or not name:
            await update.message.reply_text("Aise likho: /newfolder Folder ka naam" if acc else "Pehle /addaccount se account jodo.")
            return
        try:
            await self.make_folder(acc, name, acc.get("save_folder"))
            await update.message.reply_text(f"Folder '{name}' ban gaya ({acc['label']} > {acc.get('save_folder_name') or 'Cloud Drive'}).")
        except Exception as e:
            await update.message.reply_text(f"Folder nahi bana: {describe(e)}")

    async def cmd_auto(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        auto = not (await self.get_state()).get("auto_switch", False)
        await self.set_state(auto_switch=auto)
        await update.message.reply_text(f"Auto switch {'ON: links sabse zyada khali jagah wale account mein jayenge' if auto else 'OFF: links active account mein jayenge'}.")

    async def cmd_search(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        query = " ".join(ctx.args).strip()
        if len(query) < 2:
            await update.message.reply_text("Aise likho: /search naam (kam se kam 2 akshar)")
            return
        accs = await self.db.mega_accounts.find({}, {"_id": 0}).sort("created_at", 1).to_list(100)
        if not accs:
            await update.message.reply_text("Pehle /addaccount se account jodo.")
            return
        msg = await update.message.reply_text(f"🔎 '{query}' dhoondh raha hoon {len(accs)} accounts mein...")
        hits, failed = [], []
        for a in accs:
            try:
                hits += [(a, r) for r in await self.run(a, ms.search, query)]
            except (MissingSession, MegaError) as e:
                if isinstance(e, MegaError) and e.code != -15:
                    raise
                failed.append(a["label"])
        note = f"\n⚠️ In accounts se connect nahi hua: {', '.join(failed)}" if failed else ""
        if not hits:
            await msg.edit_text(f"🔎 '{query}' kahin nahi mila.{note}" + CREDIT)
            return
        rows = [[B(f"{'📄' if r['is_file'] else '📁'} {r['name'][:40]} · {a['label']}",
                   callback_data=f"{'i' if r['is_file'] else 'o'}:{a['id']}:{r['handle']}")] for a, r in hits[:30]]
        lines = [f"{'📄' if r['is_file'] else '📁'} {r['name']}\n   👤 {a['label']} ➥ {r['path']}" for a, r in hits[:30]]
        more = f"\n…aur {len(hits) - 30} results. Naam thoda aur likho." if len(hits) > 30 else ""
        text = "🔎 " + sb(f"{len(hits)} RESULTS") + f" '{query}'\n\n" + "\n".join(lines) + more + note + CREDIT
        await msg.edit_text(text[:4000], reply_markup=K(rows))

    def with_prefix(self, prefix: str, name: str) -> str:
        if name.startswith(prefix):
            return name
        return prefix + name if prefix[-1] in " -_|.]):" else f"{prefix} {name}"

    async def cmd_saveprefix(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        text = " ".join(ctx.args).strip()
        current = (await self.get_state()).get("prefix")
        if not text:
            await update.message.reply_text(
                "🏷 " + sb("PREFIX") + f"\nAbhi: {current or 'koi nahi'}\n\n"
                "Lagane ke liye: /saveprefix DD FREE DISH\nHatane ke liye: /saveprefix off\n"
                "Phir har saved folder link ka naam apne aap 'prefix + purana naam' ho jayega." + CREDIT
            )
            return
        if text.lower() == "off":
            await self.set_state(prefix=None)
            await update.message.reply_text("🏷 Prefix hata diya. Ab folders apne asli naam se save honge." + CREDIT)
            return
        if len(text) > 50:
            await update.message.reply_text("Prefix 50 akshar se chhota rakho.")
            return
        await self.set_state(prefix=text)
        await update.message.reply_text(
            "🏷 " + sb("PREFIX SET") + f"\n{text}\n\nMisaal: abcd ➥ {self.with_prefix(text, 'abcd')}" + CREDIT
        )

    async def cmd_status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        acc = await self.active_account()
        s = await self.get_state()
        if not acc:
            await update.message.reply_text("Koi account nahi juda.")
            return
        await update.message.reply_text(
            f"Active: {acc['label']} ({acc['email']})\nSave folder: {acc.get('save_folder_name') or 'Cloud Drive'}\nAuto switch: {'ON' if s.get('auto_switch') else 'OFF'}\nPrefix: {s.get('prefix') or 'koi nahi'}"
        )

    async def pick_account_for(self):
        s = await self.get_state()
        if not s.get("auto_switch"):
            return await self.active_account()
        best, best_free = None, -1
        for a in await self.db.mega_accounts.find({}, {"_id": 0}).to_list(100):
            try:
                st = await self.refresh_storage(a)
            except (MissingSession, MegaError) as e:
                if isinstance(e, MegaError) and e.code != -15:
                    raise
                continue
            free = st["total"] - st["used"]
            a.update(st)
            if free > best_free:
                best, best_free = a, free
        return best

    async def save_link(self, update: Update, url: str, *, account=None, job_prefix=None, job_scope=None):
        msg = await update.message.reply_text("Link check ho raha hai...")
        is_folder = ms.is_folder_link(url)
        try:
            acc = account or await self.pick_account_for()
            if not acc:
                await msg.edit_text("Kisi bhi account se connect nahi ho paya. Thodi der baad try karo.")
                return
            payload = await self.run(acc, ms.public_folder_nodes if is_folder else ms.link_info, url)
            li = ms.folder_info(payload) if is_folder else payload
            st = await self.refresh_storage(acc) if account or not (await self.get_state()).get("auto_switch") else acc
            free = st["total"] - st["used"]
            warn = f"\n⚠️ Size {gb(li['size'])} hai, khali sirf {gb(free)}. Phir bhi copy kar raha hoon (MEGA app jaisa)." if free < li["size"] else ""
            extra = f"\n{li['folders']} folders, {li['files']} files" if is_folder else ""
            await msg.edit_text(f"Save ho raha hai: {li['name']} ({gb(li['size'])}){extra}{warn}...")
            try:
                if job_prefix:
                    new_h = await self.run(acc, ms.import_folder_link, url, acc.get("save_folder"), payload, True)
                else:
                    new_h = await self.run(acc, ms.import_folder_link if is_folder else ms.import_link, url, acc.get("save_folder"), payload)
            except Exception as e:
                if isinstance(e, MegaError) and e.code == -17:
                    await msg.edit_text(f"MEGA ne mana kar diya: {acc['label']} ki storage full hai ({gb(free)} khali, chahiye {gb(li['size'])}). /auto ON karo ya dusra account jodo.")
                    return
                raise
            if not new_h:
                await msg.edit_text("MEGA did not return the copied item's handle. Check the destination before retrying.")
                return False
            if job_prefix:
                client = await self.account_client(acc)
                tree = await client.fetch_tree()
                if new_h not in tree.nodes:
                    await msg.edit_text("Folder was copied, but it could not be read for renaming. Check the destination.")
                    return False
                all_nodes = list(self.renamer.walk(tree, new_h, True)) + [tree.nodes[new_h]]
                expected = sum(node.get("t") in (0, 1) for node in payload)
                if not expected or len(all_nodes) != expected:
                    await msg.edit_text(
                        "Folder was copied, but the imported tree is incomplete or unreadable. "
                        "Check the destination before continuing."
                    )
                    return False
                nodes = list(self.renamer.walk(tree, new_h, job_scope == "all"))
                if job_scope == "root":
                    nodes = [tree.nodes[new_h]]
                elif job_scope == "all":
                    nodes.append(tree.nodes[new_h])
                items = [(node, renamed) for node in nodes
                         if (renamed := self.with_prefix(job_prefix, node.name)) != node.name]
                ok, failed = await client.rename_many(items) if items else ([], 0)
                if failed:
                    await msg.edit_text(f"Folder copied; {len(ok)} renamed, {failed} failed. Check the destination.")
                    return False
                extra += f"\nRenamed: {len(ok)}"
            prefix = (await self.get_state()).get("prefix")
            if not job_prefix and is_folder and new_h and prefix:
                new_name = self.with_prefix(prefix, li["name"])
                try:
                    await self.run(acc, ms.rename, new_h, new_name)
                    extra += f"\n🏷 Naya naam: {new_name} (purana: {li['name']})"
                    li["name"] = new_name
                except Exception as e:
                    await msg.edit_text(f"Link saved, but folder rename failed: {describe(e)}")
                    return False
            share = ""
            if new_h:
                try:
                    share = "\n\nAapke account ka link:\n" + await self.get_share_link(acc, new_h)
                except Exception as e:
                    await msg.edit_text(f"Link saved, but a share link could not be created: {describe(e)}")
                    return False
            kb = None
            if new_h:
                kb = K([[B("✏️ Naam badlo", callback_data=f"r:{acc['id']}:{new_h}"),
                         B("📂 Kholo" if is_folder else "⚙️ Options", callback_data=f"{'o' if is_folder else 'i'}:{acc['id']}:{new_h}")]])
            await msg.edit_text(
                "✅ " + sb("SAVE HO GAYA") + "\n\n"
                f"{'📁' if is_folder else '📄'} {li['name']} ({gb(li['size'])}){extra}\n👤 {acc['label']}\n📂 {acc.get('save_folder_name') or 'Cloud Drive'}{warn}{share}"
                + CREDIT,
                disable_web_page_preview=True, reply_markup=kb,
            )
            return True
        except Exception as e:
            await msg.edit_text(f"Link save stopped: {describe(e)}. Check the destination before retrying.")
            return False

    async def on_text(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        text = update.message.text.strip()
        links = ms.LINK_RE.findall(text)
        if self.folder_job and not self.folder_job.get("url"):
            if len(links) != 1 or not ms.is_folder_link(links[0]):
                await update.message.reply_text("Send exactly one valid MEGA folder link, or /cancelnewaccount.")
                return
            self.folder_job["url"] = links[0]
            await update.message.reply_text(
                "Folder link ready. Send /newaccount email password with your own email; "
                "verify the email and then send /verified."
            )
            return
        if self.folder_job and self.folder_job.get("url") and links:
            await update.message.reply_text("Finish or cancel the current folder job first.")
            return
        if links:
            for url in links:
                if not await self.save_link(update, url):
                    break
            return
        pending = (await self.get_state()).get("pending")
        if not pending:
            return
        await self.set_state(pending=None)
        acc = await self.get_account(pending["acc"])
        if not acc:
            await update.message.reply_text("That account was removed. Open /folders again.")
            return
        try:
            if pending["type"] == "rename":
                await self.run(acc, ms.rename, pending["h"], text)
                if acc.get("save_folder") == pending["h"]:
                    await self.db.mega_accounts.update_one({"id": acc["id"]}, {"$set": {"save_folder_name": text}})
                await update.message.reply_text(f"Naam badal kar '{text}' ho gaya.")
            else:
                await self.make_folder(acc, text, pending["h"])
                await update.message.reply_text(f"Folder '{text}' ban gaya.")
            tv, kb = await self.folder_view(await self.get_account(acc["id"]), pending.get("back") or pending["h"])
            await update.message.reply_text(tv, parse_mode="Markdown", reply_markup=kb)
        except Exception as e:
            await update.message.reply_text(f"Nahi hua: {describe(e)}")

    async def on_button(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        q = update.callback_query
        await q.answer()
        action, _, arg = q.data.partition(":")
        try:
            if action in ("accs", "auto", "ua", "rx"):
                if action == "auto":
                    await self.set_state(auto_switch=not (await self.get_state()).get("auto_switch", False))
                elif action == "ua":
                    if await self.get_account(arg):
                        await self.set_state(active_account_id=arg, moving=None, pending=None)
                elif action == "rx":
                    account = await self.get_account(arg)
                    if account and self.renamer.store.decode_session(account):
                        try:
                            await (await self.account_client(account)).request([{"a": "sml"}])
                        except MegaError as error:
                            if error.code != -15:
                                raise
                    await self.db.mega_accounts.delete_one({"id": arg})
                    await self.db.share_keys.delete_many({"acc": arg})
                    await self.db.bot_state.update_one({"_id": "owner", "active_account_id": arg}, {"$unset": {"active_account_id": ""}})
                text, kb = await self.accounts_view()
                if isinstance(q.message.photo, tuple) and q.message.photo:
                    await q.message.reply_text(text, parse_mode="Markdown", reply_markup=kb)
                else:
                    await q.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
                return
            if action == "wp":
                await q.message.reply_photo(random.choice(WALLPAPERS), caption="🖼 " + sb("Anime Wallpaper") + CREDIT)
                return
            if action == "fo":
                acc = await self.active_account()
                if not acc:
                    await q.message.reply_text("Pehle /addaccount se account jodo.")
                    return
                await self.set_state(moving=None, pending=None)
                text, kb = await self.folder_view(acc, acc.get("save_folder"))
                await q.message.reply_text(text, parse_mode="Markdown", reply_markup=kb)
                return
            if action == "rc":
                acc = await self.get_account(arg)
                if not acc:
                    await q.edit_message_text("Ye account pehle hi hata diya gaya hai.")
                    return
                kb = K([[B("Haan, hatao", callback_data=f"rx:{arg}"), B("Nahi", callback_data="accs")]])
                await q.edit_message_text(f"{acc['label']} ({acc['email']}) bot se hata dein? MEGA par account aur files waise hi rahenge.", reply_markup=kb)
                return
            acc_id, _, arg = arg.partition(":")
            acc = await self.get_account(acc_id)
            if not acc:
                await q.message.reply_text("Ye account ab juda nahi hai. /folders dobara kholo.")
                return
            if action == "o":
                text, kb = await self.folder_view(acc, arg)
                await q.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
            elif action == "s":
                f = await self.run(acc, ms.list_folder, arg)
                await self.db.mega_accounts.update_one({"id": acc["id"]}, {"$set": {"save_folder": f["handle"], "save_folder_name": f["name"]}})
                text, kb = await self.folder_view(await self.get_account(acc["id"]), arg)
                await q.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
                await q.message.reply_text(f"Ab links '{f['name']}' mein save honge ({acc['label']}).")
            elif action == "i":
                await self.item_menu(q, acc, arg)
            elif action == "sh":
                link = await self.get_share_link(acc, arg)
                await q.message.reply_text(f"Share link:\n{link}", disable_web_page_preview=True)
            elif action == "d":
                node = await self.run(acc, ms.node_info, arg)
                kb = K([[B("Haan, delete karo", callback_data=f"dx:{acc['id']}:{arg}"), B("Nahi", callback_data=f"i:{acc['id']}:{arg}")]])
                await q.edit_message_text(f"'{node['name']}' delete karein? Ye Rubbish Bin mein chala jayega.", reply_markup=kb)
            elif action == "dx":
                node = await self.run(acc, ms.node_info, arg)
                hit = acc.get("save_folder") and await self.run(acc, ms.is_under, acc["save_folder"], arg)
                await self.run(acc, ms.delete_node, arg)
                if hit:
                    await self.db.mega_accounts.update_one({"id": acc["id"]}, {"$set": {"save_folder": None, "save_folder_name": "Cloud Drive"}})
                text, kb = await self.folder_view(await self.get_account(acc["id"]), node["parent"])
                await q.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
                await q.message.reply_text(f"'{node['name']}' Rubbish Bin mein chala gaya.")
            elif action == "m":
                node = await self.run(acc, ms.node_info, arg)
                await self.set_state(moving={"acc": acc["id"], "h": arg, "name": node["name"]})
                text, kb = await self.folder_view(acc, node["parent"])
                await q.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
            elif action in ("mv", "mc"):
                moving = (await self.get_state()).get("moving")
                if moving and moving["acc"] != acc["id"]:
                    await q.message.reply_text("That move belongs to a different account.")
                    return
                await self.set_state(moving=None)
                if action == "mv" and moving:
                    await self.run(acc, ms.move_node, moving["h"], arg)
                    await q.message.reply_text(f"'{moving['name']}' move ho gaya.")
                text, kb = await self.folder_view(acc, arg)
                await q.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
            elif action in ("r", "n"):
                back = (await self.run(acc, ms.node_info, arg))["parent"] if action == "r" else arg
                await self.set_state(pending={"type": "rename" if action == "r" else "mkdir", "h": arg, "acc": acc["id"], "back": back})
                await q.message.reply_text("✏️ " + sb("Naya naam likh kar bhejo") if action == "r" else "➕ " + sb("Naye folder ka naam likh kar bhejo"))
        except Exception as e:
            await q.message.reply_text(f"Stopped: {describe(e)}")




MANAGER_COMMANDS = {
    "manager": "MEGA account and file manager",
    "addaccount": "Connect a MEGA account",
    "newaccount": "Create a MEGA account with your email",
    "newjob": "Create a new account and copy a folder",
    "verified": "Connect your verified new account",
    "resumejob": "Resume a waiting folder job",
    "cancelnewaccount": "Cancel pending signup",
    "accounts": "View and switch accounts",
    "folders": "Browse MEGA folders and files",
    "newfolder": "Create a folder",
    "auto": "Toggle automatic account selection",
    "search": "Search managed accounts",
    "saveprefix": "Set prefix for imported folders",
    "renameactive": "Bulk rename in the selected account",
    "status": "Show the active managed account",
    "wallpaper": "Show a wallpaper",
}


def attach_manager(app, renamer):
    manager = Manager(renamer)
    for name in MANAGER_COMMANDS:
        handler = manager.cmd_start if name == "manager" else getattr(manager, f"cmd_{name}")
        app.add_handler(CommandHandler(name, manager.guard(handler), filters=filters.UpdateType.MESSAGE))
    app.add_handler(CommandHandler("myid", renamer.my_id))
    app.add_handler(CallbackQueryHandler(
        manager.guard(manager.on_button),
        pattern=r"^(?:(?:accs|auto|fo|wp)$|(?:ua|rx|rc|o|s|i|sh|d|dx|m|mv|mc|r|n):)",
    ))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, manager.guard(manager.on_text)))
