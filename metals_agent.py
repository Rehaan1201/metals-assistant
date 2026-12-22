"""
Metals Investment Assistant

A command-line AI agent that values a gold, silver and Indian-equity portfolio from
live market data. Claude decides which of the 12 tools to call and explains the result.

Setup:  pip install -r requirements.txt
        copy .env.example to .env and add your keys
        copy portfolio.example.json to portfolio.json and enter your holdings
Run:    python metals_agent.py
Demo:   python metals_agent.py --demo     (sample data, no keys or internet needed)
"""

import requests
import json
import os
import sys
import base64
import io
import webbrowser
from dotenv import load_dotenv
from datetime import datetime, date

load_dotenv()

DEMO = "--demo" in sys.argv or os.getenv("METALS_DEMO") == "1"
YOUTUBE_KEY = os.getenv("YOUTUBE_API_KEY")
MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Demo runs keep their files apart, so they never touch your real history.
DATA_DIR = os.path.join(BASE_DIR, "demo_output") if DEMO else BASE_DIR
os.makedirs(DATA_DIR, exist_ok=True)
MEMORY_FILE = os.path.join(DATA_DIR, "memory.json")
HISTORY_FILE = os.path.join(DATA_DIR, "portfolio_history.json")
CHANNEL_CACHE_FILE = os.path.join(DATA_DIR, "youtube_channel_cache.json")
DASHBOARD_FILE = os.path.join(DATA_DIR, "dashboard.html")

OZ = 31.1035  # grams per troy ounce

# ============================================================
# PORTFOLIO: read from portfolio.json (private, never committed)
# ============================================================
def _load_config():
    own = os.path.join(BASE_DIR, "portfolio.json")
    path = own if os.path.exists(own) and not DEMO else os.path.join(BASE_DIR, "portfolio.example.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f), path == own


CONFIG, USING_OWN_PORTFOLIO = _load_config()
PHYSICAL = CONFIG["physical"]
# "metal" on an ETF tells the what-if simulator which price it follows (leave out if none).
MY_PORTFOLIO = {"stocks": CONFIG["stocks"], "etfs": CONFIG["etfs"]}

# What a dealer/jeweller typically pays you vs the local market rate when you SELL.
# Ask your dealer for their real buy-back rate and put it here.
SELL_HAIRCUT = {"gold": 0.97, "silver": 0.97}

# Your local market rate = benchmark rate (IBJA / what you enter with `set prices`) x this markup.
LOCAL_MARKUP = 1.12

# Price you'd pay to BUY physical (GST 3% + typical premium). Used only for swap maths.
BUY_PREMIUM = {"gold": 1.04, "silver": 1.04}

# Used until you calibrate with `set prices ...` (local Rs rate / international x USDINR).
DEFAULT_DOMESTIC_FACTOR = {"gold": 1.06, "silver": 1.06}

# Tax estimate on gains when you sell physical gold to swap. 12.5% = long-term (held 24m+).
# Short-term gains are taxed at your slab rate — change this if that applies. Confirm with a CA.
GAINS_TAX_RATE = 0.125

# Price alerts, in Rs per gram at local rates (or Rs per share)
PRICE_ALERTS = CONFIG["price_alerts"]

# Gold/silver ratio ladder.
# Gold -> silver: share of the ORIGINAL gold grams to swap at each ratio level.
SWAP_TO_SILVER_LADDER = {int(k): v for k, v in CONFIG["swap_to_silver_ladder"].items()}
# Silver -> gold: share of the swapped silver to convert back at each level.
SWAP_BACK_LADDER = {int(k): v for k, v in CONFIG["swap_back_ladder"].items()}
RATIO_CONTEXT = "Since 1971 avg ~60; 2010s avg ~68; 2020s avg ~80; extremes: 125 (Mar 2020), ~107 (Apr 2025), ~45 (Jan 2026)."

# ============================================================
# YOUTUBE CHANNELS — balanced mix
# handle = YouTube @handle (cheap lookup). If a handle fails, the name is searched once and cached.
# ============================================================
YOUTUBE_CHANNELS = [
    # Data & industry bodies
    {"name": "World Gold Council",   "handle": "@worldgoldcouncil", "type": "data / industry body (pro-gold, but data-driven)"},
    {"name": "Kitco NEWS",           "handle": "@kitco",            "type": "metals news & analyst interviews (dealer-owned)"},
    {"name": "CME Group",            "handle": "@CMEGroup",         "type": "futures market data & education"},
    # Mainstream markets news — covers the Fed, dollar, rates that are driving metals now
    {"name": "Bloomberg Television", "handle": "@markets",          "type": "mainstream markets news"},
    {"name": "CNBC Television",      "handle": "@CNBCtelevision",   "type": "mainstream markets news"},
    {"name": "Reuters",              "handle": "@Reuters",          "type": "mainstream news"},
    # India — MCX levels, rupee, duty, local demand
    {"name": "Business Today",       "handle": "@BusinessToday",    "type": "Indian business news (commodity segments)"},
    {"name": "Zee Business",         "handle": "@ZeeBusiness",      "type": "Indian business news (Commodity LIVE)"},
    {"name": "CNBC-TV18",            "handle": "@cnbctv18india",    "type": "Indian business news"},
    # One long-form bullish voice, so the bull case is still represented
    {"name": "Palisades Gold Radio", "handle": "@PalisadesGoldRadio", "type": "long-form interviews (strongly bullish)"},
]
YT_KEYWORDS = ["gold", "silver", "bullion", "precious", "metal", "mcx", "fed", "rate hike",
               "rate cut", "dollar", "inflation", "comex", "ratio"]

# ============================================================
# SMALL HELPERS
# ============================================================
def _load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r") as f:
                return json.load(f)
        except Exception as e:
            print(f"  ⚠️ Could not read {os.path.basename(path)}: {e}")
    return default


def _save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


def load_memory():
    m = _load_json(MEMORY_FILE, {})
    # older memory.json files miss some keys -> this was the crash on quit
    m.setdefault("sessions", [])
    m.setdefault("notes", [])
    m.setdefault("last_prices", {})
    m.setdefault("last_verdicts", {})
    m.setdefault("local_prices", {})        # {"gold": 10000, "silver": 130, "date": "..."}
    m.setdefault("domestic_factor", {})     # calibrated from local prices
    m.setdefault("ratio_alerts_fired", [])  # ladder levels already alerted
    return m


def save_memory(memory):
    # keep verdict history from growing forever
    v = memory.get("last_verdicts", {})
    if len(v) > 40:
        memory["last_verdicts"] = dict(list(v.items())[-40:])
    _save_json(MEMORY_FILE, memory)


MEMORY = load_memory()


# Fixed, made-up prices for --demo: (current, previous close)
DEMO_PRICES = {
    "GC=F": (4000.0, 3980.0), "SI=F": (50.0, 49.5), "USDINR=X": (90.0, 89.9),
    "PL=F": (1500.0, 1490.0), "PA=F": (1400.0, 1405.0),
    "RELIANCE.NS": (1500.0, 1490.0), "HDFCGOLD.NS": (110.0, 109.0), "HDFCSILVER.NS": (140.0, 139.0),
}


def _yahoo_price(symbol):
    if DEMO:
        return DEMO_PRICES[symbol]
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=5d"
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
    meta = r.json()["chart"]["result"][0]["meta"]
    return meta["regularMarketPrice"], meta.get("previousClose", meta.get("chartPreviousClose"))

# ============================================================
# TOOL: Metal prices (international + local Rs estimate)
# ============================================================
def get_physical_metal_prices() -> dict:
    tickers = {"GC=F": "gold", "SI=F": "silver", "USDINR=X": "usd_inr", "PL=F": "platinum", "PA=F": "palladium"}
    raw = {}
    errors = {}
    for symbol, name in tickers.items():
        try:
            raw[name] = _yahoo_price(symbol)[0]
        except Exception as e:
            errors[name] = str(e)
    if "gold" not in raw or "silver" not in raw:
        return {"error": f"Could not fetch gold/silver prices: {errors}"}

    usd_inr = raw.get("usd_inr")
    if not usd_inr:
        return {"error": "Could not fetch USD/INR rate", "gold_usd": raw["gold"], "silver_usd": raw["silver"]}

    out = {"timestamp": datetime.now().strftime("%Y-%m-%d %H:%M"), "usd_to_inr": round(usd_inr, 2)}
    local = MEMORY.get("local_prices", {})
    local_fresh = False
    if local.get("date"):
        age = (date.today() - date.fromisoformat(local["date"])).days
        local_fresh = age <= 2

    for metal in ["gold", "silver", "platinum", "palladium"]:
        if metal not in raw:
            continue
        usd = raw[metal]
        intl_inr_g = usd * usd_inr / OZ
        entry = {"usd_per_oz": round(usd, 2), "intl_inr_per_gram": round(intl_inr_g, 2)}
        if metal in ("gold", "silver"):
            factor = MEMORY.get("domestic_factor", {}).get(metal, DEFAULT_DOMESTIC_FACTOR[metal])
            if local_fresh and local.get(metal):
                local_g = float(local[metal])
                source = f"your benchmark rate set on {local['date']} x {LOCAL_MARKUP}"
            else:
                local_g = intl_inr_g * factor
                source = ("estimate: international x USD/INR x "
                          f"{factor:.3f} ({'calibrated' if metal in MEMORY.get('domestic_factor', {}) else 'default — run set prices to calibrate'})")
            benchmark_g = local_g
            local_g = benchmark_g * LOCAL_MARKUP
            entry.update({
                "benchmark_inr_per_gram": round(benchmark_g, 2),
                "local_inr_per_gram": round(local_g, 2),
                "local_price_source": source,
                "sell_value_inr_per_gram": round(local_g * SELL_HAIRCUT[metal], 2),
                "buy_cost_inr_per_gram": round(local_g * BUY_PREMIUM[metal], 2),
            })
        out[metal] = entry
    if errors:
        out["partial_errors"] = errors
    return out


def set_local_prices(gold_inr_per_gram: float, silver_inr_per_gram: float) -> dict:
    """Store today's local Rs rates (e.g. IBJA) and calibrate the international->local factor."""
    MEMORY["local_prices"] = {"gold": gold_inr_per_gram, "silver": silver_inr_per_gram,
                              "date": date.today().isoformat()}
    result = {"saved": MEMORY["local_prices"]}
    try:
        g_usd, _ = _yahoo_price("GC=F")
        s_usd, _ = _yahoo_price("SI=F")
        fx, _ = _yahoo_price("USDINR=X")
        MEMORY["domestic_factor"] = {
            "gold": round(gold_inr_per_gram / (g_usd * fx / OZ), 4),
            "silver": round(silver_inr_per_gram / (s_usd * fx / OZ), 4),
        }
        result["calibrated_factor"] = MEMORY["domestic_factor"]
    except Exception as e:
        result["calibration_skipped"] = str(e)
    save_memory(MEMORY)
    return result

# ============================================================
# TOOL: Indian stocks & ETFs
# ============================================================
def get_indian_stock_prices(symbols: list) -> dict:
    results = {}
    for symbol in symbols:
        try:
            curr, prev = _yahoo_price(symbol)
            prev = prev or curr
            results[symbol] = {"price": round(curr, 2), "previous_close": round(prev, 2),
                               "change_pct": round((curr - prev) / prev * 100, 2) if prev else 0}
        except Exception as e:
            results[symbol] = {"error": str(e)}
    return results

# ============================================================
# TOOL: Gold/silver ratio (international and local)
# ============================================================
def get_gold_silver_ratio(prices: dict = None) -> dict:
    p = prices or get_physical_metal_prices()
    if "error" in p:
        return {"error": p["error"]}
    intl = round(p["gold"]["usd_per_oz"] / p["silver"]["usd_per_oz"], 2)
    local = round(p["gold"]["local_inr_per_gram"] / p["silver"]["local_inr_per_gram"], 2)
    interp = (
        "EXTREME (>100) — only seen in 1991, 2020, 2025; silver very cheap vs gold." if intl > 100 else
        "HIGH (90-100) — silver cheap vs gold." if intl > 90 else
        "ELEVATED (80-90) — cheap vs the long-run avg (~60) but about average for the 2020s (~80)." if intl > 80 else
        "MID (65-80) — normal range." if intl > 65 else
        "LOW (55-65) — silver has caught up; swap-back zone." if intl > 55 else
        "VERY LOW (<55) — silver expensive vs gold."
    )
    return {"ratio_international": intl, "ratio_local_inr": local,
            "gold_usd": p["gold"]["usd_per_oz"], "silver_usd": p["silver"]["usd_per_oz"],
            "interpretation": interp, "history_context": RATIO_CONTEXT,
            "note": "Physical swaps in India happen at the LOCAL ratio."}

# ============================================================
# TOOL: Portfolio valuation (physical + stocks + ETFs)
# ============================================================
def get_portfolio_valuation(prices: dict = None) -> dict:
    holdings = {}
    p = prices or get_physical_metal_prices()
    if "error" not in p:
        for metal, info in PHYSICAL.items():
            sell_g = p[metal]["sell_value_inr_per_gram"]
            inv = info["grams"] * info["avg_cost_per_g"]
            cur = info["grams"] * sell_g
            holdings[info["name"]] = {
                "kind": "physical", "metal": metal,
                "quantity": f"{info['grams']:,} g", "avg_cost": info["avg_cost_per_g"],
                "market_rate": p[metal]["local_inr_per_gram"],
                "valued_at": sell_g, "valuation_basis": "local rate x sell haircut (what a dealer would pay)",
                "invested": round(inv, 2), "current_value": round(cur, 2),
                "pnl": round(cur - inv, 2), "pnl_pct": round((cur - inv) / inv * 100, 2),
                "break_even_rate": round(info["avg_cost_per_g"] / SELL_HAIRCUT[metal], 2),
            }
    else:
        holdings["_physical_error"] = p["error"]

    listed = {**MY_PORTFOLIO["stocks"], **MY_PORTFOLIO["etfs"]}
    sp = get_indian_stock_prices(list(listed.keys()))
    for ticker, info in listed.items():
        qty = info.get("shares") or info.get("units", 0)
        cp = sp.get(ticker, {}).get("price")
        inv = qty * info["avg_cost"]
        if cp is None:
            holdings[info["name"]] = {"kind": "listed", "ticker": ticker, "invested": round(inv, 2),
                                      "error": sp.get(ticker, {}).get("error", "no price")}
            continue
        cur = qty * cp
        holdings[info["name"]] = {
            "kind": "listed", "ticker": ticker, "metal": info.get("metal"),
            "quantity": f"{qty} {'shares' if 'shares' in info else 'units'}",
            "avg_cost": info["avg_cost"], "current_price": cp,
            "invested": round(inv, 2), "current_value": round(cur, 2),
            "pnl": round(cur - inv, 2), "pnl_pct": round((cur - inv) / inv * 100, 2) if inv else 0,
        }

    valued = [h for h in holdings.values() if isinstance(h, dict) and "current_value" in h]
    tot_inv = sum(h["invested"] for h in valued)
    tot_cur = sum(h["current_value"] for h in valued)
    return {"holdings": holdings,
            "total_invested": round(tot_inv, 2), "total_current_value": round(tot_cur, 2),
            "total_pnl": round(tot_cur - tot_inv, 2),
            "total_pnl_pct": round((tot_cur - tot_inv) / tot_inv * 100, 2) if tot_inv else 0,
            "note": "Totals include only holdings that have a price right now."}

# ============================================================
# TOOL: Price alerts
# ============================================================
def check_price_alerts(prices: dict = None) -> dict:
    mp = prices or get_physical_metal_prices()
    sp = get_indian_stock_prices(list(MY_PORTFOLIO["stocks"].keys()))
    checks = {
        "gold_inr_per_gram":   (mp.get("gold", {}).get("local_inr_per_gram", 0), "Gold (Rs/g, local)"),
        "silver_inr_per_gram": (mp.get("silver", {}).get("local_inr_per_gram", 0), "Silver (Rs/g, local)"),
        **{k: (sp.get(k, {}).get("price", 0), k.replace(".NS", "")) for k in MY_PORTFOLIO["stocks"]},
    }
    triggered = []
    for key, (price, label) in checks.items():
        levels = PRICE_ALERTS.get(key, {})
        if price and price > levels.get("above", float("inf")):
            triggered.append({"asset": label, "type": "ABOVE", "price": price, "level": levels["above"]})
        if price and price < levels.get("below", 0):
            triggered.append({"asset": label, "type": "BELOW", "price": price, "level": levels["below"]})
    return {"triggered_alerts": triggered, "total": len(triggered)}

# ============================================================
# TOOL: Ratio ladder alerts (your staged swap plan)
# ============================================================
def check_ratio_alert(prices: dict = None) -> dict:
    p = prices or get_physical_metal_prices()
    rd = get_gold_silver_ratio(p)
    if "error" in rd:
        return rd
    # Signal on the international ratio (that's what the historical levels refer to);
    # grams and tax are worked out at your local Rs prices (that's where the swap happens).
    ratio = rd["ratio_international"]
    fired = set(MEMORY.get("ratio_alerts_fired", []))
    actions = []

    gold = PHYSICAL["gold"]
    g_sell = p["gold"]["sell_value_inr_per_gram"]
    s_buy = p["silver"]["buy_cost_inr_per_gram"]
    for level, share in sorted(SWAP_TO_SILVER_LADDER.items()):
        key = f"to_silver_{level}"
        if ratio >= level and key not in fired:
            grams = round(gold["grams"] * share)
            proceeds = grams * g_sell
            gain = grams * (g_sell - gold["avg_cost_per_g"])
            actions.append({
                "ladder_step": f"Gold -> silver at ratio {level}",
                "swap_gold_grams": grams,
                "approx_silver_grams_received": round(proceeds / s_buy),
                "realised_gain_on_gold_inr": round(gain),
                "estimated_tax_inr": round(max(gain, 0) * GAINS_TAX_RATE),
                "tax_rate_used": GAINS_TAX_RATE,
            })
            fired.add(key)
    for level, share in sorted(SWAP_BACK_LADDER.items(), reverse=True):
        key = f"to_gold_{level}"
        if ratio <= level and key not in fired and any(k.startswith("to_silver") for k in fired):
            actions.append({"ladder_step": f"Silver -> gold at ratio {level}",
                            "convert_share_of_swapped_silver": share})
            fired.add(key)

    MEMORY["ratio_alerts_fired"] = sorted(fired)
    save_memory(MEMORY)
    next_up = [l for l in sorted(SWAP_TO_SILVER_LADDER) if f"to_silver_{l}" not in fired]
    return {"ratio_local_inr": rd["ratio_local_inr"], "ratio_international": ratio,
            "new_ladder_actions": actions, "next_swap_level": next_up[0] if next_up else None,
            "levels_already_alerted": sorted(fired), "interpretation": rd["interpretation"],
            "reminder": "Ladder steps are your pre-agreed plan, not a guarantee. Costs and tax reduce the gain; "
                        "the ratio can keep rising before it falls."}


def reset_ratio_alerts() -> dict:
    MEMORY["ratio_alerts_fired"] = []
    save_memory(MEMORY)
    return {"ok": True}

# ============================================================
# TOOL: YouTube (cheap: channels.list + playlistItems = 2 units per channel)
# ============================================================
def _resolve_channel(ch, cache):
    if ch["name"] in cache:
        return cache[ch["name"]]
    base = "https://www.googleapis.com/youtube/v3"
    r = requests.get(f"{base}/channels", params={"part": "contentDetails", "forHandle": ch["handle"],
                                                  "key": YOUTUBE_KEY}, timeout=8).json()
    items = r.get("items", [])
    if not items:  # fall back to one search (100 units), then cached forever
        s = requests.get(f"{base}/search", params={"part": "snippet", "q": ch["name"], "type": "channel",
                                                    "maxResults": 1, "key": YOUTUBE_KEY}, timeout=8).json()
        if not s.get("items"):
            return None
        cid = s["items"][0]["snippet"]["channelId"]
        r = requests.get(f"{base}/channels", params={"part": "contentDetails", "id": cid,
                                                      "key": YOUTUBE_KEY}, timeout=8).json()
        items = r.get("items", [])
        if not items:
            return None
    uploads = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    cache[ch["name"]] = uploads
    _save_json(CHANNEL_CACHE_FILE, cache)
    return uploads


def get_youtube_sentiment() -> dict:
    if DEMO or not YOUTUBE_KEY:
        return {"error": "YouTube is off (demo mode, or no API key set)"}
    cache = _load_json(CHANNEL_CACHE_FILE, {})
    videos, problems = [], []
    for ch in YOUTUBE_CHANNELS:
        try:
            uploads = _resolve_channel(ch, cache)
            if not uploads:
                problems.append(f"{ch['name']}: channel not found")
                continue
            r = requests.get("https://www.googleapis.com/youtube/v3/playlistItems",
                             params={"part": "snippet", "playlistId": uploads, "maxResults": 15,
                                     "key": YOUTUBE_KEY}, timeout=8).json()
            kept = 0
            for it in r.get("items", []):
                s = it["snippet"]
                text = (s.get("title", "") + " " + s.get("description", "")).lower()
                if any(k in text for k in YT_KEYWORDS):
                    videos.append({"channel": ch["name"], "channel_type": ch["type"],
                                   "title": s.get("title", ""), "published": s.get("publishedAt", "")[:10],
                                   "description": s.get("description", "")[:200]})
                    kept += 1
                if kept >= 2:
                    break
        except Exception as e:
            problems.append(f"{ch['name']}: {e}")
    return {"videos_found": len(videos), "data": videos, "problems": problems,
            "instruction": "Summarise bull AND bear arguments separately and say which channel types they came "
                           "from. Do not treat video titles as facts."}

# ============================================================
# TOOL: Portfolio history
# ============================================================
def load_portfolio_history():
    return _load_json(HISTORY_FILE, {"snapshots": []})


def log_portfolio_snapshot():
    """Logs today's portfolio value once per day (called at startup)."""
    today = date.today().isoformat()
    history = load_portfolio_history()
    if any(s["date"] == today for s in history["snapshots"]):
        return
    try:
        prices = get_physical_metal_prices()
        val = get_portfolio_valuation(prices)
        snap = {"date": today, "total_invested": val["total_invested"], "total_value": val["total_current_value"],
                "total_pnl": val["total_pnl"], "total_pnl_pct": val["total_pnl_pct"]}
        if "error" not in prices:
            snap.update({"gold_inr_g": prices["gold"]["local_inr_per_gram"],
                         "silver_inr_g": prices["silver"]["local_inr_per_gram"],
                         "ratio": get_gold_silver_ratio(prices)["ratio_international"]})
        history["snapshots"].append(snap)
        _save_json(HISTORY_FILE, history)
    except Exception as e:
        print(f"  ⚠️ Could not log today's snapshot: {e}")


def get_portfolio_history() -> dict:
    snaps = load_portfolio_history()["snapshots"]
    if not snaps:
        return {"message": "No history yet — tracking starts today.", "snapshots": []}
    first, latest = snaps[0], snaps[-1]
    return {"total_snapshots": len(snaps), "first_recorded": first["date"], "latest_recorded": latest["date"],
            "value_then": first["total_value"], "value_now": latest["total_value"],
            "pnl_now": latest.get("total_pnl"), "pnl_pct_now": latest.get("total_pnl_pct"),
            "last_30": snaps[-30:]}

# ============================================================
# TOOL: What-if simulator (all holdings)
# ============================================================
def what_if_simulator(gold_price_inr_per_gram: float = None, silver_price_inr_per_gram: float = None) -> dict:
    """Local Rs/g prices in, portfolio value out. ETFs scale with their metal; others stay at today's price."""
    p = get_physical_metal_prices()
    if "error" in p:
        return p
    hyp = {"gold": gold_price_inr_per_gram or p["gold"]["local_inr_per_gram"],
           "silver": silver_price_inr_per_gram or p["silver"]["local_inr_per_gram"]}
    res = {}
    for metal, info in PHYSICAL.items():
        inv = info["grams"] * info["avg_cost_per_g"]
        val = info["grams"] * hyp[metal] * SELL_HAIRCUT[metal]
        res[info["name"]] = {"invested": round(inv), "hypothetical_value": round(val),
                             "pnl": round(val - inv), "pnl_pct": round((val - inv) / inv * 100, 2)}
    listed = {**MY_PORTFOLIO["stocks"], **MY_PORTFOLIO["etfs"]}
    sp = get_indian_stock_prices(list(listed.keys()))
    for ticker, info in listed.items():
        cp = sp.get(ticker, {}).get("price")
        if not cp:
            continue
        metal = info.get("metal")
        scale = hyp[metal] / p[metal]["local_inr_per_gram"] if metal in ("gold", "silver") else 1.0
        qty = info.get("shares") or info.get("units", 0)
        inv, val = qty * info["avg_cost"], qty * cp * scale
        res[info["name"]] = {"invested": round(inv), "hypothetical_value": round(val),
                             "pnl": round(val - inv), "pnl_pct": round((val - inv) / inv * 100, 2) if inv else 0,
                             "scaled_with": metal or "unchanged"}
    ti = sum(v["invested"] for v in res.values())
    tv = sum(v["hypothetical_value"] for v in res.values())
    return {"assumed_local_prices": hyp, "holdings": res, "total_invested": round(ti),
            "total_hypothetical_value": round(tv), "total_pnl": round(tv - ti),
            "total_pnl_pct": round((tv - ti) / ti * 100, 2) if ti else 0}

# ============================================================
# TOOL: Weekly summary
# ============================================================
def get_weekly_summary() -> dict:
    prices = get_physical_metal_prices()
    valuation = get_portfolio_valuation(prices)
    history = get_portfolio_history()
    wow = None
    snaps = history.get("last_30", [])
    week_ago = [s for s in snaps if (date.today() - date.fromisoformat(s["date"])).days >= 7]
    if week_ago:
        then = week_ago[-1]["total_value"]
        now = valuation["total_current_value"]
        wow = {"since": week_ago[-1]["date"], "value_then": then, "value_now": now,
               "change_inr": round(now - then, 2), "change_pct": round((now - then) / then * 100, 2) if then else 0}
    return {"prices": prices, "portfolio": valuation, "ratio_ladder": check_ratio_alert(prices),
            "price_alerts": check_price_alerts(prices), "week_on_week": wow}

# ============================================================
# CHARTS / DASHBOARD
# ============================================================
C_BLUE, C_ORANGE, C_RED, C_GREEN_BLUE = "#2a78d6", "#eb6834", "#e34948", "#2a78d6"
C_INK, C_INK2, C_MUTED, C_GRID, C_SURF = "#0b0b0b", "#52514e", "#8a8984", "#e6e5e1", "#fcfcfb"


def _plt():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({
        "font.size": 10, "axes.edgecolor": C_GRID, "axes.labelcolor": C_INK2, "xtick.color": C_INK2,
        "ytick.color": C_INK2, "axes.facecolor": C_SURF, "figure.facecolor": C_SURF, "axes.grid": True,
        "grid.color": C_GRID, "grid.linewidth": 0.6, "axes.spines.top": False, "axes.spines.right": False,
        "axes.spines.left": False, "axes.titlesize": 12, "axes.titleweight": "bold", "axes.titlelocation": "left",
        "axes.titlecolor": C_INK, "axes.axisbelow": True, "savefig.dpi": 160,
    })
    return plt


def _lakh(x):
    return f"₹{x/1e5:,.2f} L"


def _fig_to_b64(fig):
    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight")
    import matplotlib.pyplot as plt
    plt.close(fig)
    return base64.b64encode(buf.getvalue()).decode()


def chart_holdings(valuation):
    plt = _plt()
    rows = [(n, h) for n, h in valuation["holdings"].items() if isinstance(h, dict) and "current_value" in h]
    rows.sort(key=lambda r: r[1]["invested"])
    fig, ax = plt.subplots(figsize=(9, 0.75 * len(rows) + 1.4))
    hgt = 0.36
    for i, (name, h) in enumerate(rows):
        ax.barh(i + hgt / 2, h["invested"], height=hgt, color=C_BLUE, edgecolor=C_SURF, linewidth=1.5)
        ax.barh(i - hgt / 2, h["current_value"], height=hgt, color=C_ORANGE, edgecolor=C_SURF, linewidth=1.5)
        pad = max(r[1]["invested"] for r in rows) * 0.01
        ax.text(h["invested"] + pad, i + hgt / 2, _lakh(h["invested"]), va="center", fontsize=8.5, color=C_INK2)
        ax.text(h["current_value"] + pad, i - hgt / 2, f"{_lakh(h['current_value'])}  ({h['pnl_pct']:+.1f}%)",
                va="center", fontsize=8.5, color=C_INK, fontweight="bold")
    ax.set_yticks(range(len(rows)))
    ax.set_yticklabels([r[0] for r in rows])
    ax.set_xlim(0, max(max(r[1]["invested"], r[1]["current_value"]) for r in rows) * 1.32)
    ax.xaxis.set_major_formatter(lambda v, _: f"₹{v/1e5:,.0f}L")
    ax.grid(axis="y", visible=False)
    ax.tick_params(length=0)
    ax.set_title("Invested vs value today", pad=24)
    from matplotlib.patches import Patch
    ax.legend(handles=[Patch(color=C_BLUE, label="Invested"), Patch(color=C_ORANGE, label="Value today (sell basis)")],
              loc="lower left", bbox_to_anchor=(0, 1.0), ncol=2, frameon=False, fontsize=9)
    return _fig_to_b64(fig)


def chart_allocation(valuation):
    plt = _plt()
    rows = [(n, h["current_value"]) for n, h in valuation["holdings"].items()
            if isinstance(h, dict) and h.get("current_value")]
    rows.sort(key=lambda r: -r[1])
    if len(rows) > 5:  # fold the tail into "Other"
        rows = rows[:4] + [("Other", sum(v for _, v in rows[4:]))]
    total = sum(v for _, v in rows)
    palette = ["#2a78d6", "#eb6834", "#1baa7f", "#eda100", "#e04d9a"]
    fig, ax = plt.subplots(figsize=(9, 1.3))
    left = 0
    for i, (name, v) in enumerate(rows):
        w = v / total * 100
        ax.barh(0, w, left=left, color=palette[i], edgecolor=C_SURF, linewidth=2, height=0.55)
        if w > 7:
            ax.text(left + w / 2, 0, f"{w:.0f}%", ha="center", va="center", color="white", fontweight="bold")
        left += w
    ax.set_xlim(0, 100)
    ax.axis("off")
    ax.set_title("Where the money is (share of current value)", pad=26)
    from matplotlib.patches import Patch
    ax.legend(handles=[Patch(color=palette[i], label=f"{n} — {_lakh(v)}") for i, (n, v) in enumerate(rows)],
              loc="upper left", bbox_to_anchor=(0, -0.05), ncol=2, frameon=False, fontsize=9)
    return _fig_to_b64(fig)


def chart_ratio_ladder(ratio_local, ratio_intl):
    plt = _plt()
    fig, ax = plt.subplots(figsize=(9, 2.3))
    zones = [(40, 55, "#d9e8f8", "Swap-back zone"), (55, 70, "#eef3f9", ""), (70, 85, C_SURF, ""),
             (85, 100, "#fbe5dc", "Gold → silver ladder"), (100, 130, "#f6c9b6", "")]
    for a, b, c, lab in zones:
        ax.axvspan(a, b, color=c, lw=0)
        if lab:
            ax.text(a + 0.8, 0.88, lab, fontsize=8.5, color=C_INK2, va="top", transform=ax.get_xaxis_transform())
    for lvl in SWAP_TO_SILVER_LADDER:
        ax.axvline(lvl, color=C_ORANGE, lw=1.2, ls="--")
        ax.text(lvl + 0.6, 0.03, f"{lvl}", color=C_ORANGE, fontsize=8.5, ha="left", transform=ax.get_xaxis_transform())
    for lvl in SWAP_BACK_LADDER:
        ax.axvline(lvl, color=C_BLUE, lw=1.2, ls="--")
        ax.text(lvl + 0.6, 0.03, f"{lvl}", color=C_BLUE, fontsize=8.5, ha="left", transform=ax.get_xaxis_transform())
    ax.scatter([ratio_intl], [0.55], s=140, color=C_INK, zorder=5, transform=ax.get_xaxis_transform())
    ax.annotate(f"Ratio now {ratio_intl:.1f}\n(local ₹ ratio {ratio_local:.1f})", (ratio_intl, 0.55),
                xycoords=("data", "axes fraction"), xytext=(10, 0), textcoords="offset points",
                va="center", fontsize=9, fontweight="bold", color=C_INK,
                bbox=dict(boxstyle="round,pad=0.3", fc="white", ec=C_GRID))
    ax.axvline(60, color=C_MUTED, lw=1, ls=":")
    ax.set_xlim(40, 130)
    ax.set_yticks([])
    ax.grid(False)
    ax.set_title("Gold/silver ratio vs your swap ladder", pad=10)
    return _fig_to_b64(fig)


def chart_break_even(prices):
    plt = _plt()
    fig, axes = plt.subplots(1, 2, figsize=(9, 2.8))
    for ax, metal in zip(axes, ["gold", "silver"]):
        info = PHYSICAL[metal]
        now = prices[metal]["local_inr_per_gram"]
        be = info["avg_cost_per_g"] / SELL_HAIRCUT[metal]
        vals = [now, be]
        labs = ["Market rate now", "Break-even\n(after dealer cut)"]
        cols = [C_BLUE, C_ORANGE]
        ax.bar(range(2), vals, color=cols, width=0.55, edgecolor=C_SURF, linewidth=2)
        for i, v in enumerate(vals):
            ax.text(i, v * 1.02, f"₹{v:,.0f}", ha="center", va="bottom", fontsize=9, fontweight="bold")
        diff = (be / now - 1) * 100
        verdict = f"needs {diff:+.0f}% to break even" if diff > 0 else f"{-diff:.0f}% above break-even"
        ax.set_title(f"{metal.title()} ₹/g — {verdict}", fontsize=10.5, pad=8)
        ax.set_xticks(range(2))
        ax.set_xticklabels(labs, fontsize=8.5)
        ax.set_ylim(0, max(vals) * 1.2)
        ax.yaxis.set_major_formatter(lambda v, _: f"₹{v:,.0f}")
        ax.grid(axis="x", visible=False)
        ax.tick_params(length=0)
    fig.tight_layout()
    return _fig_to_b64(fig)


def chart_history():
    snaps = [s for s in load_portfolio_history()["snapshots"] if s.get("total_value") and "gold_inr_g" in s]
    if len(snaps) < 2:
        return None
    plt = _plt()
    import matplotlib.dates as mdates
    xs = [datetime.fromisoformat(s["date"]) for s in snaps]
    fig, ax = plt.subplots(figsize=(9, 2.8))
    ax.plot(xs, [s["total_value"] for s in snaps], color=C_ORANGE, lw=2, label="Value")
    ax.plot(xs, [s["total_invested"] for s in snaps], color=C_BLUE, lw=2, label="Invested")
    ax.yaxis.set_major_formatter(lambda v, _: f"₹{v/1e5:,.0f}L")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b\n%Y"))
    ax.grid(axis="x", visible=False)
    ax.tick_params(length=0)
    ax.set_title("Portfolio history", pad=24)
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=2, frameon=False, fontsize=9)
    return _fig_to_b64(fig)


def build_dashboard(prices: dict = None, valuation: dict = None, open_browser: bool = True) -> dict:
    """Builds dashboard.html with charts and opens it."""
    try:
        prices = prices or get_physical_metal_prices()
        if "error" in prices:
            return {"error": prices["error"]}
        valuation = valuation or get_portfolio_valuation(prices)
        rd = get_gold_silver_ratio(prices)
        imgs = [chart_holdings(valuation), chart_allocation(valuation),
                chart_ratio_ladder(rd["ratio_local_inr"], rd["ratio_international"]), chart_break_even(prices)]
        h = chart_history()
        if h:
            imgs.append(h)
    except ImportError:
        return {"error": "matplotlib not installed — run: pip install matplotlib"}

    pnl = valuation["total_pnl"]
    tiles = [("Invested", _lakh(valuation["total_invested"]), ""),
             ("Value today", _lakh(valuation["total_current_value"]), ""),
             ("P&L", f"{'+' if pnl >= 0 else '−'}{_lakh(abs(pnl))}", f"{valuation['total_pnl_pct']:+.1f}%"),
             ("Gold/silver ratio", f"{rd['ratio_international']:.1f}", f"international · local ₹ {rd['ratio_local_inr']:.1f}")]
    tile_html = "".join(
        f"<div class='tile'><div class='lab'>{a}</div><div class='val{' neg' if a == 'P&L' and pnl < 0 else ''}'>{b}</div>"
        f"<div class='sub'>{c}</div></div>" for a, b, c in tiles)
    rows = ""
    for n, x in valuation["holdings"].items():
        if not isinstance(x, dict) or "current_value" not in x:
            continue
        cls = "neg" if x["pnl"] < 0 else "pos"
        rows += (f"<tr><td>{n}</td><td>{x['quantity']}</td><td>₹{x['avg_cost']:,.2f}</td>"
                 f"<td>₹{x.get('valued_at', x.get('current_price', 0)):,.2f}</td><td>{_lakh(x['invested'])}</td>"
                 f"<td>{_lakh(x['current_value'])}</td><td class='{cls}'>{'+' if x['pnl'] >= 0 else '−'}{_lakh(abs(x['pnl']))} ({x['pnl_pct']:+.1f}%)</td></tr>")
    src = prices["gold"]["local_price_source"]
    html = f"""<!doctype html><html><head><meta charset='utf-8'><title>Metals dashboard</title>
<meta name='viewport' content='width=device-width,initial-scale=1'>
<style>
body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#fcfcfb;color:#0b0b0b;margin:0;padding:28px;max-width:980px;margin:auto}}
h1{{font-size:24px;margin:0 0 4px}} .muted{{color:#8a8984;font-size:13px}}
.tiles{{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:20px 0}}
.tile{{background:#fff;border:1px solid #e6e5e1;border-radius:10px;padding:12px 14px}}
.lab{{color:#52514e;font-size:12px}} .val{{font-size:22px;font-weight:700;margin-top:4px}} .sub{{color:#8a8984;font-size:12px}}
.neg{{color:#c93a39}} .pos{{color:#1c5cab}}
img{{width:100%;border:1px solid #e6e5e1;border-radius:10px;margin:8px 0;background:#fcfcfb}}
table{{width:100%;border-collapse:collapse;font-size:13px;margin-top:10px}} th,td{{text-align:left;padding:7px 8px;border-bottom:1px solid #e6e5e1}}
th{{color:#52514e;background:#f3f2ef}}
@media(max-width:700px){{.tiles{{grid-template-columns:repeat(2,1fr)}}}}
</style></head><body>
<h1>Metals portfolio</h1>
<div class='muted'>Updated {prices['timestamp']} · gold ₹{prices['gold']['local_inr_per_gram']:,.0f}/g · silver ₹{prices['silver']['local_inr_per_gram']:,.1f}/g · prices: {src}</div>
<div class='tiles'>{tile_html}</div>
{''.join(f"<img src='data:image/png;base64,{i}'>" for i in imgs)}
<table><tr><th>Holding</th><th>Qty</th><th>Avg cost</th><th>Valued at</th><th>Invested</th><th>Value</th><th>P&amp;L</th></tr>{rows}</table>
<p class='muted'>Physical metal valued at local rate × sell haircut (gold {SELL_HAIRCUT['gold']}, silver {SELL_HAIRCUT['silver']}).
Not financial advice.</p></body></html>"""
    with open(DASHBOARD_FILE, "w", encoding="utf-8") as f:
        f.write(html)
    if open_browser:
        webbrowser.open("file://" + DASHBOARD_FILE)
    return {"dashboard": DASHBOARD_FILE, "charts": len(imgs)}

# ============================================================
# TOOLS FOR CLAUDE
# ============================================================
_no_args = {"type": "object", "properties": {}}
tools = [
    {"name": "get_physical_metal_prices", "description": "Gold/silver/platinum/palladium: international USD/oz, local Rs/g, sell value and buy cost per gram.", "input_schema": _no_args},
    {"name": "get_indian_stock_prices", "description": "Live NSE stock/ETF prices.", "input_schema": {"type": "object", "properties": {"symbols": {"type": "array", "items": {"type": "string"}}}, "required": ["symbols"]}},
    {"name": "get_gold_silver_ratio", "description": "Gold/silver ratio (international and local Rs) with historical context.", "input_schema": _no_args},
    {"name": "get_portfolio_valuation", "description": "Full portfolio: physical gold/silver, stocks and ETFs — invested, value, P&L.", "input_schema": _no_args},
    {"name": "check_price_alerts", "description": "Check price alert levels.", "input_schema": _no_args},
    {"name": "check_ratio_alert", "description": "Check the gold/silver ratio against the user's staged swap ladder; returns any new steps with grams and estimated tax.", "input_schema": _no_args},
    {"name": "get_youtube_sentiment", "description": "Latest gold/silver-related videos from a balanced channel list.", "input_schema": _no_args},
    {"name": "get_portfolio_history", "description": "Portfolio value over time.", "input_schema": _no_args},
    {"name": "what_if_simulator", "description": "Portfolio value at hypothetical LOCAL Rs/gram gold/silver prices.", "input_schema": {"type": "object", "properties": {"gold_price_inr_per_gram": {"type": "number"}, "silver_price_inr_per_gram": {"type": "number"}}}},
    {"name": "get_weekly_summary", "description": "Weekly summary: prices, valuation, week-on-week change, ratio ladder, alerts.", "input_schema": _no_args},
    {"name": "set_local_prices", "description": "Save today's local Rs/gram gold and silver rates (e.g. IBJA) and calibrate estimates.", "input_schema": {"type": "object", "properties": {"gold_inr_per_gram": {"type": "number"}, "silver_inr_per_gram": {"type": "number"}}, "required": ["gold_inr_per_gram", "silver_inr_per_gram"]}},
    {"name": "build_dashboard", "description": "Build and open the HTML dashboard with charts.", "input_schema": _no_args},
]


def run_tool(name, inputs):
    fn = {
        "get_physical_metal_prices": lambda: get_physical_metal_prices(),
        "get_indian_stock_prices": lambda: get_indian_stock_prices(inputs.get("symbols", [])),
        "get_gold_silver_ratio": lambda: get_gold_silver_ratio(),
        "get_portfolio_valuation": lambda: get_portfolio_valuation(),
        "check_price_alerts": lambda: check_price_alerts(),
        "check_ratio_alert": lambda: check_ratio_alert(),
        "get_youtube_sentiment": lambda: get_youtube_sentiment(),
        "get_portfolio_history": lambda: get_portfolio_history(),
        "what_if_simulator": lambda: what_if_simulator(inputs.get("gold_price_inr_per_gram"), inputs.get("silver_price_inr_per_gram")),
        "get_weekly_summary": lambda: get_weekly_summary(),
        "set_local_prices": lambda: set_local_prices(inputs["gold_inr_per_gram"], inputs["silver_inr_per_gram"]),
        "build_dashboard": lambda: build_dashboard(),
    }.get(name)
    if not fn:
        return {"error": f"Unknown tool: {name}"}
    try:
        return fn()
    except Exception as e:
        return {"error": f"{name} failed: {e}"}

# ============================================================
# SYSTEM PROMPT
# ============================================================
def system_prompt():
    g, s = PHYSICAL["gold"], PHYSICAL["silver"]
    etfs = "\n".join(f"- {v['name']} ({k.replace('.NS','')}): {v['units']} units at ₹{v['avg_cost']:.2f} avg"
                     for k, v in MY_PORTFOLIO["etfs"].items())
    stocks = "\n".join(f"- {v['name']} ({k.replace('.NS','')}): {v['shares']} shares at ₹{v['avg_cost']} avg"
                       for k, v in MY_PORTFOLIO["stocks"].items())
    notes = "\n".join(f"- [{n['date']}] {n['note']}" for n in MEMORY.get("notes", [])[-10:]) or "- none"
    return f"""You are the user's personal metals investment assistant. Today is {date.today().isoformat()}.

PHYSICAL METAL (most of the portfolio):
- Gold: {g['grams']} g at ₹{g['avg_cost_per_g']:,}/g
- Silver: {s['grams']:,} g at ₹{s['avg_cost_per_g']}/g

NSE STOCKS:
{stocks}

ETFs:
{etfs}

THE USER'S PLAN — staged gold/silver ratio swap (ladder levels refer to the INTERNATIONAL ratio; grams, costs and tax use local Rs prices):
- Gold -> silver ladder: {', '.join(f"{int(v*100)}% of gold at {k}" for k, v in SWAP_TO_SILVER_LADDER.items())}; the rest stays as gold.
- Silver -> gold exit ladder: {', '.join(f"{int(v*100)}% at {k}" for k, v in SWAP_BACK_LADDER.items())}.
- If selling physical gold realises a gain, mention estimated tax ({GAINS_TAX_RATE:.1%} assumed) and dealer costs.
Ratio history: {RATIO_CONTEXT}

Saved notes:
{notes}

How to answer:
- For a "full update": get_portfolio_valuation, get_gold_silver_ratio, check_ratio_alert, check_price_alerts,
  get_youtube_sentiment. Give one structured summary with ₹ and % P&L, then HOLD / ADD / TRIM / SWAP per holding.
- Value physical metal on the sell basis the tools return (not a buying premium). Show the local price source;
  if it is an uncalibrated estimate, suggest `set prices gold <₹/g> silver <₹/g>` with today's IBJA rates.
- Be balanced: give the bull and the bear case, say what would change the view, never present a video title as fact.
- Be concise. Remind the user occasionally that this is not financial advice when suggesting trades."""

# ============================================================
# AGENT LOOP
# ============================================================
def _client():
    import anthropic
    return anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))


def run_agent(user_input, conversation_history):
    low = user_input.strip().lower()

    if low.startswith("remember"):
        MEMORY["notes"].append({"date": datetime.now().strftime("%Y-%m-%d"), "note": user_input[8:].strip()})
        save_memory(MEMORY)
        print("\n💾 Saved to memory!\n")
        return conversation_history

    if low.startswith("set prices"):
        # set prices gold 10000 silver 130
        parts = low.replace("set prices", "").split()
        try:
            vals = {parts[i]: float(parts[i + 1].replace(",", "")) for i in range(0, len(parts), 2)}
            print(json.dumps(set_local_prices(vals["gold"], vals["silver"]), indent=2))
        except Exception:
            print("Usage: set prices gold 10000 silver 130   (₹ per gram)")
        return conversation_history

    if low in ("charts", "dashboard"):
        print("  📊 Building dashboard...")
        print(build_dashboard())
        return conversation_history

    if low == "reset ratio alerts":
        print(reset_ratio_alerts())
        return conversation_history

    if low == "full":
        user_input = ("Run a complete update: get_portfolio_valuation, get_gold_silver_ratio, check_ratio_alert, "
                      "check_price_alerts, get_portfolio_history, get_youtube_sentiment. Combine into one structured "
                      "summary and end with a verdict per holding. Then call build_dashboard.")

    client = _client()
    conversation_history.append({"role": "user", "content": user_input})
    while True:
        response = client.messages.create(model=MODEL, max_tokens=3000, system=system_prompt(),
                                          tools=tools, messages=conversation_history, timeout=180)
        if response.stop_reason == "tool_use":
            results = []
            for block in response.content:
                if block.type == "tool_use":
                    print(f"  🔍 {block.name.replace('_', ' ')}...")
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": json.dumps(run_tool(block.name, block.input), default=str)})
            conversation_history.append({"role": "assistant", "content": response.content})
            conversation_history.append({"role": "user", "content": results})
        else:
            reply = "".join(b.text for b in response.content if hasattr(b, "text"))
            conversation_history.append({"role": "assistant", "content": reply})
            print(f"\n🤖 Assistant:\n{reply}\n")
            if any(w in reply.upper() for w in ["BUY", "HOLD", "SELL", "TRIM", "SWAP"]):
                MEMORY["last_verdicts"][datetime.now().strftime("%Y-%m-%d %H:%M")] = reply[:4000]
                save_memory(MEMORY)
            break
    return conversation_history

# ============================================================
# MAIN
# ============================================================
def run_demo():
    print("\nDEMO: made-up prices and holdings, no API calls\n")
    prices = get_physical_metal_prices()
    val = get_portfolio_valuation(prices)
    for name, h in val["holdings"].items():
        print(f"  {name:<20} {_lakh(h['current_value']):>12}   {h['pnl_pct']:+.1f}%")
    print(f"  {'Total':<20} {_lakh(val['total_current_value']):>12}   {val['total_pnl_pct']:+.1f}%")
    print(f"\n  Gold/silver ratio: {get_gold_silver_ratio(prices)['ratio_international']}")
    print(f"  Dashboard: {build_dashboard(prices, val).get('dashboard')}\n")


def main():
    if DEMO:
        return run_demo()
    if not os.getenv("ANTHROPIC_API_KEY"):
        print("No ANTHROPIC_API_KEY found. Copy .env.example to .env and add your key, or try --demo.")
        return
    print("\n" + "=" * 60)
    print("   🪙  METALS INVESTMENT ASSISTANT")
    print("=" * 60)

    if MEMORY["sessions"]:
        last = MEMORY["sessions"][-1]
        print(f"\n📂 Last session: {last.get('date', 'unknown')}")
        lp = MEMORY.get("last_prices", {})
        if lp.get("gold_per_gram"):
            print(f"   Gold was ₹{lp['gold_per_gram']}/g | Silver was ₹{lp.get('silver_per_gram', '?')}/g")
    else:
        print("\n👋 Welcome!")
    if MEMORY["notes"]:
        print("\n📝 Saved notes:")
        for n in MEMORY["notes"][-3:]:
            print(f"   [{n['date']}] {n['note']}")

    lp = MEMORY.get("local_prices", {})
    if not lp.get("date") or (date.today() - date.fromisoformat(lp["date"])).days > 2:
        print("\n💡 Tip: set today's local rates for accurate values, e.g.  set prices gold 10000 silver 130")

    if not USING_OWN_PORTFOLIO:
        print("\nUsing the sample portfolio. Copy portfolio.example.json to portfolio.json to use your own.")

    print("\nCommands: full · charts · set prices gold <₹/g> silver <₹/g> · remember <note> · "
          "reset ratio alerts · quit")
    print("-" * 60 + "\n")

    log_portfolio_snapshot()
    current_prices = {}
    try:
        mp = get_physical_metal_prices()
        if "error" not in mp:
            current_prices = {"gold_per_gram": mp["gold"]["local_inr_per_gram"],
                              "silver_per_gram": mp["silver"]["local_inr_per_gram"]}
    except Exception as e:
        print(f"  ⚠️ Price fetch failed: {e}")

    conversation_history = []
    if date.today().weekday() == 0:
        print("📅 It's Monday — fetching your weekly summary...\n")
        conversation_history = run_agent("Give me my weekly summary using get_weekly_summary, then build_dashboard.",
                                         conversation_history)

    while True:
        try:
            user_input = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            user_input = "quit"
        if not user_input:
            continue
        if user_input.lower() in ("quit", "bye", "exit"):
            MEMORY["sessions"].append({"date": datetime.now().strftime("%Y-%m-%d %H:%M"),
                                       "session_number": len(MEMORY["sessions"]) + 1,
                                       "messages": len(conversation_history) // 2})
            MEMORY["session_count"] = len(MEMORY["sessions"])
            if current_prices:
                MEMORY["last_prices"] = current_prices
            save_memory(MEMORY)
            print("\n👋 Goodbye! Session saved.\n")
            break
        turns_before = len(conversation_history)
        try:
            conversation_history = run_agent(user_input, conversation_history)
        except Exception as e:
            print(f"\n⚠️ Error: {e}\n")
            # roll back the half-finished exchange so the next message still works
            del conversation_history[turns_before:]


if __name__ == "__main__":
    main()
