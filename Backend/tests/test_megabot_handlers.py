# Unit-level tests for MegaRenamerBot handlers, login/session/cooldown/logout flow,, new_name, run_rename, MegaClient.rename_many, real MEGA login + API
import asyncio
import os
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
load_dotenv(Path(__file__).resolve().parents[2] / "frontend" / ".env")

from megabot import bot as botmod  # noqa: E402
from megabot.bot import MegaRenamerBot, new_name  # noqa: E402
from megabot.client import MegaClient, MegaError, Node, Tree  # noqa: E402
from megabot.store import Store  # noqa: E402

OWNER = 8712354210
P = "@FreeDish1 [TG]"
BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")


def run(coro_fn):
    """Run an async test body with a fresh Store on an isolated DB (test_megabot_<rand>)."""
    async def main():
        name = f"test_megabot_{uuid.uuid4().hex[:8]}"
        cli = AsyncIOMotorClient(os.environ["MONGO_URL"])
        store = Store(cli[name], os.environ["SESSION_SECRET"])
        try:
            await coro_fn(store)
        finally:
            await cli.drop_database(name)
            cli.close()
    asyncio.run(main())


def mk_update(uid, text="", args=None, username="tester", reply_from=None, cb_data=None):
    sent = []
    chat = MagicMock()

    async def send_message(t, **kw):
        m = MagicMock()
        m.text = t
        m.edits = []

        async def edit_text(tt, **k):
            m.edits.append(tt)
        m.edit_text = edit_text
        sent.append(m)
        return m
    chat.send_message = send_message
    user = SimpleNamespace(id=uid, username=username, first_name="T", full_name="Test User")
    msg = MagicMock()
    msg.text = text
    msg.delete = AsyncMock()
    msg.reply_to_message = (reply_from if isinstance(reply_from, SimpleNamespace) else SimpleNamespace(from_user=SimpleNamespace(id=reply_from, is_bot=False), text="")) if reply_from else None
    tgbot = MagicMock()
    tgbot.send_message = AsyncMock()
    upd = MagicMock()
    upd.effective_chat = chat
    upd.effective_user = user
    upd.effective_message = msg
    upd.get_bot = MagicMock(return_value=tgbot)
    if cb_data:
        q = MagicMock()
        q.data = cb_data
        q.answer = AsyncMock()
        q.edit_message_text = AsyncMock()
        upd.callback_query = q
    ctx = SimpleNamespace(args=args or [], bot=tgbot, error=None)
    return upd, ctx, sent, tgbot


# ---------- new_name ----------
class TestNewName:
    def test_replace_keeps_ext(self):
        assert new_name("Movie.Hindi.720p.mkv", P, False) == "@FreeDish1 [TG].mkv"
        assert new_name("a.MP4", P, False) == "@FreeDish1 [TG].MP4"

    def test_folder_bare_prefix(self):
        assert new_name("Season.01.mkv", P, False, is_file=False) == P

    def test_already_renamed(self):
        assert new_name("@FreeDish1 [TG].mkv", P, False) is None
        assert new_name(P, P, False, is_file=False) is None

    def test_swap(self):
        assert new_name("Movie.mkv", P, True) == "@FreeDish1 [TG] Movie.mkv"
        assert new_name("Movie.mkv", "@Chan_", True) == "@Chan_Movie.mkv"
        assert new_name("@FreeDish1 [TG] x.mkv", P, True) is None

    def test_no_extension(self):
        assert new_name("README", P, False) == P
        assert new_name(".bashrc", P, False) == P


# ---------- auth / access ----------
class TestAccess:
    def test_unauthorized_prefix_denied_and_owner_notified(self):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            upd, ctx, sent, tgbot = mk_update(123, "/prefix @X")
            await b.guard(b.prefix)(upd, ctx)
            assert "Access denied" in sent[0].text
            tgbot.send_message.assert_awaited()
            assert tgbot.send_message.call_args.args[0] == OWNER
            kb = tgbot.send_message.call_args.kwargs["reply_markup"]
            assert kb.inline_keyboard[0][0].callback_data == "auth:123"
            assert not (await store.get_user(123)).get("prefix")
        run(body)

    def test_owner_auth_then_user_can_use(self):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            upd, ctx, sent, _ = mk_update(OWNER, "/auth 123", ["123"])
            await b.guard(b.auth, owner_only=True)(upd, ctx)
            assert "authorized" in sent[0].text
            assert (await store.get_user(123))["authorized"] is True
            upd, ctx, sent, _ = mk_update(123, "/prefix @FreeDish1 [TG]")
            await b.guard(b.prefix)(upd, ctx)
            assert sent[0].text == "✅ Prefix updated to: @FreeDish1 [TG]"
            assert (await store.get_user(123))["prefix"] == P
            upd, ctx, sent, _ = mk_update(123, "/settings")
            await b.guard(b.settings)(upd, ctx)
            assert "Settings" in sent[0].text and "@FreeDish1 [TG]" in sent[0].text
            # unauth
            upd, ctx, sent, _ = mk_update(OWNER, "/unauth 123", ["123"])
            await b.guard(b.unauth, owner_only=True)(upd, ctx)
            assert (await store.get_user(123))["authorized"] is False
            upd, ctx, sent, _ = mk_update(123, "/settings")
            await b.guard(b.settings)(upd, ctx)
            assert "Access denied" in sent[0].text
        run(body)

    def test_auth_by_reply(self):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            upd, ctx, sent, _ = mk_update(OWNER, "/auth", [], reply_from=555)
            await b.auth(upd, ctx)
            assert (await store.get_user(555))["authorized"] is True
        run(body)

    def test_owner_only_commands_rejected_for_non_owner(self):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(123, authorized=True)
            for fn in (b.auth, b.unauth, b.users, b.stats):
                upd, ctx, sent, _ = mk_update(123, "/x 999", ["999"])
                await b.guard(fn, owner_only=True)(upd, ctx)
                assert "Only the owner" in sent[0].text
            assert await store.get_user(999) is None
        run(body)

    def test_users_and_stats_owner(self):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(42, authorized=True, username="bob")
            upd, ctx, sent, _ = mk_update(OWNER)
            await b.guard(b.users, owner_only=True)(upd, ctx)
            assert "Authorized users (1)" in sent[0].text and "42" in sent[0].text
            upd, ctx, sent, _ = mk_update(OWNER)
            await b.guard(b.stats, owner_only=True)(upd, ctx)
            assert "Authorized users: 1" in sent[0].text
        run(body)

    def test_toggle_callback_flips(self):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(7, authorized=True)
            upd, ctx, _, _ = mk_update(7, cb_data="toggle:folders")
            await b.on_toggle(upd, ctx)
            assert (await store.get_user(7))["folders"] is True
            await b.on_toggle(upd, ctx)
            assert (await store.get_user(7))["folders"] is False
            upd, ctx, _, _ = mk_update(7, cb_data="toggle:swap")
            await b.on_toggle(upd, ctx)
            assert (await store.get_user(7))["swap"] is True
            upd.callback_query.edit_message_text.assert_awaited()
            # unauthorized
            upd, ctx, _, _ = mk_update(8, cb_data="toggle:swap")
            await b.on_toggle(upd, ctx)
            assert upd.callback_query.answer.call_args.args[0].startswith("⛔")
        run(body)

    def test_toggle_command(self):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            upd, ctx, sent, _ = mk_update(OWNER)
            await b.guard(b.toggle("folders", "📂 Folder Rename"))(upd, ctx)
            assert "Enabled" in sent[0].text
        run(body)

    def test_auth_button_owner_only(self):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            upd, ctx, _, _ = mk_update(123, cb_data="auth:123")
            await b.on_auth_button(upd, ctx)
            assert await store.get_user(123) is None
            upd, ctx, _, _ = mk_update(OWNER, cb_data="auth:123")
            await b.on_auth_button(upd, ctx)
            assert (await store.get_user(123))["authorized"] is True
            upd.callback_query.edit_message_text.assert_awaited()
        run(body)


# ---------- run_rename with mocked MegaClient ----------
def fake_tree():
    t = Tree(root="R")
    t.add(Node("f1", "R", 0, "Movie.Hindi.720p.mkv", {"n": "Movie.Hindi.720p.mkv"}, [0] * 8, [0] * 4))
    t.add(Node("d1", "R", 1, "Season 1", {"n": "Season 1"}, [0] * 4, [0] * 4))
    t.add(Node("f2", "d1", 0, "E01.mp4", {"n": "E01.mp4"}, [0] * 8, [0] * 4))
    t.add(Node("d2", "d1", 1, "Extras", {"n": "Extras"}, [0] * 4, [0] * 4))
    t.add(Node("f3", "d2", 0, "@FreeDish1 [TG].srt", {"n": "@FreeDish1 [TG].srt"}, [0] * 8, [0] * 4))
    return t


class FakeMega:
    """Stand-in for MegaClient: records constructor args + login calls (class-level registry)."""
    instances = []
    login_calls = []
    login_exc = None
    rename_exc = None
    tree = None
    renamed = None
    login_gate = None
    progress = False

    def __init__(self, http, sid=None, master_key=None, user_handle=None):
        self.sid, self.master_key, self.user_handle = sid, master_key, user_handle
        self.requests = []
        FakeMega.instances.append(self)

    @classmethod
    def reset(cls, **kw):
        cls.instances, cls.login_calls = [], []
        cls.login_exc = cls.rename_exc = cls.login_gate = None
        cls.progress = False
        cls.tree, cls.renamed = fake_tree(), []
        for k, v in kw.items():
            setattr(cls, k, v)

    async def login(self, email, password, mfa=None):
        FakeMega.login_calls.append((email, password, mfa))
        if FakeMega.login_gate:
            await FakeMega.login_gate.wait()
        if FakeMega.login_exc:
            raise FakeMega.login_exc
        self.sid, self.master_key, self.user_handle = "SID123", [1, 2, 3, 4], "UH1"

    async def fetch_tree(self):
        if FakeMega.rename_exc:
            raise FakeMega.rename_exc
        return FakeMega.tree

    async def rename_many(self, items, on_progress=None):
        if FakeMega.progress:
            await on_progress(1, 2)
        FakeMega.renamed.extend(items)
        return list(items), 0

    async def request(self, cmds, retries=6):
        self.requests.append(cmds)
        return [0]


@pytest.fixture
def fake_mega():
    FakeMega.reset()
    with patch.object(botmod, "MegaClient", FakeMega):
        yield FakeMega


async def do_login(b, uid=OWNER, args=("A@B.c", "secretpw")):
    upd, ctx, sent, _ = mk_update(uid, "/login", list(args))
    await b.guard(b.login)(upd, ctx)
    return upd, sent


# ---------- login / session flow ----------
class TestLoginSession:
    def test_login_saves_encrypted_session_no_password(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            upd, sent = await do_login(b)
            upd.effective_message.delete.assert_awaited()
            assert "Logged in" in sent[0].edits[-1]
            assert fake_mega.login_calls == [("A@B.c", "secretpw", None)]
            raw = await store.db.bot_users.find_one({"tg_id": OWNER}, {"_id": 0})
            assert raw["email"] == "a@b.c"
            assert "secretpw" not in str(raw) and "SID123" not in str(raw) and "password" not in raw
            assert store.decode_session(raw) == {"sid": "SID123", "mk": [1, 2, 3, 4], "uh": "UH1"}
        run(body)

    def test_login_2fa_and_usage(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await do_login(b, args=("a@b.c", "pw", "123456"))
            assert fake_mega.login_calls[-1] == ("a@b.c", "pw", "123456")
            upd, ctx, sent, _ = mk_update(OWNER, "/login", ["a@b.c"])
            await b.login(upd, ctx)
            assert "Usage: /login" in sent[0].text
        run(body)

    def test_rename_after_login_reuses_session(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(OWNER, prefix=P)
            await do_login(b)
            fake_mega.login_calls.clear()
            fake_mega.instances.clear()
            upd, ctx, sent, _ = mk_update(OWNER, "/rename", [])
            await b.guard(b.rename)(upd, ctx)
            assert fake_mega.login_calls == []
            assert len(fake_mega.instances) == 1
            c = fake_mega.instances[0]
            assert (c.sid, c.master_key, c.user_handle) == ("SID123", [1, 2, 3, 4], "UH1")
            assert sent[0].edits[-1].startswith("✅ Renamed 2 items")
            assert {n.h: nn for n, nn in fake_mega.renamed} == {"f1": "@FreeDish1 [TG].mkv", "f2": "@FreeDish1 [TG].mp4"}
        run(body)

    def test_rename_with_same_email_reuses_session(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(OWNER, prefix=P)
            await do_login(b)
            fake_mega.login_calls.clear()
            upd, ctx, sent, _ = mk_update(OWNER, "/rename", ["a@B.C", "pw"])
            await b.rename(upd, ctx)
            assert fake_mega.login_calls == []
            assert sent[0].edits[-1].startswith("✅")
        run(body)

    def test_rename_with_other_email_logs_in_and_saves(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(OWNER, prefix=P)
            await do_login(b)
            upd, ctx, sent, _ = mk_update(OWNER, "/rename", ["other@x.y", "pw2"])
            await b.rename(upd, ctx)
            assert fake_mega.login_calls[-1] == ("other@x.y", "pw2", None)
            assert (await store.get_user(OWNER))["email"] == "other@x.y"
            assert sent[0].edits[-1].startswith("✅")
        run(body)

    def test_rename_with_args_no_session_logs_in_and_saves(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(OWNER, prefix=P, folders=True)
            upd, ctx, sent, _ = mk_update(OWNER, "/rename", ["a@b.c", "pw"])
            await b.rename(upd, ctx)
            assert len(fake_mega.login_calls) == 1
            assert store.decode_session(await store.get_user(OWNER))["sid"] == "SID123"
            names = {n.h: nn for n, nn in fake_mega.renamed}
            assert names["d1"] == P and names["d2"] == P and len(names) == 4
            assert "Folder Rename: ✅ Enabled" in sent[0].edits[-1]
            assert (await store.stats())["renamed"] == 4
        run(body)

    def test_failed_login_sets_cooldown(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            fake_mega.login_exc = MegaError(-9)
            upd, sent = await do_login(b)
            assert "Login failed" in sent[0].edits[-1] and "wrong email or password" in sent[0].edits[-1]
            assert b.fail_until[OWNER] - botmod.time.time() > 100
            assert store.decode_session(await store.get_user(OWNER) or {}) is None
            fake_mega.login_exc = None
            upd, sent = await do_login(b)
            assert len(fake_mega.login_calls) == 1  # second attempt NOT sent to MEGA
            assert "Too many failed logins" in sent[0].edits[-1]
            # /rename with creds during cooldown also blocked
            await store.update_user(OWNER, prefix=P)
            upd, ctx, sent, _ = mk_update(OWNER, "/rename", ["a@b.c", "pw"])
            await b.rename(upd, ctx)
            assert len(fake_mega.login_calls) == 1
            assert "Too many failed logins" in sent[0].edits[-1]
            # after cooldown passes, login allowed
            b.fail_until[OWNER] = b.fail_until["a@b.c"] = 0
            upd, sent = await do_login(b)
            assert len(fake_mega.login_calls) == 2 and "Logged in" in sent[0].edits[-1]
        run(body)

    def test_rename_no_session_no_args(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(OWNER, prefix=P)
            upd, ctx, sent, _ = mk_update(OWNER, "/rename", [])
            await b.rename(upd, ctx)
            assert "Log in once first" in sent[0].text
            assert fake_mega.instances == []
        run(body)

    def test_rename_no_prefix(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            upd, ctx, sent, _ = mk_update(OWNER, "/rename", ["a@b.c", "pw"])
            await b.rename(upd, ctx)
            assert "Set a prefix first" in sent[0].text
        run(body)

    def test_session_expired_clears_session(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(OWNER, prefix=P)
            await do_login(b)
            fake_mega.rename_exc = MegaError(-15)
            upd, ctx, sent, _ = mk_update(OWNER, "/rename", [])
            await b.rename(upd, ctx)
            assert "session expired" in sent[0].edits[-1].lower() and "/login" in sent[0].edits[-1]
            u = await store.get_user(OWNER)
            assert "session" not in u and "email" not in u and u["prefix"] == P
            upd, ctx, sent, _ = mk_update(OWNER, "/rename", [])
            await b.rename(upd, ctx)
            assert "Log in once first" in sent[0].text
        run(body)

    def test_other_megaerror_keeps_session(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(OWNER, prefix=P)
            await do_login(b)
            fake_mega.rename_exc = MegaError(-3)
            upd, ctx, sent, _ = mk_update(OWNER, "/rename", [])
            await b.rename(upd, ctx)
            assert sent[0].edits[-1].startswith("❌ Server busy")
            assert "session" in await store.get_user(OWNER)
        run(body)

    def test_logout_removes_session_and_calls_sml(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(OWNER, prefix=P)
            await do_login(b)
            fake_mega.instances.clear()
            upd, ctx, sent, _ = mk_update(OWNER, "/logout")
            await b.guard(b.logout)(upd, ctx)
            assert "Logged out" in sent[0].text
            assert fake_mega.instances[0].sid == "SID123"
            assert fake_mega.instances[0].requests == [[{"a": "sml"}]]
            u = await store.get_user(OWNER)
            assert "session" not in u and "email" not in u and u["prefix"] == P
        run(body)

    def test_logout_without_session(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            upd, ctx, sent, _ = mk_update(OWNER, "/logout")
            await b.logout(upd, ctx)
            assert "Logged out" in sent[0].text and fake_mega.instances == []
        run(body)

    def test_users_excludes_session(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(42, authorized=True, username="bob")
            await do_login(b, uid=42)
            rows = await store.authorized_users()
            assert rows and "session" not in rows[0]
            upd, ctx, sent, _ = mk_update(OWNER)
            await b.guard(b.users, owner_only=True)(upd, ctx)
            raw_sess = (await store.db.bot_users.find_one({"tg_id": 42}))["session"]
            assert raw_sess not in sent[0].text and "Authorized users (1)" in sent[0].text
        run(body)

    def test_bad_secret_session_undecodable(self):
        s = Store(None, os.environ["SESSION_SECRET"])
        assert s.decode_session({"session": "garbage"}) is None
        assert s.decode_session({}) is None


# ---------- run_rename misc ----------
class TestRunRename:
    def test_walk(self):
        b = MegaRenamerBot(None, OWNER)
        t = fake_tree()
        assert {n.h for n in b.walk(t, t.root, False)} == {"f1", "f2", "f3"}
        assert {n.h for n in b.walk(t, t.root, True)} == {"f1", "f2", "f3", "d1", "d2"}

    def test_rename_unexpected_exception_message(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(OWNER, prefix=P)
            fake_mega.login_exc = KeyError("k")
            upd, ctx, sent, _ = mk_update(OWNER, "/rename", ["a@b.c", "pw"])
            await b.rename(upd, ctx)
            assert sent[0].edits[-1] == "❌ Unexpected error. Please try again."
            logs = await store.db.bot_logs.find({"level": "ERROR"}).to_list(10)
            assert any("KeyError" in l["msg"] for l in logs)
            assert not b.locks[OWNER].locked()
        run(body)

    def test_lock_prevents_concurrent(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(OWNER, prefix=P)
            fake_mega.login_gate = asyncio.Event()
            u1, c1, s1, _ = mk_update(OWNER, "/rename", ["a@b.c", "pw"])
            t1 = asyncio.create_task(b.rename(u1, c1))
            await asyncio.sleep(0.05)
            u2, c2, s2, _ = mk_update(OWNER, "/rename", ["a@b.c", "pw"])
            await b.rename(u2, c2)
            assert "already running" in s2[0].text
            fake_mega.login_gate.set()
            await t1
            assert s1[0].edits[-1].startswith("✅")
        run(body)

    def test_progress_edits(self, fake_mega):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            await store.update_user(OWNER, prefix=P)
            fake_mega.progress = True
            upd, ctx, sent, _ = mk_update(OWNER, "/rename", ["a@b.c", "pw"])
            await b.rename(upd, ctx)
            edits = sent[0].edits
            assert any("Reading your cloud drive" in e for e in edits)
            assert any("0/2 items" in e for e in edits)
            assert any("50%" in e and "1/2 items" in e for e in edits)
        run(body)


# ---------- iteration_2 fixes ----------
class TestIter2Fixes:
    def test_new_name_no_ext_for_digits(self):
        assert new_name("Movie.2024", P, False) == P
        assert new_name("Movie.2024.mkv", P, False) == "@FreeDish1 [TG].mkv"
        assert new_name("a.mp4", P, False) == "@FreeDish1 [TG].mp4"

    def test_target_id_args_first(self):
        b = MegaRenamerBot(None, OWNER)
        upd, ctx, _, _ = mk_update(OWNER, "/auth 999", ["999"], reply_from=555)
        assert b.target_id(upd, ctx) == 999

    def test_target_id_reply_to_bot_parses_id(self):
        b = MegaRenamerBot(None, OWNER)
        reply = SimpleNamespace(from_user=SimpleNamespace(id=1, is_bot=True),
                                text="🔔 Access request\n👤 X (@x)\n🆔 7654321")
        upd, ctx, _, _ = mk_update(OWNER, "/auth", [], reply_from=reply)
        assert b.target_id(upd, ctx) == 7654321
        reply.text = "no id here"
        assert b.target_id(upd, ctx) is None

    def test_target_id_reply_to_user(self):
        b = MegaRenamerBot(None, OWNER)
        upd, ctx, _, _ = mk_update(OWNER, "/auth", [], reply_from=555)
        assert b.target_id(upd, ctx) == 555

    def test_notify_throttle(self):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            upd, ctx, sent, tgbot = mk_update(321, "/prefix @x")
            await b.guard(b.prefix)(upd, ctx)
            await b.guard(b.prefix)(upd, ctx)
            await b.guard(b.prefix)(upd, ctx)
            assert tgbot.send_message.await_count == 1
            assert sum("Access denied" in m.text for m in sent) == 3
            b.notified[321] -= 601
            await b.guard(b.prefix)(upd, ctx)
            assert tgbot.send_message.await_count == 2
        run(body)

    def test_users_chunking(self):
        async def body(store):
            b = MegaRenamerBot(store, OWNER)
            for i in range(300):
                await store.update_user(10_000_000 + i, authorized=True, username="u" * 60)
            upd, ctx, sent, _ = mk_update(OWNER)
            await b.users(upd, ctx)
            assert len(sent) > 1
            assert all(len(m.text) < 4096 for m in sent)
            assert sum(m.text.count("• <code>") for m in sent) == 300
        run(body)


# ---------- MegaClient.rename_many ----------
def mk_nodes(n):
    return [(Node(f"h{i}", "R", 0, f"f{i}.mkv", {"n": f"f{i}.mkv"}, [1] * 8, [1] * 4), f"new{i}.mkv") for i in range(n)]


class TestRenameMany:
    def test_paced_batches_count_individual_failures(self):
        async def body():
            c = MegaClient(None, master_key=[1, 2, 3, 4])
            c.request = AsyncMock(side_effect=[[0, -11], [0]])
            items = mk_nodes(3)
            ok, failed = await c.rename_many(items, batch=2)
            assert c.request.await_count == 2
            assert ok == [items[0], items[2]] and failed == 1
            assert items[0][0].name == "new0.mkv"
        asyncio.run(body())

    def test_error_stops_later_batches(self):
        async def body():
            c = MegaClient(None, master_key=[1, 2, 3, 4])
            c.request = AsyncMock(side_effect=MegaError(-4))
            with pytest.raises(MegaError):
                await c.rename_many(mk_nodes(3), batch=2)
            assert c.request.await_count == 1
        asyncio.run(body())


def test_shared_account_and_duplicate_login(fake_mega):
    async def body(store):
        b = MegaRenamerBot(store, OWNER)
        fake_mega.login_gate = asyncio.Event()
        await store.update_user(55, authorized=True)
        first = asyncio.create_task(do_login(b))
        while not fake_mega.login_calls:
            await asyncio.sleep(0)
        _, sent = await do_login(b, uid=55, args=("a@b.C", "pw"))
        assert "already running" in sent[0].text
        fake_mega.login_gate.set()
        await first
        await do_login(b)
        assert len(fake_mega.login_calls) == 1
    run(body)


@pytest.mark.parametrize("status,payload,code", [(429, None, -4), (503, None, -3), (200, [-16], -16), (200, -4, -4)])
def test_api_errors_never_replayed(status, payload, code):
    import httpx
    http = AsyncMock()
    http.post.return_value = httpx.Response(status, json=payload)
    with pytest.raises(MegaError) as err:
        asyncio.run(MegaClient(http).login("test@example.invalid", "pw"))
    assert err.value.code == code
    assert http.post.await_count == 1


def test_ambiguous_write_is_not_replayed():
    import httpx
    http = AsyncMock()
    http.post.side_effect = httpx.ReadTimeout("no reply")
    client = MegaClient(http, master_key=[1, 2, 3, 4])
    with pytest.raises(MegaError):
        asyncio.run(client.rename_many(mk_nodes(3), batch=2))
    assert http.post.await_count == 1


def test_repeated_challenge_stops():
    import httpx
    http = AsyncMock()
    http.post.return_value = httpx.Response(402, headers={"X-Hashcash": "test"})
    with patch("megabot.client.solve_hashcash", return_value="response") as solve:
        with pytest.raises(MegaError):
            asyncio.run(MegaClient(http).request([{"a": "us0"}]))
    assert http.post.await_count == 2
    solve.assert_called_once()


def test_poller_exclusion_across_processes(tmp_path, monkeypatch):
    import subprocess
    from megabot.instance import poller_lock
    monkeypatch.setenv("MEGABOT_LOCK_DIR", str(tmp_path))
    cmd = [sys.executable, "-c", "from megabot.instance import poller_lock\nwith poller_lock('test'): pass"]
    with poller_lock("test"):
        assert subprocess.run(cmd).returncode != 0
    assert subprocess.run(cmd).returncode == 0


# ---------- Real MEGA login (fake creds) ----------
def test_real_mega_login_fake_creds():
    async def body():
        import httpx
        async with httpx.AsyncClient(timeout=60) as http:
            with pytest.raises(MegaError) as ei:
                await MegaClient(http).login(f"test_{uuid.uuid4().hex[:8]}@example.com", "wrongpass")
            assert ei.value.code == -9
    asyncio.run(body())


# ---------- Public API ----------
class TestAPI:
    def test_status(self):
        r = requests.get(f"{BASE_URL}/api/status", timeout=20)
        assert r.status_code == 200 and r.json()["running"] is True

    def test_stats(self):
        d = requests.get(f"{BASE_URL}/api/stats", timeout=20).json()
        assert isinstance(d["authorized"], int)

    def test_commands(self):
        cmds = {c["command"] for c in requests.get(f"{BASE_URL}/api/commands", timeout=20).json()}
        assert {"auth", "unauth", "users", "stats", "prefix", "rename", "login", "logout"} <= cmds
