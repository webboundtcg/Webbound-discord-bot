"""
Webbound TCG Discord Bot
- Auto-gives the "Server Member" role on join + a little welcome message
- /card, /randomcard, /starterdecks, /play, /rules (real data: cards.json, 1000 printings)
- Ranked claims: /claim <code> grants the matching rank role, /leaderboard
  lists Discord-verified climbers by role, /unclaim (mods) revokes a rank
- Moderation: /kick, /ban, /timeout, /purge (mod-permission only)

Config is in .env (see .env.example). NEVER share your DISCORD_TOKEN.

Honest note on /claim (read before promising "verification" to players):
the site's claim codes carry a checksum seal — the site builds them from
tier + wins + losses + today's date, then seals the digits so only ~1 in
100 number combinations is valid (see rkClaimCode in the site source), and
the bot re-checks the seal on every /claim. That stops typed, guessed or
example codes cold. It is NOT a cryptographic proof: the seal formula
lives in the site's public source, so a determined reader could still
forge a valid code — mods can /unclaim a bad claim, and every successful
claim posts publicly in the channel. True proof would need signed codes
(HMAC with a shared secret), which a static site cannot hold.
The Discord ROLE is the durable record: claims.json (the one-claim-per-code
ledger) lives next to bot.py and is wiped on a Railway redeploy, but roles
survive redeploys, so /leaderboard reads roles, not the ledger.
"""
import json
import os
import random
import re
from datetime import datetime, timezone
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

# Ranked tiers, bottom to top — prefixes and colours mirror the site
# (RK_TIERS / RK_CODE_PREFIX in the site source). The code carries no
# division, so a claim grants the TIER role (e.g. "Root"), not a division.
RANK_TIERS = [
    {"name": "Seed", "prefix": "SEED", "color": 0x6FAE5A},
    {"name": "Root", "prefix": "ROOT", "color": 0xB5A642},
    {"name": "Clan", "prefix": "CLAN", "color": 0x9DB4D0},
    {"name": "Blooded", "prefix": "BLOOD", "color": 0xA9324A},
    {"name": "Strandwoven", "prefix": "STRAND", "color": 0x9B7ED9},
    {"name": "Crownbound", "prefix": "CROWN", "color": 0xC5A253},
    {"name": "Emberbound", "prefix": "EMBER", "color": 0xE34234},
    {"name": "Webbound", "prefix": "WEB", "color": 0xFFD98A},
    {"name": "Webbound Prime", "prefix": "PRIME", "color": 0xE879F9},
]
_CLAIM_RE = re.compile(r"^(" + "|".join(t["prefix"] for t in RANK_TIERS) + r")-(\d{4})$")
CLAIMS_PATH = BASE / "claims.json"


def _code_hash(text: str) -> int:
    """FNV-1a 32-bit — must match rkCodeHash in the site source exactly."""
    h = 0x811C9DC5
    for ch in text:
        h ^= ord(ch)
        h = (h * 0x01000193) & 0xFFFFFFFF
    return h


def code_sealed(code: str) -> bool:
    """The site's checksum seal: only ~1 in 100 digit combos is valid."""
    return _code_hash(code + "|webbound-ascent") % 100 == 7


def parse_claim_code(code: str):
    """Return the tier index for a sealed code like EMBER-XXXX, or None.

    Checks the format (a real tier prefix + exactly 4 digits) AND the
    site's checksum seal. See the module docstring for what that proves
    and what it doesn't.
    """
    m = _CLAIM_RE.match((code or "").strip().upper())
    if not m:
        return None
    if not code_sealed(m.group(0).strip().upper()):
        return None
    return next(i for i, t in enumerate(RANK_TIERS) if t["prefix"] == m.group(1))


def rank_name(tier_idx: int) -> str:
    return RANK_TIERS[tier_idx]["name"]


def load_claims() -> dict:
    """One-claim-per-code ledger: {CODE: {user_id, tier, claimed_at}}."""
    try:
        data = json.loads(CLAIMS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_claims(claims: dict) -> None:
    tmp = CLAIMS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(claims, indent=2), encoding="utf-8")
    os.replace(tmp, CLAIMS_PATH)


def member_tier(member) -> int | None:
    """Highest ranked tier a member currently holds (by role name), or None."""
    held = {r.name for r in getattr(member, "roles", [])}
    best = None
    for i, t in enumerate(RANK_TIERS):
        if t["name"] in held:
            best = i
    return best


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
    if c.get("image"):
        e.set_image(url=c["image"])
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
                f"🎴 Browse all {len(CARDS)} cards, build a deck, and play free in your browser: {SITE_URL}\n"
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


# ---------- Ranked claims ----------

async def ensure_rank_role(guild: discord.Guild, tier_idx: int) -> discord.Role:
    """Find the tier's role, or create it (colour matches the site)."""
    tier = RANK_TIERS[tier_idx]
    role = discord.utils.get(guild.roles, name=tier["name"])
    if role is None:
        role = await guild.create_role(
            name=tier["name"],
            colour=discord.Colour(tier["color"]),
            reason=f"Webbound Ranked role for {tier['name']} (created by /claim)",
        )
    return role


@tree.command(name="claim", description="Claim a Ranked tier with your code from the site, e.g. /claim EMBER-XXXX")
@app_commands.describe(code="Your claim code from the Ranked hub, e.g. EMBER-XXXX")
async def claim(interaction: discord.Interaction, code: str):
    tier_idx = parse_claim_code(code)
    if tier_idx is None:
        await interaction.response.send_message(
            "That doesn't look like a claim code. It should be a tier prefix + 4 digits, "
            "e.g. `EMBER-XXXX` — copy it exactly from the Ranked hub after a tier promotion.",
            ephemeral=True,
        )
        return
    code = code.strip().upper()
    member = interaction.user
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "Use `/claim` in the Webbound server, not in DMs — the rank role lives there.",
            ephemeral=True,
        )
        return
    claims = load_claims()
    prior = claims.get(code)
    if prior and prior.get("user_id") == member.id:
        await interaction.response.send_message(
            f"You've already claimed `{code}` — you hold the **{rank_name(tier_idx)}** rank.",
            ephemeral=True,
        )
        return
    if prior:
        await interaction.response.send_message(
            f"`{code}` was already claimed by <@{prior['user_id']}>. If that's you on another "
            "account, or something looks off, ask a mod — they can `/unclaim` it.",
            ephemeral=True,
        )
        return
    current = member_tier(member)
    if current is not None and current >= tier_idx:
        await interaction.response.send_message(
            f"You already hold **{rank_name(current)}**, which is above this code's "
            f"**{rank_name(tier_idx)}** — nothing to claim.",
            ephemeral=True,
        )
        return
    try:
        role = await ensure_rank_role(guild, tier_idx)
        lower = [r for r in member.roles
                 if r.name in {t["name"] for t in RANK_TIERS[:tier_idx]}]
        if lower:
            await member.remove_roles(*lower, reason=f"Promoted to {rank_name(tier_idx)} via /claim")
        await member.add_roles(role, reason=f"Ranked claim {code}")
    except discord.Forbidden:
        await interaction.response.send_message(
            "I couldn't grant that role — the bot's role needs to sit above the rank roles "
            "in Server Settings → Roles (same fix as the Server Member auto-role). Ask a mod.",
            ephemeral=True,
        )
        return
    claims[code] = {
        "user_id": member.id,
        "tier": tier_idx,
        "claimed_at": datetime.now(timezone.utc).isoformat(),
    }
    save_claims(claims)
    embed = discord.Embed(
        title=f"🏆 {member.display_name} claimed {rank_name(tier_idx)}",
        description=(
            f"{member.mention} ranked up in Ranked — The Ascent!\n"
            f"Claim code: `{code}`\n"
            f"See the verified climbers with `/leaderboard`. Only Discord-verified "
            f"climbers count for season prizes."
        ),
        color=RANK_TIERS[tier_idx]["color"],
    )
    await interaction.response.send_message(embed=embed)


@tree.command(name="leaderboard", description="Verified Ranked climbers, by rank role")
async def leaderboard(interaction: discord.Interaction):
    guild = interaction.guild
    lines = []
    for tier_idx in range(len(RANK_TIERS) - 1, -1, -1):
        tier = RANK_TIERS[tier_idx]
        role = discord.utils.get(guild.roles, name=tier["name"])
        members = sorted((m.display_name for m in (role.members if role else [])), key=str.lower)
        shown = members[:20]
        extra = f" (+{len(members) - len(shown)} more)" if len(members) > len(shown) else ""
        lines.append(
            f"**{tier['name']}** — {', '.join(shown) if shown else '—'}{extra}"
            if members else f"**{tier['name']}** — —"
        )
    embed = discord.Embed(
        title="🏆 Ranked Leaderboard — Discord-verified climbers",
        description="\n".join(lines),
        color=0xFFD98A,
    )
    embed.set_footer(text="Climb in Ranked — The Ascent, then /claim your code. Only Discord-verified climbers count for season prizes.")
    await interaction.response.send_message(embed=embed)


@tree.command(name="unclaim", description="Revoke a member's rank roles and free their claim codes (mods only)")
@app_commands.checks.has_permissions(manage_roles=True)
@app_commands.describe(member="The member whose rank roles to remove")
async def unclaim(interaction: discord.Interaction, member: discord.Member):
    rank_roles = [r for r in member.roles if r.name in {t["name"] for t in RANK_TIERS}]
    if rank_roles:
        try:
            await member.remove_roles(*rank_roles, reason=f"Rank revoked by {interaction.user} via /unclaim")
        except discord.Forbidden:
            await interaction.response.send_message(
                "I couldn't remove those roles — the bot's role needs to sit above the rank roles.",
                ephemeral=True,
            )
            return
    claims = load_claims()
    freed = [c for c, v in claims.items() if v.get("user_id") == member.id]
    for c in freed:
        del claims[c]
    if freed:
        save_claims(claims)
    await interaction.response.send_message(
        f"Removed {member.mention}'s rank role(s)"
        + (f" ({', '.join(r.name for r in rank_roles)})" if rank_roles else " (none held)")
        + (f" and freed {len(freed)} claim code(s)." if freed else ".")
    )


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


for cmd in (kick, ban, timeout, purge, unclaim):
    @cmd.error
    async def _mod_error(interaction: discord.Interaction, error):
        await interaction.response.send_message("You don't have permission for that.", ephemeral=True)


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN is missing — copy .env.example to .env and put your bot token there (never share it).")
    client.run(TOKEN)
