"""
Wild Rift Patch Analyzer Telegram Bot
-------------------------------------

What this bot does
- Periodically polls the official Wild Rift patch notes page for new patches.
- Parses the latest patch text and extracts champion / item changes.
- Uses a rules-based analyzer (keyword heuristics + role checks) to suggest build *archetypes* and playstyle changes.
- Sends an analysis summary to subscribers or on-demand via Telegram commands.

Why archetypes (not fixed lists)?
- Wild Rift items, rune names and meta can change; hardcoding exact builds can produce poor results.
- This bot therefore recommends stat/item *archetypes* (e.g., "Prioritize Attack Damage + Crit + Attack Speed") and gives short tactical advice.
- The code is designed so you (or I) can later add a local item DB (JSON) and a champion-role DB to make recommendations more concrete.

Files this bot creates/uses:
- subscribers.json    (list of chat IDs who want automatic alerts)
- last_patch.json     (last seen patch link + title)

Requirements (put in requirements.txt):
python-telegram-bot==13.15
requests
beautifulsoup4

Run: python3 wild_rift_patch_bot.py
Set environment variables: BOT_TOKEN (required). Optionally: PATCH_URL, CHECK_INTERVAL_SECONDS

"""

import os
import json
import re
import time
import logging
from datetime import datetime
from typing import List, Dict, Tuple

import requests
from bs4 import BeautifulSoup
from telegram import Update, ParseMode
from telegram.ext import Updater, CommandHandler, CallbackContext

# ------------------------
# Configuration (env or defaults)
# ------------------------
BOT_TOKEN = os.environ.get("BOT_TOKEN", "REPLACE_WITH_YOUR_TOKEN")
PATCH_URL = os.environ.get(
    "PATCH_URL",
    "https://wildrift.leagueoflegends.com/en-us/news/tags/patch-notes/",
)
# how often to check for new patch (in seconds)
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL_SECONDS", 60 * 60 * 3))  # 3 hours default
# who receives admin messages (optional). If set, startup messages go there (chat id integer)
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", None)

# filenames to persist state
SUBSCRIBERS_FILE = "subscribers.json"
LAST_PATCH_FILE = "last_patch.json"

# basic logging
logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# ------------------------
# Lightweight champion-role hints
# (You can expand this file or replace it with a JSON database later.)
# We keep it short and conservative to avoid suggesting incompatible builds.
# ------------------------
CHAMPION_ROLE_HINTS = {
    "ahri": ["mage"],
    "akali": ["assassin", "fighter"],
    "ashe": ["marksman"],
    "ezreal": ["marksman", "mage"],
    "jhin": ["marksman"],
    "kai'sa": ["marksman"],
    "kaisa": ["marksman"],
    "kai'sa": ["marksman"],
    "kai sa": ["marksman"],
    "seraphine": ["mage", "support"],
    "sona": ["support"],
    "nautilus": ["tank"],
    "lee sin": ["fighter", "assassin"],
    "garen": ["fighter", "tank"],
    "vayne": ["marksman"],
    "yasuo": ["fighter"],
    "zed": ["assassin"],
    "vi": ["fighter"],
    "lux": ["mage", "support"],
    "miss fortune": ["marksman"],
    "mordekaiser": ["fighter", "tank"],
    "gragas": ["fighter", "mage", "support"],
}

# ------------------------
# Heuristic keyword -> stat mapping
# ------------------------
KEYWORD_TO_ARCHETYPE = [
    (re.compile(r"\b(ability power|ap|ap scaling|ap ratio|ability power scaling)\b", re.I), ["AP"]),
    (re.compile(r"\b(attack damage|ad|ad scaling|ad ratio|attack-damage)\b", re.I), ["AD"]),
    (re.compile(r"\b(attack speed|atk speed|attackspeed)\b", re.I), ["Attack Speed"]),
    (re.compile(r"\b(crit|critical strike|critical damage)\b", re.I), ["Crit"]),
    (re.compile(r"\b(cooldown reduction|cdr|ability haste|cooldown)\b", re.I), ["Ability Haste / CDR"]),
    (re.compile(r"\b(armor penetration|armor pen|lethality|armor reduction)\b", re.I), ["Armor Penetration / Lethality"]),
    (re.compile(r"\b(magic penetration|magic pen|mpen|magic resist penetration)\b", re.I), ["Magic Penetration"]),
    (re.compile(r"\b(on-hit|on hit|on-hit effects)\b", re.I), ["On-Hit"]),
    (re.compile(r"\b(shield|shield amount|shielding)\b", re.I), ["Shield / Sustain (Support/Tank)"]),
    (re.compile(r"\b(health|hp|max health|bonus health)\b", re.I), ["Tankiness / Health"]),
]

# ------------------------
# Utility functions to persist state
# ------------------------

def safe_load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def safe_save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


# ------------------------
# Scraping helpers
# ------------------------

def fetch_page(url: str, timeout: int = 15) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; WildRiftPatchBot/1.0; +https://t.me/YourBot)"
    }
    r = requests.get(url, headers=headers, timeout=timeout)
    r.raise_for_status()
    return r.text


def find_latest_patch_link(landing_html: str, base_url: str = "https://wildrift.leagueoflegends.com") -> Tuple[str, str]:
    """
    Conservative search for a patch notes link and title on the official tags page.
    Returns (title, url) or (None, None).
    """
    soup = BeautifulSoup(landing_html, "html.parser")

    # Strategy: find anchors that mention "patch" and/or "patch notes" in their text or href.
    anchors = soup.find_all("a", href=True)
    candidates = []
    for a in anchors:
        href = a["href"]
        txt = (a.text or "").strip()
        if "patch" in href.lower() or "patch" in txt.lower() or "patch-notes" in href.lower():
            # normalize URL
            if href.startswith("/"):
                full = base_url.rstrip("/") + href
            elif href.startswith("http"):
                full = href
            else:
                full = base_url.rstrip("/") + "/" + href
            candidates.append((txt, full))

    # Deduplicate while preserving order
    seen = set()
    dedup = []
    for txt, full in candidates:
        if full in seen:
            continue
        seen.add(full)
        if txt == "":
            # try to extract a title from the URL
            txt = full.split("/")[-1].replace("-", " ")
        dedup.append((txt, full))

    if dedup:
        # prefer the first candidate (page usually lists newest first)
        title, url = dedup[0]
        return title.strip(), url
    return None, None


def extract_patch_text(patch_html: str) -> str:
    """Attempt to extract the human-readable patch text from a patch page HTML."""
    soup = BeautifulSoup(patch_html, "html.parser")

    # Look for <article> first
    article = soup.find("article")
    if article:
        txt = article.get_text(separator="\n").strip()
        if len(txt) > 100:
            return txt

    # Otherwise look for large content containers
    selectors = [
        "div[class*='content']",
        "div[class*='article']",
        "div[class*='main']",
        "div[id*='content']",
    ]
    for sel in selectors:
        node = soup.select_one(sel)
        if node:
            txt = node.get_text(separator="\n").strip()
            if len(txt) > 100:
                return txt

    # Fallback: whole page text
    return soup.get_text(separator="\n").strip()


# ------------------------
# Parsing + analysis
# ------------------------

def split_into_sections(text: str) -> Dict[str, str]:
    """
    Heuristic: split text into sections that look like "ChampionName - description" or
    "ChampionName:\n  - change 1\n  - change 2".

    Returns a dict champion_name -> extracted description text (not perfect, but useful).
    """
    sections = {}

    # Normalize dashes to a single character
    text = text.replace("—", "-").replace("–", "-")

    # split by lines and scan for lines that look like a new header (Champion - )
    lines = [l.strip() for l in text.splitlines() if l.strip()]

    current = None
    buffer = []

    header_pattern = re.compile(r"^([A-Z][A-Za-z'\. ]{1,30})\s*[-:\u2014]\s*(.*)$")

    for line in lines:
        m = header_pattern.match(line)
        if m:
            # store previous
            if current and buffer:
                sections[current] = "\n".join(buffer)
            name = m.group(1).strip()
            rest = m.group(2).strip()
            current = name
            buffer = [rest] if rest else []
        else:
            # if no header and we haven't set current, try to detect a top section name like "Champion Balances"
            if not current:
                # detect short all-caps headers like "CHAMPION BALANCES" or typical section names
                if len(line) < 40 and line.upper() == line and any(w in line.lower() for w in ["champion", "balance", "items", "items"]):
                    current = line
                    buffer = []
                    continue
                else:
                    # just continue scanning until we find a header
                    continue
            buffer.append(line)

    if current and buffer:
        sections[current] = "\n".join(buffer)

    return sections


def analyze_change_text(text: str) -> Tuple[List[str], float, List[str]]:
    """
    Given a change text, return (recommended_archetypes, confidence_score, reasons)
    - archetypes: list like ["AD", "Crit"]
    - confidence_score: 0.0..1.0
    - reasons: short list explaining why
    """
    archetypes = []
    reasons = []
    score = 0

    lowered = text.lower()

    # keyword heuristics
    for pattern, arch_list in KEYWORD_TO_ARCHETYPE:
        if pattern.search(text):
            for a in arch_list:
                if a not in archetypes:
                    archetypes.append(a)
            reasons.append(f"Matched keyword pattern: {pattern.pattern}")
            score += 1

    # sentence-level signals
    if re.search(r"\b(increased|buff|buffed|buffing|strengthened|boost)\b", lowered):
        reasons.append("Detected `buff` wording")
        score += 0.5
    if re.search(r"\b(decreased|nerf|nerfed|nerfing|reduced|weakened)\b", lowered):
        reasons.append("Detected `nerf` wording")
        score += 0.5

    # numerical signals: large percent/number changes give more confidence
    if re.search(r"\b(\+|increase|decrease)\s*\d{1,3}%\b", text):
        reasons.append("Detected a numeric percent change")
        score += 0.5

    # if no archetype extracted, attempt role inference
    if not archetypes:
        # if the text mentions words like "marksman" or "mage" etc
        if re.search(r"\b(marksman|adc|ad carry|bot lane)\b", lowered):
            archetypes.append("AD / Crit / Attack Speed")
            reasons.append("Found role hint: marksman/ADC")
            score += 0.6
        elif re.search(r"\b(mage|apc|ability power)\b", lowered):
            archetypes.append("AP / Magic Pen")
            reasons.append("Found role hint: mage")
            score += 0.6

    # Normalize confidence to 0..1 (cap at 1)
    confidence = min(1.0, score / 3.0)

    return archetypes, confidence, reasons


def build_suggestions_from_section(champion_name: str, section_text: str) -> Dict:
    """
    Build a suggestion dictionary for the champion based on the change text.
    The suggestion includes:
      - champion name
      - role hints (if available)
      - recommended archetype(s)
      - confidence score
      - short actionable advice (rune/playstyle/item archetype)
    """
    name_key = champion_name.lower()
    role_hints = CHAMPION_ROLE_HINTS.get(name_key, [])

    archetypes, conf, reasons = analyze_change_text(section_text)

    # Post-process: if role hint exists, make archetypes compatible
    if role_hints and archetypes:
        # simple filter: if champion is tank but archetype suggests "Crit", reduce confidence
        if "tank" in role_hints:
            archetypes = [a for a in archetypes if "Tank" in a or "Health" in a or "Shield" in a]
            if not archetypes:
                # fallback to conservative: tankiness
                archetypes = ["Tankiness / Health / Armor / MR"]
                conf = min(1.0, conf + 0.2)
    elif role_hints and not archetypes:
        # propose defaults by role
        r = role_hints[0]
        if r in ["marksman"]:
            archetypes = ["AD", "Crit", "Attack Speed"]
        elif r in ["mage"]:
            archetypes = ["AP", "Magic Pen", "Ability Haste"]
        elif r in ["assassin"]:
            archetypes = ["AD / Lethality", "Burst"]
        elif r in ["tank"]:
            archetypes = ["Health", "Armor", "MR"]
        conf = min(1.0, conf + 0.4)

    # Create short tactical advice
    advice = []
    if any("AD" in a for a in archetypes):
        advice.append("Favor Attack Damage/AD-scaling items and early skirmish aggression when the champion gets AD scaling buffs.")
    if any("AP" in a for a in archetypes):
        advice.append("Favor Ability Power items and magic penetration; abuse roams and burst windows.")
    if any("Attack Speed" in a for a in archetypes):
        advice.append("Attack Speed increases -> consider replacing heavy burst items with attack-speed/crit for sustained DPS.")
    if any("Crit" in a for a in archetypes):
        advice.append("Crit increases -> include crit items and prioritize farming to reach item power spikes.")
    if any("Ability Haste" in a for a in archetypes) or re.search(r"cooldown", section_text, re.I):
        advice.append("Ability Haste/CDR buffs -> look for play patterns that rely on more frequent ability usage (more all-ins).")
    if any("Armor Penetration" in a or "Lethality" in a for a in archetypes):
        advice.append("Armor pen/lethality -> target squishies; swap to penetration/assassin options.")
    if not advice:
        advice.append("No high-confidence tactical change detected; consider focusing on the stated numeric/stat changes in the patch notes.")

    suggestion = {
        "champion": champion_name,
        "role_hints": role_hints,
        "archetypes": archetypes,
        "confidence": round(conf, 2),
        "reasons": reasons,
        "advice": advice,
    }
    return suggestion


# ------------------------
# High-level orchestration
# ------------------------

def analyze_patch_and_generate_report(patch_title: str, patch_url: str) -> Dict:
    """Fetch the patch page, parse and analyze, and return a structured report."""
    logger.info("Fetching patch page: %s", patch_url)
    html = fetch_page(patch_url)
    page_text = extract_patch_text(html)

    # Parse sections heuristically
    sections = split_into_sections(page_text)

    # We'll analyze the top N sections that look like champion names or 'Champion Balances'
    report = {
        "patch_title": patch_title,
        "patch_url": patch_url,
        "timestamp": datetime.utcnow().isoformat() + "Z",
        "summary_sections_count": len(sections),
        "suggestions": [],
    }

    # Sort sections: prefer ones whose keys are short (likely champion names) or contain 'champion'
    prioritized = sorted(
        sections.items(),
        key=lambda kv: (0 if "champion" in kv[0].lower() else 1, len(kv[0]))
    )

    count = 0
    for header, body in prioritized:
        if count >= 12:
            break
        # filter out big sections that aren't champion entries
        if len(header) > 80:
            continue

        # produce suggestion
        suggestion = build_suggestions_from_section(header, body)
        # only include if we have some archetypes or reasonable confidence
        if suggestion["archetypes"] and suggestion["confidence"] >= 0.15:
            report["suggestions"].append(suggestion)
            count += 1

    # If we found nothing specific, produce a fallback: analyze whole text to find top keywords
    if not report["suggestions"]:
        archetypes, conf, reasons = analyze_change_text(page_text)
        report["suggestions"].append({
            "champion": "(general patch effects)",
            "role_hints": [],
            "archetypes": archetypes or ["General: read patch notes for specific numbers"],
            "confidence": round(conf, 2),
            "reasons": reasons,
            "advice": ["No champion-specific lines detected with high confidence. Read the Champions/Items section manually."],
        })

    return report


# ------------------------
# Telegram command handlers
# ------------------------

def start_command(update: Update, context: CallbackContext):
    update.message.reply_text(
        "Hello! I'm the Wild Rift Patch Analyzer Bot.\nUse /updates to fetch the latest patch and /analyze to analyze it.\nUse /subscribe to receive automatic patch alerts."
    )


def updates_command(update: Update, context: CallbackContext):
    try:
        page = fetch_page(PATCH_URL)
        title, url = find_latest_patch_link(page)
        if title and url:
            update.message.reply_text(f"Latest Patch: *{title}*\n{url}", parse_mode=ParseMode.MARKDOWN)
        else:
            update.message.reply_text("Couldn't find the latest patch on the landing page.")
    except Exception as e:
        logger.exception("Error in updates_command")
        update.message.reply_text(f"Error fetching patch landing page: {e}")


def analyze_command(update: Update, context: CallbackContext):
    """Fetch latest patch and send an analysis summary."""
    chat_id = update.effective_chat.id
    try:
        page = fetch_page(PATCH_URL)
        title, url = find_latest_patch_link(page)
        if not (title and url):
            update.message.reply_text("Couldn't find a patch link on the landing page.")
            return

        report = analyze_patch_and_generate_report(title, url)

        msg = f"*Patch Analysis:* {report['patch_title']}\n{report['patch_url']}\n\n"
        for s in report["suggestions"][:6]:
            msg += f"*{s['champion']}* (confidence: {s['confidence']})\n"
            if s["role_hints"]:
                msg += f"Role hint: {', '.join(s['role_hints'])}\n"
            msg += f"Archetypes: {', '.join(s['archetypes'])}\n"
            msg += "Advice:\n"
            for a in s["advice"][:3]:
                msg += f" - {a}\n"
            msg += "\n"

        msg += "_Tip: this bot uses heuristics. Confidence <0.4 means double-check the patch numbers before changing your final build._"
        update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)

    except Exception as e:
        logger.exception("Error in analyze_command")
        update.message.reply_text(f"Error analyzing patch: {e}")


def analyze_url_command(update: Update, context: CallbackContext):
    """Analyze a user-provided patch URL: /analyze_url <url>"""
    if not context.args:
        update.message.reply_text("Usage: /analyze_url <url>")
        return
    url = context.args[0]
    try:
        html = fetch_page(url)
        title = url
        report = analyze_patch_and_generate_report(title, url)
        msg = f"*Patch Analysis:* {report['patch_title']}\n{report['patch_url']}\n\n"
        for s in report["suggestions"][:8]:
            msg += f"*{s['champion']}* (confidence: {s['confidence']})\n"
            if s["role_hints"]:
                msg += f"Role hint: {', '.join(s['role_hints'])}\n"
            msg += f"Archetypes: {', '.join(s['archetypes'])}\n"
            msg += "Advice:\n"
            for a in s["advice"][:3]:
                msg += f" - {a}\n"
            msg += "\n"
        update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)
    except Exception as e:
        logger.exception("Error in analyze_url_command")
        update.message.reply_text(f"Error fetching / analyzing URL: {e}")


def subscribe_command(update: Update, context: CallbackContext):
    chat_id = str(update.effective_chat.id)
    subs = safe_load_json(SUBSCRIBERS_FILE, [])
    if chat_id in subs:
        update.message.reply_text("You are already subscribed to patch alerts.")
        return
    subs.append(chat_id)
    safe_save_json(SUBSCRIBERS_FILE, subs)
    update.message.reply_text("Subscribed! I will DM this chat when a new patch arrives.")


def unsubscribe_command(update: Update, context: CallbackContext):
    chat_id = str(update.effective_chat.id)
    subs = safe_load_json(SUBSCRIBERS_FILE, [])
    if chat_id not in subs:
        update.message.reply_text("You are not subscribed.")
        return
    subs = [c for c in subs if c != chat_id]
    safe_save_json(SUBSCRIBERS_FILE, subs)
    update.message.reply_text("Unsubscribed from patch alerts.")


# ------------------------
# Periodic check job: find new patch and notify subscribers
# ------------------------

def check_for_new_patch(context: CallbackContext):
    logger.info("Running scheduled check for new patches...")
    try:
        page = fetch_page(PATCH_URL)
        title, url = find_latest_patch_link(page)
        if not (title and url):
            logger.warning("No patch link found during scheduled check.")
            return

        last = safe_load_json(LAST_PATCH_FILE, {})
        last_url = last.get("url")
        if last_url == url:
            logger.info("No new patch detected.")
            return

        # New patch found
        report = analyze_patch_and_generate_report(title, url)

        # save last seen
        safe_save_json(LAST_PATCH_FILE, {"title": title, "url": url, "checked_at": datetime.utcnow().isoformat()})

        # build message
        msg = f"*New Wild Rift Patch:* {title}\n{url}\n\n"
        for s in report["suggestions"][:6]:
            msg += f"*{s['champion']}* (confidence: {s['confidence']})\n"
            msg += f"Archetypes: {', '.join(s['archetypes'])}\n"
            for a in s["advice"][:2]:
                msg += f" - {a}\n"
            msg += "\n"

        # send to admin if set
        if ADMIN_CHAT_ID:
            try:
                context.bot.send_message(chat_id=int(ADMIN_CHAT_ID), text="[AUTONOTIFY] New patch detected. Sending summary...")
            except Exception:
                logger.exception("Failed to notify admin")

        # send to subscribers
        subs = safe_load_json(SUBSCRIBERS_FILE, [])
        for chat in subs:
            try:
                context.bot.send_message(chat_id=int(chat), text=msg, parse_mode=ParseMode.MARKDOWN)
            except Exception:
                logger.exception("Failed sending patch summary to subscriber %s", chat)

    except Exception:
        logger.exception("Exception while checking for new patch")


# ------------------------
# Main
# ------------------------

def main():
    if BOT_TOKEN == "REPLACE_WITH_YOUR_TOKEN":
        logger.error("You must set BOT_TOKEN environment variable before running the bot.")
        return

    updater = Updater(BOT_TOKEN, use_context=True)
    dp = updater.dispatcher

    # commands
    dp.add_handler(CommandHandler("start", start_command))
    dp.add_handler(CommandHandler("updates", updates_command))
    dp.add_handler(CommandHandler("analyze", analyze_command))
    dp.add_handler(CommandHandler("analyze_url", analyze_url_command, pass_args=True))
    dp.add_handler(CommandHandler("subscribe", subscribe_command))
    dp.add_handler(CommandHandler("unsubscribe", unsubscribe_command))

    # schedule periodic checks
    job_queue = updater.job_queue
    job_queue.run_repeating(check_for_new_patch, interval=CHECK_INTERVAL, first=10)

    # Ensure state files exist
    safe_load_json(SUBSCRIBERS_FILE, [])
    safe_load_json(LAST_PATCH_FILE, {})

    logger.info("Starting bot polling...")
    updater.start_polling()

    # Optionally, ping admin
    if ADMIN_CHAT_ID:
        try:
            updater.bot.send_message(chat_id=int(ADMIN_CHAT_ID), text="Wild Rift Patch Analyzer Bot started and scheduling checks.")
        except Exception:
            logger.exception("Failed to send startup message to admin")

    updater.idle()


if __name__ == "__main__":
    main()
