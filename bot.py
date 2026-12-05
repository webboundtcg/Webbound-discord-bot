"""
Webbound TCG Discord Bot
- Auto-gives the "Server Member" role on join + a little welcome message
- /card, /randomcard, /starterdecks, /play, /rules (real data: cards.json, 657 printings)
- Moderation: /kick, /ban, /timeout, /purge (mod-permission only)

Config is in .env (see .env.example). NEVER share your DISCORD_TOKEN.
"""
import json
import os
import random
from datetime import timedelta
from pathlib import Path

import discord
from discord import app_commands
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN", "")
GUILD_ID = os.getenv("GUILD_ID", "").strip()  # optional: faster slash-command sync in your one server
MEMBER_ROLE_NAME = os.getenv("MEMBER_ROLE_NAME", "Server Member")
WELCOME_CHANNEL_NAME = os.getenv("WELCOME_CHANNEL_NAME", "welcome")  # falls back to system channel
SITE_URL = "https://webboundtcg.netlify.app/"

BASE = Path(__file__).parent
CARDS = json.loads((BASE / "cards.json").read_text(encoding="utf-8"))
TYPE_NAMES = {"S": "Strand", "B": "Root", "M": "Manifestation", "R": "Relic"}
ELEMENT_EMOJI = {"Fire": "🔥", "Water": "💧", "Air": "🌸", "Life": "🌿", "Metal": "⚙️", "Earth": "🪨", "All": "🌳"}
STARTER_DECKS = ["Crimson Covenant", "Tharna Warrior", "Old Legion Rainbow", "The Low Company", "Performer"]


def search_cards(query: str, limit: int = 10):
    q = query.strip().lower()
    exact = [c for c in CARDS if c["name"].lower() == q]
    starts = [c for c in CARDS if c["name"].lower().startswith(q) and c not in exact]
    contains = [c for c in CARDS if q in c["name"].lower() and c not in exact and c not in starts]
    return (exact + starts + contains)[:limit]


def card_embed(c: dict) -> discord.Embed:
    title = f"{c['name']} — {c['job']}"
    power = f" • {c['power']} power" if c.get("power") else ""
    e = discord.Embed(title=title, description=c["text"], color=0x2F9E44, url=SITE_URL)
    e.add_field(name="Card", value=f"{ELEMENT_EMOJI.get(c['element'], '')} {c['element']} • {TYPE_NAMES.get(c['type'], c['type'])}", inline=True)
    e.add_field(name="Cost / Rarity", value=f"{c['cost']} Sap • {c['rarity']}{power}", inline=True)
    e.set_footer(text="Webbound TCG • webboundtcg.netlify.app")
    return e


intents = discord.Intents.default()
intents.members = True  # REQUIRED for auto-role + welcome (enable Server Members Intent in the portal too)
intents.guilds = True
intents.messages = True  # for /purge

# Tiny health server for free web hosts that require a listening port (Render/Koyeb).
# Harmless on worker hosts too.
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

def _health_server():
    port = int(os.getenv("PORT", "0") or "0")
    if not port:
        return
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(b"Webbound bot is running")
        def log_message(self, *a):
            pass
    threading.Thread(target=HTTPServer(("0.0.0.0", port), H).serve_forever, daemon=True).start()

_health_server()

client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


@client.event
async def on_ready():
    if GUILD_ID:
        guild = discord.Object(id=int(GUILD_ID))
        tree.copy_global_to(guild=guild)
        await tree.sync(guild=guild)
    else:
        await tree.sync()
    print(f"Logged in as {client.user} — {len(CARDS)} cards loaded")


@client.event
async def on_member_join(member: discord.Member):
    # 1) Auto-role: "Server Member"
    role = discord.utils.get(member.guild.roles, name=MEMBER_ROLE_NAME)
    if role is not None:
        try:
            await member.add_roles(role, reason="Auto-role on join (Webbound bot)")
        except discord.Forbidden:
            print(f"Missing permission / role too low to give '{MEMBER_ROLE_NAME}' to {member}. "
                  f"Move the bot's role ABOVE '{MEMBER_ROLE_NAME}' in Server Settings > Roles.")
    else:
        print(f"Role '{MEMBER_ROLE_NAME}' not found in {member.guild.name} — create it with that exact name.")

    # 2) Little welcome message
    channel = discord.utils.get(member.guild.text_channels, name=WELCOME_CHANNEL_NAME) or member.guild.system_channel
    if channel is not None:
        embed = discord.Embed(
            title="Welcome to Webbound TCG! 🕸️",
            description=(
                f"Hey {member.mention}, welcome in!\n\n"
                f"🎴 Browse all 657 cards, build a deck, and play free in your browser: {SITE_URL}\n"
                f"📖 New here? Try `/starterdecks` and `/rules` — Crimson Covenant is a great first deck.\n"
                f"Good luck, and may the Web hold."
            ),
            color=0x2F9E44,
        )
        try:
            await channel.send(embed=embed)
        except discord.Forbidden:
            print(f"No permission to post welcome in #{channel.name}")


# ---------- Player commands ----------

@tree.command(name="card", description="Look up a Webbound card by name")
@app_commands.describe(name="Card name, e.g. Jill")
async def card(interaction: discord.Interaction, name: str):
    results = search_cards(name)
    if not results:
        await interaction.response.send_message(f"No card found for “{name}”. Try a different spelling.", ephemeral=True)
        return
    await interaction.response.send_message(embed=card_embed(results[0]))
    for extra in results[1:4]:  # other printings of the same / similar name
        await interaction.followup.send(embed=card_embed(extra))


@tree.command(name="randomcard", description="Get a random Webbound card")
async def randomcard(interaction: discord.Interaction):
    await interaction.response.send_message(embed=card_embed(random.choice(CARDS)))


@tree.command(name="starterdecks", description="The 5 recommended starter decks")
async def starterdecks(interaction: discord.Interaction):
    txt = "\n".join(f"• **{d}**" for d in STARTER_DECKS)
    await interaction.response.send_message(f"**Recommended Starter Decks**\n{txt}\n\nBrowse & play them: {SITE_URL}")


@tree.command(name="play", description="Link to play Webbound free in your browser")
async def play(interaction: discord.Interaction):
    await interaction.response.send_message(f"🎴 Play Webbound TCG free — no download: {SITE_URL}")


@tree.command(name="rules", description="Link to the Webbound rules / How to Play")
async def rules(interaction: discord.Interaction):
    await interaction.response.send_message(f"📖 How to Play & full rules are on the site: {SITE_URL}")


@tree.command(name="ping", description="Check the bot is alive")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message("Pong! 🕸️")


# ---------- Moderation (permission-gated by Discord itself) ----------

@tree.command(name="kick", description="Kick a member (mods only)")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason given"):
    await member.kick(reason=reason)
    await interaction.response.send_message(f"Kicked {member.mention} — {reason}")


@tree.command(name="ban", description="Ban a member (mods only)")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason given"):
    await member.ban(reason=reason)
    await interaction.response.send_message(f"Banned {member.mention} — {reason}")


@tree.command(name="timeout", description="Timeout a member for N minutes (mods only)")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(interaction: discord.Interaction, member: discord.Member, minutes: int, reason: str = "No reason given"):
    await member.timeout(timedelta(minutes=minutes), reason=reason)
    await interaction.response.send_message(f"Timed out {member.mention} for {minutes} min — {reason}")


@tree.command(name="purge", description="Delete the last N messages in this channel (mods only)")
@app_commands.checks.has_permissions(manage_messages=True)
async def purge(interaction: discord.Interaction, amount: int):
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=max(1, min(amount, 100)))
    await interaction.followup.send(f"Deleted {len(deleted)} messages.", ephemeral=True)


for cmd in (kick, ban, timeout, purge):
    @cmd.error
    async def _mod_error(interaction: discord.Interaction, error):
        await interaction.response.send_message("You don't have permission for that.", ephemeral=True)


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN is missing — copy .env.example to .env and put your bot token there (never share it).")
    client.run(TOKEN)
