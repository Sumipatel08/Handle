import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from megabot.bot import MegaRenamerBot, build_application
from megabot.client import MegaClient, MegaError
from megabot.crypto import a32_to_b64, encrypt_attr, encrypt_key, b64url_encode
from megabot.manager import Manager, MANAGER_COMMANDS, MissingSession
from megabot import manager_service as ms

from test_megabot_handlers import OWNER, run


def update(owner=OWNER, chat_type="private", args=None, message_text=""):
    msg = SimpleNamespace(reply_text=AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock())), delete=AsyncMock(), text=message_text)
    chat = SimpleNamespace(type=chat_type, send_message=AsyncMock())
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=owner), effective_chat=chat,
        message=msg, effective_message=msg, callback_query=None,
    ), SimpleNamespace(args=args or [])


def test_single_application_registers_both_command_sets():
    async def check(store):
        app = build_application("1234:synthetic", store, OWNER)
        commands = [name for handler in app.handlers[0] for name in getattr(handler, "commands", ())]
        assert commands.count("prefix") == commands.count("rename") == 1
        assert set(MANAGER_COMMANDS) <= set(commands)
        assert len(app.handlers) == 1
        await app.post_shutdown(app)
    run(check)


def test_managed_account_reuses_owner_session_and_preserves_settings():
    async def check(store):
        owner_session = SimpleNamespace(sid="existing", master_key=[1, 2, 3, 4], user_handle="owner")
        await store.save_session(OWNER, "owner@example.invalid", owner_session)
        await store.db.mega_accounts.insert_one({
            "email": "owner@example.invalid", "id": "keep-this", "password_enc": "legacy", "save_folder": "keep-folder",
        })
        bot = MegaRenamerBot(store, OWNER)
        bot.authenticate = AsyncMock()
        try:
            manager = Manager(bot)
            req, ctx = update(args=["OWNER@example.invalid", "unused"])
            await manager.guard(manager.cmd_addaccount)(req, ctx)
            req.message.delete.assert_awaited_once()
            bot.authenticate.assert_not_awaited()
            row = await store.db.mega_accounts.find_one({"email": "owner@example.invalid"})
            assert row["id"] == "keep-this" and row["save_folder"] == "keep-folder"
            assert "password_enc" not in row and "session" not in row
            assert (await manager.account_client(row)).sid == "existing"
        finally:
            await bot.http.aclose()
    run(check)


def test_manager_requires_owner_private_chat_and_blocks_same_account_overlap():
    async def check(store):
        bot = MegaRenamerBot(store, OWNER)
        try:
            manager = Manager(bot)
            bot.get_client = AsyncMock()
            running = asyncio.Event()
            release = asyncio.Event()

            async def op(req, ctx):
                running.set()
                await release.wait()
            guarded = manager.guard(op)
            for uid, kind in [(OWNER + 1, "private"), (OWNER, "group")]:
                req, ctx = update(owner=uid, chat_type=kind)
                await guarded(req, ctx)
                req.message.reply_text.assert_awaited_once()
            assert not running.is_set()

            await store.update_user(OWNER + 1, email="owner@example.invalid", session="present", prefix="New")
            await store.db.mega_accounts.insert_one({"email": "owner@example.invalid"})
            req, ctx = update()
            job = asyncio.create_task(guarded(req, ctx))
            await asyncio.wait_for(running.wait(), 1)
            second, ctx = update(owner=OWNER + 1)
            await bot.rename(second, ctx)
            assert "already running" in second.effective_chat.send_message.call_args.args[0]
            bot.get_client.assert_not_awaited()
            release.set()
            await job
            assert not bot.busy_accounts
        finally:
            await bot.http.aclose()
    run(check)


def test_manager_session_expiry_does_not_login_again():
    async def check(store):
        bot = MegaRenamerBot(store, OWNER)
        try:
            manager = Manager(bot)
            session = SimpleNamespace(sid="old", master_key=[1, 2, 3, 4], user_handle="owner")
            row = {"id": "one", "email": "owner@example.invalid", "session": store.encode_session(session)}
            await store.db.mega_accounts.insert_one(dict(row))

            def expired(m):
                raise MegaError(-15)

            with pytest.raises(MegaError, match="Session expired"):
                await manager.run(row, expired)
            row = await store.db.mega_accounts.find_one({"id": "one"})
            assert "session" not in row
            with pytest.raises(MissingSession):
                await manager.run(row, expired)
        finally:
            await bot.http.aclose()
    run(check)


def test_file_link_import_uses_bounded_transport_and_saved_session():
    async def check(store):
        key = [1, 2, 3, 4, 5, 6, 7, 8]
        name_key = [key[i] ^ key[i + 4] for i in range(4)]
        calls = []

        def respond(req):
            cmd, = json.loads(req.content)
            calls.append(cmd)
            assert req.url.params.get("sid") == "saved"
            if cmd["a"] == "g":
                return httpx.Response(200, json=[{"s": 17, "at": b64url_encode(encrypt_attr({"n": "sample.txt"}, name_key))}])
            if cmd["a"] == "p":
                assert cmd["t"] == "DEST"
                assert cmd["n"][0]["ph"] == "ABCDEFGH"
                return httpx.Response(200, json=[{"f": [{"p": "DEST", "h": "NEW"}]}])
            raise AssertionError(cmd["a"])

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            session = MegaClient(http, "saved", [11, 12, 13, 14], "owner")
            url = f"https://mega.nz/file/ABCDEFGH#{a32_to_b64(key)}"
            info = await ms.run(session, ms.link_info, url)
            assert info["name"] == "sample.txt"
            assert await ms.run(session, ms.import_link, url, "DEST", info) == "NEW"
        assert [c["a"] for c in calls] == ["g", "p"]
    run(check)


def test_public_folder_read_omits_session_and_backs_off_on_rate_limit():
    async def flow():
        calls = []

        def respond(req):
            calls.append(req)
            assert req.url.params.get("sid") is None
            assert req.url.params["n"] == "ABCDEFGH"
            return httpx.Response(429)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            session = MegaClient(http, "saved", [11, 12, 13, 14], "owner")
            url = f"https://mega.nz/folder/ABCDEFGH#{a32_to_b64([1, 2, 3, 4])}"
            with pytest.raises(MegaError, match="Rate limited"):
                await ms.run(session, ms.public_folder_nodes, url)
        assert len(calls) == 1
    asyncio.run(flow())


def test_renameactive_uses_selected_session():
    async def check(store):
        bot = MegaRenamerBot(store, OWNER)
        try:
            key = [1, 2, 3, 4]
            for handle in ("first", "selected"):
                session = SimpleNamespace(sid=handle, master_key=key, user_handle="owner")
                await store.db.mega_accounts.insert_one({
                    "id": handle, "email": f"{handle}@example.invalid", "session": store.encode_session(session),
                })
            await store.update_user(OWNER, prefix="New prefix")
            manager = Manager(bot)
            await manager.set_state(active_account_id="selected")
            actual_sessions = []

            async def rename(req, ctx, user, tg, *, get_client, expire_session):
                actual_sessions.append((await get_client()).sid)
                assert user["prefix"] == "New prefix"
                await expire_session()

            req, ctx = update()
            with patch.object(bot, "run_rename", new=rename):
                await manager.guard(manager.cmd_renameactive)(req, ctx)
            assert actual_sessions == ["selected"]
            assert "session" not in await store.db.mega_accounts.find_one({"id": "selected"})
            assert "session" in await store.db.mega_accounts.find_one({"id": "first"})
        finally:
            await bot.http.aclose()
    run(check)


def test_public_folder_import_reuses_listing_and_encrypts_for_destination():
    async def flow():
        share_key = [9, 10, 11, 12]
        node_key = [5, 6, 7, 8]
        master_key = [1, 2, 3, 4]
        public_handle = "ABCDEFGH"
        dest_handle = "SAVETO12"
        calls = []

        def respond(req):
            cmd, = json.loads(req.content)
            calls.append(cmd["a"])
            if cmd["a"] == "f":
                assert req.url.params["n"] == public_handle
                assert "sid" not in req.url.params
                return httpx.Response(200, json=[{"f": [
                    {"t": 1, "h": "FOLDER01", "p": "", "k": f"{public_handle}:{a32_to_b64(encrypt_key(node_key, share_key))}",
                     "a": b64url_encode(encrypt_attr({"n": "Example folder"}, node_key))}
                ]}])
            assert cmd["a"] == "p" and cmd["t"] == dest_handle
            assert req.url.params["sid"] == "saved"
            assert cmd["n"][0]["k"] == a32_to_b64(encrypt_key(node_key, master_key))
            return httpx.Response(200, json=[{"f": [{"h": "NEW", "p": dest_handle}]}])

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            session = MegaClient(http, "saved", master_key, "owner")
            url = f"https://mega.nz/folder/{public_handle}#{a32_to_b64(share_key)}"
            nodes = await ms.run(session, ms.public_folder_nodes, url)
            assert ms.folder_info(nodes)["name"] == "Example folder"
            assert await ms.run(session, ms.import_folder_link, url, dest_handle, nodes) == "NEW"
        assert calls == ["f", "p"]
    asyncio.run(flow())


def test_signup_challenge_and_key_derivation():
    import hashlib
    from megabot.crypto import b64_to_a32, b64url_decode, a32_to_bytes, decrypt_key, encrypt_key, bytes_to_a32

    async def flow():
        calls = []
        chosen = {}

        async def request(commands):
            cmd, = commands
            calls.append(cmd)
            if cmd["a"] == "up":
                chosen["up"] = cmd
                return ["USER"]
            if cmd["a"] == "us":
                assert cmd["user"] == "USER"
                # The server returns the signup master key encrypted by the ephemeral key.
                ek = chosen["ek"]
                mk = decrypt_key(b64_to_a32(chosen["up"]["k"]), ek)
                challenge = bytes_to_a32(b"temporary-check!")
                tsid = a32_to_bytes(challenge) + a32_to_bytes(encrypt_key(challenge, mk))
                return [{"k": chosen["up"]["k"], "tsid": b64url_encode(tsid)}]
            if cmd["a"] == "ug":
                assert client.sid
                return [{"u": "USER"}]
            assert cmd["a"] == "uc2"
            return [0]

        client = MegaClient(None)
        client.request = request
        values = [bytes.fromhex("01" * 16), bytes.fromhex("02" * 16), bytes.fromhex("03" * 16), bytes.fromhex("04" * 16)]
        chosen["ek"] = bytes_to_a32(values[1])
        with patch("megabot.manager_service.os.urandom", side_effect=values):
            await ms.begin_signup(client, "owner@example.invalid", "example-password", "owner")

        assert [c["a"] for c in calls] == ["up", "us", "ug", "uc2"]
        uc2 = calls[-1]
        assert b64url_decode(uc2["m"]) == b"owner@example.invalid"
        crv = b64url_decode(uc2["crv"])
        salt = hashlib.sha256(b"mega.nz".ljust(200, b"P") + crv).digest()
        dk = hashlib.pbkdf2_hmac("sha512", b"example-password", salt, 100000, 32)
        assert b64url_decode(uc2["hak"]) == hashlib.sha256(dk[16:]).digest()[:16]
        assert list(decrypt_key(b64_to_a32(uc2["k"]), bytes_to_a32(dk[:16]))) == bytes_to_a32(values[0])
    asyncio.run(flow())


def test_signup_then_verified_uses_once_and_never_persists_password():
    async def check(store):
        bot = MegaRenamerBot(store, OWNER)
        try:
            manager = Manager(bot)
            req, ctx = update(args=["NEW@EXAMPLE.invalid", "sample-password"])
            registered = AsyncMock()
            saved = SimpleNamespace(sid="new-session", master_key=[1, 2, 3, 4], user_handle="u")

            async def authenticate(tg_id, args, save):
                assert args == ["new@example.invalid", "sample-password"]
                await save(args[0], saved)
                return saved

            with patch("megabot.manager_service.begin_signup", new=registered), patch.object(bot, "authenticate", new=authenticate), \
                    patch.object(ms, "ensure_signup_keys", new=AsyncMock()):
                await manager.guard(manager.cmd_newaccount)(req, ctx)
                req.message.delete.assert_awaited_once()
                assert manager.pending_signup == ("new@example.invalid", "sample-password")
                assert await store.db.mega_accounts.count_documents({}) == 0
                verified, verify_ctx = update()
                await manager.guard(manager.cmd_verified)(verified, verify_ctx)
                account = await store.db.mega_accounts.find_one({"email": "new@example.invalid"})
                assert store.decode_session(account)["sid"] == "new-session"
                assert "sample-password" not in str(account)
                assert (await manager.get_state())["active_account_id"] == account["id"]
                assert manager.pending_signup is None
                assert manager.signup_timer is None
                registered.assert_awaited_once()
        finally:
            manager.clear_signup()
            await bot.http.aclose()
    run(check)


def test_signup_failure_has_cooldown_and_no_pending_credentials():
    async def check(store):
        bot = MegaRenamerBot(store, OWNER)
        manager = Manager(bot)
        try:
            req, ctx = update(args=["owner@example.invalid", "sample-password"])
            failed = AsyncMock(side_effect=MegaError(-4))
            with patch("megabot.manager_service.begin_signup", new=failed):
                await manager.guard(manager.cmd_newaccount)(req, ctx)
                assert manager.pending_signup is None and manager.signup_timer is None
                assert bot.fail_until["owner@example.invalid"] > 0
                assert await store.db.mega_accounts.count_documents({}) == 0
                await manager.guard(manager.cmd_newaccount)(req, ctx)
                failed.assert_awaited_once()
        finally:
            manager.clear_signup()
            await bot.http.aclose()
    run(check)


@pytest.mark.parametrize(
    ("scope", "renamed"),
    [("all", {"copy", "sub", "file"}), ("files", {"file"}), ("root", {"copy"})],
)
def test_new_folder_job_targets_only_created_account_and_imported_tree(scope, renamed):
    from megabot.client import Node, Tree

    async def check(store):
        bot = MegaRenamerBot(store, OWNER)
        manager = Manager(bot)
        try:
            await store.update_user(OWNER, prefix="Channel")
            # An unrelated account must never be selected by automatic switching.
            await store.db.mega_accounts.insert_one({"id": "old", "email": "old@example.invalid", "used": 0, "total": 1000})
            await manager.set_state(auto_switch=True)
            req, ctx = update(args=[scope])
            await manager.guard(manager.cmd_newjob)(req, ctx)
            link = "https://mega.nz/folder/ABCDEFGH#folderkey"
            req, ctx = update(message_text=link)
            await manager.guard(manager.on_text)(req, ctx)
            assert manager.folder_job["url"] == link

            req, ctx = update(args=["new@example.invalid", "password-for-test"])
            with patch("megabot.manager_service.begin_signup", new=AsyncMock()):
                await manager.guard(manager.cmd_newaccount)(req, ctx)
            assert manager.folder_job["email"] == "new@example.invalid"

            mock_client = SimpleNamespace(fetch_tree=AsyncMock(), rename_many=AsyncMock())
            tree = Tree(root="drive")
            tree.add(Node("copy", "drive", 1, "Movie", {"n": "Movie"}, [], []))
            tree.add(Node("sub", "copy", 1, "Season", {"n": "Season"}, [], []))
            tree.add(Node("file", "sub", 0, "episode.mkv", {"n": "episode.mkv"}, [], []))
            tree.add(Node("unrelated", "drive", 0, "keep.txt", {"n": "keep.txt"}, [], []))
            mock_client.fetch_tree.return_value = tree

            async def rename(items):
                assert {node.h for node, _ in items} == renamed
                assert all(name.startswith("Channel ") for _, name in items)
                return items, 0
            mock_client.rename_many.side_effect = rename

            async def authenticate(tg_id, args, save):
                await save(args[0], SimpleNamespace(sid="new", master_key=[1, 2, 3, 4], user_handle="u"))
                return mock_client

            async def operation(acc, fn, *args):
                assert acc["email"] == "new@example.invalid"
                if fn == ms.public_folder_nodes:
                    return [{"h": "copy", "t": 1}, {"h": "sub", "t": 1}, {"h": "file", "t": 0}]
                if fn == ms.import_folder_link:
                    return "copy"
                raise AssertionError(fn)

            async def share(acc, h):
                assert acc["email"] == "new@example.invalid" and h == "copy"
                return "https://mega.nz/folder/NEW#synthetic"

            req, ctx = update()
            with patch.object(bot, "authenticate", new=authenticate), patch.object(manager, "run", new=operation), \
                    patch.object(ms, "ensure_signup_keys", new=AsyncMock()), \
                    patch.object(manager, "account_client", new=AsyncMock(return_value=mock_client)), \
                    patch.object(manager, "refresh_storage", new=AsyncMock(return_value={"used": 0, "total": 1000})), \
                    patch.object(manager, "get_share_link", new=share), \
                    patch.object(ms, "folder_info", return_value={"name": "Movie", "size": 10, "files": 1, "folders": 2}):
                await manager.guard(manager.cmd_verified)(req, ctx)
            message = req.message.reply_text.return_value.edit_text.call_args.args[0]
            assert "https://mega.nz/folder/NEW#synthetic" in message
            assert manager.folder_job is None and manager.pending_signup is None
            assert mock_client.rename_many.await_count == 1
        finally:
            manager.clear_signup()
            manager.clear_folder_job()
            await bot.http.aclose()
    run(check)


def test_folder_job_stops_before_share_on_partial_rename():
    from megabot.client import Node, Tree

    async def check(store):
        bot = MegaRenamerBot(store, OWNER)
        manager = Manager(bot)
        try:
            tree = Tree(root="drive")
            tree.add(Node("copy", "drive", 1, "Movie", {"n": "Movie"}, [], []))
            client = SimpleNamespace(fetch_tree=AsyncMock(return_value=tree), rename_many=AsyncMock(return_value=([], 1)))
            acc = {"id": "new", "email": "new@example.invalid", "save_folder": None}
            async def operation(account, fn, *args):
                return [{"h": "copy", "t": 1}] if fn == ms.public_folder_nodes else "copy"

            req, ctx = update()
            with patch.object(manager, "run", new=operation), \
                    patch.object(manager, "account_client", new=AsyncMock(return_value=client)), \
                    patch.object(manager, "refresh_storage", new=AsyncMock(return_value={"used": 0, "total": 1000})), \
                    patch.object(manager, "get_share_link", new=AsyncMock()) as share, \
                    patch.object(ms, "folder_info", return_value={"name": "Movie", "size": 10, "files": 0, "folders": 1}):
                result = await manager.save_link(req, "https://mega.nz/folder/ABCDEFGH#key", account=acc, job_prefix="X", job_scope="all")
                assert result is False
                share.assert_not_awaited()
                assert "1 failed" in req.message.reply_text.return_value.edit_text.call_args.args[0]
        finally:
            await bot.http.aclose()
    run(check)


def test_signup_key_setup_uses_existing_keys_without_writing():
    async def flow():
        client = SimpleNamespace(request=AsyncMock(return_value=[{"pubk": "existing"}]))
        await ms.ensure_signup_keys(client)
        client.request.assert_awaited_once_with([{"a": "ug"}])
    asyncio.run(flow())


def test_signup_key_setup_prepares_missing_keys_without_relogin():
    async def flow():
        rsa = SimpleNamespace(p=3, q=5, d=7, u=2, n=15, e=3)
        client = SimpleNamespace(request=AsyncMock(side_effect=[[{}], [0]]), master_key=[1, 2, 3, 4])
        with patch("megabot.manager_service.RSA.generate", return_value=rsa):
            await ms.ensure_signup_keys(client)
        cmds = [call.args[0][0] for call in client.request.await_args_list]
        assert [cmd["a"] for cmd in cmds] == ["ug", "up"]
        assert "pubk" in cmds[-1] and "privk" in cmds[-1]
    asyncio.run(flow())


def test_folder_import_requires_unambiguous_copied_root():
    m = SimpleNamespace(
        master_key=[1, 2, 3, 4], request_id="id",
        _api_request=lambda cmd: {"f": [{"h": "child", "p": "other"}]},
    )
    nodes = [{"h": "x", "p": "", "t": 1, "a": "attr", "key": [5, 6, 7, 8]}]
    with pytest.raises(ValueError, match="exactly one"):
        ms.import_folder_link(m, "unused", "DEST", nodes, True)


def test_folder_share_is_created_with_account_session_and_returns_key():
    from megabot.crypto import b64url_decode

    async def flow():
        calls = []
        folder_key = [5, 6, 7, 8]
        node = {"h": "FOLDER01", "t": 1, "k": folder_key, "key": folder_key}

        def respond(req):
            assert req.url.params["sid"] == "saved"
            cmd, = json.loads(req.content)
            calls.append(cmd["a"])
            if cmd["a"] == "s2":
                assert cmd["n"] == "FOLDER01"
                assert cmd["s"] == [{"u": "EXP", "r": 0}]
                return httpx.Response(200, json=[{}])
            assert cmd["a"] == "l"
            return httpx.Response(200, json=["PUBLIC01"])

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            client = MegaClient(http, "saved", [1, 2, 3, 4], "owner")
            with patch.object(ms.SessionMega, "get_files", return_value={"FOLDER01": node}):
                link = await ms.run(client, ms.share_link, "FOLDER01")
        assert link.startswith("https://mega.nz/folder/PUBLIC01#")
        assert len(b64url_decode(link.split("#")[1])) == 16
        assert calls == ["s2", "l"]
    asyncio.run(flow())


def test_new_job_rejects_missing_prefix_and_never_requests_signup():
    async def check(store):
        bot = MegaRenamerBot(store, OWNER)
        manager = Manager(bot)
        try:
            req, ctx = update()
            with patch.object(ms, "begin_signup", new=AsyncMock()) as signup:
                await manager.guard(manager.cmd_newjob)(req, ctx)
                assert "prefix" in req.effective_chat.send_message.call_args.args[0]
                assert manager.folder_job is None
                signup.assert_not_awaited()
        finally:
            manager.clear_signup()
            manager.clear_folder_job()
            await bot.http.aclose()
    run(check)


def test_signup_cooldown_and_manual_cancel():
    async def check(store):
        bot = MegaRenamerBot(store, OWNER)
        manager = Manager(bot)
        try:
            signup = AsyncMock()
            req, ctx = update(args=["new@example.invalid", "password-for-test"])
            with patch.object(ms, "begin_signup", new=signup):
                await manager.guard(manager.cmd_newaccount)(req, ctx)
                await manager.guard(manager.cmd_cancelnewaccount)(req, ctx)
                assert manager.pending_signup is None and manager.signup_timer is None
                req2, ctx2 = update(args=["second@example.invalid", "password-for-test"])
                await manager.guard(manager.cmd_newaccount)(req2, ctx2)
                signup.assert_awaited_once()
                assert "Wait two minutes" in req2.effective_chat.send_message.call_args.args[0]
        finally:
            manager.clear_signup()
            manager.clear_folder_job()
            await bot.http.aclose()
    run(check)
