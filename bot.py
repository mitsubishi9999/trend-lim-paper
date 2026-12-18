#!/usr/bin/env python3
"""
Dual-Engine Paper Trading Bot (GitHub Actions + cron-job.org)
  - Engine 1: 5m TREND_LIM  (EMA 9/20/200 + ADX>25 + Limit EMA20 + TP=1.8R)
  - Engine 2: 1h DONCHIAN   (LB=20 breakout + EMA 50/200 + ADX>22 + Trail 2.5 ATR)
Feed: Hyperliquid public candle API (zero auth, zero external deps).
"""

import json
import math
import os
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone

STATE_FILE = "paper_state.json"
README_FILE = "README.md"
HL_URL = "https://api.hyperliquid.xyz/info"

SYMBOLS = [
    "BTC", "ETH", "SOL", "DOGE",
    "SUI", "AVAX", "LINK", "XRP",
]

# Risk & Portfolio (Dual D: 0.75 * 0.75% = 0.5625% per trade)
INITIAL_EQUITY = 1000.0
BASE_R_PCT = 0.0075          # 0.75%
ENGINE_WEIGHT = 0.75         # effective risk per trade = 0.5625%
MAX_OPEN_POS = 4
MAX_PENDING = 3
MAX_SAME_DIR = 3
DAILY_KILL_R = -3.5

# 5m TREND_LIM params
TL_ADX_MIN = 25.0
TL_SL_ATR = 2.5
TL_MIN_SL_PCT = 0.005
TL_TP_R = 1.8
TL_EXPIRY_BARS = 6
TL_MAX_HOLD_BARS = 60

# 1h DONCHIAN params
DON_LB = 20
DON_ADX_MIN = 22.0
DON_SL_ATR = 2.5
DON_TRAIL_ATR = 2.5
DON_MAX_HOLD_BARS = 120


def post_hl(payload, retries=3):
    data = json.dumps(payload).encode("utf-8")
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                HL_URL,
                data=data,
                headers={"Content-Type": "application/json", "User-Agent": "dual-paper-bot/1.0"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(1.5 * (attempt + 1))


def fetch_candles(coin, interval, lookback_ms):
    now_ms = int(time.time() * 1000)
    payload = {
        "type": "candleSnapshot",
        "req": {
            "coin": coin,
            "interval": interval,
            "startTime": now_ms - lookback_ms,
            "endTime": now_ms,
        },
    }
    raw = post_hl(payload)
    bars = []
    for row in raw:
        t = int(row["t"])
        o = float(row["o"])
        h = float(row["h"])
        l = float(row["l"])
        c = float(row["c"])
        if c > 0:
            bars.append((t, o, h, l, c))
    bars.sort(key=lambda x: x[0])
    dedup = []
    last_t = -1
    for b in bars:
        if b[0] != last_t:
            dedup.append(b)
            last_t = b[0]
    return dedup


def compute_indicators(bars):
    n = len(bars)
    ema9 = [0.0] * n
    ema20 = [0.0] * n
    ema50 = [0.0] * n
    ema200 = [0.0] * n
    atr = [0.0] * n
    adx = [0.0] * n

    k9, k20, k50, k200 = 2.0 / 10.0, 2.0 / 21.0, 2.0 / 51.0, 2.0 / 201.0
    c0 = bars[0][4]
    ema9[0] = ema20[0] = ema50[0] = ema200[0] = c0

    tr_sum = pdm_sum = mdm_sum = 0.0
    sm_tr = sm_pdm = sm_mdm = 0.0
    dx_vals = []
    adx_val = 0.0

    for i in range(1, n):
        _, o, h, l, c = bars[i]
        _, _, ph, pl, pc = bars[i - 1]

        ema9[i] = c * k9 + ema9[i - 1] * (1.0 - k9)
        ema20[i] = c * k20 + ema20[i - 1] * (1.0 - k20)
        ema50[i] = c * k50 + ema50[i - 1] * (1.0 - k50)
        ema200[i] = c * k200 + ema200[i - 1] * (1.0 - k200)

        tr = max(h - l, abs(h - pc), abs(l - pc))
        up, dn = h - ph, pl - l
        pdm = up if (up > dn and up > 0.0) else 0.0
        mdm = dn if (dn > up and dn > 0.0) else 0.0

        if i <= 14:
            tr_sum += tr
            pdm_sum += pdm
            mdm_sum += mdm
            if i == 14:
                sm_tr, sm_pdm, sm_mdm = tr_sum, pdm_sum, mdm_sum
                atr[i] = sm_tr / 14.0
        else:
            sm_tr = sm_tr - (sm_tr / 14.0) + tr
            sm_pdm = sm_pdm - (sm_pdm / 14.0) + pdm
            sm_mdm = sm_mdm - (sm_mdm / 14.0) + mdm
            atr[i] = sm_tr / 14.0

        if i >= 14 and sm_tr > 0.0:
            pdi = 100.0 * sm_pdm / sm_tr
            mdi = 100.0 * sm_mdm / sm_tr
            di_sum = pdi + mdi
            dx = 100.0 * abs(pdi - mdi) / di_sum if di_sum > 0.0 else 0.0
            if len(dx_vals) < 14:
                dx_vals.append(dx)
                if len(dx_vals) == 14:
                    adx_val = sum(dx_vals) / 14.0
                    adx[i] = adx_val
            else:
                adx_val = (adx_val * 13.0 + dx) / 14.0
                adx[i] = adx_val

    return {"ema9": ema9, "ema20": ema20, "ema50": ema50, "ema200": ema200, "atr": atr, "adx": adx}


def load_state():
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r") as f:
            st = json.load(f)
        st.setdefault("started_utc", now_str)
        st.setdefault("equity", INITIAL_EQUITY)
        st.setdefault("peak_equity", INITIAL_EQUITY)
        st.setdefault("max_dd_pct", 0.0)
        st.setdefault("positions", {})
        st.setdefault("pending", {})
        st.setdefault("closed_trades", [])
        st.setdefault("last_1h_bar_ts", {})
        st.setdefault("daily_r", {})
        return st
    return {
        "started_utc": now_str,
        "equity": INITIAL_EQUITY,
        "peak_equity": INITIAL_EQUITY,
        "max_dd_pct": 0.0,
        "positions": {},
        "pending": {},
        "closed_trades": [],
        "last_1h_bar_ts": {},
        "daily_r": {},
    }


def save_state(st):
    with open(STATE_FILE, "w") as f:
        json.dump(st, f, indent=2)


def fmt_px(px):
    if px >= 1000:
        return f"{px:.1f}"
    if px >= 10:
        return f"{px:.3f}"
    if px >= 1:
        return f"{px:.4f}"
    return f"{px:.6f}"


def main():
    state = load_state()
    now_dt = datetime.now(timezone.utc)
    now_str = now_dt.strftime("%Y-%m-%d %H:%M UTC")
    day_key = str(int(time.time()) // 86400)
    state["last_update_utc"] = now_str

    # Fetch 5m (last ~4 days) and 1h (last ~25 days for EMA200)
    bars_5m, ind_5m = {}, {}
    bars_1h, ind_1h = {}, {}
    live_px = {}

    for sym in SYMBOLS:
        b5 = fetch_candles(sym, "5m", 4 * 86400 * 1000)
        b1 = fetch_candles(sym, "1h", 26 * 86400 * 1000)
        if len(b5) >= 220:
            bars_5m[sym] = b5
            ind_5m[sym] = compute_indicators(b5)
            live_px[sym] = b5[-1][4]
        if len(b1) >= 210:
            bars_1h[sym] = b1
            ind_1h[sym] = compute_indicators(b1)

    positions = state["positions"]
    pending = state["pending"]
    daily_r = state["daily_r"]
    daily_r.setdefault(day_key, 0.0)

    def record_close(sym, pos, ex_px, reason, bar_ts):
        side = pos["side"]
        sl_dist = pos["sl_dist"]
        risk_mult = pos["risk_mult"]
        raw_r = ((ex_px - pos["entry"]) * side) / sl_dist
        net_r = raw_r * risk_mult
        pnl_usd = state["equity"] * BASE_R_PCT * net_r
        state["equity"] = max(1.0, state["equity"] + pnl_usd)
        if state["equity"] > state["peak_equity"]:
            state["peak_equity"] = state["equity"]
        dd_pct = 100.0 * (state["peak_equity"] - state["equity"]) / state["peak_equity"]
        if dd_pct > state["max_dd_pct"]:
            state["max_dd_pct"] = dd_pct
        daily_r[day_key] = daily_r.get(day_key, 0.0) + net_r
        state["closed_trades"].append({
            "time_utc": now_str,
            "symbol": sym,
            "engine": pos["engine"],
            "side": "LONG" if side == 1 else "SHORT",
            "entry": pos["entry"],
            "exit": ex_px,
            "r": round(net_r, 3),
            "reason": reason,
            "bar_ts": bar_ts,
        })
        state["closed_trades"] = state["closed_trades"][-200:]

    # 1. Check pending 5m TREND_LIM limit orders
    for sym in list(pending.keys()):
        if sym in positions:
            del pending[sym]
            continue
        if sym not in bars_5m:
            continue
        p = pending[sym]
        b5 = bars_5m[sym]
        last_bar = b5[-1]
        if (last_bar[0] - p["created_ts"]) >= TL_EXPIRY_BARS * 300 * 1000:
            del pending[sym]
            continue
        side = p["side"]
        _, o, h, l, c = last_bar
        filled = (l <= p["entry"] <= h) or (side == 1 and o <= p["entry"]) or (side == -1 and o >= p["entry"])
        if filled and len(positions) < MAX_OPEN_POS and daily_r[day_key] > DAILY_KILL_R:
            fill_px = o if ((side == 1 and o < p["entry"]) or (side == -1 and o > p["entry"])) else p["entry"]
            sl_dist = abs(fill_px - p["sl"])
            if sl_dist > 0:
                positions[sym] = {
                    "engine": "5m_TL",
                    "side": side,
                    "entry": fill_px,
                    "sl": p["sl"],
                    "tp": p["tp"],
                    "sl_dist": sl_dist,
                    "best_px": fill_px,
                    "entry_ts": last_bar[0],
                    "bars_held": 0,
                    "risk_mult": ENGINE_WEIGHT,
                }
            del pending[sym]

    # 2. Manage open positions (conservative SL-first)
    for sym in list(positions.keys()):
        if sym not in bars_5m:
            continue
        pos = positions[sym]
        side = pos["side"]
        _, o, h, l, c = bars_5m[sym][-1]

        hit_sl = (l <= pos["sl"]) if side == 1 else (h >= pos["sl"])
        hit_tp = False
        if pos["tp"] is not None:
            hit_tp = (h >= pos["tp"]) if side == 1 else (l <= pos["tp"])

        if hit_sl:
            ex_px = o if ((side == 1 and o < pos["sl"]) or (side == -1 and o > pos["sl"])) else pos["sl"]
            record_close(sym, pos, ex_px, "SL" if ((ex_px - pos["entry"]) * side) < 0 else "TRAIL", bars_5m[sym][-1][0])
            del positions[sym]
            continue
        if hit_tp:
            record_close(sym, pos, pos["tp"], "TP", bars_5m[sym][-1][0])
            del positions[sym]
            continue

        if pos["engine"] == "5m_TL":
            pos["bars_held"] = pos.get("bars_held", 0) + 1
            if pos["bars_held"] >= TL_MAX_HOLD_BARS:
                record_close(sym, pos, c, "TIME", bars_5m[sym][-1][0])
                del positions[sym]
        elif pos["engine"] == "1h_DON" and sym in bars_1h:
            b1 = bars_1h[sym]
            i1 = ind_1h[sym]
            # Use last closed 1h bar (index -2)
            idx = len(b1) - 2
            if idx >= 200:
                _, _, h1, l1, _ = b1[idx]
                a1 = i1["atr"][idx]
                if side == 1:
                    pos["best_px"] = max(pos.get("best_px", pos["entry"]), h1)
                    pos["sl"] = max(pos["sl"], pos["best_px"] - DON_TRAIL_ATR * a1)
                else:
                    pos["best_px"] = min(pos.get("best_px", pos["entry"]), l1)
                    pos["sl"] = min(pos["sl"], pos["best_px"] + DON_TRAIL_ATR * a1)
                pos["hours_held"] = pos.get("hours_held", 0) + 1
                if pos["hours_held"] >= DON_MAX_HOLD_BARS:
                    record_close(sym, pos, c, "TIME", b1[idx][0])
                    del positions[sym]

    # 3. Scan new signals (only if daily kill-switch not triggered)
    scanner_rows = []
    if daily_r[day_key] > DAILY_KILL_R:
        # 3a. Engine 2: 1h DONCHIAN on newly closed 1h bar
        for sym in SYMBOLS:
            if sym not in bars_1h or sym not in live_px:
                continue
            b1 = bars_1h[sym]
            i1 = ind_1h[sym]
            idx = len(b1) - 2  # last confirmed closed 1h bar
            if idx < max(205, DON_LB + 1):
                continue
            bar_ts, _, _, _, c1 = b1[idx]
            a1 = i1["atr"][idx]
            adx1 = i1["adx"][idx]
            e50 = i1["ema50"][idx]
            e200 = i1["ema200"][idx]
            prev_h = max(b1[k][2] for k in range(idx - DON_LB, idx))
            prev_l = min(b1[k][3] for k in range(idx - DON_LB, idx))

            if state["last_1h_bar_ts"].get(sym) == bar_ts:
                continue
            state["last_1h_bar_ts"][sym] = bar_ts

            if sym in positions or sym in pending or len(positions) >= MAX_OPEN_POS:
                continue
            if a1 <= 0 or adx1 <= DON_ADX_MIN:
                continue

            side = 0
            if c1 > prev_h and c1 > e200 and e50 > e200:
                side = 1
            elif c1 < prev_l and c1 < e200 and e50 < e200:
                side = -1

            if side != 0:
                same_dir = sum(1 for v in positions.values() if v["side"] == side)
                if same_dir < MAX_SAME_DIR:
                    ent = live_px[sym]
                    sl_dist = DON_SL_ATR * a1
                    positions[sym] = {
                        "engine": "1h_DON",
                        "side": side,
                        "entry": ent,
                        "sl": ent - side * sl_dist,
                        "tp": None,
                        "sl_dist": sl_dist,
                        "best_px": ent,
                        "entry_ts": bar_ts,
                        "hours_held": 0,
                        "risk_mult": ENGINE_WEIGHT,
                    }

        # 3b. Engine 1: 5m TREND_LIM on last closed 5m bar
        for sym in SYMBOLS:
            if sym not in bars_5m:
                continue
            b5 = bars_5m[sym]
            i5 = ind_5m[sym]
            idx = len(b5) - 2  # last confirmed closed 5m bar
            if idx < 205:
                continue
            bar_ts, _, _, _, c5 = b5[idx]
            a5 = i5["atr"][idx]
            adx5 = i5["adx"][idx]
            e9, e20, e200 = i5["ema9"][idx], i5["ema20"][idx], i5["ema200"][idx]
            e9_p, e20_p = i5["ema9"][idx - 1], i5["ema20"][idx - 1]

            bias = "BULL" if c5 > e200 else "BEAR"
            ema_rel = "9 > 20" if e9 > e20 else "9 < 20"
            if adx5 <= TL_ADX_MIN:
                status = "Wait ADX>25"
            else:
                status = "TREND READY"
            scanner_rows.append((sym, c5, bias, ema_rel, adx5, status))

            if sym in positions or sym in pending:
                continue
            if len(positions) + len(pending) >= MAX_OPEN_POS + MAX_PENDING:
                continue
            if a5 <= 0 or adx5 <= TL_ADX_MIN:
                continue
            sl_dist = TL_SL_ATR * a5
            if (sl_dist / c5) < TL_MIN_SL_PCT:
                continue

            cross_up = (e9_p <= e20_p) and (e9 > e20)
            cross_dn = (e9_p >= e20_p) and (e9 < e20)
            side = 0
            if cross_up and c5 > e200 and e20 > e200:
                side = 1
            elif cross_dn and c5 < e200 and e20 < e200:
                side = -1

            if side != 0:
                same_dir = sum(1 for v in positions.values() if v["side"] == side) + sum(1 for v in pending.values() if v["side"] == side)
                if same_dir < MAX_SAME_DIR:
                    ent = e20
                    pending[sym] = {
                        "engine": "5m_TL",
                        "side": side,
                        "entry": ent,
                        "sl": ent - side * sl_dist,
                        "tp": ent + side * (TL_TP_R * sl_dist),
                        "created_ts": bar_ts,
                    }
    else:
        for sym in SYMBOLS:
            if sym in bars_5m:
                idx = len(bars_5m[sym]) - 2
                i5 = ind_5m[sym]
                c5 = bars_5m[sym][idx][4]
                bias = "BULL" if c5 > i5["ema200"][idx] else "BEAR"
                ema_rel = "9 > 20" if i5["ema9"][idx] > i5["ema20"][idx] else "9 < 20"
                scanner_rows.append((sym, c5, bias, ema_rel, i5["adx"][idx], "DAILY KILL"))

    # Stats & README
    closed = state["closed_trades"]
    n_tr = len(closed)
    wins = sum(1 for t in closed if t["r"] > 0)
    wr = (100.0 * wins / n_tr) if n_tr else 0.0
    tot_r = sum(t["r"] for t in closed)
    tl_r = sum(t["r"] for t in closed if t["engine"] == "5m_TL")
    don_r = sum(t["r"] for t in closed if t["engine"] == "1h_DON")
    ret_pct = 100.0 * (state["equity"] - INITIAL_EQUITY) / INITIAL_EQUITY

    lines = [
        "# DUAL ENGINE (5m TREND_LIM + 1h DONCHIAN) — Live Paper Trading Dashboard",
        "",
        f"Feed: Hyperliquid | Last Update: {now_str} | Started: {state['started_utc']} | Risk/Trade: {BASE_R_PCT*ENGINE_WEIGHT*100:.2f}%",
        "",
        "| Equity | Return | Total R | 5m TL R | 1h DON R | Trades | Win% | MaxDD | Open / Pending |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        f"| ${state['equity']:.2f} | {ret_pct:+.2f}% | {tot_r:+.2f}R | {tl_r:+.2f}R | {don_r:+.2f}R | {n_tr} | {wr:.1f}% | {state['max_dd_pct']:.2f}% | {len(positions)} / {len(pending)} (Max {MAX_OPEN_POS}) |",
        "",
        "## Open Positions",
        "",
        "| Symbol | Engine | Side | Entry | Live | SL | TP | Unrealized |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    if positions:
        for sym, pos in positions.items():
            px = live_px.get(sym, pos["entry"])
            ur = (((px - pos["entry"]) * pos["side"]) / pos["sl_dist"]) * pos["risk_mult"]
            tp_s = fmt_px(pos["tp"]) if pos["tp"] is not None else "Trail 2.5 ATR"
            lines.append(
                f"| {sym} | {pos['engine']} | {'LONG' if pos['side']==1 else 'SHORT'} | "
                f"{fmt_px(pos['entry'])} | {fmt_px(px)} | {fmt_px(pos['sl'])} | {tp_s} | {ur:+.2f}R |"
            )
    else:
        lines.append("| — | — | — | — | — | — | — | — |")

    lines += [
        "",
        "## Pending Limit Orders (5m EMA20 Pullback)",
        "",
        "| Symbol | Side | Entry | SL | TP |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    if pending:
        for sym, p in pending.items():
            lines.append(
                f"| {sym} | {'LONG' if p['side']==1 else 'SHORT'} | "
                f"{fmt_px(p['entry'])} | {fmt_px(p['sl'])} | {fmt_px(p['tp'])} |"
            )
    else:
        lines.append("| No pending limit orders | — | — | — | — |")

    lines += [
        "",
        "## 8-Symbol Scanner (5m TREND_LIM)",
        "",
        "| Symbol | Price | Bias (EMA200) | EMA9 vs EMA20 | ADX(14) | Status |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for sym, c5, bias, ema_rel, adx5, status in scanner_rows:
        lines.append(f"| {sym} | {fmt_px(c5)} | {bias} | {ema_rel} | {adx5:.1f} | {status} |")

    with open(README_FILE, "w") as f:
        f.write("\n".join(lines) + "\n")

    save_state(state)


if __name__ == "__main__":
    main()
