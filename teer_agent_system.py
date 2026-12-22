import os
import re
import json
import logging
from datetime import datetime
from typing import Optional, Dict

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("teer_agents")

# --- Config ---
WP_URL = os.getenv("WP_URL", "").rstrip("/")
WP_USER = os.getenv("WP_USER", "")
WP_APP_PASSWORD = os.getenv("WP_APP_PASSWORD", "")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID", "")

CF_ZONE_ID = os.getenv("CF_ZONE_ID", "")
CF_API_TOKEN = os.getenv("CF_API_TOKEN", "")

DRY_RUN = os.getenv("DRY_RUN", "true").lower() == "true"
SOURCE_URL_PRIMARY = os.getenv("SOURCE_URL_PRIMARY", "https://shillongteerground.com/")
STATE_FILE = "teer_state.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; TeerResultAgent/1.0)"
}


# ============================================================
# AGENT 1: Fetcher & Verifier Agent
# ============================================================
def fetch_results_from_source(url: str) -> Dict[str, Optional[str]]:
    """
    Fetches today's FR/SR result from the configured HTML page.
    Update the CSS selector/regex if your primary source changes layout.
    """
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        resp.raise_for_status()
    except Exception as e:
        log.error(f"[Fetcher] Failed to reach {url}: {e}")
        return {"fr": None, "sr": None}

    soup = BeautifulSoup(resp.text, "html.parser")
    text = soup.get_text(" ", strip=True)

    # Generic pattern matcher for FR / SR 2-digit numbers (adjust to match your exact source table)
    fr_match = re.search(r"F/R\s*\([^)]*\)\s*[:\-]?\s*(\d{2})\b", text, re.IGNORECASE)
    sr_match = re.search(r"S/R\s*\([^)]*\)\s*[:\-]?\s*(\d{2})\b", text, re.IGNORECASE)

    fr = fr_match.group(1) if fr_match else None
    sr = sr_match.group(1) if sr_match else None

    return {"fr": fr, "sr": sr}


def load_state() -> Dict:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state: Dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


# ============================================================
# AGENT 2: WordPress Publishing & SEO Agent
# ============================================================
def build_post_html(date_str: str, fr: Optional[str], sr: Optional[str]) -> str:
    fr_display = fr if fr else "Waiting..."
    sr_display = sr if sr else "Waiting..."
    return f"""
<p>Here are today's latest <strong>Shillong Teer Result</strong> updates for <strong>{date_str}</strong>. This page updates automatically as soon as First Round (FR) and Second Round (SR) results are announced.</p>
<table style="width:100%; border-collapse:collapse; text-align:center; font-size:18px;" border="1" cellpadding="10">
  <thead>
    <tr>
      <th>Round</th>
      <th>Result</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td><strong>First Round (FR)</strong></td>
      <td><strong>{fr_display}</strong></td>
    </tr>
    <tr>
      <td><strong>Second Round (SR)</strong></td>
      <td><strong>{sr_display}</strong></td>
    </tr>
  </tbody>
</table>
<p><small><em>Disclaimer: Results are posted for informational purposes only. Please verify with authorized counters.</em></small></p>
""".strip()


def upsert_wordpress_post(date_str: str, slug: str, fr: Optional[str], sr: Optional[str]) -> Optional[str]:
    title = f"Shillong Teer Result Today {date_str} (FR & SR)"
    content = build_post_html(date_str, fr, sr)

    if DRY_RUN:
        log.info(f"[WP Agent][DRY_RUN] Would upsert post '{title}' (slug={slug}) -> FR={fr}, SR={sr}")
        return f"{WP_URL}/{slug}/"

    if not (WP_URL and WP_USER and WP_APP_PASSWORD):
        log.error("[WP Agent] Missing WP_URL, WP_USER, or WP_APP_PASSWORD in .env")
        return None

    auth = (WP_USER, WP_APP_PASSWORD)
    api_base = f"{WP_URL}/wp-json/wp/v2/posts"

    # Check if today's post already exists
    search_resp = requests.get(api_base, params={"slug": slug, "status": "any"}, auth=auth, timeout=15)
    search_resp.raise_for_status()
    existing = search_resp.json()

    payload = {
        "title": title,
        "slug": slug,
        "content": content,
        "status": "publish",
    }

    if existing:
        post_id = existing[0]["id"]
        resp = requests.post(f"{api_base}/{post_id}", json=payload, auth=auth, timeout=15)
        action = "Updated"
    else:
        resp = requests.post(api_base, json=payload, auth=auth, timeout=15)
        action = "Created"

    resp.raise_for_status()
    post_url = resp.json().get("link")
    log.info(f"[WP Agent] {action} post: {post_url}")
    return post_url


# ============================================================
# AGENT 3: Cloudflare Cache Purge & Telegram Distribution Agent
# ============================================================
def purge_cloudflare_urls(urls: list) -> None:
    if DRY_RUN:
        log.info(f"[Cloudflare Agent][DRY_RUN] Would purge URLs: {urls}")
        return

    if not (CF_ZONE_ID and CF_API_TOKEN):
        log.info("[Cloudflare Agent] Skipping cache purge (CF credentials not set).")
        return

    endpoint = f"https://api.cloudflare.com/client/v4/zones/{CF_ZONE_ID}/purge_cache"
    headers = {
        "Authorization": f"Bearer {CF_API_TOKEN}",
        "Content-Type": "application/json",
    }
    resp = requests.post(endpoint, headers=headers, json={"files": urls}, timeout=15)
    if resp.ok and resp.json().get("success"):
        log.info(f"[Cloudflare Agent] Purged cache for: {urls}")
    else:
        log.error(f"[Cloudflare Agent] Purge failed: {resp.text}")


def send_telegram_alert(date_str: str, fr: Optional[str], sr: Optional[str], post_url: str) -> None:
    fr_display = fr if fr else "Waiting..."
    sr_display = sr if sr else "Waiting..."
    message = (
        f"🎯 *Shillong Teer Result — {date_str}*\n\n"
        f"• *FR:* `{fr_display}`\n"
        f"• *SR:* `{sr_display}`\n\n"
        f"🔗 Full details: {post_url}"
    )

    if DRY_RUN:
        log.info(f"[Telegram Agent][DRY_RUN] Would send:\n{message}")
        return

    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHANNEL_ID):
        log.info("[Telegram Agent] Skipping alert (Telegram credentials not set).")
        return

    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHANNEL_ID,
        "text": message,
        "parse_mode": "Markdown",
    }
    resp = requests.post(api_url, json=payload, timeout=15)
    if resp.ok:
        log.info("[Telegram Agent] Alert sent successfully.")
    else:
        log.error(f"[Telegram Agent] Failed to send alert: {resp.text}")


# ============================================================
# ORCHESTRATOR
# ============================================================
def run_once() -> None:
    now = datetime.now()
    date_str = now.strftime("%d %B %Y")   # e.g., 22 December 2026
    slug = f"shillong-teer-result-{now.strftime('%d-%m-%Y')}"

    log.info(f"Running Shillong Teer agents for {date_str} (DRY_RUN={DRY_RUN})")

    results = fetch_results_from_source(SOURCE_URL_PRIMARY)
    fr, sr = results["fr"], results["sr"]

    if not fr and not sr:
        log.info("No FR/SR results detected yet. Exiting.")
        return

    state = load_state()
    today_key = now.strftime("%Y-%m-%d")
    prev = state.get(today_key, {})

    # Only publish & notify when something actually changed
    if prev.get("fr") == fr and prev.get("sr") == sr:
        log.info(f"No new changes since last run (FR={fr}, SR={sr}). Exiting.")
        return

    post_url = upsert_wordpress_post(date_str, slug, fr, sr)
    if post_url:
        purge_cloudflare_urls([f"{WP_URL}/", post_url])
        send_telegram_alert(date_str, fr, sr, post_url)

        state[today_key] = {"fr": fr, "sr": sr, "updated_at": now.isoformat()}
        save_state(state)
        log.info("All agents completed successfully.")


if __name__ == "__main__":
    run_once()
