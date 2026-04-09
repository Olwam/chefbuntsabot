import os
import re
import json
import time
import math
import base64
import tempfile
import traceback
import threading
from datetime import datetime, timezone
from http.server import HTTPServer, BaseHTTPRequestHandler

import requests
import telebot
from openai import OpenAI

# =============================================================================
# CONFIG
# =============================================================================

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o")
PORT = int(os.getenv("PORT", "5000"))

DATA_FILE = os.getenv("DATA_FILE", "bot_data.json")
USER_COOLDOWN_SECONDS = int(os.getenv("USER_COOLDOWN_SECONDS", "20"))
MAX_SIGNALS_HISTORY = int(os.getenv("MAX_SIGNALS_HISTORY", "500"))
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "20"))

bot = telebot.TeleBot(TOKEN)
client = OpenAI(api_key=OPENAI_API_KEY)
http = requests.Session()

DATA_LOCK = threading.RLock()
COOLDOWN_LOCK = threading.RLock()
LAST_REQUEST_AT = {}
ALERTED_NEWS_IDS = set()

# =============================================================================
# AI PROMPT
# =============================================================================

SYSTEM_PROMPT = """
You are a senior proprietary forex trader with 20+ years of live chart-reading experience.

Your job:
- Analyze the chart image.
- Return the single most logical trade idea available.
- You must be decisive.
- You should still avoid nonsense or random entries.
- If the chart is readable, give a trade.
- Only return no_signal=true if the chart is completely unreadable.

Trading style:
- Use current visible structure, momentum, nearby zones, and nearest logical target.
- Prefer the strongest current directional bias.
- If structure is mixed, use the most recent impulsive direction.
- Entry should be near current price or nearest logical reaction zone.
- Stop loss must be placed at a real invalidation point.
- Take profit must target a real structure/liquidity level.
- Prefer RR >= 2.0, but if the chart does not allow it cleanly, still give the best setup available.

Price scaling:
- XAUUSD: use prices exactly as shown
- XAGUSD: use prices exactly as shown
- Forex majors: use prices exactly as shown
- JPY pairs: use prices exactly as shown
- Indices: use prices exactly as shown
- Do not divide or multiply unless clearly impossible

Return ONLY valid JSON matching this structure:
{
  "no_signal": false,
  "pair": "XAUUSD",
  "timeframe": "M15",
  "direction": "BUY",
  "entry": 3245.5,
  "stop_loss": 3238.2,
  "take_profit": 3261.0,
  "rr": 2.1,
  "confidence": 78,
  "reason": "Bullish structure with momentum from support targeting recent highs.",
  "market_regime": "trending",
  "setup_quality": "good"
}

Rules:
- direction must be BUY or SELL
- confidence must be integer 35-95
- setup_quality must be one of: weak, okay, good, strong
- market_regime must be one of: trending, pullback, reversal, range, mixed
- reason must be one short sentence
- if no_signal is true, still fill pair/timeframe if visible, and set reason
""".strip()

USER_TEXT = "Analyze this trading chart image and return only JSON."

# =============================================================================
# DATA HELPERS
# =============================================================================

def default_data():
    return {
        "users": [],
        "signals": [],
        "stats": {},
        "watchlists": {},
        "balances": {}
    }

def load_data():
    with DATA_LOCK:
        if not os.path.exists(DATA_FILE):
            return default_data()
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return default_data()
            base = default_data()
            base.update(data)
            return base
        except Exception:
            return default_data()

def save_data(data):
    with DATA_LOCK:
        tmp_path = f"{DATA_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, DATA_FILE)

def register_user(chat_id: int):
    data = load_data()
    if chat_id not in data["users"]:
        data["users"].append(chat_id)
        save_data(data)

def safe_send_message(chat_id: int, text: str):
    try:
        bot.send_message(chat_id, text)
    except Exception as e:
        print(f"Send error for {chat_id}: {e}")

def broadcast(message: str):
    data = load_data()
    for chat_id in data["users"]:
        safe_send_message(chat_id, message)

# =============================================================================
# COOLDOWN
# =============================================================================

def get_cooldown_remaining(chat_id: int) -> int:
    with COOLDOWN_LOCK:
        last_ts = LAST_REQUEST_AT.get(chat_id)
        if last_ts is None:
            return 0
        elapsed = time.time() - last_ts
        remain = USER_COOLDOWN_SECONDS - int(elapsed)
        return max(remain, 0)

def mark_request(chat_id: int):
    with COOLDOWN_LOCK:
        LAST_REQUEST_AT[chat_id] = time.time()

# =============================================================================
# NEWS
# =============================================================================

def fetch_calendar_events():
    try:
        url = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
        r = http.get(url, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, list) else []
    except Exception as e:
        print(f"Calendar fetch error: {e}")
        return []

def parse_event_datetime(date_str: str):
    if not date_str:
        return None
    try:
        dt = datetime.fromisoformat(date_str)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None

def fetch_todays_high_impact_news():
    today = datetime.now(timezone.utc).date()
    high_impact = []
    for e in fetch_calendar_events():
        if str(e.get("impact", "")).lower() != "high":
            continue
        dt = parse_event_datetime(e.get("date", ""))
        if dt and dt.date() == today:
            high_impact.append(e)
    high_impact.sort(key=lambda x: parse_event_datetime(x.get("date", "")) or datetime.max.replace(tzinfo=timezone.utc))
    return high_impact

def event_id(e: dict) -> str:
    return f"{e.get('date','')}|{e.get('country','')}|{e.get('title','')}"

def format_news_event(e: dict) -> str:
    title = e.get("title", "Unknown Event")
    country = e.get("country", "")
    forecast = e.get("forecast", "—")
    previous = e.get("previous", "—")
    dt = parse_event_datetime(e.get("date", ""))
    time_part = dt.strftime("%H:%M UTC / %H:%M SAST") if dt else "TBA"
    return f"🔴 {country} — {title}\n⏰ {time_part}\n📊 Forecast: {forecast} | Previous: {previous}"

def check_upcoming_news():
    try:
        now_utc = datetime.now(timezone.utc)
        for e in fetch_calendar_events():
            if str(e.get("impact", "")).lower() != "high":
                continue
            dt = parse_event_datetime(e.get("date", ""))
            if not dt:
                continue
            diff_minutes = (dt - now_utc).total_seconds() / 60.0
            eid = event_id(e)
            if 28 <= diff_minutes <= 32 and eid not in ALERTED_NEWS_IDS:
                ALERTED_NEWS_IDS.add(eid)
                country = e.get("country", "")
                title = e.get("title", "")
                forecast = e.get("forecast", "—")
                previous = e.get("previous", "—")
                broadcast(
                    "⚠️ NEWS ALERT — 30 MIN WARNING\n\n"
                    f"🔴 {country} — {title}\n"
                    f"📊 Forecast: {forecast} | Previous: {previous}\n"
                    f"⏰ Release in ~30 minutes.\n"
                    "📌 Avoid opening fresh trades into the spike."
                )
    except Exception as e:
        print(f"News check error: {e}")

# =============================================================================
# UTC SCHEDULER
# =============================================================================

LAST_RUN_MARKS = set()

def once_per_minute(key: str) -> bool:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    mark = f"{key}|{now}"
    if mark in LAST_RUN_MARKS:
        return False
    LAST_RUN_MARKS.add(mark)
    if len(LAST_RUN_MARKS) > 5000:
        LAST_RUN_MARKS.clear()
    return True

def send_morning_brief():
    events = fetch_todays_high_impact_news()
    now_str = datetime.now(timezone.utc).strftime("%A, %d %B %Y")
    if events:
        lines = [f"☀️ DAILY BRIEF — {now_str}", "", "📅 High-Impact News Today:"]
        for e in events:
            lines.append("")
            lines.append(format_news_event(e))
        lines.append("")
        lines.append("⚠️ Plan around these releases. Patience is edge.")
        broadcast("\n".join(lines))
    else:
        broadcast(
            f"☀️ DAILY BRIEF — {now_str}\n\n"
            "✅ No high-impact news scheduled today.\n"
            "Clean trading conditions expected."
        )

def send_london_open():
    data = load_data()
    broadcast(
        "🇬🇧 LONDON KILLZONE — NOW OPEN\n\n"
        "⏰ 07:00 UTC / 09:00 SAST\n\n"
        "🎯 Focus:\n"
        "• Asian high/low sweeps\n"
        "• BOS on M15/M30\n"
        "• OB/FVG reactions\n"
        "• Strong displacement candles\n\n"
        "📸 Send your chart."
    )
    for uid, wl in data.get("watchlists", {}).items():
        if wl:
            safe_send_message(
                int(uid),
                "👁 Your Watchlist — London Open\n\n"
                f"{', '.join(wl)}\n\n"
                "Check these pairs now."
            )

def send_newyork_open():
    data = load_data()
    broadcast(
        "🇺🇸 NEW YORK KILLZONE — NOW OPEN\n\n"
        "⏰ 12:30 UTC / 14:30 SAST\n\n"
        "🎯 Focus:\n"
        "• London high/low sweeps\n"
        "• Sharp displacement from key zones\n"
        "• Continuation or CHoCH reversal setups\n\n"
        "📸 Send your chart."
    )
    for uid, wl in data.get("watchlists", {}).items():
        if wl:
            safe_send_message(
                int(uid),
                "👁 Your Watchlist — New York Open\n\n"
                f"{', '.join(wl)}\n\n"
                "Check these pairs now."
            )

def send_london_close():
    broadcast(
        "🔔 LONDON SESSION CLOSING\n\n"
        "⏰ 16:00 UTC / 18:00 SAST\n\n"
        "Checklist:\n"
        "• Move SL to breakeven where valid\n"
        "• Avoid random late entries\n"
        "• Log your result with /win or /loss\n"
        "• Review your trades"
    )

def run_scheduler():
    while True:
        try:
            now = datetime.now(timezone.utc)
            hhmm = now.strftime("%H:%M")

            if hhmm == "06:30" and once_per_minute("morning_brief"):
                send_morning_brief()

            if hhmm == "07:00" and once_per_minute("london_open"):
                send_london_open()

            if hhmm == "12:30" and once_per_minute("newyork_open"):
                send_newyork_open()

            if hhmm == "16:00" and once_per_minute("london_close"):
                send_london_close()

            if now.minute in (0, 30) and once_per_minute("news_check"):
                check_upcoming_news()

        except Exception as e:
            print(f"Scheduler error: {e}")

        time.sleep(5)

# =============================================================================
# LOT SIZE
# =============================================================================

def normalize_symbol(symbol: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", symbol.upper())

def estimate_lot_size(symbol: str, entry: float, stop_loss: float, account_balance: float):
    """
    Approximate lot sizing for common symbols.
    Exact values vary by broker contract specs.
    """
    if not account_balance or account_balance <= 0:
        return None, "No balance set."
    stop_distance = abs(entry - stop_loss)
    if stop_distance <= 0:
        return None, "Invalid stop distance."

    risk_amount = account_balance * 0.01
    sym = normalize_symbol(symbol)

    # $ per 1.0 full price move for 1.0 lot
    dollars_per_one_move = None
    note = "Estimated using standard contract assumptions."

    if sym == "XAUUSD":
        dollars_per_one_move = 100.0  # 100 oz per lot
    elif sym == "XAGUSD":
        dollars_per_one_move = 5000.0  # common CFD assumption
    elif "NAS100" in sym or sym == "NAS" or "USTEC" in sym:
        dollars_per_one_move = 1.0
    elif "US30" in sym or "DJI" in sym or "WS30" in sym:
        dollars_per_one_move = 1.0
    elif len(sym) >= 6 and sym.endswith("JPY"):
        # Approximation for JPY-quoted FX pairs converted to USD
        dollars_per_one_move = 100000.0 / max(entry, 1.0)
    elif len(sym) >= 6:
        # Standard major FX approximation where quote currency ~ USD
        dollars_per_one_move = 100000.0
    else:
        return None, "Unsupported symbol for lot estimation."

    risk_per_lot = stop_distance * dollars_per_one_move
    if risk_per_lot <= 0:
        return None, "Invalid risk-per-lot."

    lots = risk_amount / risk_per_lot
    if not math.isfinite(lots) or lots <= 0:
        return None, "Lot size calc failed."

    lots = round(max(lots, 0.01), 2)
    if lots > 100:
        return None, "Estimated lot size unrealistic; check balance or symbol specs."

    return lots, note

# =============================================================================
# OPENAI ANALYSIS
# =============================================================================

def call_openai_chart_analysis(image_b64: str) -> dict:
    """
    Uses Chat Completions with image input + JSON mode for broad compatibility.
    """
    response = client.chat.completions.create(
        model=OPENAI_MODEL,
        temperature=0.2,
        max_tokens=450,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": USER_TEXT},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}
                    }
                ]
            }
        ],
    )
    content = response.choices[0].message.content
    return json.loads(content)

def coerce_float(value):
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        raise ValueError("Value is not numeric.")
    cleaned = re.sub(r"[^0-9.\-]", "", value)
    if cleaned.count(".") > 1:
        raise ValueError("Invalid float format.")
    return float(cleaned)

def sanitize_analysis(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("AI response was not a JSON object.")

    no_signal = bool(raw.get("no_signal", False))
    pair = str(raw.get("pair", "")).strip().upper() or "UNKNOWN"
    timeframe = str(raw.get("timeframe", "")).strip().upper() or "UNKNOWN"
    direction = str(raw.get("direction", "")).strip().upper()

    reason = str(raw.get("reason", "")).strip()
    market_regime = str(raw.get("market_regime", "mixed")).strip().lower()
    setup_quality = str(raw.get("setup_quality", "okay")).strip().lower()

    valid_regimes = {"trending", "pullback", "reversal", "range", "mixed"}
    valid_qualities = {"weak", "okay", "good", "strong"}

    if market_regime not in valid_regimes:
        market_regime = "mixed"
    if setup_quality not in valid_qualities:
        setup_quality = "okay"

    confidence = int(raw.get("confidence", 55))
    confidence = max(35, min(confidence, 95))

    if no_signal:
        return {
            "no_signal": True,
            "pair": pair,
            "timeframe": timeframe,
            "direction": "",
            "entry": None,
            "stop_loss": None,
            "take_profit": None,
            "rr": None,
            "confidence": confidence,
            "reason": reason or "Chart unreadable.",
            "market_regime": market_regime,
            "setup_quality": setup_quality,
        }

    if direction not in {"BUY", "SELL"}:
        raise ValueError("Invalid direction.")

    entry = coerce_float(raw.get("entry"))
    stop_loss = coerce_float(raw.get("stop_loss"))
    take_profit = coerce_float(raw.get("take_profit"))
    rr = float(raw.get("rr", 0))

    if entry <= 0 or stop_loss <= 0 or take_profit <= 0:
        raise ValueError("Prices must be positive.")

    # Basic directional validation
    if direction == "BUY":
        if not (stop_loss < entry < take_profit):
            raise ValueError("BUY structure invalid.")
    elif direction == "SELL":
        if not (take_profit < entry < stop_loss):
            raise ValueError("SELL structure invalid.")

    # If rr is poor, recompute a rough effective RR from prices
    risk = abs(entry - stop_loss)
    reward = abs(take_profit - entry)
    if risk <= 0:
        raise ValueError("Risk distance invalid.")
    effective_rr = round(reward / risk, 2)
    if rr <= 0:
        rr = effective_rr
    else:
        rr = round(rr, 2)

    if not reason:
        reason = "Structure and momentum support the trade toward the nearest target."

    return {
        "no_signal": False,
        "pair": pair,
        "timeframe": timeframe,
        "direction": direction,
        "entry": round(entry, 5),
        "stop_loss": round(stop_loss, 5),
        "take_profit": round(take_profit, 5),
        "rr": effective_rr,
        "confidence": confidence,
        "reason": reason,
        "market_regime": market_regime,
        "setup_quality": setup_quality,
    }

def analyze_chart_bytes(image_bytes: bytes) -> dict:
    image_b64 = base64.b64encode(image_bytes).decode("utf-8")

    # retry once if parse/validation fails
    last_error = None
    for _ in range(2):
        try:
            raw = call_openai_chart_analysis(image_b64)
            return sanitize_analysis(raw)
        except Exception as e:
            last_error = e
            time.sleep(0.8)

    raise RuntimeError(f"AI analysis failed: {last_error}")

# =============================================================================
# TELEGRAM FORMATTERS
# =============================================================================

def format_signal_text(analysis: dict, chat_id: int) -> str:
    if analysis["no_signal"]:
        return (
            f"🚫 SIGNAL RESULT\n\n"
            f"Pair: {analysis['pair']}\n"
            f"Timeframe: {analysis['timeframe']}\n"
            f"Confidence: {analysis['confidence']}%\n"
            f"Market Regime: {analysis['market_regime']}\n"
            f"Setup Quality: {analysis['setup_quality']}\n\n"
            f"Reason: {analysis['reason']}"
        )

    data = load_data()
    balance = data["balances"].get(str(chat_id))
    lot_text = ""

    if balance:
        lots, note = estimate_lot_size(
            analysis["pair"],
            analysis["entry"],
            analysis["stop_loss"],
            balance
        )
        if lots:
            lot_text = (
                f"\nEstimated Lot Size (1% risk on ${balance:,.2f}): {lots} lots"
                f"\nNote: {note}"
            )

    return (
        "🚨 CHEFBUNTSA SIGNAL\n\n"
        f"📊 {analysis['pair']} | {analysis['timeframe']}\n\n"
        f"Direction: {analysis['direction']}\n"
        f"Entry: {analysis['entry']}\n"
        f"Stop Loss: {analysis['stop_loss']}\n"
        f"Take Profit: {analysis['take_profit']}\n"
        f"RR: 1:{analysis['rr']}\n"
        f"Confidence: {analysis['confidence']}%\n"
        f"Market Regime: {analysis['market_regime']}\n"
        f"Setup Quality: {analysis['setup_quality']}\n\n"
        f"Reason: {analysis['reason']}"
        f"{lot_text}"
    )

def save_signal_history(chat_id: int, analysis: dict):
    data = load_data()
    data["signals"].append({
        "chat_id": chat_id,
        "time": datetime.now(timezone.utc).isoformat(),
        "pair": analysis.get("pair"),
        "timeframe": analysis.get("timeframe"),
        "direction": analysis.get("direction"),
        "confidence": analysis.get("confidence"),
        "setup_quality": analysis.get("setup_quality"),
        "signal": analysis,
    })
    if len(data["signals"]) > MAX_SIGNALS_HISTORY:
        data["signals"] = data["signals"][-MAX_SIGNALS_HISTORY:]
    save_data(data)

# =============================================================================
# COMMANDS
# =============================================================================

@bot.message_handler(commands=["start"])
def cmd_start(message):
    register_user(message.chat.id)
    bot.reply_to(
        message,
        "👋 Chefbuntsa Forex Bot is live.\n\n"
        "Send an M15 / M30 / H1 chart screenshot for analysis.\n\n"
        "Commands:\n"
        "/news — Today's high-impact news\n"
        "/lot 1000 — Set account balance for estimated lot sizing\n"
        "/watch EURUSD XAUUSD — Add to watchlist\n"
        "/unwatch EURUSD — Remove from watchlist\n"
        "/win — Log a winning trade\n"
        "/loss — Log a losing trade\n"
        "/stats — View your stats\n"
        "/help — Help"
    )

@bot.message_handler(commands=["help"])
def cmd_help(message):
    register_user(message.chat.id)
    bot.reply_to(
        message,
        "📖 How to use the bot\n\n"
        "1) Open MT4 / MT5 / TradingView\n"
        "2) Screenshot your chart\n"
        "3) Send the screenshot here\n"
        "4) Receive one structured trade idea\n\n"
        "Alerts:\n"
        "• 06:30 UTC / 08:30 SAST — Daily brief\n"
        "• 07:00 UTC / 09:00 SAST — London open\n"
        "• 12:30 UTC / 14:30 SAST — New York open\n"
        "• 16:00 UTC / 18:00 SAST — London close\n"
        "• ~30 min before high-impact news\n\n"
        "Risk warning: This is an educational assistant, not guaranteed financial advice."
    )

@bot.message_handler(commands=["news"])
def cmd_news(message):
    register_user(message.chat.id)
    events = fetch_todays_high_impact_news()
    if not events:
        bot.reply_to(message, "✅ No high-impact news scheduled today.")
        return

    lines = ["📅 Today's High-Impact News:"]
    for e in events:
        lines.append("")
        lines.append(format_news_event(e))
    bot.reply_to(message, "\n".join(lines))

@bot.message_handler(commands=["lot"])
def cmd_lot(message):
    register_user(message.chat.id)
    parts = message.text.strip().split(maxsplit=1)
    if len(parts) < 2:
        bot.reply_to(message, "Usage: /lot 1000")
        return
    try:
        balance = float(parts[1].replace(",", "").strip())
        if balance <= 0:
            raise ValueError
        data = load_data()
        data["balances"][str(message.chat.id)] = balance
        save_data(data)
        bot.reply_to(
            message,
            f"✅ Balance set to ${balance:,.2f}\n"
            f"Risk per trade at 1%: ${balance * 0.01:,.2f}"
        )
    except Exception:
        bot.reply_to(message, "❌ Invalid amount. Example: /lot 1000")

@bot.message_handler(commands=["watch"])
def cmd_watch(message):
    register_user(message.chat.id)
    data = load_data()
    uid = str(message.chat.id)
    data["watchlists"].setdefault(uid, [])

    parts = message.text.strip().split()
    if len(parts) < 2:
        current = data["watchlists"][uid]
        if current:
            bot.reply_to(message, "👁 Your watchlist:\n" + ", ".join(current))
        else:
            bot.reply_to(message, "👁 Your watchlist is empty.")
        return

    added = []
    for pair in parts[1:]:
        pair = pair.upper()
        if pair not in data["watchlists"][uid]:
            data["watchlists"][uid].append(pair)
            added.append(pair)

    save_data(data)
    bot.reply_to(message, f"✅ Added: {', '.join(added) if added else 'Nothing new added'}")

@bot.message_handler(commands=["unwatch"])
def cmd_unwatch(message):
    register_user(message.chat.id)
    data = load_data()
    uid = str(message.chat.id)
    data["watchlists"].setdefault(uid, [])

    parts = message.text.strip().split()
    if len(parts) < 2:
        bot.reply_to(message, "Usage: /unwatch EURUSD")
        return

    removed = []
    for pair in parts[1:]:
        pair = pair.upper()
        if pair in data["watchlists"][uid]:
            data["watchlists"][uid].remove(pair)
            removed.append(pair)

    save_data(data)
    bot.reply_to(message, f"✅ Removed: {', '.join(removed) if removed else 'Nothing found'}")

def update_stats(chat_id: int, win: bool):
    data = load_data()
    uid = str(chat_id)
    data["stats"].setdefault(uid, {"wins": 0, "losses": 0})
    if win:
        data["stats"][uid]["wins"] += 1
    else:
        data["stats"][uid]["losses"] += 1
    save_data(data)
    return data["stats"][uid]

@bot.message_handler(commands=["win"])
def cmd_win(message):
    register_user(message.chat.id)
    stats = update_stats(message.chat.id, True)
    wins = stats["wins"]
    losses = stats["losses"]
    total = wins + losses
    wr = round((wins / total) * 100) if total else 0
    bot.reply_to(message, f"✅ Win logged.\nRecord: {wins}W / {losses}L\nWin Rate: {wr}%")

@bot.message_handler(commands=["loss"])
def cmd_loss(message):
    register_user(message.chat.id)
    stats = update_stats(message.chat.id, False)
    wins = stats["wins"]
    losses = stats["losses"]
    total = wins + losses
    wr = round((wins / total) * 100) if total else 0
    bot.reply_to(message, f"❌ Loss logged.\nRecord: {wins}W / {losses}L\nWin Rate: {wr}%")

@bot.message_handler(commands=["stats"])
def cmd_stats(message):
    register_user(message.chat.id)
    data = load_data()
    uid = str(message.chat.id)
    stats = data["stats"].get(uid, {"wins": 0, "losses": 0})
    wins = stats["wins"]
    losses = stats["losses"]
    total = wins + losses
    wr = round((wins / total) * 100) if total else 0

    user_signals = [s for s in data["signals"] if s.get("chat_id") == message.chat.id]
    bot.reply_to(
        message,
        f"📊 Your Stats\n\n"
        f"Wins: {wins}\n"
        f"Losses: {losses}\n"
        f"Total Trades Logged: {total}\n"
        f"Win Rate: {wr}%\n"
        f"Signals Received: {len(user_signals)}"
    )

# =============================================================================
# PHOTO HANDLER
# =============================================================================

@bot.message_handler(content_types=["photo"])
def handle_photo(message):
    register_user(message.chat.id)

    remaining = get_cooldown_remaining(message.chat.id)
    if remaining > 0:
        bot.reply_to(message, f"⏳ Cooldown active. Try again in {remaining}s.")
        return

    mark_request(message.chat.id)

    temp_path = None
    try:
        bot.reply_to(message, "📸 Chart received. Analyzing...")

        file_info = bot.get_file(message.photo[-1].file_id)
        downloaded = bot.download_file(file_info.file_path)

        if not downloaded:
            raise RuntimeError("Could not download image.")
        if len(downloaded) > 12 * 1024 * 1024:
            raise RuntimeError("Image too large. Please send a smaller screenshot.")

        with tempfile.NamedTemporaryFile(delete=False, suffix=".jpg") as tmp:
            tmp.write(downloaded)
            temp_path = tmp.name

        analysis = analyze_chart_bytes(downloaded)
        text = format_signal_text(analysis, message.chat.id)
        bot.reply_to(message, text)
        save_signal_history(message.chat.id, analysis)

        print(f"✅ Signal sent to {message.chat.id}: {analysis.get('pair')} {analysis.get('direction')}")

    except Exception as e:
        bot.reply_to(message, f"❌ Error: {e}")
        print("🚨 PHOTO HANDLER ERROR:\n", traceback.format_exc())
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except Exception:
                pass

@bot.message_handler(func=lambda message: True)
def handle_text(message):
    register_user(message.chat.id)
    bot.reply_to(message, "📷 Send a chart screenshot to get a signal.\nType /help for commands.")

# =============================================================================
# HEALTH SERVER
# =============================================================================

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK - Chefbuntsa Forex Bot is running")

    def log_message(self, format, *args):
        return

def run_health_server():
    server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
    print(f"🌐 Health server running on port {PORT}")
    server.serve_forever()

# =============================================================================
# STARTUP
# =============================================================================

def main():
    health_thread = threading.Thread(target=run_health_server, daemon=True)
    scheduler_thread = threading.Thread(target=run_scheduler, daemon=True)

    health_thread.start()
    scheduler_thread.start()

    print(f"🚀 Chefbuntsa Forex Bot running on {OPENAI_MODEL}")
    print("📅 UTC scheduler enabled")
    print("⚠️ News checks at minute 00 and 30")
    bot.infinity_polling(timeout=30, long_polling_timeout=30)

if __name__ == "__main__":
    main()