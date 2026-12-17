import json
import os
import time
from datetime import datetime, timezone

import requests

# ================= TREND_LIM (5m) CONFIG =================
SYMS = ["SOL", "ETH", "SUI", "DOGE", "BTC", "AVAX", "LINK", "XRP"]
MAX_POS = 3
ADX_MIN = 25.0
SL_MULT = 2.5
TP_R = 1.5
EXP_BARS = 6            # انقضای سفارش لیمیت: 6 کندل 5 دقیقه (30 دقیقه)
MAX_HOLD_BARS = 60      # سقف نگهداری پوزیشن: 60 کندل (5 ساعت)
SLIP = 0.0005           # اسلیپیج 0.05% روی استاپ و خروج زمانی (کارمزد لایتر 0%)
RISK_PCT = 0.01         # ریسک مجازی 1% در هر معامله
START_EQUITY = 1000.0
FETCH_LIMIT = 450
MAX_CATCHUP_BARS = 48   # حداکثر کندل‌های عقب‌افتاده در هر اجرا (4 ساعت)
FIVE_MIN_MS = 300_000

STATE_FILE = "paper_state.json"
README_FILE = "README.md"

TG_TOKEN = os.environ.get("TG_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()


def send_tg(msg):
    if not TG_TOKEN or not TG_CHAT_ID:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": msg},
            timeout=8,
        )
    except Exception:
        pass


def fetch_klines_5m(sym, limit=FETCH_LIMIT):
    """Multi-source 5m candle fetcher safe for GitHub Actions US runners."""
    # 1. Hyperliquid Perpetuals
    try:
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - (limit + 15) * FIVE_MIN_MS
        r = requests.post(
            "https://api.hyperliquid.xyz/info",
            json={
                "type": "candleSnapshot",
                "req": {"coin": sym, "interval": "5m", "startTime": start_ms, "endTime": now_ms},
            },
            timeout=12,
        )
        if r.status_code == 200:
            arr = r.json()
            if isinstance(arr, list) and len(arr) >= 230:
                rows = [
                    [int(x["t"]), float(x["o"]), float(x["h"]), float(x["l"]), float(x["c"]), float(x["v"])]
                    for x in arr
                ]
                rows.sort(key=lambda x: x[0])
                return rows, "Hyperliquid"
    except Exception:
        pass

    # 2. Binance Vision Public Data API
    try:
        r = requests.get(
            "https://data-api.binance.vision/api/v3/klines",
            params={"symbol": f"{sym}USDT", "interval": "5m", "limit": limit},
            timeout=12,
        )
        if r.status_code == 200:
            arr = r.json()
            if isinstance(arr, list) and len(arr) >= 230:
                rows = [
                    [int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5])]
                    for x in arr
                ]
                rows.sort(key=lambda x: x[0])
                return rows, "BinanceVision"
    except Exception:
        pass

    # 3. Kraken Public OHLC fallback
    try:
        kmap = {
            "BTC": "XBTUSD", "ETH": "ETHUSD", "SOL": "SOLUSD", "DOGE": "XDGUSD",
            "AVAX": "AVAXUSD", "LINK": "LINKUSD", "SUI": "SUIUSD", "XRP": "XRPUSD",
        }
        r = requests.get(
            "https://api.kraken.com/0/public/OHLC",
            params={"pair": kmap.get(sym, f"{sym}USD"), "interval": 5},
            timeout=12,
        )
        if r.status_code == 200:
            res = r.json().get("result", {})
            for k, arr in res.items():
                if k != "last" and isinstance(arr, list) and len(arr) >= 230:
                    rows = [
                        [int(x[0]) * 1000, float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[6])]
                        for x in arr[-limit:]
                    ]
                    rows.sort(key=lambda x: x[0])
                    return rows, "Kraken"
    except Exception:
        pass

    return [], "ERROR"


def calc_ema(c, p):
    n = len(c)
    out = [None] * n
    if n < p:
        return out
    s = sum(c[:p]) / p
    out[p - 1] = s
    al = 2.0 / (p + 1.0)
    om = 1.0 - al
    for i in range(p, n):
        s = al * c[i] + om * s
        out[i] = s
    return out


def calc_atr_adx(h, l, c, p=14):
    n = len(c)
    atr = [None] * n
    adx = [None] * n
    if n <= 2 * p + 1:
        return atr, adx
    tr = [0.0] * n
    pdm = [0.0] * n
    mdm = [0.0] * n
    for i in range(1, n):
        hi, lo, pc = h[i], l[i], c[i - 1]
        d1, d2, d3 = hi - lo, abs(hi - pc), abs(lo - pc)
        tr[i] = d1 if (d1 >= d2 and d1 >= d3) else (d2 if d2 >= d3 else d3)
        up = hi - h[i - 1]
        dn = l[i - 1] - lo
        if up > dn and up > 0.0:
            pdm[i] = up
        elif dn > up and dn > 0.0:
            mdm[i] = dn
    s_tr = sum(tr[1 : p + 1])
    s_pdm = sum(pdm[1 : p + 1])
    s_mdm = sum(mdm[1 : p + 1])
    inv_p = 1.0 / p
    atr[p] = s_tr * inv_p
    dx_vals = []
    adx_val = 0.0
    for i in range(p, n):
        if i > p:
            s_tr = s_tr - s_tr * inv_p + tr[i]
            s_pdm = s_pdm - s_pdm * inv_p + pdm[i]
            s_mdm = s_mdm - s_mdm * inv_p + mdm[i]
            atr[i] = s_tr * inv_p
        if s_tr > 0.0:
            pdi = 100.0 * s_pdm / s_tr
            mdi = 100.0 * s_mdm / s_tr
            denom = pdi + mdi
            dx = (100.0 * abs(pdi - mdi) / denom) if denom > 0.0 else 0.0
        else:
            dx = 0.0
        dx_vals.append(dx)
        if len(dx_vals) == p:
            adx_val = sum(dx_vals) * inv_p
            adx[i] = adx_val
        elif len(dx_vals) > p:
            adx_val = (adx_val * (p - 1) + dx) * inv_p
            adx[i] = adx_val
    return atr, adx


def default_state():
    return {
        "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "equity": START_EQUITY,
        "peak_equity": START_EQUITY,
        "max_dd_pct": 0.0,
        "positions": {},
        "pendings": {},
        "trades": [],
        "last_bar_ts": {},
        "last_exit_ts": {},
        "last_run_utc": "-",
        "last_source": "-",
        "logs": [],
    }


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default_state()


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


def log_msg(state, msg, tg=False, ts_ms=None):
    if ts_ms is None:
        tstr = datetime.now(timezone.utc).strftime("%m-%d %H:%M")
    else:
        tstr = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%m-%d %H:%M")
    line = f"[{tstr}] {msg}"
    print(line, flush=True)
    state["logs"].insert(0, line)
    state["logs"] = state["logs"][:100]
    if tg:
        send_tg(line)


def record_close(state, sym, p, exit_px, reason, bar_ts):
    side, ent, dist = p["side"], p["ent"], p["dist"]
    r = ((exit_px - ent) if side == 1 else (ent - exit_px)) / dist
    pnl_usd = state["equity"] * RISK_PCT * r
    state["equity"] += pnl_usd
    if state["equity"] > state["peak_equity"]:
        state["peak_equity"] = state["equity"]
    dd = (state["equity"] - state["peak_equity"]) / state["peak_equity"] * 100.0
    if dd < state["max_dd_pct"]:
        state["max_dd_pct"] = dd

    side_txt = "LONG" if side == 1 else "SHORT"
    state["trades"].insert(0, {
        "time": datetime.fromtimestamp(bar_ts / 1000, tz=timezone.utc).strftime("%m-%d %H:%M"),
        "sym": sym,
        "side": side_txt,
        "ent": round(ent, 6),
        "ex": round(exit_px, 6),
        "r": round(r, 3),
        "pnl": round(pnl_usd, 2),
        "reason": reason,
    })
    state["trades"] = state["trades"][:300]
    log_msg(
        state,
        f"CLOSE {sym} {side_txt} ({reason}) | Entry={ent:.6g} Exit={exit_px:.6g} | {r:+.2f}R (${pnl_usd:+.2f}) | Eq=${state['equity']:.2f}",
        tg=True,
        ts_ms=bar_ts,
    )


def prepare_symbol(rows, now_ms):
    if len(rows) < 220:
        return None
    if now_ms - rows[-1][0] < FIVE_MIN_MS:
        forming_px = rows[-1][4]
        closed = rows[:-1]
    else:
        forming_px = rows[-1][4]
        closed = rows
    if len(closed) < 215:
        return None

    c = [x[4] for x in closed]
    h = [x[2] for x in closed]
    l = [x[3] for x in closed]
    e9 = calc_ema(c, 9)
    e20 = calc_ema(c, 20)
    e200 = calc_ema(c, 200)
    a14, adx14 = calc_atr_adx(h, l, c, 14)

    ts_idx = {closed[idx][0]: idx for idx in range(len(closed))}
    return {
        "closed": closed,
        "ts_idx": ts_idx,
        "latest_ts": closed[-1][0],
        "live_px": forming_px,
        "e9": e9,
        "e20": e20,
        "e200": e200,
        "a14": a14,
        "adx": adx14,
    }


def step_all(state, market_data, now_ms):
    if not market_data:
        return False

    changed = False
    is_boot = len(state["last_bar_ts"]) == 0
    if is_boot:
        for sym, d in market_data.items():
            state["last_bar_ts"][sym] = d["latest_ts"]
        log_msg(state, f"TREND_LIM 5m GitHub Actions Paper Bot initialized ({len(market_data)}/{len(SYMS)} symbols).", tg=True)
        return True

    all_new_ts = set()
    for sym, d in market_data.items():
        prev_ts = state["last_bar_ts"].get(sym, 0)
        if prev_ts == 0:
            state["last_bar_ts"][sym] = d["latest_ts"]
            changed = True
            continue
        new_ts = [b[0] for b in d["closed"] if b[0] > prev_ts]
        if len(new_ts) > MAX_CATCHUP_BARS:
            new_ts = new_ts[-MAX_CATCHUP_BARS:]
            state["last_bar_ts"][sym] = new_ts[0] - 1
        all_new_ts.update(new_ts)

    if not all_new_ts:
        return changed

    positions = state["positions"]
    pendings = state["pendings"]

    for bar_ts in sorted(all_new_ts):
        active_syms = [
            s for s in SYMS
            if s in market_data and bar_ts in market_data[s]["ts_idx"] and bar_ts > state["last_bar_ts"].get(s, 0)
        ]
        if not active_syms:
            continue
        changed = True
        filled_now = set()

        # 1. بررسی پر شدن یا انقضای سفارش‌های لیمیت
        for sym in active_syms:
            if sym not in pendings:
                continue
            d = market_data[sym]
            i = d["ts_idx"][bar_ts]
            o_i, h_i, l_i = d["closed"][i][1], d["closed"][i][2], d["closed"][i][3]
            po = pendings[sym]
            po["age"] += 1
            if po["age"] > EXP_BARS or len(positions) >= MAX_POS or sym in positions:
                log_msg(state, f"EXPIRED LIMIT {sym} {'LONG' if po['side']==1 else 'SHORT'} @ {po['lim']:.6g}", ts_ms=bar_ts)
                del pendings[sym]
                continue
            side, lim = po["side"], po["lim"]
            if (l_i <= lim) if side == 1 else (h_i >= lim):
                fp = min(o_i, lim) if side == 1 else max(o_i, lim)
                dist = po["dist"]
                sl = (fp - dist) if side == 1 else (fp + dist)
                tp = (fp + TP_R * dist) if side == 1 else (fp - TP_R * dist)
                pos = {
                    "side": side, "ent": fp, "sl": sl, "tp": tp, "dist": dist,
                    "age": 0, "opened_at": datetime.fromtimestamp(bar_ts / 1000, tz=timezone.utc).strftime("%m-%d %H:%M"),
                }
                if (l_i <= sl) if side == 1 else (h_i >= sl):
                    ex = sl * (1.0 - SLIP if side == 1 else 1.0 + SLIP)
                    record_close(state, sym, pos, ex, "SL_SAMEBAR", bar_ts)
                    state["last_exit_ts"][sym] = bar_ts
                else:
                    positions[sym] = pos
                    filled_now.add(sym)
                    log_msg(
                        state,
                        f"FILLED {sym} {'LONG' if side==1 else 'SHORT'} @ {fp:.6g} | SL={sl:.6g} TP={tp:.6g}",
                        tg=True,
                        ts_ms=bar_ts,
                    )
                del pendings[sym]

        # 2. مدیریت پوزیشن‌های باز
        for sym in active_syms:
            if sym not in positions or sym in filled_now:
                continue
            d = market_data[sym]
            i = d["ts_idx"][bar_ts]
            o_i, h_i, l_i, c_i = d["closed"][i][1], d["closed"][i][2], d["closed"][i][3], d["closed"][i][4]
            p = positions[sym]
            p["age"] += 1
            side = p["side"]
            if (l_i <= p["sl"]) if side == 1 else (h_i >= p["sl"]):
                raw = min(o_i, p["sl"]) if side == 1 else max(o_i, p["sl"])
                ex = raw * (1.0 - SLIP if side == 1 else 1.0 + SLIP)
                record_close(state, sym, p, ex, "SL", bar_ts)
                del positions[sym]
                state["last_exit_ts"][sym] = bar_ts
            elif (h_i >= p["tp"]) if side == 1 else (l_i <= p["tp"]):
                record_close(state, sym, p, p["tp"], "TP", bar_ts)
                del positions[sym]
                state["last_exit_ts"][sym] = bar_ts
            elif p["age"] >= MAX_HOLD_BARS:
                ex = c_i * (1.0 - SLIP if side == 1 else 1.0 + SLIP)
                record_close(state, sym, p, ex, "TIME_5H", bar_ts)
                del positions[sym]
                state["last_exit_ts"][sym] = bar_ts

        # 3. جستجوی سیگنال جدید TREND_LIM
        for sym in active_syms:
            state["last_bar_ts"][sym] = bar_ts
            if sym in positions or sym in pendings or state["last_exit_ts"].get(sym) == bar_ts:
                continue
            if len(positions) + len(pendings) >= MAX_POS:
                continue
            d = market_data[sym]
            i = d["ts_idx"][bar_ts]
            if i < 210:
                continue
            c_i = d["closed"][i][4]
            e9_i, e9_p = d["e9"][i], d["e9"][i - 1]
            e20_i, e20_p = d["e20"][i], d["e20"][i - 1]
            e200_i = d["e200"][i]
            a14_i = d["a14"][i]
            adx_i = d["adx"][i]
            if e200_i is None or a14_i is None or adx_i is None or e9_p is None:
                continue
            if adx_i <= ADX_MIN:
                continue
            cu = (e9_p <= e20_p) and (e9_i > e20_i) and (c_i > e200_i) and (e20_i > e200_i)
            cd = (e9_p >= e20_p) and (e9_i < e20_i) and (c_i < e200_i) and (e20_i < e200_i)
            if cu or cd:
                side = 1 if cu else -1
                dist = SL_MULT * a14_i
                if dist / c_i >= 0.0050:
                    pendings[sym] = {
                        "side": side,
                        "lim": e20_i,
                        "dist": dist,
                        "age": 0,
                        "placed_at": datetime.fromtimestamp(bar_ts / 1000, tz=timezone.utc).strftime("%m-%d %H:%M"),
                    }
                    log_msg(
                        state,
                        f"NEW LIMIT {sym} {'LONG' if side==1 else 'SHORT'} @ {e20_i:.6g} | ADX={adx_i:.1f} | Exp=30m",
                        tg=True,
                        ts_ms=bar_ts,
                    )

    return changed


def render_readme(state, market_data):
    trades = state["trades"]
    n = len(trades)
    wins = sum(1 for t in trades if t["r"] > 0)
    tot_r = sum(t["r"] for t in trades)
    win_pct = (100.0 * wins / n) if n else 0.0
    ret_pct = (state["equity"] - START_EQUITY) / START_EQUITY * 100.0

    md = [
        "# TREND_LIM (5m) — Live Paper Trading Dashboard",
        f"**Feed:** `{state['last_source']}` | **Last Update:** `{state['last_run_utc']}` | **Started:** `{state['started_at']}`",
        "",
        "| Equity | Return | Total R | Trades | Win% | MaxDD | Open / Pending |",
        "| :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        f"| **${state['equity']:.2f}** | **{ret_pct:+.2f}%** | **{tot_r:+.2f}R** | {n} | {win_pct:.1f}% | {state['max_dd_pct']:.2f}% | {len(state['positions'])} / {len(state['pendings'])} (Max {MAX_POS}) |",
        "",
        "## Open Positions",
    ]
    if state["positions"]:
        md.append("| Symbol | Side | Entry | Live | SL | TP | Unrealized | Age |")
        md.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for s, p in state["positions"].items():
            px = market_data.get(s, {}).get("live_px", p["ent"])
            ur = ((px - p["ent"]) if p["side"] == 1 else (p["ent"] - px)) / p["dist"]
            md.append(
                f"| **{s}** | {'LONG' if p['side']==1 else 'SHORT'} | {p['ent']:.6g} | {px:.6g} | {p['sl']:.6g} | {p['tp']:.6g} | **{ur:+.2f}R** | {p['age']*5}m |"
            )
    else:
        md.append("_No open positions._")

    md.append("\n## Pending Limit Orders (EMA20 Pullback)")
    if state["pendings"]:
        md.append("| Symbol | Side | Limit Price | Live | Bars Left | Placed |")
        md.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
        for s, po in state["pendings"].items():
            px = market_data.get(s, {}).get("live_px", po["lim"])
            md.append(
                f"| **{s}** | {'LONG' if po['side']==1 else 'SHORT'} | {po['lim']:.6g} | {px:.6g} | {max(0, EXP_BARS - po['age'])} | {po['placed_at']} |"
            )
    else:
        md.append("_No pending limit orders._")

    md.append("\n## 8-Symbol Scanner (Last Closed 5m Bar)")
    md.append("| Symbol | Price | Bias (EMA200) | EMA9 vs EMA20 | ADX(14) | Status |")
    md.append("| :--- | :---: | :---: | :---: | :---: | :--- |")
    for s in SYMS:
        d = market_data.get(s)
        if not d or d["e200"][-1] is None or d["adx"][-1] is None:
            md.append(f"| {s} | - | - | - | - | Unavailable |")
            continue
        px = d["live_px"]
        e9, e20, e200, adx = d["e9"][-1], d["e20"][-1], d["e200"][-1], d["adx"][-1]
        bias = "BULL" if (px > e200 and e20 > e200) else ("BEAR" if (px < e200 and e20 < e200) else "MIXED")
        rel = "9 > 20" if e9 > e20 else "9 < 20"
        status = "TREND READY" if adx > ADX_MIN else "Wait ADX>25"
        md.append(f"| **{s}** | {px:.6g} | {bias} | {rel} | {adx:.1f} | {status} |")

    md.append("\n## Recent Closed Trades (Last 20)")
    if trades:
        md.append("| Time (UTC) | Symbol | Side | Entry | Exit | R | PnL | Reason |")
        md.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |")
        for t in trades[:20]:
            md.append(
                f"| {t['time']} | **{t['sym']}** | {t['side']} | {t['ent']:.6g} | {t['ex']:.6g} | **{t['r']:+.2f}R** | ${t['pnl']:+.2f} | {t['reason']} |"
            )
    else:
        md.append("_No closed trades yet._")

    md.append("\n## Activity Log")
    md.append("```text\n" + ("\n".join(state["logs"][:20]) if state["logs"] else "Waiting...") + "\n```")

    tmp = README_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    os.replace(tmp, README_FILE)


def main():
    state = load_state()
    now_ms = int(time.time() * 1000)
    market_data = {}
    sources = []

    for sym in SYMS:
        rows, src = fetch_klines_5m(sym)
        if rows:
            prep = prepare_symbol(rows, now_ms)
            if prep:
                market_data[sym] = prep
                sources.append(src)
        time.sleep(0.25)

    if sources:
        state["last_source"] = max(set(sources), key=sources.count)
    state["last_run_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    changed = step_all(state, market_data, now_ms)
    if changed or not os.path.exists(README_FILE):
        save_state(state)
        render_readme(state, market_data)
        print(f"Updated state & README (source={state['last_source']}, syms={len(market_data)}/{len(SYMS)})")
    else:
        print("No new closed 5m bars since last run.")


if __name__ == "__main__":
    main()
