"""
Webbound TCG Discord Bot
- Auto-gives the "Server Member" role on join + a little welcome message
- /card, /randomcard, /starterdecks, /play, /rules (real data: cards.json, 1000 printings)
- /card and /randomcard render the actual site card face as an image
  (frame, cost drop, element medal, job label, textbox, credit, power
  badge) for every printing — with its artwork when the card has art on
  the site, and with the site's logo placeholder when it doesn't yet.
  Art/icons/logo are fetched from the live site and cached; if rendering
  ever fails, the bot falls back to the plain text embed.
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
import asyncio
import io
import json
import os
import random
import re
import textwrap
from datetime import datetime, timedelta, timezone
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
TYPE_NAMES = {"S": "Strand", "B": "Root", "M": "Manifestation", "X": "Beast", "R": "Relic"}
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
    els_label = " / ".join("Grove" if e == "All" else e for e in (c.get("els") or [c["element"]]))
    e.add_field(name="Card", value=f"{ELEMENT_EMOJI.get(c['element'], '')} {els_label} • {TYPE_NAMES.get(c['type'], c['type'])}", inline=True)
    e.add_field(name="Cost / Rarity", value=f"{c['cost']} Sap • {c['rarity']}{power}", inline=True)
    if c.get("image"):
        e.set_image(url=c["image"])
    e.set_footer(text="Webbound TCG • webboundtcg.netlify.app")
    return e


# ---------- Site-style card face rendering ----------
# Mirrors egInnerHTML in the site source: 784x1200, element-coloured
# double frame (arched top for Strands), cost drop top-left (split for
# dual/quad element), element medal top-right, name bar, job label,
# gold textbox (transparent for the two Meaves, like the site), footer
# credit + rarity letter, power/type badge bottom-right. Cards with art
# use the site's art file; cards without art get the site's placeholder
# (dark web backdrop + logo, "Art by —"). Nothing is baked in: art,
# icons and logo come from the live site, so new art shows up as soon
# as cards.json carries its path.
ELEMENT_COLORS = {
    "Water": ("#4169e1", "#ffffff"), "Fire": ("#e34234", "#ffffff"),
    "Air": ("#f8bbd0", "#14161c"), "Life": ("#32cd32", "#14161c"),
    "Metal": ("#c0c0c0", "#14161c"), "Earth": ("#b5a642", "#14161c"),
    "All": ("#f08a3d", "#14161c"),
}
ELEMENT_ICONS = {el: f"assets/element_{el.lower()}.png" for el in ELEMENT_COLORS}
ELEMENT_ICONS["All"] = "assets/element_mother_tree.png"
RARITY_LETTER = {"Clan": "C", "Blooded": "B", "Remnant-Touched": "R", "Khal'tul": "K"}
FONT_URLS = {
    "serif": "https://cdn.jsdelivr.net/gh/google/fonts@main/ofl/ebgaramond/EBGaramond%5Bwght%5D.ttf",
    "sans": "https://cdn.jsdelivr.net/gh/google/fonts@main/ofl/inter/Inter%5Bopsz%2Cwght%5D.ttf",
}
_asset_cache: dict = {}
_font_cache: dict = {}
_card_png_cache: dict = {}


async def _fetch_bytes(url: str):
    if url in _asset_cache:
        return _asset_cache[url]
    data = None
    try:
        import aiohttp  # ships with discord.py
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status == 200:
                    data = await resp.read()
    except Exception:
        data = None
    if data:
        _asset_cache[url] = data
    return data


async def _site_asset(path: str):
    return await _fetch_bytes(SITE_URL + path)


async def _font_bytes(kind: str):
    if kind not in _font_cache:
        _font_cache[kind] = await _fetch_bytes(FONT_URLS[kind])
    return _font_cache[kind]


def _font(kind: str, size: int, weight: int = 400):
    from PIL import ImageFont
    data = _font_cache.get(kind)
    if data:
        try:
            f = ImageFont.truetype(io.BytesIO(data), size)
            try:
                f.set_variation_by_axes([weight] if kind != "sans" else [14, weight])
            except Exception:
                pass
            return f
        except Exception:
            pass
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return ImageFont.load_default()


def _hex(color: str):
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))


def _mix(color: str, other: str, frac: float):
    a, b = _hex(color), _hex(other)
    return tuple(round(a[i] * (1 - frac) + b[i] * frac) for i in range(3))


def _wrap(draw, text, font, max_width):
    lines = []
    for para in str(text).split("\n"):
        if not para.strip():
            lines.append("")
            continue
        line = ""
        for word in para.split():
            trial = f"{line} {word}".strip()
            if draw.textlength(trial, font=font) <= max_width or not line:
                line = trial
            else:
                lines.append(line)
                line = word
        if line:
            lines.append(line)
    return lines


def _modal_lines(text: str):
    """Site modal treatment: choose-one / semicolon options as ✦ bullets.
    Returns (intro, [options], outro) or None for plain text."""
    t = str(text or "")
    m = re.match(r"^([\s\S]*?)\s*choose one — ([\s\S]+?)(?:\.\s+([\s\S]*)|\.?)$", t, re.I)
    if m and "; or " in m.group(2):
        intro = m.group(1).strip().rstrip(",")
        intro = intro[:1].upper() + intro[1:] + ":"
        opts = m.group(2).split("; or ")
        opts[-1] = opts[-1].rstrip(".")
        return intro, opts, (m.group(3) or "").strip()
    m = re.match(r"^([\s\S]*?)\s*choose one — ([\s\S]+?), or ([\s\S]+?)\.\s+([\s\S]*)$", t, re.I)
    if m:
        intro = m.group(1).strip()
        intro = intro[:1].upper() + intro[1:] + ":"
        return intro, [m.group(2), m.group(3)], m.group(4).strip()
    if "; or " in t:
        parts = t.split("; or ")
        first = parts[0]
        cut = max(first.rfind(": "), first.rfind(". "))
        if cut > 0:
            intro, opts = first[:cut + 1].strip(), [first[cut + 2:]]
            opts += parts[1:]
            outro = ""
            last = opts[-1]
            dot = last.find(". ")
            if dot > 0:
                outro, opts[-1] = last[dot + 2:].strip(), last[:dot]
            else:
                opts[-1] = last.rstrip(".")
            return intro, opts, outro
    return None


def _card_paragraphs(c: dict):
    """[(kind, text)] — kind: plain | modal-intro | modal-opt | special.
    Specials print as their own orange-headed paragraph, like the site.
    Inline "Special —" text (Patch-Up Pam style) is split out the same
    way; SPECIALS entries from cards.json replace their inline copy."""
    paras = []
    main = c.get("text") or ""
    specials = c.get("specials") or []
    if specials:
        # drop any inline Special copy; the structured entry renders below
        main = re.split(r"\s*Special — ", main)[0].strip()
    else:
        m = re.match(r"^([\s\S]*?)\s*(Special — [\s\S]*)$", main)
        if m:
            main = m.group(1).strip()
            inline = m.group(2).strip()
            ci = inline.find(":")
            if ci > 0:
                specials = [{"name": inline[len("Special — "):ci].strip(),
                             "cost": "", "text": inline[ci + 1:].strip(), "inline": True}]
    modal = _modal_lines(main)
    if modal:
        intro, opts, outro = modal
        if intro:
            paras.append(("modal-intro", intro))
        for o in opts:
            o = o.strip()
            paras.append(("modal-opt", o[:1].upper() + o[1:]))
        if outro:
            paras.append(("plain", outro))
    elif main:
        paras.append(("plain", main.replace(". [Dim]", ".\n\n[Dim]")))
    for sp in specials:
        if sp.get("inline"):
            head = f"Special — {sp['name']}:"
        else:
            head = f"Special — {sp['name']} {sp.get('cost', '')}:".replace("  ", " ")
        paras.append(("special", f"{head} {sp['text']}"))
    return paras


def _render_card_png(c: dict, art_bytes, logo_bytes, icon_bytes: dict, std_bytes) -> bytes:
    from PIL import Image, ImageDraw, ImageFilter
    W, H = 784, 1200
    el = c.get("element") or "Metal"
    elc, dropink = ELEMENT_COLORS.get(el, ELEMENT_COLORS["Metal"])
    el_rgb = _hex(elc)
    img = Image.new("RGB", (W, H), _hex("#0a0c10"))
    d = ImageDraw.Draw(img, "RGBA")

    # --- backdrop: art, or the site placeholder ---
    style = c.get("art_style") or "full"
    if art_bytes:
        art = Image.open(io.BytesIO(art_bytes)).convert("RGB")
        if style in ("vec", "ink", "ink-low", "cutout"):
            # contained on cream, like the site's vector/ink/cutout art
            grad = Image.new("RGB", (1, H))
            for y in range(H):
                grad.putpixel((0, y), _mix("#f8f5ee", "#e7dfd0", y / H))
            img.paste(grad.resize((W, H)), (0, 0))
            d = ImageDraw.Draw(img, "RGBA")
            scale = {"vec": 1.3, "ink": 1.14, "ink-low": 1.14, "cutout": 0.94}[style]
            top_frac = {"vec": 0.04, "ink": 0.06, "ink-low": 0.11, "cutout": 0.08}[style]
            aw = int(W * scale)
            ah = int(art.height * aw / art.width)
            if ah > int(H * scale):
                ah = int(H * scale)
                aw = int(art.width * ah / art.height)
            art = art.resize((aw, ah), Image.LANCZOS)
            img.paste(art, ((W - aw) // 2, int(H * top_frac)))
        else:
            # cover, object-position center 18%
            scale = max(W / art.width, H / art.height)
            aw, ah = int(art.width * scale + 0.5), int(art.height * scale + 0.5)
            art = art.resize((aw, ah), Image.LANCZOS)
            x = (W - aw) // 2
            y = int((H - ah) * 0.18)
            img.paste(art, (x, y))
        d = ImageDraw.Draw(img, "RGBA")
    else:
        grad = Image.new("RGB", (1, H))
        for y in range(H):
            grad.putpixel((0, y), _mix("#101418", "#07090c", y / H))
        img.paste(grad.resize((W, H)), (0, 0))
        d = ImageDraw.Draw(img, "RGBA")
        # element-tinted glow + web lines (site placeholder decor)
        glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow)
        gd.ellipse([W * 0.02, H * 0.02, W * 0.98, H * 0.62], fill=el_rgb + (56,))
        img.paste(Image.alpha_composite(img.convert("RGBA"),
                                        glow.filter(ImageFilter.GaussianBlur(90))).convert("RGB"), (0, 0))
        d = ImageDraw.Draw(img, "RGBA")
        web = [(392, 430), (60, 160), (392, 90), (724, 160), (760, 470),
               (24, 470), (150, 740), (634, 740)]
        for pt in web[1:]:
            d.line([web[0], pt], fill=el_rgb + (90,), width=3)
        ring = [(210, 280), (392, 210), (574, 280), (620, 430),
                (540, 600), (392, 660), (244, 600), (164, 430)]
        d.line(ring + [ring[0]], fill=el_rgb + (90,), width=3)
        for pt in [web[0]] + ring[::2]:
            d.ellipse([pt[0] - 6, pt[1] - 6, pt[0] + 6, pt[1] + 6], fill=(255, 248, 231, 160))
        if logo_bytes:
            try:
                logo = Image.open(io.BytesIO(logo_bytes)).convert("RGBA")
                lw = int(W * 0.87)
                lh = int(logo.height * lw / logo.width)
                logo = logo.resize((lw, lh), Image.LANCZOS)
                img.paste(logo, ((W - lw) // 2, int(H * 0.375) - lh // 2), logo)
                d = ImageDraw.Draw(img, "RGBA")
            except Exception:
                pass

    # --- type decor (Root sprout / Beast paws / Relic ring) ---
    if c.get("type") == "B":
        cx, cy = W // 2, 26
        d.line([(cx, cy + 84), (cx, cy)], fill=el_rgb + (230,), width=7)
        d.polygon([(cx, cy + 44), (cx - 58, cy + 30), (cx - 44, cy - 16)], fill=el_rgb + (230,))
        d.polygon([(cx, cy + 34), (cx + 56, cy + 18), (cx + 40, cy - 26)], fill=(255, 248, 231, 230))
    elif c.get("type") == "X":
        for cx, cy, s, a in [(620, 300, 1.6, 115), (120, 950, 1.0, 80)]:
            d.ellipse([cx - 42 * s, cy - 24 * s, cx + 42 * s, cy + 40 * s], fill=el_rgb + (a,))
            for dx, dy in [(-58, -34), (-24, -56), (16, -58), (50, -40)]:
                d.ellipse([cx + dx * s - 15 * s, cy + dy * s - 19 * s,
                           cx + dx * s + 15 * s, cy + dy * s + 19 * s], fill=el_rgb + (a,))
    elif c.get("type") == "R":
        d.ellipse([87, 145, 697, 755], outline=el_rgb + (220,), width=9)
        d.ellipse([110, 168, 674, 732], outline=(255, 248, 231, 170), width=3)
        for pt in [(42, 42), (742, 42), (42, 1158), (742, 1158),
                   (392, 34), (392, 1166), (34, 600), (750, 600)]:
            d.ellipse([pt[0] - 11, pt[1] - 11, pt[0] + 11, pt[1] + 11],
                      fill=el_rgb + (255,), outline=(0, 0, 0, 255), width=2)

    # --- double frame (arched for Strands) ---
    def frame(inset, width, alpha):
        box = [inset, inset, W - inset, H - inset]
        if c.get("type") == "S":
            # site arch: border-radius 47%/31% — elliptical top
            arch_h = int(H * 0.31)
            d.arc([inset, inset, W - inset, inset + 2 * arch_h], start=180, end=360,
                  fill=el_rgb + (alpha,), width=width)
            d.line([(inset, inset + arch_h), (inset, H - inset - 26)], fill=el_rgb + (alpha,), width=width)
            d.line([(W - inset, inset + arch_h), (W - inset, H - inset - 26)], fill=el_rgb + (alpha,), width=width)
            d.arc([inset, H - inset - 52, inset + 52, H - inset], start=90, end=180,
                  fill=el_rgb + (alpha,), width=width)
            d.arc([W - inset - 52, H - inset - 52, W - inset, H - inset], start=0, end=90,
                  fill=el_rgb + (alpha,), width=width)
            d.line([(inset + 26, H - inset), (W - inset - 26, H - inset)], fill=el_rgb + (alpha,), width=width)
        else:
            d.rounded_rectangle(box, radius=26, outline=el_rgb + (alpha,), width=width)
    frame(13, 6, 255)
    frame(24, 3, 150)

    # --- name bar ---
    name = c.get("display_name") or c["name"]
    bar = [int(W * 0.04), int(H * 0.062), int(W * 0.96), int(H * 0.125)]
    d.rounded_rectangle(bar, radius=13, fill=(5, 5, 5, 235), outline=el_rgb + (255,), width=4)
    size = 49
    while size > 24:
        f = _font("serif", size, 700)
        lines = _wrap(d, name, f, W - 2 * 102)
        if len(lines) <= 2 and max(d.textlength(l, font=f) for l in lines) <= W - 204:
            break
        size -= 3
    f = _font("serif", size, 700)
    lines = _wrap(d, name, f, W - 204)[:2]
    ty = (bar[1] + bar[3]) / 2 - len(lines) * size * 0.54
    for line in lines:
        d.text((W / 2, ty), line, font=f, fill=(255, 248, 231), anchor="ma")
        ty += size * 1.08

    # --- cost drop (split for dual / quad element) ---
    els = [e for e in (c.get("els") or [el]) if e != "All"]
    drop_box = [9, 17, 9 + 106, 17 + 129]
    # droplet mask, supersampled: pointed top + round bottom
    big = Image.new("L", (424, 516), 0)
    bd = ImageDraw.Draw(big)
    bd.polygon([(212, 8), (392, 300), (32, 300)], fill=255)
    bd.ellipse([20, 140, 404, 504], fill=255)
    mask = big.resize((106, 129), Image.LANCZOS)
    pts = [(53, 2), (98, 75), (53, 126), (8, 75)]  # outline anchor points
    fill = Image.new("RGBA", (106, 129), _hex(ELEMENT_COLORS.get(els[0] if els else el, ELEMENT_COLORS["Metal"])[0]) + (255,))
    fd = ImageDraw.Draw(fill)
    if len(els) >= 4:
        cols = [_hex(ELEMENT_COLORS[e][0]) for e in els[:4]]
        fd.rectangle([0, 0, 53, 64], fill=cols[0] + (255,))
        fd.rectangle([53, 0, 106, 64], fill=cols[1] + (255,))
        fd.rectangle([0, 64, 53, 129], fill=cols[2] + (255,))
        fd.rectangle([53, 64, 106, 129], fill=cols[3] + (255,))
        fd.line([(53, 0), (53, 129)], fill=(255, 248, 231, 230), width=3)
        fd.line([(0, 64), (106, 64)], fill=(255, 248, 231, 230), width=3)
    elif len(els) >= 2:
        cols = [_hex(ELEMENT_COLORS[e][0]) for e in els[:2]]
        fd.rectangle([0, 0, 53, 129], fill=cols[0] + (255,))
        fd.rectangle([53, 0, 106, 129], fill=cols[1] + (255,))
        fd.line([(53, 0), (53, 129)], fill=(255, 248, 231, 230), width=3)
    fill.putalpha(mask)
    img.paste(fill, (drop_box[0], drop_box[1]), fill)
    d = ImageDraw.Draw(img, "RGBA")
    edge = Image.new("RGBA", (106, 129), (255, 248, 231, 0))
    edge.putalpha(mask.point(lambda a: 220 if 40 < a < 215 else 0))
    img.paste(edge, (drop_box[0], drop_box[1]), edge)
    d = ImageDraw.Draw(img, "RGBA")
    cost_ink = (255, 255, 255) if len(els) > 1 else _hex(dropink)
    d.text((62, 96), str(c["cost"]), font=_font("sans", 50, 800), fill=cost_ink,
           anchor="mm", stroke_width=2 if len(els) > 1 else 0, stroke_fill=(0, 0, 0))

    # --- element medal ---
    medal_els = c.get("els") or [el]
    icons = []
    for e in medal_els:
        raw = icon_bytes.get(e)
        if raw:
            try:
                ic = Image.open(io.BytesIO(raw)).convert("RGBA")
                tint = Image.new("RGBA", ic.size, _hex(ELEMENT_COLORS.get(e, ELEMENT_COLORS["Metal"])[0]) + (255,))
                tint.putalpha(ic.split()[3])
                icons.append(tint)
            except Exception:
                pass
    if len(icons) > 4:  # Ozheva: vertical stack like the site
        mw, mh = 90, 44 + len(icons) * 40
        mx, my = W - 16 - mw, 41
        d.rounded_rectangle([mx, my, mx + mw, my + mh], radius=45,
                            fill=(5, 5, 5, 235), outline=el_rgb + (255,), width=4)
        for i, ic in enumerate(icons):
            ic = ic.resize((42, 42), Image.LANCZOS)
            img.paste(ic, (mx + (mw - 42) // 2, my + 18 + i * 40), ic)
    else:
        mw = 90 if len(icons) <= 1 else 44 + len(icons) * 46
        mx, my = W - 16 - mw, 41
        d.rounded_rectangle([mx, my, mx + mw, my + 90], radius=45,
                            fill=(5, 5, 5, 235), outline=el_rgb + (255,), width=4)
        total = len(icons) * 50 - 8 if icons else 0
        ix = mx + (mw - total) // 2
        for ic in icons:
            ic = ic.resize((50, 50), Image.LANCZOS)
            img.paste(ic, (ix, my + 20), ic)
            ix += 58
    d = ImageDraw.Draw(img, "RGBA")

    # --- standard-unit mark ---
    if c.get("standard") and std_bytes:
        try:
            sx, sy = W - 24 - 74, int(H * 0.15)
            d.ellipse([sx, sy, sx + 74, sy + 74], fill=(5, 5, 5, 235),
                      outline=el_rgb + (255,), width=4)
            ic = Image.open(io.BytesIO(std_bytes)).convert("RGBA")
            white = Image.new("RGBA", ic.size, (255, 255, 255, 255))
            white.putalpha(ic.split()[3])
            white = white.resize((44, 44), Image.LANCZOS)
            img.paste(white, (sx + 15, sy + 15), white)
            d = ImageDraw.Draw(img, "RGBA")
        except Exception:
            pass

    # --- job label ---
    tn = TYPE_NAMES.get(c["type"], c["type"])
    if c["type"] == "X":
        tn = "Beast"
    type_line = tn if not c.get("job") or c["job"] == tn else f"{tn} · {c['job']}"
    job_top = int(H * (0.61 if c["key"] == "meave2" else 0.572))
    jf_size = 26
    while jf_size > 15:
        jf = _font("sans", jf_size, 800)
        if d.textlength(type_line.upper(), font=jf) + 70 <= W * 0.92:
            break
        jf_size -= 2
    jf = _font("sans", jf_size, 800)
    jw = d.textlength(type_line.upper(), font=jf) + 70
    d.rounded_rectangle([(W - jw) / 2, job_top, (W + jw) / 2, job_top + 46], radius=13,
                        fill=(5, 5, 5, 235), outline=el_rgb + (255,), width=3)
    d.text((W / 2, job_top + 23), type_line.upper(), font=jf,
           fill=_mix(elc, "#ffffff", 0.55), anchor="mm")

    # --- textbox ---
    paras = _card_paragraphs(c)
    plain_len = sum(len(t) for _, t in paras)
    top = int(H * (0.656 if c["key"] == "meave2" else 0.63 if c["key"] == "meaveW"
                   else 0.60 if plain_len > 420 else 0.606 if plain_len > 325
                   else 0.612 if plain_len > 245 else 0.618 if plain_len > 160 else 0.626))
    if c["key"] not in ("meaveW", "meave2"):
        top = max(top, job_top + 54)  # never slide under the job label
    box = [int(W * 0.045), top, int(W * 0.955), int(H * 0.925)]
    clear = c["key"] in ("meaveW", "meave2")
    pad_x, pad_y = 33, 22
    max_w = box[2] - box[0] - 2 * pad_x
    max_h = box[3] - box[1] - 2 * pad_y
    base = 34 if plain_len <= 160 else 28 if plain_len <= 245 else 24 if plain_len <= 325 else 22 if plain_len <= 420 else 20
    while base >= 13:
        f = _font("serif", base, 500)
        lh = base * 1.32
        rendered = []  # (kind, line, indent)
        for kind, text in paras:
            if kind == "modal-opt":
                for i, line in enumerate(_wrap(d, text, f, max_w - 34)):
                    rendered.append((kind, ("• " if i == 0 else "   ") + line, 18))
            else:
                for line in _wrap(d, text, f, max_w):
                    rendered.append((kind, line, 0))
            rendered.append(("gap", "", 0))
        if rendered:
            rendered.pop()
        if len(rendered) * lh <= max_h:
            break
        base -= 1
    # shrink the box to the text (site box hugs content), keep top fixed
    text_h = len(rendered) * lh
    box[3] = min(box[3], int(box[1] + text_h + 2 * pad_y))
    if not clear:
        d.rounded_rectangle([box[0] - 6, box[1] - 6, box[2] + 6, box[3] + 6], radius=22,
                            outline=(201, 162, 39, 140), width=2)
        d.rounded_rectangle(box, radius=17, fill=(46, 32, 16, 240),
                            outline=(201, 162, 39, 255), width=3)
    else:
        d.rounded_rectangle(box, radius=17, outline=(201, 162, 39, 255), width=3)
    ty = box[1] + pad_y
    for kind, line, indent in rendered:
        if kind == "gap":
            ty += lh * 0.55
            continue
        if kind == "special":
            # orange head up to the colon, cream body — drawn as one
            # centred line when it fits, else wrapped with orange first chunk
            ci = line.find(":")
            head, body = line[:ci + 1], line[ci + 1:]
            hw = d.textlength(head, font=f)
            bw = d.textlength(body, font=f)
            x = W / 2 - (hw + bw) / 2
            shadow = dict(stroke_width=3, stroke_fill=(0, 0, 0)) if clear else {}
            d.text((x, ty), head, font=f, fill=(255, 154, 60), anchor="la", **shadow)
            d.text((x + hw, ty), body, font=f, fill=(245, 233, 207), anchor="la", **shadow)
        elif kind == "modal-opt":
            shadow = dict(stroke_width=3, stroke_fill=(0, 0, 0)) if clear else {}
            d.text((box[0] + pad_x + indent, ty), line, font=f,
                   fill=(245, 233, 207), anchor="la", **shadow)
        else:
            shadow = dict(stroke_width=3, stroke_fill=(0, 0, 0)) if clear else {}
            d.text((W / 2, ty), line, font=f, fill=(245, 233, 207), anchor="ma", **shadow)
        ty += lh

    # --- footer + badge ---
    foot_y = H - 52
    ff = _font("sans", 24, 700)
    credit = f"Art by {c['credit']}" if c.get("credit") else "Art by —"
    for x, txt, anchor in [(39, "WTCG", "la"), (W / 2, credit, "ma")]:
        d.text((x, foot_y), txt, font=ff, fill=(232, 223, 200), anchor=anchor,
               stroke_width=2, stroke_fill=(0, 0, 0))
    badge = (str(c["power"]) if c["type"] == "S" else "+1" if c["type"] == "B" else "")
    bf = _font("sans", 36, 800)
    bw = max(74, d.textlength(badge, font=bf) + 46) if badge else 74
    bx, by = W - 31 - bw, H - 18 - 52
    d.rounded_rectangle([bx, by, bx + bw, by + 52], radius=14,
                        fill=(5, 5, 5, 235), outline=el_rgb + (255,), width=4)
    if c["type"] == "X":  # paw
        cx, cy = bx + bw / 2, by + 30
        d.ellipse([cx - 15, cy - 8, cx + 15, cy + 14], fill=_mix(elc, "#ffffff", 0.45))
        for dx, dy in [(-21, -13), (-8, -20), (6, -20), (18, -13)]:
            d.ellipse([cx + dx - 6, cy + dy - 7, cx + dx + 6, cy + dy + 7],
                      fill=_mix(elc, "#ffffff", 0.45))
    elif c["type"] == "M":  # four-point star
        cx, cy = bx + bw / 2, by + 26
        col = _mix(elc, "#ffffff", 0.45)
        d.polygon([(cx, cy - 17), (cx + 5, cy - 5), (cx + 17, cy), (cx + 5, cy + 5),
                   (cx, cy + 17), (cx - 5, cy + 5), (cx - 17, cy), (cx - 5, cy - 5)], fill=col)
    elif c["type"] == "R":  # crossed blades
        cx, cy = bx + bw / 2, by + 26
        col = _mix(elc, "#ffffff", 0.45)
        d.line([(cx - 14, cy + 14), (cx + 14, cy - 14)], fill=col, width=5)
        d.line([(cx + 14, cy + 14), (cx - 14, cy - 14)], fill=col, width=5)
        d.ellipse([cx - 4, cy - 4, cx + 4, cy + 4], fill=col)
    else:
        d.text((bx + bw / 2, by + 26), badge, font=bf,
               fill=_mix(elc, "#ffffff", 0.45), anchor="mm")
    # rarity letter, left of the badge (site footer right slot)
    d.text((bx - 16, foot_y), RARITY_LETTER.get(c["rarity"], ""), font=ff,
           fill=(232, 223, 200), anchor="ra", stroke_width=2, stroke_fill=(0, 0, 0))

    # Card silhouette: elliptical arch for Strands (site border-radius
    # 47%/31%), rounded corners otherwise. The cost drop and medal sit
    # outside the arch on the site, so keep them: redraw is overkill —
    # instead the silhouette is applied to a copy and the corner
    # elements are composited back from the unmasked render.
    mask = Image.new("L", (W, H), 0)
    md = ImageDraw.Draw(mask)
    if c.get("type") == "S":
        arch_h = int(H * 0.31)
        md.pieslice([0, 0, W, 2 * arch_h], start=180, end=360, fill=255)
        md.rectangle([0, arch_h, W, H - 18], fill=255)
        md.rounded_rectangle([0, H - 70, W, H], radius=18, fill=255,
                             corners=(False, False, True, True))
    else:
        md.rounded_rectangle([0, 0, W, H], radius=18, fill=255)
    out = img.convert("RGBA")
    out.putalpha(mask)
    corner = img.convert("RGBA")
    cmask = Image.new("L", (W, H), 0)
    cd = ImageDraw.Draw(cmask)
    cd.polygon([(62, 16), (112, 92), (62, 148), (12, 92)], fill=255)  # cost drop
    cd.ellipse([12, 52, 112, 148], fill=255)
    medal_h = (44 + len(icons) * 40) if len(icons) > 4 else 90
    cd.rounded_rectangle([mx, my, mx + mw, my + medal_h], radius=45, fill=255)  # medal
    if c.get("type") == "S":
        # only where the arch actually cut (outside silhouette)
        inv = mask.point(lambda a: 255 - a)
        cmask = Image.composite(cmask, Image.new("L", (W, H), 0), inv)
    corner.putalpha(cmask)
    out.alpha_composite(corner)
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()


async def card_png(c: dict):
    """Rendered site-style card face PNG bytes, or None to fall back."""
    key = c.get("key") or c["name"]
    if key in _card_png_cache:
        return _card_png_cache[key]
    try:
        import PIL  # noqa: F401  (Pillow, in requirements.txt)
    except Exception:
        return None
    try:
        for kind in FONT_URLS:
            await _font_bytes(kind)
        art = await _site_asset(c["art"]) if c.get("art") else None
        logo = None if art else await _site_asset("assets/logo_alpha.png")
        icons = {}
        for e in (c.get("els") or [c.get("element")]):
            if e in ELEMENT_ICONS:
                icons[e] = await _site_asset(ELEMENT_ICONS[e])
        std = await _site_asset("assets/icon_standard_unit.png") if c.get("standard") else None
        png = await asyncio.to_thread(_render_card_png, c, art, logo, icons, std)
    except Exception:
        return None
    if len(_card_png_cache) >= 64:
        _card_png_cache.clear()
    _card_png_cache[key] = png
    return png


async def send_card(send, c: dict):
    """Send one card the site way: rendered face image + embed fields.
    Falls back to the plain embed if rendering is unavailable."""
    png = await card_png(c)
    if png:
        embed = card_embed(c)
        embed.set_image(url="attachment://card.png")
        await send(embed=embed, file=discord.File(io.BytesIO(png), filename="card.png"))
    else:
        await send(embed=card_embed(c))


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
    await interaction.response.defer()
    for extra in results[:4]:  # the card + other printings of the same / similar name
        await send_card(interaction.followup.send, extra)


@tree.command(name="randomcard", description="Get a random Webbound card")
async def randomcard(interaction: discord.Interaction):
    await interaction.response.defer()
    await send_card(interaction.followup.send, random.choice(CARDS))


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



# ---------- Premium (Patreon) codes ----------

SUPPORTER_ROLE_NAME = os.getenv("SUPPORTER_ROLE_NAME", "Webbound Supporter")
PREMIUM_CLAIMS_PATH = BASE / "premium_claims.json"


def _load_premium_claims() -> dict:
    try:
        return json.loads(PREMIUM_CLAIMS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}



async def mint_codes(specs):
    """Mint one-use site codes. specs=[(type,count),...] -> [code,...] or None.
    Seeds only SHA-256 hashes via WB_ADMIN_KEY (codes.mjs entries API)."""
    admin = os.getenv("WB_ADMIN_KEY", "")
    if not admin:
        return None
    import hashlib, secrets as _secrets
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    codes = ["WB-" + "-".join("".join(_secrets.choice(alphabet) for _ in range(4)) for _ in range(3))
             for _ in specs]
    entries = [{"hash": hashlib.sha256(c.encode()).hexdigest(), "type": t, "count": n}
               for c, (t, n) in zip(codes, specs)]
    try:
        import aiohttp
        async with aiohttp.ClientSession() as session:
            async with session.post(
                SITE_URL + ".netlify/functions/codes",
                json={"action": "seed", "admin": admin, "entries": entries},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                data = await resp.json()
        if not data.get("ok"):
            return None
    except Exception:
        return None
    return codes

@tree.command(name="premium", description="Patreon supporters: get your one-use premium board colour code")
async def premium(interaction: discord.Interaction):
    member = interaction.user
    roles = getattr(member, "roles", []) or []
    if not any(r.name == SUPPORTER_ROLE_NAME for r in roles):
        await interaction.response.send_message(
            "Premium board colours are a Patreon supporter perk. "
            "Support Webbound on Patreon, make sure your Discord is linked there "
            f"so you get the **{SUPPORTER_ROLE_NAME}** role, then run /premium again.",
            ephemeral=True)
        return
    claims = _load_premium_claims()
    if str(member.id) in claims:
        await interaction.response.send_message(
            "You already claimed your premium code — it's one per supporter. "
            "If you lost your unlock (new device / cleared browser), message Ashidra.",
            ephemeral=True)
        return
    if not os.getenv("WB_ADMIN_KEY", ""):
        await interaction.response.send_message(
            "Premium codes aren't switched on yet — message Ashidra.", ephemeral=True)
        return
    codes = await mint_codes([("premium", 1), ("pack", 3)])
    if not codes:
        await interaction.response.send_message(
            "Couldn't generate your code just now — try again in a bit.", ephemeral=True)
        return
    claims[str(member.id)] = {"claimedAt": datetime.now(timezone.utc).isoformat()}
    PREMIUM_CLAIMS_PATH.write_text(json.dumps(claims, indent=2), encoding="utf-8")
    await interaction.response.send_message(
        f"✨ Your premium code: `{codes[0]}`\n"
        "Paste it in the **Skins tab** on the site to unlock the premium board colours.\n"
        f"🎴 Bonus — 3 free packs: `{codes[1]}`\n"
        "Paste that one in the **Packs tab**. Both codes are one-use and yours alone — don't share them.",
        ephemeral=True)


@tree.command(name="givepack", description="Give a member pack code(s) (admins only)")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(member="Who gets the packs", count="How many packs (default 1)")
async def givepack(interaction: discord.Interaction, member: discord.Member, count: int = 1):
    count = max(1, min(count, 50))
    codes = await mint_codes([("pack", count)])
    if not codes:
        await interaction.response.send_message(
            "Couldn't mint a pack code — is WB_ADMIN_KEY set?", ephemeral=True)
        return
    try:
        await member.send(
            f"🎴 You've been given **{count} Webbound pack{'s' if count != 1 else ''}**!\n"
            f"Your one-use code: `{codes[0]}`\n"
            "Paste it in the **Packs tab** on https://webboundtcg.netlify.app/ to claim.")
        await interaction.response.send_message(
            f"Sent {count} pack(s) to {member.mention}.", ephemeral=True)
    except discord.Forbidden:
        await interaction.response.send_message(
            f"{member.mention} has DMs closed — give them this code yourself: `{codes[0]}`",
            ephemeral=True)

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
    pack_note = ""
    if RANK_TIERS[tier_idx]["name"] in ("Webbound", "Webbound Prime"):
        grants_path = BASE / "pack_grants.json"
        try:
            grants = json.loads(grants_path.read_text(encoding="utf-8"))
        except Exception:
            grants = {}
        mine = grants.setdefault(str(member.id), [])
        if RANK_TIERS[tier_idx]["name"] not in mine:
            codes = await mint_codes([("pack", 1)])
            if codes:
                mine.append(RANK_TIERS[tier_idx]["name"])
                grants_path.write_text(json.dumps(grants, indent=2), encoding="utf-8")
                pack_note = (f"\n🎴 Reaching {RANK_TIERS[tier_idx]['name']} grants a free pack — "
                             f"your one-use code: `{codes[0]}` (paste in the Packs tab)")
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
    if pack_note:
        await interaction.followup.send(pack_note.strip(), ephemeral=True)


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


for cmd in (kick, ban, timeout, purge, unclaim, givepack):
    @cmd.error
    async def _mod_error(interaction: discord.Interaction, error):
        await interaction.response.send_message("You don't have permission for that.", ephemeral=True)


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN is missing — copy .env.example to .env and put your bot token there (never share it).")
    client.run(TOKEN)
