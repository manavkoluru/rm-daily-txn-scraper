import json
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta

import requests
from bs4 import BeautifulSoup

from shared_split import (
    daily_split,
    earliest_activation_date,
    load_shared_accounts,
    split_status,
)
from rate_rules import resolve_is_91
from shared_split import parse_activation_date
from commission_tracker import (
    ACCOUNT,
    REFERRAL_ACCOUNT,
    REFERRAL_DAILY_USD,
    BOT as COMMISSION_BOT,
    build_report as build_commission_report,
    load_state as load_commission_state,
    save_state as save_commission_state,
    today_ist,
    IST,
)

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

# ── Constants ─────────────────────────────────────────────────────────────────
LOGIN_URL = os.getenv("RM_LOGIN_URL", "https://app.richmakers.space")
DASHBOARD_URL = os.getenv(
    "RM_DASHBOARD_URL",
    "https://app.richmakers.space/member/6e4c797573632532425a6f4a77253344/6e62756c736463253344",
)
PERSONAL_INFO_URL = "https://app.richmakers.space/member/70724b7875394773/70724b347264476365715761644b79576f3559253344"
ACTIVATION_HISTORY_URL = "https://app.richmakers.space/member/6e4c797573632532425a6f4a77253344/6c62476c6e4d4362704a69646d41253344253344/68374b747367253344253344"

# Shared password for all accounts (set as repo secret RM_PASSWORD)
SHARED_PASSWORD = os.getenv("RM_PASSWORD", "")
MAX_LOGIN_ATTEMPTS = 3

_BASE = os.path.dirname(os.path.abspath(__file__))


# ── Config loaders ────────────────────────────────────────────────────────────

def load_bot_config() -> dict:
    """Returns {bot_name: {token_env, chat_id_env}} from bot_config.json."""
    path = os.path.join(_BASE, "bot_config.json")
    with open(path, "r") as f:
        return json.load(f)


def load_user_bot_mapping() -> dict:
    """Returns {bot_name: [R_ID, ...]} from user_bot_mapping.json.

    Skips the '_comment' key automatically.
    """
    path = os.path.join(_BASE, "user_bot_mapping.json")
    with open(path, "r") as f:
        raw = json.load(f)
    return {k: v for k, v in raw.items() if not k.startswith("_")}


def load_user_name_mapping() -> dict:
    """Returns {R_ID: display_name} from user_name_mapping.json."""
    path = os.path.join(_BASE, "user_name_mapping.json")
    with open(path, "r") as f:
        raw = json.load(f)
    return {k: v for k, v in raw.items() if not k.startswith("_")}


def load_user_rate_mapping() -> dict:
    """Returns {R_ID: rate} where rate is 100 (rate_91 list is empty).
    Accounts in rate_91 list get 91, all others get 100.
    """
    path = os.path.join(_BASE, "user_rate_mapping.json")
    with open(path, "r") as f:
        raw = json.load(f)
    rate_91_set = set(raw.get("rate_91", []))
    return rate_91_set  # caller checks membership


def load_moved_activations() -> dict:
    """Returns {R_ID: usd_moved} from moved_activations.json (latest activations moved elsewhere)."""
    path = os.path.join(_BASE, "moved_activations.json")
    try:
        with open(path, "r") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return {}
    return {k: float(v) for k, v in raw.items() if not k.startswith("_")}


def investment_inr(usd: float, is_91: bool) -> float:
    """Investment conversion — no tax.
    91rs accounts: 94 INR/USD  ($1000 → ₹94,000)
    100rs accounts: 100 INR/USD ($1000 → ₹1,00,000)
    """
    rate = 94 if is_91 else 100
    return round(usd * rate, 2)


def returns_inr(usd: float, is_91: bool) -> float:
    """Returns/income conversion — 7% tax deducted.
    91rs accounts: $10 → 10 * 91 * 0.93 = ₹846.30
    100rs accounts: $10 → 10 * 100 * 0.93 = ₹930.00
    """
    rate = 91 if is_91 else 100
    return round(usd * rate * 0.93, 2)


def inr_bracket(amount_inr: float) -> str:
    """Returns formatted INR string in brackets, e.g. (₹846.30)"""
    return f"(₹{amount_inr:,.2f})"


def get_accounts(bot_user_mapping: dict) -> list[str]:
    """Derives the unique set of R-ID usernames to scrape across all bots."""
    seen = set()
    accounts = []
    for user_ids in bot_user_mapping.values():
        for uid in user_ids:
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
    """Sends *message* via the named bot using its env-var credentials.
    Automatically chunks messages to respect Telegram's 4096 character limit."""
    cfg = bot_config.get(bot_name)
    if not cfg:
        print(f"[WARN] No config for bot '{bot_name}'. Skipping.")
        return

    token = os.getenv(cfg["token_env"])
    chat_id = os.getenv(cfg["chat_id_env"])

    if not token or not chat_id:
        if cfg.get("no_fallback"):
            print(f"[ERROR] Missing credentials for '{bot_name}'. Cannot deliver report.")
            return
        if bot_name != "rm_daily_txns_others_bot":
            print(
                f"[WARN] Missing env vars for '{bot_name}'. "
                "Falling back to rm_daily_txns_others_bot."
            )
            send_to_bot("rm_daily_txns_others_bot", bot_config, message)
        else:
            print(
                f"[ERROR] Missing env vars '{cfg['token_env']}' or '{cfg['chat_id_env']}' "
                "for others_bot. Cannot deliver message."
            )
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"

    # Split into chunks if needed
    chunks = chunk_message(message)
    for i, chunk in enumerate(chunks):
        chunk_info = f" (part {i+1}/{len(chunks)})" if len(chunks) > 1 else ""
        payload = {"chat_id": chat_id, "text": chunk, "parse_mode": "Markdown"}
        try:
            res = requests.post(url, json=payload, timeout=10)
            res.raise_for_status()
            print(f"[OK] Sent to {bot_name}{chunk_info}")
        except Exception as e:
            print(f"[ERROR] Failed to send to {bot_name}{chunk_info}: {e}")


# ── Scraping ──────────────────────────────────────────────────────────────────

def parse_dashboard_html(html_content: str) -> dict:
    """Parses extracted HTML content using BeautifulSoup."""
    soup = BeautifulSoup(html_content, "html.parser")
    details = {}

    # 1. User ID
    user_name_elem = soup.find(class_="user-name")
    if user_name_elem:
        match = re.search(r"R\d+", user_name_elem.get_text())
        if match:
            details["user_id"] = match.group(0)

    # 2. Current Rank
    rank_elem = soup.find(class_="rank-badge")
    if rank_elem:
        details["rank"] = rank_elem.get_text(strip=True)

    # 3. Active Investment
    active_inv_elem = soup.find(string=re.compile("Active Investment"))
    if active_inv_elem:
        parent = active_inv_elem.find_parent("div", class_="ms-3")
        if parent:
            match = re.search(r"\$\s*([\d,]+\.?\d*)", parent.get_text())
            if match:
                details["active_investment"] = float(match.group(1).replace(",", ""))

    # 4. Wallet Balances
    wallet_containers = soup.find_all("div", class_="progress")
    for progress in wallet_containers:
        parent_div = progress.find_parent("div")
        if parent_div:
            label_elem = parent_div.find("p")
            val_elem = parent_div.find("h5")
            if label_elem and val_elem:
                label = label_elem.get_text(strip=True).lower()
                val_match = re.search(r"\$\s*([\d,]+\.?\d*)", val_elem.get_text())
                if val_match:
                    amount = float(val_match.group(1).replace(",", ""))
                    if "e-wallet" in label:
                        details["e_wallet_balance"] = amount
                    elif "a-wallet" in label:
                        details["a_wallet_balance"] = amount

    # 5. Reward / Bonus Cards (Revenue Reward, Direct Reward, Level Bonus, Remaining, etc.)
    cards = soup.find_all("div", class_="card")
    for card in cards:
        h5_elem = card.find("h5")
        p_elem = card.find("p")
        if h5_elem and p_elem:
            label = re.sub(r"\s+", " ", p_elem.get_text().replace("\xa0", " ")).strip()
            val_match = re.search(r"\$\s*([\d,]+\.?\d*)", h5_elem.get_text())
            if val_match:
                amount = float(val_match.group(1).replace(",", ""))
                key = label.lower().replace(" ", "_").rstrip("_")
                details[key] = amount
                if key == "total_reward":
                    details["total_rewards"] = amount

    # 6. Most recent Credit transaction (E-wallet only) & last 3 credits for flushout check
    txn_table = soup.find("h5", string=re.compile("Recent Transaction"))
    if txn_table:
        table = txn_table.find_parent("div", class_="card-body")
        if table:
            rows = table.find_all("tr")
            credit_entries = []
            for row in rows:
                cells = row.find_all("td")
                if len(cells) < 4:
                    continue
                wallet_badge = cells[1].find("span")
                mode_badge = cells[2].find("span")
                if not wallet_badge or not mode_badge:
                    continue
                if "E-wallet" in wallet_badge.get_text() and "Credit" in mode_badge.get_text():
                    amt_match = re.search(r"\$\s*([\d,]+\.?\d*)", cells[3].get_text())
                    if amt_match:
                        amount = float(amt_match.group(1).replace(",", ""))
                        date_str = cells[0].get_text(strip=True).split(" ")[0]
                        credit_entries.append({"amount": amount, "date": date_str})
                        if len(credit_entries) >= 3:
                            break
            if credit_entries:
                details["recent_credit_amount"] = credit_entries[0]["amount"]
                details["recent_credit_date"] = credit_entries[0]["date"]
                details["credit_history"] = [e["amount"] for e in credit_entries]

    return details


def fetch_data_for_account(page, username: str) -> dict:
    """Navigates, logs in, and extracts dashboard metrics for one account."""
    page.goto(LOGIN_URL)
    page.fill("input[name='user_id']", username)
    page.fill("input[name='password']", SHARED_PASSWORD)
    page.click("button[type='submit']")
    page.wait_for_url(DASHBOARD_URL)
#     page.wait_for_selector(".user-name")
    return parse_dashboard_html(page.content())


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
        print(f"[WARN] Could not fetch account name: {e}")
        return ""


def fetch_activation_history(page) -> list[dict]:
    """Fetches activation history from the Activation History page.

    Returns list of dicts: [{"date": "31-Mar-2026", "amount": 1000.0}, ...]
    """
    try:
        page.goto(ACTIVATION_HISTORY_URL)
        page.wait_for_load_state("domcontentloaded", timeout=10_000)
        html = page.content()
        soup = BeautifulSoup(html, "html.parser")

        activations = []

        # Look for "ACTIVATION HISTORY" heading on the page
        has_activation_section = False
        for heading in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "div", "span"]):
            if "ACTIVATION HISTORY" in heading.get_text().upper():
                has_activation_section = True
                break

        # Find tables on the page
        tables = soup.find_all("table")

        for table in tables:
            # Look for activation history table
            rows = table.find_all("tr")
            if not rows:
                continue

            # Check if this table contains activation data (has Date and Amount columns)
            header_row = rows[0]
            header_text = header_row.get_text().upper()

            # Check if this looks like an activation history table (case-insensitive)
            has_date_col = "DATE" in header_text
            has_amount_col = "AMOUNT" in header_text

            if not (has_date_col and has_amount_col):
                continue

            # Process data rows (skip header)
            for row_idx, row in enumerate(rows):
                if row_idx == 0:  # Skip header row
                    continue

                # Find cells (both td and th elements can appear in body rows)
                cells = row.find_all(["td", "th"])
                if len(cells) < 4:  # Need at least: #, Date, Package, Amount
                    continue

                try:
                    # Extract date (column index 1) and amount (column index 3)
                    date_cell = cells[1].get_text(strip=True) if len(cells) > 1 else ""
                    amount_cell = cells[3].get_text(strip=True) if len(cells) > 3 else ""

                    # Skip if either is empty
                    if not date_cell or not amount_cell:
                        continue

                    # Extract date part only (format: "08-Sep-2026 11:00 PM" → "08-Sep-2026")
                    date_part = date_cell.split()[0] if date_cell else ""

                    # Parse amount - extract number from text (e.g., "$ 1,000.00")
                    amount_match = re.search(r"([\d,]+\.?\d*)", amount_cell.replace("$", "").strip())
                    if amount_match and date_part:
                        try:
                            amount = float(amount_match.group(1).replace(",", ""))
                            activations.append({
                                "date": date_part,
                                "amount": amount,
                            })
                        except ValueError:
                            continue
                except (IndexError, AttributeError, ValueError):
                    continue

        # Sort by date (newest first) for better display
        activations.sort(key=lambda x: x.get("date", ""), reverse=True)

        return activations
    except Exception as e:
        print(f"[WARN] Could not fetch activation history: {e}")
        return []


ROI_PER_1000_USD = 3.3   # fixed daily ROI per $1000 for every account


def credit_is_recent(data: dict, today=None) -> bool:
    """True if the recent credit was credited today or yesterday (IST).

    No credit data -> False. Unparseable date -> True (cannot tell, do not flag).
    """
    if data.get("recent_credit_amount") is None:
        return False
    parsed = parse_activation_date(data.get("recent_credit_date", "") or "")
    if parsed is None:
        return True
    today = today or datetime.now(IST).date()
    return parsed.date() >= today - timedelta(days=1)


def effective_credit(data: dict) -> float:
    """Recent credit counted for totals/splits; 0 when the account is INACTIVE."""
    return data.get("recent_credit_amount", 0.0) if credit_is_recent(data) else 0.0


def active_investment_usd(credit: float) -> float:
    """Active investment implied by the recent credit at the fixed ROI (3.3 per $1000)."""
    return round(credit / ROI_PER_1000_USD) * 1000.0


def format_days_to_zero(remaining: float, credit: float) -> str:
    """Days/months until remaining reaches zero at the current daily credit."""
    if credit <= 0 or remaining <= 0:
        return ""
    days = int(-(-remaining // credit))  # ceil
    months = days / 30
    return f"{days} days (~{months:.1f} months)"


def apply_moved_activations(activations: list[dict], moved_usd: float) -> list[dict]:
    """Marks the newest activations (up to moved_usd) as moved to another scheme.

    Returns parsed entries [{"date": datetime, "amount": float, "moved": bool}], newest first.
    A partially moved activation is split into a moved part and a remaining part.
    """
    parsed = []
    for a in activations or []:
        d = parse_activation_date(a.get("date", ""))
        amt = a.get("amount", 0)
        if d and amt > 0:
            parsed.append({"date": d, "amount": amt, "moved": False})
    parsed.sort(key=lambda x: x["date"], reverse=True)  # newest first

    left = moved_usd or 0.0
    out = []
    for e in parsed:
        if left <= 0.01:
            out.append(e)
        elif e["amount"] <= left + 0.01:
            left -= e["amount"]
            out.append({**e, "moved": True})
        else:
            out.append({**e, "amount": left, "moved": True})
            out.append({**e, "amount": e["amount"] - left})
            left = 0.0
    return out


def allocate_active(entries: list[dict], recent_credit: float = None) -> tuple[list, list, float]:
    """Splits entries into active/inactive so active total == credit-implied target.

    Newest non-moved activations fill the target first; the last one may be partly active.
    Returns (active [(date, used, full)], inactive [entry], active_total).
    """
    usable = [e for e in entries if not e["moved"]]
    if recent_credit is None or recent_credit <= 0:
        target = sum(e["amount"] for e in usable)  # no credit info: all non-moved active
    else:
        target = active_investment_usd(recent_credit)

    active, inactive, used = [], [e for e in entries if e["moved"]], 0.0
    for e in usable:
        room = target - used
        if room <= 0.01:
            inactive.append(e)
        elif e["amount"] <= room + 0.01:
            active.append((e["date"], e["amount"], e["amount"]))
            used += e["amount"]
        else:
            active.append((e["date"], room, e["amount"]))
            inactive.append({**e, "amount": e["amount"] - room})
            used += room
    return active, inactive, used


def format_activation_history(activations: list[dict], recent_credit: float = None, moved_usd: float = 0.0) -> tuple[str, float]:
    """Returns (text, active_total). Active investment derived from recent credit."""
    entries = apply_moved_activations(activations, moved_usd)
    if not entries:
        return "", 0.0
    active, inactive, used = allocate_active(entries, recent_credit)

    lines = [f"📊 *Active Investment:* ${used:,.2f}"]
    for d, amt, full in active:
        part = f" of ${full:,.2f}" if amt < full - 0.01 else ""
        lines.append(f"  ✅ ${amt:,.2f}{part} ({d.strftime('%d-%b-%Y')})")
    moved_total = sum(e["amount"] for e in inactive if e["moved"])
    other = [e for e in inactive if not e["moved"]]
    if other:
        lines.append(f"  ⏸ Inactive: {len(other)} activation(s), ${sum(e['amount'] for e in other):,.2f}")
    if moved_total:
        lines.append(f"  ➡️ Moved to other scheme (inactive): ${moved_total:,.2f}")
    return "\n".join(lines), used


def fetch_last_withdrawal(page) -> dict:
    """Newest withdrawal from the history page: {"date", "amount", "status"} or {}."""
    try:
        from withdraw_history import WITHDRAWAL_HISTORY_URL, parse_withdrawal_history
        page.goto(WITHDRAWAL_HISTORY_URL)
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
        history = parse_withdrawal_history(page.content())  # oldest -> newest
        return history[-1] if history else {}
    except Exception as e:
        print(f"[WARN] Could not fetch withdrawal history: {e}")
        return {}


def format_manav_shared_lines(credit: float, cfg: dict, status: tuple, is_91: bool) -> list[str]:
    """Owner-group (Manav) lines for a shared account: equal split with Ranjitha."""
    active, days = status
    ranj, owner = daily_split(credit, active, cfg)
    total = cfg["total_investment_usd"]
    split = cfg["split_share_usd"]
    lines = [
        f"  🤝 *Shared account* — Total investment: ${total:,} "
        f"(Ranjitha ${split:,} / Manav ${total - split:,})"
    ]
    if active:
        day_info = f" (day {days} of {cfg['split_days']})" if days is not None else ""
        lines.append(f"  • *Ranjitha share:* ${ranj:,.2f} {inr_bracket(returns_inr(ranj, is_91))}/day{day_info}")
    else:
        lines.append(f"  • *Ranjitha share:* ended after {cfg['split_days']} days")
    lines.append(f"  • *Manav share:* ${owner:,.2f} {inr_bracket(returns_inr(owner, is_91))}/day")
    return lines


def format_ranjitha_shared_block(username: str, data: dict, display_name: str, is_91: bool, cfg: dict, status: tuple) -> str:
    """Ranjitha-group block for a shared account (her $3,000 share only)."""
    active, days = status
    label = f"{display_name} ({username})" if display_name else username
    rate_tag = "@91rs" if is_91 else "@100rs"
    credit = effective_credit(data)
    ranj, _ = daily_split(credit, active, cfg)
    lines = [
        f"🤝 *{label}* _{rate_tag}_ _(shared)_",
        f"  • *Total active investment:* ${cfg['total_investment_usd']:,}",
        f"  • *Your share:* ${cfg['split_share_usd']:,}",
    ]
    if not credit_is_recent(data):
        lines.append(f"  🔴 *INACTIVE* — last credit: {data.get('recent_credit_date', 'none')}")
    if active:
        day_info = f" (day {days} of {cfg['split_days']})" if days is not None else " (activation date unknown)"
        lines.append(
            f"  • *Your daily credit:* ${ranj:,.2f} {inr_bracket(returns_inr(ranj, is_91))}{day_info}"
        )
    else:
        lines.append(f"  • *Your daily credit:* ended after {cfg['split_days']} days")
    return "\n".join(lines)


def format_account_report(username: str, data: dict, display_name: str = "", is_91: bool = False, activation_history: list[dict] = None, shared_lines: list[str] = None, moved_usd: float = 0.0, last_withdrawal: dict = None) -> str:
    """Formats dashboard data into Markdown for Telegram.

    E-Wallet / Remaining / Recent Credit: after 7% tax (100 INR/USD)
    Active Investment: derived from recent credit (3.3 per $1000)

    Includes TOPUP alert if remaining balance < 15 days of daily credit.
    """
    label = f"{display_name} ({username})" if display_name else username
    rate_tag = "@91rs" if is_91 else "@100rs"
    recent = credit_is_recent(data)
    status_tag = "" if recent else " 🔴 *INACTIVE*"
    lines = [f"👤 *{label}* _{rate_tag}_{status_tag}"]
    if "user_id" in data:
        lines.append(f"  • *User ID:* `{data['user_id']}`")
    if "rank" in data:
        lines.append(f"  • *Rank:* {data['rank']}")

    # Show activation history breakdown instead of total active investment
    if activation_history is not None and len(activation_history) > 0:
        # Show activation history breakdown
        activation_text, _ = format_activation_history(activation_history, data.get("recent_credit_amount"), moved_usd)
        if activation_text:
            lines.append("")
            lines.append(activation_text)
    else:
        # Fallback: show active investment from dashboard if no history available
        if "active_investment" in data:
            v = data["active_investment"]
            lines.append(f"  • *Active Inv:* ${v:,.2f}")
    if "total_rewards" in data:
        v = data["total_rewards"]
        lines.append(f"  • *Total Rewards:* ${v:,.2f} {inr_bracket(returns_inr(v, is_91))}")
    if "e_wallet_balance" in data:
        v = data["e_wallet_balance"]
        lines.append(f"  • *E-Wallet:* ${v:,.2f} {inr_bracket(returns_inr(v, is_91))}")
    if "remaining" in data:
        v = data["remaining"]
        lines.append(f"  • *Remaining:* ${v:,.2f} {inr_bracket(returns_inr(v, is_91))}")

        # Check if remaining is below 15 days threshold
        if "recent_credit_amount" in data and data["recent_credit_amount"] > 0:
            daily_credit = data["recent_credit_amount"]
            days_remaining = v / daily_credit
            zero_text = format_days_to_zero(v, daily_credit)
            if zero_text:
                lines.append(f"  • *Zero in:* {zero_text} at ${daily_credit:,.2f}/day")
            if days_remaining < 15:
                lines.append(f"  ⚠️  *TOPUP NEEDED* — Remaining covers only ~{int(days_remaining)} days at ${daily_credit:,.2f}/day")

    if "recent_credit_amount" in data:
        v = data["recent_credit_amount"]
        date_str = data.get("recent_credit_date", "")
        lines.append(f"  • *Recent Credit:* ${v:,.2f} {inr_bracket(returns_inr(v, is_91))} on {date_str}")
    if last_withdrawal:
        amt = str(last_withdrawal.get("amount", "")).strip()
        if amt and not amt.startswith("$"):
            amt = f"${amt}"
        lines.append(f"  • *Last Withdrawal:* {amt} on {last_withdrawal.get('date', '')} ({last_withdrawal.get('status', '')})")
    else:
        lines.append("  • *Last Withdrawal:* none found")
    if shared_lines:
        lines.append("")
        lines.extend(shared_lines)
    return "\n".join(lines)


# ── Main ──────────────────────────────────────────────────────────────────────

def main(only_bot: str = None, exclude_manjula: bool = False, commission_only: bool = False):
    if not PLAYWRIGHT_AVAILABLE:
        print("Error: playwright is not installed. Run: pip install playwright && playwright install chromium")
        return

    if not SHARED_PASSWORD:
        print("Error: RM_PASSWORD secret is not set.")
        return

    bot_config = load_bot_config()
    bot_user_mapping = load_user_bot_mapping()
    name_mapping = load_user_name_mapping()
    rate_91_set = load_user_rate_mapping()

    # Filter by bot and optionally exclude manjula
    filtered_mapping = {k: v for k, v in bot_user_mapping.items() if not only_bot or k == only_bot}
    if exclude_manjula:
        filtered_mapping = {k: v for k, v in filtered_mapping.items() if k != "rm_daily_txns_manjula_bot"}
    usernames = [ACCOUNT, REFERRAL_ACCOUNT] if commission_only else get_accounts(filtered_mapping)

    # Shared accounts must also be scraped for their split bot (e.g. Ranjitha)
    shared_accounts = load_shared_accounts()
    for uid, cfg in shared_accounts.items():
        if commission_only:
            break
        if cfg["split_bot"] in filtered_mapping and uid not in usernames:
            usernames.append(uid)

    if not usernames:
        print("Error: user_bot_mapping.json has no user entries.")
        return

    # Scrape each unique account once — cache both formatted text and raw data
    scraped_text: dict[str, str] = {}
    scraped_data: dict[str, dict] = {}
    activation_histories: dict[str, list] = {}  # {R-ID: activation history} (commission referral start)
    account_is_91: dict[str, bool] = {}       # {R-ID: 91 rate applies (after top-up check)}
    shared_status: dict[str, tuple] = {}      # {shared R-ID: (active, days_elapsed)}
    shared_split_text: dict[str, str] = {}    # {shared R-ID: Ranjitha-group block}
    account_active_inv: dict[str, float] = {}  # {R-ID: active investment USD (credit-derived)}
    moved_map = load_moved_activations()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)

        for username in usernames:
            shared_cfg = shared_accounts.get(username)
            last_error = None
            for attempt in range(1, MAX_LOGIN_ATTEMPTS + 1):
                # Fresh context per attempt so a bad session/cookie does not carry over
                context = browser.new_context()
                page = context.new_page()
                try:
                    # Fetch account name from website (fallback to mapping if not available)
                    display_name = fetch_account_name(page)
                    if not display_name:
                        display_name = name_mapping.get(username, "")

                    data = fetch_data_for_account(page, username)
                    activation_history = fetch_activation_history(page)
                    activation_histories[username] = activation_history
                    is_91 = resolve_is_91(username, rate_91_set, activation_history)
                    account_is_91[username] = is_91
                    scraped_data[username] = data
                    last_withdrawal = fetch_last_withdrawal(page)
                    moved_usd = moved_map.get(username, 0.0)
                    if not credit_is_recent(data):
                        account_active_inv[username] = 0.0  # INACTIVE: nothing counted
                    elif activation_history:
                        _, account_active_inv[username] = format_activation_history(
                            activation_history, data.get("recent_credit_amount"), moved_usd
                        )
                    else:
                        account_active_inv[username] = data.get("active_investment", 0.0)

                    shared_lines = None
                    if shared_cfg:
                        status = split_status(earliest_activation_date(activation_history), shared_cfg)
                        shared_status[username] = status
                        shared_lines = format_manav_shared_lines(
                            effective_credit(data), shared_cfg, status, is_91
                        )
                        shared_split_text[username] = "✅ " + format_ranjitha_shared_block(
                            username, data, display_name, is_91, shared_cfg, status
                        )

                    scraped_text[username] = f"✅ {format_account_report(username, data, display_name, is_91, activation_history, shared_lines, moved_usd, last_withdrawal)}"
                    last_error = None
                    break
                except Exception as e:
                    last_error = e
                    if attempt < MAX_LOGIN_ATTEMPTS:
                        print(f"[RETRY] {username} attempt {attempt}/{MAX_LOGIN_ATTEMPTS} failed: {e}")
                finally:
                    context.close()

            if last_error is not None:
                display_name = name_mapping.get(username, "")
                label = f"{display_name} ({username})" if display_name else username
                scraped_data[username] = {}
                scraped_text[username] = f"❌ *{label}*: Failed after {MAX_LOGIN_ATTEMPTS} attempts (`{str(last_error)}`)"
                if shared_cfg:
                    shared_split_text[username] = scraped_text[username]
            print(scraped_text[username])

        browser.close()

    # Commission report (Sujatha / R152545) — manav bot only
    if commission_only:
        data = scraped_data.get(ACCOUNT) or {}
        if not data or "remaining" not in data:
            send_to_bot(COMMISSION_BOT, bot_config, f"❌ Commission report: could not scrape {ACCOUNT}")
            return
        ref_data = scraped_data.get(REFERRAL_ACCOUNT) or {}
        ref_start = earliest_activation_date(activation_histories.get(REFERRAL_ACCOUNT, []))
        state = load_commission_state()
        report, state = build_commission_report(
            remaining=data.get("remaining", 0.0),
            sujatha_daily=data.get("recent_credit_amount", 0.0),
            referral_daily=REFERRAL_DAILY_USD,
            referral_start=ref_start.date() if ref_start else None,
            today=today_ist(),
            state=state,
        )
        save_commission_state(state)
        send_to_bot(COMMISSION_BOT, bot_config, report)
        return

    # Send per-bot consolidated messages using the bot → [user_ids] mapping
    for bot_name, user_ids in bot_user_mapping.items():
        if only_bot and bot_name != only_bot:
            continue
        # Shared accounts whose split goes to this bot (e.g. Ranjitha)
        split_uids = [uid for uid, cfg in shared_accounts.items()
                      if cfg["split_bot"] == bot_name and uid in shared_split_text]

        lines = [scraped_text[uid] for uid in user_ids if uid in scraped_text]
        lines += [shared_split_text[uid] for uid in split_uids]
        if not lines:
            continue

        # Compute bot-level totals (USD and INR per account, then summed)
        total_ewallet_usd = 0.0
        total_ewallet_inr = 0.0
        total_credit_usd = 0.0
        total_credit_inr = 0.0
        total_remaining_usd = 0.0
        total_remaining_inr = 0.0
        total_rewards_usd = 0.0
        total_rewards_inr = 0.0
        total_activation_usd = 0.0
        months_to_zero = []   # per-account months until remaining reaches zero
        shared_notes = []

        for uid in user_ids:
            if uid not in scraped_data:
                continue
            d = scraped_data[uid]
            is_91 = account_is_91.get(uid, False)
            ew = d.get("e_wallet_balance", 0.0)
            cr = full_cr = effective_credit(d)
            rem = d.get("remaining", 0.0)
            rw = d.get("total_rewards", 0.0)
            if uid in shared_status:
                # Owner bot (Manav): credit minus Ranjitha's share
                cfg = shared_accounts[uid]
                ranj_cr, cr = daily_split(cr, shared_status[uid][0], cfg)
                shared_notes.append(
                    f"🤝 *{uid}* shared: Ranjitha share ${ranj_cr:,.2f} "
                    f"(₹{returns_inr(ranj_cr, is_91):,.2f}) deducted from Total Daily Credit"
                )
            total_ewallet_usd += ew
            total_ewallet_inr += returns_inr(ew, is_91)
            total_credit_usd += cr
            total_credit_inr += returns_inr(cr, is_91)
            total_remaining_usd += rem
            total_remaining_inr += returns_inr(rem, is_91)
            total_rewards_usd += rw
            total_rewards_inr += returns_inr(rw, is_91)
            act = account_active_inv.get(uid, 0.0)
            if uid in shared_status:
                act = max(act - shared_accounts[uid]["split_share_usd"], 0.0) if shared_status[uid][0] else act
            total_activation_usd += act
            if full_cr > 0 and rem > 0:
                months_to_zero.append(rem / full_cr / 30)

        for uid in split_uids:
            # Split bot (Ranjitha): her fixed share is added to Total Daily Credit
            if uid not in shared_status:  # scrape failed — no credit data
                continue
            cfg = shared_accounts[uid]
            is_91 = account_is_91.get(uid, False)
            ranj_cr, _ = daily_split(effective_credit(scraped_data[uid]), shared_status[uid][0], cfg)
            total_credit_usd += ranj_cr
            total_credit_inr += returns_inr(ranj_cr, is_91)
            if shared_status[uid][0] and ranj_cr > 0:
                total_activation_usd += min(cfg["split_share_usd"], account_active_inv.get(uid, 0.0))
            shared_notes.append(
                f"🤝 *{uid}* shared: your share ${ranj_cr:,.2f} "
                f"(₹{returns_inr(ranj_cr, is_91):,.2f}) included in Total Daily Credit"
            )

        # Count successful accounts (not errors)
        success_count = len([l for l in lines if l.startswith("✅")])

        # Extract group name from bot_name: rm_daily_txns_manav_bot → Manav
        group_label = bot_name.replace("rm_daily_txns_", "").replace("_bot", "").capitalize()

        summary_footer = (
            "\n\n━━━━━━━━━━━━━━━━━━━━\n"
            f"💰 *Total E-Wallet:* ${total_ewallet_usd:,.2f} (₹{total_ewallet_inr:,.2f})\n"
            f"📈 *Total Daily Credit:* ${total_credit_usd:,.2f} (₹{total_credit_inr:,.2f})\n"
            f"💼 *Total Activation Amount:* ${total_activation_usd:,.2f}\n"
            f"🏦 *Total Remaining:* ${total_remaining_usd:,.2f} (₹{total_remaining_inr:,.2f})\n"
            f"🏆 *Total Rewards:* ${total_rewards_usd:,.2f} (₹{total_rewards_inr:,.2f})"
        )
        if months_to_zero:
            avg_months = sum(months_to_zero) / len(months_to_zero)
            summary_footer += (
                f"\n⏳ *Avg. time for remaining to reach zero:* ~{avg_months:.1f} months "
                f"(avg of {len(months_to_zero)} accounts)"
            )
        if shared_notes:
            summary_footer += "\n" + "\n".join(shared_notes)

        message = (
            f"📊 *Daily Automated Summary — {group_label}*\n"
            f"👥 {success_count} account{'s' if success_count != 1 else ''}\n\n"
            + "\n\n".join(lines) + summary_footer
        )

        # Send to group's own bot
        send_to_bot(bot_name, bot_config, message)
        # Poornima group: also send to manav and others bots
        if bot_name == "rm_daily_txns_poornima_bot":
            send_to_bot("rm_daily_txns_manav_bot", bot_config, message)
            send_to_bot("rm_daily_txns_others_bot", bot_config, message)
        # Other groups: send to others bot
        elif bot_name not in ("rm_daily_txns_others_bot", "rm_daily_txns_prithvi_bot", "rm_daily_txns_roopa_bot", "rm_daily_txns_gayathri_bot", "rm_daily_txns_navya_bot"):
            send_to_bot("rm_daily_txns_others_bot", bot_config, message)
        # Prithvi & Ranjitha groups: also send to manav bot
        if bot_name in ("rm_daily_txns_prithvi_bot", "rm_daily_txns_ranjitha_bot"):
            send_to_bot("rm_daily_txns_manav_bot", bot_config, message)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--bot", help="Run only this bot (e.g. rm_daily_txns_pavana_bot)")
    parser.add_argument("--exclude-manjula", action="store_true", help="Exclude manjula group from daily report")
    parser.add_argument("--commission", action="store_true", help="Send Sujatha commission status to manav bot only")
    args = parser.parse_args()
    main(only_bot=args.bot, exclude_manjula=args.exclude_manjula, commission_only=args.commission)
