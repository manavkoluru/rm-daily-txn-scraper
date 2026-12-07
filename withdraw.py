"""
Weekly automated withdrawal script for richmakers.space.
Runs every Saturday at 08:00 IST via GitHub Actions.

For each account:
  1. Logs in via Playwright
  2. Navigates directly to the withdrawal page
  3. Reads current balance
  4. Skips if floor(balance) < MIN_WITHDRAWAL_USD (default $10)
  5. Submits withdrawal of floor(balance) to the shared wallet address
  6. Captures exact UI message (alert/toast) as the result reason
  7. Sends per-bot Telegram summary with all details + INR totals

Usage:
    python withdraw.py                   # run all accounts
    python withdraw.py --dry-run         # preview amounts, no form submission
    python withdraw.py --account R523341 # single account only
"""

import argparse
import json
import math
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta

import requests

from main import fetch_activation_history
from rate_rules import resolve_is_91
from shared_split import earliest_activation_date, load_shared_accounts, split_status, weekly_split

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

# ── Config ────────────────────────────────────────────────────────────────────

WALLET_ADDRESS      = "0x6E8fD80B07BE01FD47bf3b2d47B8048e65c4A698"
LOGIN_URL           = os.getenv("RM_LOGIN_URL", "https://app.richmakers.space")
WITHDRAWAL_URL      = "https://app.richmakers.space/member/71363674754d5373/71376131744d4f716d7136586e77253344253344"
PERSONAL_INFO_URL   = "https://app.richmakers.space/member/70724b7875394773/70724b347264476365715761644b79576f3559253344"
WALLET_SETTINGS_URL = "https://app.richmakers.space/member/6c62436b7539536d7251253344253344/6f636152767336656f714f62"
SHARED_PASSWORD     = os.getenv("RM_PASSWORD", "")
MIN_WITHDRAWAL_USD  = 10    # skip if floor(balance) < this
MAX_WITHDRAWAL_USD  = 1000  # cap single withdrawal at this amount

_BASE = os.path.dirname(os.path.abspath(__file__))

W = 64   # console width


# ── INR conversion (mirrors main.py) ─────────────────────────────────────────

def load_rate_91_set() -> set:
    path = os.path.join(_BASE, "user_rate_mapping.json")
    with open(path) as f:
        data = json.load(f)
    return set(data.get("rate_91", []))


def returns_inr(usd: float, is_91: bool) -> float:
    """E-wallet withdrawals use the returns rate (7% tax deducted)."""
    return round(usd * (91 if is_91 else 97) * 0.93, 2)


def ordinal_day(day: int) -> str:
    suffix = "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


# ── Shared account split (see shared_accounts.json) ──────────────────────────

def effective_usd(r: dict) -> float:
    """Amount this result adds to its own group's total (owner share for shared accounts)."""
    return r["shared"]["owner_usd"] if "shared" in r else r["amount"]


def shared_split_text(r: dict) -> str:
    """Owner-group (Manav) lines for a shared account withdrawal."""
    sh = r["shared"]
    cfg = sh["cfg"]
    lines = [f"     🤝 Shared with Ranjitha — total investment ${cfg['total_investment_usd']:,}"]
    if sh["active"]:
        lines.append(
            f"     Ranjitha share: *${sh['ranj_usd']:,}* (₹{cfg['weekly_share_inr']:,}) · "
            f"Manav share: *${sh['owner_usd']:,}* (₹{returns_inr(sh['owner_usd'], r['is_91']):,.2f})"
        )
    else:
        lines.append(f"     Ranjitha share ended after {cfg['split_days']} days — full amount to Manav")
    if r["amount"] < cfg["withdraw_alert_below_usd"]:
        lines.append(
            f"     ⚠️ Withdrawal ${r['amount']} is below ${cfg['withdraw_alert_below_usd']} "
            f"(Manav portion below ${cfg['manav_alert_below_usd']})"
        )
    return "\n".join(lines)


def ranjitha_shared_text(r: dict) -> str:
    """Ranjitha-group line for a shared account withdrawal."""
    name = f"{r['display_name']} ({r['username']})"
    if "shared" not in r:
        return f"  ⏭  *{name}* _(shared)_\n     Reason: {r['reason']}"
    sh = r["shared"]
    cfg = sh["cfg"]
    rate = "@91rs" if r["is_91"] else "@97rs"
    lines = [
        f"  🤝 *{name}* _{rate} (shared)_",
        f"     Total investment: ${cfg['total_investment_usd']:,} · Your share: ${cfg['split_share_usd']:,}",
    ]
    if sh["active"]:
        lines.append(
            f"     Weekly share: *${sh['ranj_usd']:,}* (₹{cfg['weekly_share_inr']:,}) — added to total"
        )
    else:
        lines.append(f"     Share ended after {cfg['split_days']} days")
    return "\n".join(lines)


# ── JSON loaders ─────────────────────────────────────────────────────────────

def _load(filename) -> dict:
    path = os.path.join(_BASE, filename)
    with open(path) as f:
        raw = json.load(f)
    return {k: v for k, v in raw.items() if not k.startswith("_")}


def get_all_accounts(mapping: dict) -> list[str]:
    seen, accounts = set(), []
    for ids in mapping.values():
        for uid in ids:
            if uid not in seen:
                seen.add(uid)
                accounts.append(uid)
    return accounts


# ── Telegram ──────────────────────────────────────────────────────────────────

def chunk_message(message: str, max_length: int = 4096) -> list[str]:
    """Splits a message into chunks at \n\n boundaries to respect Telegram's character limit."""
    if len(message) <= max_length:
        return [message]

    chunks = []
    current_chunk = ""

    for paragraph in message.split("\n\n"):
        if len(current_chunk) + len(paragraph) + 2 <= max_length:
            current_chunk += paragraph + "\n\n"
        else:
            if current_chunk:
                chunks.append(current_chunk.rstrip("\n"))
            current_chunk = paragraph + "\n\n"

    if current_chunk:
        chunks.append(current_chunk.rstrip("\n"))

    return chunks if chunks else [message]


def send_to_bot(bot_name: str, bot_config: dict, message: str) -> None:
    cfg = bot_config.get(bot_name)
    if not cfg:
        return
    token   = os.getenv(cfg["token_env"])
    chat_id = os.getenv(cfg["chat_id_env"])
    if not token or not chat_id:
        if cfg.get("exclusive"):
            print(f"  [ERROR] Missing credentials for '{bot_name}' — cannot deliver exclusive report")
            return
        if bot_name != "rm_daily_txns_others_bot":
            send_to_bot("rm_daily_txns_others_bot", bot_config, message)
        else:
            print(f"  [ERROR] No credentials for others_bot — cannot deliver message")
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"

    # Split into chunks if needed
    chunks = chunk_message(message)
    for i, chunk in enumerate(chunks):
        chunk_info = f" (part {i+1}/{len(chunks)})" if len(chunks) > 1 else ""
        try:
            res = requests.post(
                url,
                json={"chat_id": chat_id, "text": chunk, "parse_mode": "Markdown"},
                timeout=10,
            )
            res.raise_for_status()
            print(f"  [OK] Telegram → {bot_name}{chunk_info}")
        except Exception as e:
            print(f"  [ERROR] Telegram {bot_name}{chunk_info}: {e}")


# ── Browser helpers ───────────────────────────────────────────────────────────

def dismiss_modal(page) -> None:
    """Force-removes the Bootstrap image modal and backdrop via JS."""
    page.evaluate("""
        const m = document.getElementById('imageModal');
        if (m) { m.classList.remove('show'); m.style.display = 'none'; }
        document.querySelectorAll('.modal-backdrop').forEach(el => el.remove());
        document.body.classList.remove('modal-open');
        document.body.style.overflow = '';
    """)


def fetch_account_name(page) -> str:
    """Fetches account name from Personal Information section."""
    try:
        page.goto(PERSONAL_INFO_URL)
        page.wait_for_load_state("domcontentloaded", timeout=10_000)
        html = page.content()
        soup = BeautifulSoup(html, "html.parser")

        # Look for "Your Personal Information" section and "Your Name" attribute
        sections = soup.find_all(["div", "section"])
        for section in sections:
            section_text = section.get_text().lower()
            if "your personal information" in section_text:
                # Find "Your Name" in this section
                rows = section.find_all(["tr", "div"])
                for row in rows:
                    row_text = row.get_text()
                    if "your name" in row_text.lower():
                        # Extract name from the next element or same row
                        cells = row.find_all(["td", "span", "p"])
                        for cell in cells:
                            cell_text = cell.get_text(strip=True)
                            if cell_text and "your name" not in cell_text.lower():
                                return cell_text
        return ""
    except Exception as e:
        return ""


def read_ui_alerts(page) -> str:
    """
    Reads all visible alert / toast / notification text from the page.
    Returns the combined text, or '' if none found.
    """
    try:
        text = page.evaluate("""
            () => {
                const selectors = [
                    '.alert', '.toast', '[class*="alert"]', '[class*="toast"]',
                    '[class*="notification"]', '[class*="swal"]',
                    '.text-danger', '.text-success', '.text-warning'
                ];
                const seen = new Set();
                const msgs = [];
                for (const sel of selectors) {
                    for (const el of document.querySelectorAll(sel)) {
                        const t = el.innerText.trim();
                        if (t && !seen.has(t)) { seen.add(t); msgs.push(t); }
                    }
                }
                return msgs.join(' | ');
            }
        """)
        return (text or "").strip()
    except Exception:
        return ""


def update_wallet_address(page) -> bool:
    """
    Updates the wallet address in Profile Settings → Withdraw Details.
    Called when "Please update Crypto Wallet Address" error is encountered.
    Returns True if update successful, False otherwise.
    """
    try:
        print("Updating wallet address... ", end="", flush=True)
        page.goto(WALLET_SETTINGS_URL)
        page.wait_for_load_state("domcontentloaded", timeout=10_000)
        time.sleep(1)

        # Find and fill the USDT BEP-20 field (name="usdt_address", id="input49")
        try:
            page.wait_for_selector("input[name='usdt_address']", timeout=5_000)
        except:
            # Try alternative selectors
            page.wait_for_selector("#input49, input[placeholder*='USDT']", timeout=5_000)

        # Fill the field with the wallet address
        page.fill("input[name='usdt_address']", WALLET_ADDRESS)
        time.sleep(0.5)

        # Look for save button and click it
        try:
            page.click("button[type='submit']:has-text('Save'), button:has-text('Update'), button:has-text('Confirm')")
            time.sleep(2)
        except:
            # Try to find any submit button
            page.click("button[type='submit']")
            time.sleep(2)

        # Check for success message
        success_msg = read_ui_alerts(page)
        if "success" in success_msg.lower() or "updated" in success_msg.lower():
            print("✅ Success")
            return True
        else:
            print("⚠️  Updated (no confirmation)")
            return True  # Assume success

    except Exception as e:
        print(f"❌ Failed: {e}")
        return False


# ── Core withdrawal ───────────────────────────────────────────────────────────

def do_withdrawal(page, username: str, dry_run: bool = False) -> dict:
    """
    Result dict:
      status   : "success" | "skipped" | "error"
      amount   : int    — USD floor amount (0 if not attempted)
      balance  : float  — balance read from page (0.0 if not reached)
      reason   : str    — our label
      ui_msg   : str    — exact text the site showed (alert / error banner)
    """
    result = {"status": "error", "amount": 0, "balance": 0.0, "reason": "", "ui_msg": "", "time_blocked": False}

    # ── Step 1: Login ─────────────────────────────────────────────────────────
    try:
        page.goto(LOGIN_URL)
        page.wait_for_selector("input[name='user_id']", timeout=15_000)
        page.fill("input[name='user_id']", username)
        page.fill("input[name='password']", SHARED_PASSWORD)
        page.click("button[type='submit']")
        page.wait_for_url("**/member/**", timeout=20_000)
        print("Login OK  │  ", end="", flush=True)
    except Exception as e:
        print("Login FAILED")
        result["reason"] = "Login failed"
        result["ui_msg"] = str(e)
        return result

    # ── Step 2: Navigate to withdrawal page ───────────────────────────────────
    try:
        print("Loading page... ", end="", flush=True)
        page.goto(WITHDRAWAL_URL)
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
        time.sleep(2)
        dismiss_modal(page)
        time.sleep(0.5)
        page.wait_for_selector("input[placeholder='re-enter your withdrawal address']", timeout=10_000)
        print("Ready  │  ", end="", flush=True)
    except Exception as e:
        print("Page load FAILED")
        result["reason"] = "Could not load withdrawal page"
        result["ui_msg"] = str(e)
        return result

    # ── Step 3: Capture any banner shown before touching the form ─────────────
    pre_alerts = read_ui_alerts(page)
    if pre_alerts:
        print(f"\n         ⚠  Site says: \"{pre_alerts}\"")
        # Time restriction — abort flag so main() stops all remaining accounts
        if "allowed only between" in pre_alerts.lower() or "not allowed" in pre_alerts.lower():
            result["status"]       = "skipped"
            result["reason"]       = "Outside withdrawal window"
            result["ui_msg"]       = pre_alerts
            result["time_blocked"] = True
            print()
            return result

    # ── Step 4: Read balance ──────────────────────────────────────────────────
    try:
        body_text = page.inner_text("body")
        m = re.search(r"Balance\s*\$\s*([\d,]+\.?\d*)", body_text, re.IGNORECASE)
        if not m:
            # fallback: first readonly input value
            raw = page.locator("input[readonly]").first.input_value(timeout=5_000)
            m2  = re.search(r"[\d,]+\.?\d*", raw.replace("$", "").strip())
            balance = float(m2.group(0).replace(",", "")) if m2 else None
        else:
            balance = float(m.group(1).replace(",", ""))

        if balance is None:
            result["reason"] = "Could not read balance"
            result["ui_msg"] = "Balance element not found on page"
            return result
    except Exception as e:
        result["reason"] = "Balance read error"
        result["ui_msg"] = str(e)
        return result

    result["balance"] = balance
    amount = math.floor(balance)
    # Cap at MAX_WITHDRAWAL_USD ($1000)
    amount = min(amount, MAX_WITHDRAWAL_USD)
    print(f"Balance ${balance:.2f}  │  ", end="", flush=True)

    # ── Step 5: Threshold check ───────────────────────────────────────────────
    if amount < MIN_WITHDRAWAL_USD:
        result["status"] = "skipped"
        result["reason"] = f"Balance ${balance:.2f} below minimum ${MIN_WITHDRAWAL_USD}"
        result["ui_msg"] = ""
        print(f"Below min — skipped")
        return result

    result["amount"] = amount

    if dry_run:
        result["status"] = "skipped"
        result["reason"] = "Dry run"
        result["ui_msg"] = f"Would withdraw ${amount}"
        print(f"[DRY RUN] Would withdraw ${amount}")
        return result

    # ── Step 6: Fill form ─────────────────────────────────────────────────────
    try:
        page.fill("input[placeholder='re-enter your withdrawal address']", WALLET_ADDRESS)
        page.fill("input[placeholder='Enter Amount']", str(amount))
        page.fill("input[placeholder='Enter Login Password']", SHARED_PASSWORD)
    except Exception as e:
        result["reason"] = "Form fill error"
        result["ui_msg"] = str(e)
        return result

    # ── Step 7: Submit ────────────────────────────────────────────────────────
    retry_count = 0
    max_retries = 5

    while retry_count <= max_retries:
        try:
            print(f"Submitting ${amount}... ", end="", flush=True)
            page.click("button:has-text('Submit')", timeout=10_000)
            time.sleep(3)

            post_alerts = read_ui_alerts(page)
            page_text   = page.inner_text("body")
            result["ui_msg"] = post_alerts or ""

            # Classify result by site message
            combined = (post_alerts + " " + page_text).lower()

            if any(kw in combined for kw in ["success", "submitted", "request has been", "withdrawal request"]):
                result["status"] = "success"
                result["reason"] = f"Withdrew ${amount}"
                print(f"✅  {post_alerts or 'Success'}")
                return result

            elif "allowed only between" in combined or "not allowed" in combined:
                result["status"]       = "skipped"
                result["reason"]       = "Outside withdrawal window (rejected after submit)"
                result["time_blocked"] = True
                print(f"⏭  {post_alerts}")
                return result

            elif "please update crypto wallet address" in combined or "update crypto wallet" in combined:
                # New account: wallet address not set in profile
                if retry_count == 0:
                    print(f"⚠️  {post_alerts}")
                    if update_wallet_address(page):
                        # Return to withdrawal page and retry
                        retry_count += 1
                        print("         Retrying withdrawal... ", end="", flush=True)
                        page.goto(WITHDRAWAL_URL)
                        page.wait_for_load_state("domcontentloaded", timeout=10_000)
                        time.sleep(1)
                        page.fill("input[placeholder='re-enter your withdrawal address']", WALLET_ADDRESS)
                        page.fill("input[placeholder='Enter Amount']", str(amount))
                        page.fill("input[placeholder='Enter Login Password']", SHARED_PASSWORD)
                        continue
                    else:
                        result["status"] = "error"
                        result["reason"] = "Could not update wallet address"
                        print(f"❌ Wallet update failed")
                        return result
                else:
                    # Already retried once, give up
                    result["status"] = "error"
                    result["reason"] = "Wallet address update did not resolve issue"
                    print(f"❌ Still missing wallet address after update")
                    return result

            elif "low wallet balance" in combined or "low balance" in combined:
                # Retry with reduced amount (balance - 1)
                if amount > MIN_WITHDRAWAL_USD:
                    amount -= 1
                    retry_count += 1
                    print(f"Retry with ${amount}... ", end="", flush=True)
                    # Reload the form for retry
                    page.reload()
                    time.sleep(1)
                    page.fill("input[placeholder='re-enter your withdrawal address']", WALLET_ADDRESS)
                    page.fill("input[placeholder='Enter Amount']", str(amount))
                    page.fill("input[placeholder='Enter Login Password']", SHARED_PASSWORD)
                    continue
                else:
                    result["status"] = "error"
                    result["reason"] = "Low wallet balance (could not retry)"
                    print(f"❌  {post_alerts or 'Low balance'}")
                    return result

            elif any(kw in combined for kw in ["insufficient", "pending", "already", "invalid", "error", "failed"]):
                result["status"] = "error"
                result["reason"] = "Site rejected the request"
                print(f"❌  {post_alerts or 'Unknown error'}")
                return result

            else:
                # No recognisable signal — log raw alerts and flag as unknown
                result["status"] = "error"
                result["reason"] = "Unclear response after submit"
                print(f"❓  {post_alerts or '(no alert text found)'}")
                return result

        except Exception as e:
            result["reason"] = "Submit exception"
            result["ui_msg"] = str(e)
            print(f"❌  Exception: {e}")
            return result

    # Should not reach here, but return error if we do
    return result


# ── Main ──────────────────────────────────────────────────────────────────────

def group_to_bot_key(group: str) -> str:
    """e.g. 'manav' → 'rm_daily_txns_manav_bot'"""
    return f"rm_daily_txns_{group.lower()}_bot"


def derive_known_groups(bot_mapping: dict) -> list[str]:
    """Dynamically derive group names from bot_mapping keys.
    e.g. 'rm_daily_txns_manav_bot' → 'manav'
    """
    groups = []
    for key in bot_mapping.keys():
        if key.startswith("rm_daily_txns_") and key.endswith("_bot"):
            group = key.replace("rm_daily_txns_", "").replace("_bot", "")
            groups.append(group)
    return sorted(groups)


def main(only_account: str = None, only_group: str = None, dry_run: bool = False, exclude_manjula: bool = False):
    if not PLAYWRIGHT_AVAILABLE:
        print("playwright not installed. Run: pip install playwright && playwright install chromium")
        return
    if not SHARED_PASSWORD:
        print("RM_PASSWORD is not set.")
        return

    mapping      = _load("user_bot_mapping.json")
    name_map     = _load("user_name_mapping.json")
    rate_91_set  = load_rate_91_set()
    known_groups = derive_known_groups(mapping)
    shared_accounts = load_shared_accounts()

    with open(os.path.join(_BASE, "bot_config.json")) as f:
        bot_cfg = json.load(f)

    # Handle special "all" group: all except manjula
    if only_group == "all":
        mapping = {k: v for k, v in mapping.items() if k != "rm_daily_txns_manjula_bot" and k != "rm_daily_txns_others_bot"}
    elif only_group:
        bot_key = group_to_bot_key(only_group)
        if bot_key not in mapping:
            print(f"Group '{only_group}' not found. Valid: {known_groups}")
            return
        mapping = {bot_key: mapping[bot_key]}

    # Optionally exclude manjula
    if exclude_manjula:
        mapping = {k: v for k, v in mapping.items() if k != "rm_daily_txns_manjula_bot"}

    all_accounts = get_all_accounts(mapping)

    # Filter by single account (e.g. --account R553232)
    if only_account:
        all_accounts = [a for a in all_accounts if a == only_account]
        if not all_accounts:
            print(f"Account '{only_account}' not found in user_bot_mapping.json")
            return

    # username → bot_name (first bot that contains this user)
    user_to_bot: dict[str, str] = {}
    for bot_name, ids in mapping.items():
        for uid in ids:
            if uid not in user_to_bot:
                user_to_bot[uid] = bot_name

    results: list[dict] = []
    tag = "[DRY RUN] " if dry_run else ""

    scope = f"group:{only_group}" if only_group else (f"account:{only_account}" if only_account else "all accounts")
    print(f"\n{'═'*W}")
    print(f"  💸 {tag}Weekly Withdrawal — {len(all_accounts)} account(s) [{scope}]")
    print(f"  🪙  To     : {WALLET_ADDRESS}")
    print(f"  💵 Min    : ${MIN_WITHDRAWAL_USD}  |  Amount : floor(balance)")
    print(f"  🕗 Started: {datetime.now().strftime('%Y-%m-%d %H:%M:%S IST')}")
    print(f"{'═'*W}\n")

    time_block_msg = ""   # set when site rejects due to time window

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)

        remaining = list(enumerate(all_accounts, 1))
        for i, username in remaining:
            is_91   = username in rate_91_set

            # Already know we're outside the window — skip without logging in
            if time_block_msg:
                display = name_map.get(username, username)
                r = {
                    "status": "skipped", "amount": 0, "balance": 0.0,
                    "reason": "Skipped — withdrawal window closed",
                    "ui_msg": time_block_msg, "time_blocked": False,
                }
                r["username"]     = username
                r["display_name"] = display
                r["bot"]          = user_to_bot.get(username, "rm_daily_txns_others_bot")
                r["is_91"]        = is_91
                results.append(r)
                label = f"{display} ({username})"
                print(f"  [{i:02d}/{len(all_accounts):02d}] {label}  ⏭  Skipped (window closed)")
                continue

            context = browser.new_context()
            page    = context.new_page()

            # Fetch account name from website (fallback to mapping if not available)
            display = fetch_account_name(page)
            if not display:
                display = name_map.get(username, username)
            label   = f"{display} ({username})"

            print(f"  [{i:02d}/{len(all_accounts):02d}] {label}")
            print(f"         ", end="", flush=True)

            try:
                r = do_withdrawal(page, username, dry_run=dry_run)
                if username in rate_91_set:
                    # 91 only while the account has a single investment; a top-up moves it to 97
                    is_91 = resolve_is_91(username, rate_91_set, fetch_activation_history(page))
                if username in shared_accounts and r["amount"] > 0 and (r["status"] == "success" or dry_run):
                    cfg = shared_accounts[username]
                    start = earliest_activation_date(fetch_activation_history(page))
                    active, days = split_status(start, cfg)
                    ranj_usd, owner_usd = weekly_split(r["amount"], active, cfg)
                    r["shared"] = {"cfg": cfg, "active": active, "days": days,
                                   "ranj_usd": ranj_usd, "owner_usd": owner_usd}
            except Exception as e:
                r = {"status": "error", "amount": 0, "balance": 0.0,
                     "reason": "Unhandled exception", "ui_msg": str(e), "time_blocked": False}
                print(f"❌  {e}")
            finally:
                context.close()

            r["username"]     = username
            r["display_name"] = display
            r["bot"]          = user_to_bot.get(username, "rm_daily_txns_others_bot")
            r["is_91"]        = is_91
            results.append(r)

            # Print ui_msg if not already shown inline
            if r["ui_msg"] and r["status"] != "success":
                print(f"         ℹ  Site message: \"{r['ui_msg']}\"")
            print()

            # Time restriction detected — abort remaining accounts
            if r.get("time_blocked"):
                time_block_msg = r["ui_msg"] or "Site restricted: outside withdrawal window"
                print(f"  ⚠  Time restriction detected. Skipping all remaining accounts.\n")

        browser.close()

    # ── Console summary ────────────────────────────────────────────────────────
    success_list = [r for r in results if r["status"] == "success"]
    skipped_list = [r for r in results if r["status"] == "skipped"]
    error_list   = [r for r in results if r["status"] == "error"]
    total_usd    = sum(r["amount"] for r in success_list)
    total_inr    = sum(returns_inr(r["amount"], r["is_91"]) for r in success_list)

    print(f"{'═'*W}")
    print(f"  ✅ Success : {len(success_list):>3}   ⏭  Skipped : {len(skipped_list):>3}   ❌ Errors : {len(error_list):>3}")
    print(f"  💵 Total withdrawn : ${total_usd:,}  (₹{total_inr:,.2f})")
    if error_list:
        print(f"\n  ❌ Failed accounts:")
        for r in error_list:
            print(f"     • {r['display_name']} ({r['username']})")
            print(f"       Reason  : {r['reason']}")
            if r["ui_msg"]:
                print(f"       Site msg: {r['ui_msg']}")
    print(f"{'═'*W}\n")

    # ── Detect accounts needing Sunday withdrawal ─────────────────────────────
    # Sunday withdrawals: MIN = $50, MAX = $1000
    # Only for accounts with remaining balance > $50 after Saturday withdrawal
    pending_sunday = []
    for r in success_list:
        # For successful withdrawals, check if remaining balance > $50
        remaining = r["balance"] - r["amount"]
        if remaining > 50:  # Only schedule if remaining > $50
            pending_sunday.append({
                "username": r["username"],
                "display_name": r["display_name"],
                "remaining_balance": remaining,
                "is_91": r["is_91"],
                "bot": r["bot"],
            })

    # Save pending Sunday withdrawals to JSON
    if pending_sunday:
        pending_file = os.path.join(_BASE, "pending_sunday_withdrawals.json")
        with open(pending_file, "w") as f:
            json.dump(pending_sunday, f, indent=2)
        print(f"  📅 Scheduled {len(pending_sunday)} account(s) for Sunday withdrawal:")
        for acc in pending_sunday:
            print(f"     • {acc['display_name']} ({acc['username']}) — ${acc['remaining_balance']:.2f} remaining")
        print()

    # ── Telegram — send per-group messages ────────────────────────────────────
    # Group name label from bot key, e.g. rm_daily_txns_manav_bot → Manav
    def group_label(bot_key: str) -> str:
        part = bot_key.replace("rm_daily_txns_", "").replace("_bot", "")
        return part.capitalize()

    # Group results by their original daily-bot mapping
    group_results: dict[str, list] = defaultdict(list)
    for r in results:
        group_results[r["bot"]].append(r)

    # Shared accounts: the split bot (e.g. Ranjitha) also gets a message for its share
    shared_by_bot: dict[str, list] = defaultdict(list)
    for r in results:
        if r["username"] in shared_accounts:
            shared_by_bot[shared_accounts[r["username"]]["split_bot"]].append(r)
    for split_bot in shared_by_bot:
        group_results.setdefault(split_bot, [])

    # Send one message per group to their bot + others bot
    tg_tag = "\\[DRY RUN\\] " if dry_run else ""
    time_notice = (
        f"\n\n🚫 *Withdrawal window closed*\n_{time_block_msg}_\n"
        f"_Remaining accounts were skipped automatically._"
    ) if time_block_msg else ""
    group_inr_totals: dict[str, float] = {}
    group_success_counts: dict[str, int] = {}

    for group_bot, group_res in group_results.items():
        # Count successful withdrawals
        success_count = len([r for r in group_res if r["status"] == "success"]) + len(
            [r for r in shared_by_bot.get(group_bot, []) if r["status"] == "success"]
        )
        header = f"👥 *{group_label(group_bot)}* ({success_count} account{'s' if success_count != 1 else ''})"
        account_lines = []
        for r in group_res:
            icon = {"success": "✅", "skipped": "⏭", "error": "❌"}.get(r["status"], "❓")
            name = f"{r['display_name']} ({r['username']})"
            rate = "@91rs" if r["is_91"] else "@97rs"

            if r["status"] == "success":
                inr = returns_inr(r["amount"], r["is_91"])
                account_lines.append(
                    f"  {icon} *{name}* _{rate}_\n"
                    f"     Balance ${r['balance']:.2f} → Withdrew *${r['amount']}* (₹{inr:,.2f})"
                )
            elif r["status"] == "skipped":
                bal_str  = f"\n     Balance ${r['balance']:.2f}" if r["balance"] else ""
                site_str = f"\n     Site: _{r['ui_msg']}_"       if r["ui_msg"]  else ""
                account_lines.append(
                    f"  {icon} *{name}* _{rate}_"
                    f"{bal_str}"
                    f"\n     Reason: {r['reason']}"
                    f"{site_str}"
                )
            else:  # error
                site_str = f"\n     Site: _{r['ui_msg']}_" if r["ui_msg"] else ""
                account_lines.append(
                    f"  {icon} *{name}* _{rate}_\n"
                    f"     Balance ${r['balance']:.2f}\n"
                    f"     Error: {r['reason']}"
                    f"{site_str}"
                )
            if "shared" in r:
                account_lines[-1] += "\n" + shared_split_text(r)

        for r in shared_by_bot.get(group_bot, []):
            account_lines.append(ranjitha_shared_text(r))

        g_usd = sum(effective_usd(r) for r in group_res if r["status"] == "success")
        g_inr = sum(returns_inr(effective_usd(r), r["is_91"]) for r in group_res if r["status"] == "success")
        split_rows = [r for r in shared_by_bot.get(group_bot, []) if "shared" in r and r["status"] == "success"]
        split_usd = sum(r["shared"]["ranj_usd"] for r in split_rows)
        split_inr = sum(r["shared"]["cfg"]["weekly_share_inr"] for r in split_rows if r["shared"]["active"])
        group_inr_totals[group_bot] = g_inr + split_inr
        group_success_counts[group_bot] = success_count
        t_usd = g_usd + split_usd
        t_inr = g_inr + split_inr
        subtotal = f"\n  _Subtotal: ${t_usd:,} (₹{t_inr:,.2f})_" if t_usd else ""
        for r in group_res:
            if "shared" in r and r["status"] == "success":
                owner = r["shared"]["owner_usd"]
                subtotal += (
                    f"\n  🤝 _{r['username']} Manav share ${owner:,} "
                    f"(₹{returns_inr(owner, r['is_91']):,.2f}) explicitly added to this total "
                    f"(Ranjitha share excluded)_"
                )
        for r in split_rows:
            subtotal += (
                f"\n  🤝 _{r['username']} Ranjitha share ${r['shared']['ranj_usd']:,} "
                f"(₹{r['shared']['cfg']['weekly_share_inr']:,}) explicitly added to this total_"
            )

        group_msg = (
            f"💸 *{tg_tag}Weekly Withdrawal — {group_label(group_bot)}*\n"
            f"_{datetime.now().strftime('%d %b %Y, %I:%M %p IST')}_\n\n"
            + header + "\n" + "\n\n".join(account_lines) + subtotal
            + time_notice
        )

        # Send to group's own bot
        send_to_bot(group_bot, bot_cfg, group_msg)
        if bot_cfg.get(group_bot, {}).get("exclusive"):
            continue
        # Poornima group: also send to manav and others bots
        if group_bot == "rm_daily_txns_poornima_bot":
            send_to_bot("rm_daily_txns_manav_bot", bot_cfg, group_msg)
            send_to_bot("rm_daily_txns_others_bot", bot_cfg, group_msg)
        # Other groups: send to others bot
        elif group_bot not in ("rm_daily_txns_others_bot", "rm_daily_txns_prithvi_bot", "rm_daily_txns_roopa_bot", "rm_daily_txns_gayathri_bot", "rm_daily_txns_navya_bot"):
            send_to_bot("rm_daily_txns_others_bot", bot_cfg, group_msg)
        # Pavana, Prithvi & Ranjitha groups: also send to manav bot
        if group_bot in ("rm_daily_txns_pavana_bot", "rm_daily_txns_prithvi_bot", "rm_daily_txns_ranjitha_bot"):
            send_to_bot("rm_daily_txns_manav_bot", bot_cfg, group_msg)

    withdrawal_date = datetime.now()
    payment_date = withdrawal_date + timedelta(days=7)
    summary_lines = [
        f"💸 *{ordinal_day(withdrawal_date.day)} {withdrawal_date:%B} Withdrawal "
        f"({ordinal_day(payment_date.day)} {payment_date:%B} payment)*",
        "",
    ]
    for group_bot, amount_inr in sorted(
        group_inr_totals.items(),
        key=lambda item: group_label(item[0]).casefold(),
    ):
        successes = group_success_counts[group_bot]
        if successes > 0:
            account_label = "account" if successes == 1 else "accounts"
            summary_lines.append(
                f"{group_label(group_bot)} : ₹{amount_inr:,.0f} "
                f"({successes} successful {account_label})"
            )

    total_inr = sum(group_inr_totals.values())
    if len(summary_lines) == 2:
        summary_lines.append("No successful withdrawals.")
    summary_lines.extend([
        "",
        f"*Total : ₹{total_inr:,.0f}*",
        "",
        f"Accounts processed: {len(results)}",
        f"✅ Successful: {len(success_list)}  |  ⏭ Skipped: {len(skipped_list)}  |  ❌ Errors: {len(error_list)}",
    ])
    summary_errors = [r for r in error_list if not bot_cfg.get(r["bot"], {}).get("exclusive")]
    if summary_errors:
        summary_lines.extend(["", "*Failed accounts*"])
        for r in summary_errors:
            summary_lines.append(
                f"❌ {r['display_name']} ({r['username']}) — {group_label(r['bot'])}\n"
                f"Reason: {r['reason']}"
            )
            if r["ui_msg"]:
                summary_lines.append(f"Site message: {r['ui_msg']}")
    exclusive_errors = len(error_list) - len(summary_errors)
    if exclusive_errors:
        summary_lines.append(f"\n{exclusive_errors} exclusive-group error(s): account details restricted to the group's bot.")
    send_to_bot("rm_daily_txns_manav_bot", bot_cfg, "\n".join(summary_lines))


if __name__ == "__main__":
    # Load mapping to get valid groups
    bot_mapping = _load("user_bot_mapping.json")
    valid_groups = derive_known_groups(bot_mapping)
    valid_groups.append("all")  # Add "all" as valid group

    parser = argparse.ArgumentParser(description="Automated weekly withdrawal — richmakers.space")
    parser.add_argument("--dry-run", action="store_true", help="Preview only, do not submit")
    parser.add_argument("--account", help="Single R-ID (e.g. R523341)")
    parser.add_argument("--group",   help=f"Group name: {' | '.join(valid_groups)}")
    parser.add_argument("--exclude-manjula", action="store_true", help="Exclude manjula group")
    args = parser.parse_args()
    main(only_account=args.account, only_group=args.group, dry_run=args.dry_run, exclude_manjula=args.exclude_manjula)
