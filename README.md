# Webbound TCG Discord Bot

Built for Sam's Webbound TCG server (https://discord.gg/apZYYUVnEd).

## What it does
- **On join:** automatically gives the **Server Member** role + posts a little welcome message
- **/card <name>** — real card lookup (all 657 printings, from `cards.json` pulled from the live site data)
- **/randomcard**, **/starterdecks**, **/play**, **/rules**, **/ping**
- **Moderation (mods only):** /kick, /ban, /timeout, /purge

## Setup (phone-friendly, in order)

### 1. Create the bot on Discord
1. Go to https://discord.com/developers/applications → **New Application** → name it `Webbound` (or similar)
2. Left menu **Bot** → **Reset Token** → copy the token. **Never paste it in chat / never share it.**
3. On that same Bot page, turn ON **Server Members Intent** (needed for auto-role + welcome)
4. Left menu **OAuth2 → URL Generator** → check **bot** and **applications.commands**
   → Bot Permissions: Manage Roles, Send Messages, Embed Links, Kick Members, Ban Members,
   Moderate Members, Manage Messages, Read Message History
   → open the generated URL and add it to your Webbound server

### 2. Server prep (in Discord)
- Make sure a role named exactly **Server Member** exists
- In Server Settings → Roles, drag the **bot's role above Server Member** (Discord won't let a bot give a role higher than its own)
- Optional: a channel named **welcome** — if none exists, the welcome goes to the server's system channel

### 3. Run it
Locally / on a host:
```bash
cp .env.example .env   # paste your token into .env
pip install -r requirements.txt
python bot.py
```
The bot only works while this program is running, so for 24/7 uptime it needs a host
(free options to set up with Kirby: Railway / Render / a small VPS — put the token in the host's Secrets/Env, never in code).

## Config (.env)
- `DISCORD_TOKEN` — your bot token (secret)
- `GUILD_ID` — optional, your server ID for instant command sync
- `MEMBER_ROLE_NAME` — default `Server Member`
- `WELCOME_CHANNEL_NAME` — default `welcome`
