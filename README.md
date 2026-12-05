<!-- coderabbit-ai-generated:v1 -->

<!-- coderabbit-ai-generated-section:v1:5421d53a5348309f21bfab8402d7c4b87c82a538bd4177e3c142bca366f0c6c3 -->

# MEGA Unified Bot

One Telegram bot for bulk renaming and for managing multiple MEGA accounts. Authorized users retain the Renamer commands and their own saved sessions. The owner can also manage accounts and files from a private chat.

- Send `/manager` to open the account and folder menu. Add an account with `/addaccount email password [2fa]`, then use `/accounts` to select it.
- Browse and select a save folder with `/folders`. Paste a file or folder MEGA link in the owner's private chat to copy it. Copied items include a share link when MEGA permits sharing.
- Use `/search name` to find items and `/auto` to choose the account with the most available space for imports. File and folder actions include rename, move, share, and move to Rubbish Bin.
- `/prefix` controls bulk rename. `/saveprefix` controls the prefix of newly imported folders. `/renameactive` bulk renames the selected Manager account; `/rename` still uses the normal Renamer session.
<!-- coderabbit-ai-generated:v1 -->

<!-- coderabbit-ai-generated-section:v1:7440a67ab5733e734a774e065af2ba06503d5a1ef706649f14c1d99b706e4270 -->

- To copy a folder into a new account, set `/prefix your prefix`, send `/newjob`, then send one MEGA folder link. Use `/newaccount your@email.com password`, verify the email yourself on MEGA, and send `/verified`. The bot connects that account, copies the folder, adds the prefix, and returns a share link if each step succeeds.
- `/newjob` prefixes the imported root, files and subfolders. Use `/newjob files` for files only or `/newjob root` for the top folder only. It preserves each original name after the prefix. Existing `/rename` and `/saveprefix` behavior is unchanged.
- Signup credentials are held only in bot memory for up to 30 minutes and cleared after verification or `/cancelnewaccount`; they are not saved to MongoDB. The pending folder job expires after one hour and is lost if the bot restarts. If the account is verified but needs reconnecting before the job expires, use `/addaccount`; `/resumejob` retries the key setup when explicitly requested.
- Signup requests are spaced by at least two minutes per process and are not retried automatically. If a request or a folder operation has an uncertain outcome, inspect the email and MEGA account before trying again.

<!-- /coderabbit-ai-generated:v1 -->

Both command sets share one Telegram poller and serialize work on the same MEGA account. The bot stores encrypted MEGA sessions, never passwords. Reconnect expired Manager sessions explicitly with `/addaccount`. If a copy fails or the response is uncertain, check the destination before trying again.

### Existing data

To retain the Renamer's sessions, settings and jobs, use its existing MongoDB database and `SESSION_SECRET`. The Manager reads its existing account and folder metadata when those collections are in the same database; it does not automatically import from another database or use old stored passwords. Reconnect each account explicitly. Reconnection removes the legacy password field for that account from the database in use.

Based on `mega-renamer-bot` (`f4f490d`) and `Mega_handler` (`c26f3ab`).

<!-- /coderabbit-ai-generated:v1 -->

## How it works
```
You:  /login you@mail.com yourpassword      (only once)
Bot:  ✅ Logged in. Session saved
You:  /prefix @FreeDish1 [TG]
Bot:  ✅ Prefix updated to: @FreeDish1 [TG]
You:  /rename
Bot:  ⚡ Renaming… ▰▰▰▰▰▰▱▱▱▱▱▱ 50%   (live progress)
Bot:  ✅ Renamed 235 items
      🔤 Prefix: @FreeDish1 [TG]
      📂 Folder Rename: 🚫 Disabled
      🔁 Swap Mode: 🚫 Disabled
      ⏱️ 4.99s
```
`Movie.Hindi.720p.mkv` ➜ `@FreeDish1 [TG].mkv`. The old name is removed and the extension is kept.

### User commands (authorized users only)
| Command | Effect |
|---|---|
| `/prefix <text>` | Saves your prefix |
| `/login email password [2fa]` | Logs in **once** and saves an encrypted session. The bot deletes your message right away. |
| `/rename` | Renames every file in your Cloud Drive using the saved session, with no new login |
| `/logout` | Closes the MEGA session and deletes it |
| `/settings` | Settings panel with tap buttons |
| `/folder` | Turns folder renaming on or off |
| `/swap` | Keeps the old name after the prefix (`@FreeDish1 [TG] Movie.mkv`) |
| `/id` | Shows your Telegram ID (works for everyone) |

### Owner commands (`OWNER_ID` in .env)
| Command | Effect |
|---|---|
| `/auth <user_id>` or reply to a user with `/auth` | Allows a user |
| `/unauth <user_id>` | Removes a user |
| `/users` | Lists allowed users |
| `/stats` | Shows bot statistics |

When an unauthorized user tries the bot, the owner gets an access request with an **✅ Authorize** button.

<!-- coderabbit-ai-generated:v1 -->

<!-- coderabbit-ai-generated-section:v1:0be0ddd59b264a7385c53f51f77de89686e01bdd49f473eb9c50a25a4368fc89 -->

### MEGA sessions and account locks

Repeated login commands for the same Telegram user and MEGA email reuse the encrypted session. An expired session needs an explicit login. Failed authentication starts a two-minute cooldown for both the Telegram user and the normalized email. Cooldowns are in memory and reset on restart.

Login, rename and logout reject overlapping commands for the same user or email. Renames send at most 150 changes per request, one batch at a time, with a pause between batches. If MEGA signals a rate limit, a block or an uncertain request outcome, the job stops. Inspect the drive before starting another job; earlier writes may have succeeded.

Run one poller per bot token. On a single Linux VPS the standalone worker and dashboard use the same file lock. Containers must mount the same lock directory (as in Compose); isolated hosts or private temporary directories do not coordinate. Set `RUN_BOT=false` for a separate dashboard. Keep the existing Mongo volume, database name and `SESSION_SECRET` across restarts.

Only MEGA can confirm the reason it locked an account. For an incident, record the deployed commit, UTC job/login times, MEGA error codes and the time of the lock notice. Do not share passwords, tokens, session IDs or full request URLs.

<!-- /coderabbit-ai-generated:v1 -->

<!-- coderabbit-ai-generated:v1 -->

<!-- coderabbit-ai-generated-section:v1:e7f5d984031328591b09dea8c5c5b556b6b1867c29ce1bdbf40d9530826ef343 -->

## Project layout
```
backend/
  megabot/        # the bot (standalone: python -m megabot)
    crypto.py     # MEGA crypto (AES / key derivation / RSA session)
    client.py     # async MEGA API client with sequential rename batches
    store.py      # MongoDB (user settings, jobs, logs)
    bot.py        # Telegram handlers
  server.py       # optional FastAPI dashboard API (also runs the bot)
  Dockerfile
frontend/         # optional React dashboard
docker-compose.yml
```

<!-- /coderabbit-ai-generated:v1 -->

<!-- coderabbit-ai-generated:v1 -->

<!-- coderabbit-ai-generated-section:v1:7fbcad63735ae2f5df211bfe793b10e5e5645956afd0ebd5eaeb7443b17a86a0 -->

## Deploy on a Linux VPS

Use one token from [BotFather](https://t.me/BotFather). Find your own Telegram user ID and set it as `OWNER_ID`. Generate a fresh Fernet key for a new database, or keep your current key if reusing the Renamer database.

```bash
cp backend/env.example backend/.env
# Edit backend/.env to set TELEGRAM_BOT_TOKEN, OWNER_ID and SESSION_SECRET
docker compose up -d --build
docker compose logs -f bot
```

For a standalone installation with a running MongoDB instance:

```bash
cd backend
pip install -r requirements-bot.txt
cp env.example .env
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# Edit .env, including MONGO_URL and SESSION_SECRET, before starting
python -m megabot
```

Stop the old bot processes before starting the combined bot with an existing token.

<!-- /coderabbit-ai-generated:v1 -->

## Web dashboard (optional)
`backend/server.py` runs the bot inside the API process and serves `/api/status`, `/api/stats`, `/api/jobs` and `/api/logs`. The React app in `frontend/` shows that data.
Run **only one** poller per bot token. If you run `python -m megabot` somewhere else, set `RUN_BOT=false` for the dashboard.

## Deploy guide
1. Create a bot with [@BotFather](https://t.me/BotFather) using `/newbot` and copy the token.
2. Get MongoDB, either a free MongoDB Atlas cluster or the `mongo` service in docker-compose.
3. Deploy `backend/Dockerfile` as a worker on a VPS, Railway, Render or Fly.io. No public port is needed.
4. Set the env vars: `TELEGRAM_BOT_TOKEN`, `OWNER_ID`, `SESSION_SECRET`, `MONGO_URL`, `DB_NAME`.

## Tests
```bash
cd backend && python -m pytest tests/test_megabot.py
```
