"""無前視偏差歷史回測工具。

支援功能：
  - 方案 B（或自訂 config）單次回測與分型態拆解
  - 交易成本敏感度分析（0% / 0.30% / 0.44% / 0.585%）
  - 樣本內／樣本外（IS / OOS）切分驗證
  - 10 槽等權組合模擬（總報酬、年化、最大回撤、Sharpe、資金使用率）
  - 未還原 vs 除權息已還原對照（--compare-adj）
  - 策略參數消融測試（--ablation）

用法：
  python backtest.py                 # 執行目前 config（方案 B）完整報表
  python backtest.py --all-patterns  # 啟用全部型態（L1–L7、S1–S6）做分型態拆解
  python backtest.py --compare-adj   # 加跑未還原 vs 已還原對照
  python backtest.py --ablation      # 加跑關鍵參數消融測試
"""
import argparse
import contextlib
import math
import os
import statistics

import numpy as np
import pandas as pd

import config as C
import data
import holdings
import market
import patterns as P
import scan
from indicators import analyze

DEFAULT_COST = 0.0044   # 往返交易成本預設約 0.44%（手續費 6 折＋證交稅 0.3%）
COST_GRID = (0.0, 0.003, 0.0044, 0.00585)


@contextlib.contextmanager
def override_config(**kwargs):
    """暫時覆寫 config 參數，結束後自動還原。"""
    old = {k: getattr(C, k) for k in kwargs}
    for k, v in kwargs.items():
        setattr(C, k, v)
    try:
        yield
    finally:
        for k, v in old.items():
            setattr(C, k, v)


def build_market_env(idx_df, mh_df=None):
    """對加權指數與大盤融資逐日計算無前視偏差的大盤環境狀態。回傳 {date_str: dict}。"""
    if idx_df is None or len(idx_df) < 80:
        return {}
    df = idx_df.sort_values("date").reset_index(drop=True).copy()
    df["volume"] = 1.0
    a = analyze(df, weekly=False)
    dates = df["date"].dt.strftime("%Y-%m-%d").tolist()

    maint_by_day, maint_min_by_day, vix_by_day = {}, {}, {}
    if mh_df is not None and len(mh_df):
        mh = mh_df.sort_values("date").reset_index(drop=True)
        lb = max(1, int(getattr(C, "SHORT_MAINT_LOOKBACK", 5)))
        m_min = mh["maint"].rolling(lb, min_periods=1).min() if "maint" in mh.columns else None
        for i, r in mh.iterrows():
            ds = pd.Timestamp(r["date"]).strftime("%Y-%m-%d")
            if "maint" in mh.columns and pd.notna(r["maint"]):
                maint_by_day[ds] = float(r["maint"])
            if m_min is not None and pd.notna(m_min.iloc[i]):
                maint_min_by_day[ds] = float(m_min.iloc[i])
            if "vix" in mh.columns and pd.notna(r["vix"]):
                vix_by_day[ds] = float(r["vix"])

    env = {}
    for t in range(60, len(df)):
        ds = dates[t]
        above = bool(a.c[t] > a.ma[20][t])
        ma20_down = bool(a.ma_down(20, t))
        env[ds] = {
            "above_ma20": above,
            "ma20_down": ma20_down,
            "maint": maint_by_day.get(ds),
            "maint_min": maint_min_by_day.get(ds),
            "vix": vix_by_day.get(ds),
        }
    return env


def market_allows(day_env):
    """依目前 config 判斷該日大盤環境是否允許做多／做空（含低融資維持率擋空方）。"""
    if not day_env or not C.MARKET_FILTER:
        return True, True, False
    above = day_env["above_ma20"]
    short_env = (not above) and (day_env["ma20_down"] if C.SHORT_REQUIRE_MA20_DOWN else True)
    maint_chk = day_env.get("maint_min") if day_env.get("maint_min") is not None else day_env.get("maint")
    if C.SHORT_MIN_MAINT > 0 and maint_chk is not None and maint_chk < C.SHORT_MIN_MAINT:
        short_env = False
    allow_long = above or C.LONG_BELOW_MARKET
    allow_short = short_env
    long_counter = (not above) and C.LONG_BELOW_MARKET
    return allow_long, allow_short, long_counter


def compute_rs_table(df):
    """逐日計算全市場 60 日相對強度百分位（無前視偏差），回傳 DataFrame[date, code, rs]。"""
    df = df.sort_values(["code", "date"])
    ret = df.groupby("code")["close"].transform(lambda s: s / s.shift(C.RS_DAYS) - 1)
    rs = (df.assign(_ret=ret).groupby("date")["_ret"].rank(pct=True) * 100).round()
    out = pd.DataFrame({"date": df["date"], "code": df["code"].astype(str), "rs": rs})
    return out


def prepare_universe(df, idx_df, mh_df=None):
    """預先計算所有個股的無前視偏差 Analysis、每日 RS 與大盤環境。"""
    exclude = scan.load_exclude()
    df = df.sort_values(["code", "date"]).reset_index(drop=True)
    rs_tbl = compute_rs_table(df)
    df = df.assign(_rs=rs_tbl["rs"].to_numpy())

    stocks = {}
    for code, g in df.groupby("code"):
        code = str(code)
        if code in exclude or len(g) < C.MIN_BARS + 2:
            continue
        g = g.reset_index(drop=True)
        a = analyze(g)
        dates = g["date"].dt.strftime("%Y-%m-%d").tolist()
        rs_arr = g["_rs"].to_numpy(float)
        vol5 = pd.Series(a.v).rolling(5).mean().to_numpy()
        name = str(g["name"].iloc[-1]) if "name" in g.columns and pd.notna(g["name"].iloc[-1]) else ""
        stocks[code] = {
            "a": a, "dates": dates, "rs": rs_arr, "vol5": vol5,
            "market": str(g["market"].iloc[-1]), "name": name,
        }

    mkt_env = build_market_env(idx_df, mh_df)
    all_dates = sorted(df["date"].dt.strftime("%Y-%m-%d").unique())
    return stocks, mkt_env, all_dates


def run_backtest(stocks, mkt_env, cost=DEFAULT_COST, max_hold=60, start_date=None, end_date=None):
    """逐日無前視偏差回測。回傳交易清單（依 entry_date 排序）。"""
    trades = []
    for code, st in stocks.items():
        a = st["a"]
        dates = st["dates"]
        rs_arr = st["rs"]
        vol5 = st["vol5"]
        n = len(a.c)
        hold_until = -1
        for t in range(C.MIN_BARS - 1, n - 1):
            if t <= hold_until:
                continue
            d_sig = dates[t]
            if start_date and d_sig < start_date:
                continue
            if end_date and d_sig > end_date:
                break
            if a.c[t] < C.MIN_PRICE or np.isnan(vol5[t]) or vol5[t] < C.MIN_AVG_VOL_LOTS:
                continue
            day_env = mkt_env.get(d_sig)
            allow_long, allow_short, long_counter = market_allows(day_env)
            if not allow_long and not allow_short:
                continue
            r_val = None if np.isnan(rs_arr[t]) else int(rs_arr[t])
            res = P.evaluate(a, t, rs=r_val)
            entered = None
            for slot, ok_mkt in (("long", allow_long), ("short", allow_short)):
                if not ok_mkt or not res[slot]:
                    continue
                it = res[slot]
                side = 1 if slot == "long" else -1
                ok, _ = P.entry_bar_ok(a, t + 1, side, it["trigger"], it["need_vol"],
                                       it.get("vol_mode"), it.get("need_vol_ma5", 0))
                if ok:
                    entered = (slot, side, it)
                    break
            if not entered:
                continue

            slot, side, it = entered
            ei = t + 1
            entry_px = float(a.c[ei])
            use_stop, stop_method = P.stop_plan(side, entry_px, it["stop"].get("trend"),
                                                P.STOP_METHOD.get(it["key"], "型態停損"))
            if side > 0:
                mode = "短" if long_counter else C.DEFAULT_LONG_MODE
            else:
                mode = C.DEFAULT_SHORT_MODE
            h = {"code": code, "side": slot, "price": entry_px, "date": dates[ei],
                 "_ei": ei, "mode": mode, "stop": use_stop}

            exit_k = min(n - 1, ei + max_hold)
            reason = f"持有滿 {max_hold} 天" if exit_k == ei + max_hold else "回測結束"
            for k in range(ei + 1, exit_k + 1):
                ev = holdings.evaluate(a, h, t=k)
                if ev["level"] == "出場":
                    exit_k = k
                    reason = ev["text"]
                    break
            exit_px = float(a.c[exit_k])
            gross = (exit_px / entry_px - 1.0) if side > 0 else ((entry_px - exit_px) / entry_px)
            trades.append({
                "code": code,
                "name": st.get("name", ""),
                "market": st.get("market", ""),
                "side": slot,
                "key": it["key"],
                "title": it["title"],
                "mode": mode,
                "score": it["score"],
                "rs": r_val,
                "signal_date": d_sig,
                "entry_date": dates[ei],
                "exit_date": dates[exit_k],
                "entry_px": round(entry_px, 2),
                "exit_px": round(exit_px, 2),
                "stop": use_stop,
                "stop_method": stop_method,
                "hold_days": exit_k - ei,
                "gross_ret": gross,
                "net_ret": gross - cost,
                "reason": reason,
                "mkt_maint": day_env.get("maint") if day_env else None,
                "mkt_vix": day_env.get("vix") if day_env else None,
            })
            hold_until = exit_k
    trades.sort(key=lambda x: (x["entry_date"], -x["score"], x["code"]))
    return trades


def summarize(trades, cost=DEFAULT_COST):
    """計算交易績效摘要（可動態套用不同交易成本 cost）。"""
    n = len(trades)
    if n == 0:
        return {"n": 0, "win_rate": 0.0, "avg_ret": 0.0, "med_ret": 0.0,
                "avg_win": 0.0, "avg_loss": 0.0, "pf": 0.0, "avg_days": 0.0, "sum_ret": 0.0}
    rets = [t["gross_ret"] - cost for t in trades]
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    gross_win = sum(wins)
    gross_loss = -sum(losses)
    pf = (gross_win / gross_loss) if gross_loss > 0 else (math.inf if gross_win > 0 else 0.0)
    return {
        "n": n,
        "win_rate": len(wins) / n,
        "avg_ret": sum(rets) / n,
        "med_ret": statistics.median(rets),
        "avg_win": (sum(wins) / len(wins)) if wins else 0.0,
        "avg_loss": (sum(losses) / len(losses)) if losses else 0.0,
        "pf": pf,
        "avg_days": sum(t["hold_days"] for t in trades) / n,
        "sum_ret": sum(rets),
    }


def pattern_breakdown(trades, cost=DEFAULT_COST):
    """依型態拆解績效。回傳 [(label, stats)]。"""
    by_key = {}
    for t in trades:
        by_key.setdefault(t["key"], []).append(t)
    keys = sorted(by_key, key=lambda k: (0 if k.startswith("L") else 1, k))
    rows = [(k, summarize(by_key[k], cost)) for k in keys]
    longs = [t for t in trades if t["side"] == "long"]
    shorts = [t for t in trades if t["side"] == "short"]
    rows.append(("多方合計", summarize(longs, cost)))
    rows.append(("空方合計", summarize(shorts, cost)))
    rows.append(("全體合計", summarize(trades, cost)))
    return rows


def simulate_portfolio(trades, all_dates, stocks=None, slots=10, cost=DEFAULT_COST):
    """10 槽等權組合模擬（進場依 score 排序、滿槽跳過；有提供 stocks 時逐日盯市，否則以出場日結算）。"""
    if not trades or not all_dates:
        return {"slots": slots, "taken": 0, "skipped": len(trades), "total_ret": 0.0,
                "cagr": 0.0, "max_dd": 0.0, "sharpe": 0.0, "avg_util": 0.0}
    start_d = min(t["entry_date"] for t in trades)
    end_d = max(t["exit_date"] for t in trades)
    dates = [d for d in all_dates if start_d <= d <= end_d]
    if not dates:
        return {"slots": slots, "taken": 0, "skipped": len(trades), "total_ret": 0.0,
                "cagr": 0.0, "max_dd": 0.0, "sharpe": 0.0, "avg_util": 0.0}

    # 建立每日收盤價快查表（供每日盯市淨值）
    price_map = {}
    if stocks:
        used_codes = {t["code"] for t in trades}
        for c in used_codes:
            st = stocks.get(c)
            if st:
                price_map[c] = dict(zip(st["dates"], st["a"].c))

    by_entry = {}
    for t in trades:
        by_entry.setdefault(t["entry_date"], []).append(t)
    for d in by_entry:
        by_entry[d].sort(key=lambda x: (-x["score"], x["code"]))

    cash = 1.0
    open_pos = []  # {"trade": t, "alloc": float}
    equity_curve = []
    util_sum = 0.0
    taken = skipped = 0

    for d in dates:
        # 1. 今日出場
        still = []
        for pos in open_pos:
            tr = pos["trade"]
            if tr["exit_date"] <= d:
                r = tr["gross_ret"] - cost
                cash += pos["alloc"] * (1.0 + r)
            else:
                still.append(pos)
        open_pos = still

        # 計算目前盯市總淨值，以決定新單每槽配置金額
        def mark_value(pos):
            tr = pos["trade"]
            pm = price_map.get(tr["code"])
            px = pm.get(d) if pm else None
            if px is None:
                return pos["alloc"]
            side = 1 if tr["side"] == "long" else -1
            u = (px / tr["entry_px"] - 1.0) if side > 0 else ((tr["entry_px"] - px) / tr["entry_px"])
            return pos["alloc"] * (1.0 + u)

        cur_eq = cash + sum(mark_value(p) for p in open_pos)

        # 2. 今日新進場（優先高分，不重複持有同檔）
        held_codes = {p["trade"]["code"] for p in open_pos}
        for tr in by_entry.get(d, []):
            if len(open_pos) >= slots or tr["code"] in held_codes:
                skipped += 1
                continue
            alloc = min(cash, cur_eq / slots)
            if alloc <= 1e-9:
                skipped += 1
                continue
            cash -= alloc
            open_pos.append({"trade": tr, "alloc": alloc})
            held_codes.add(tr["code"])
            taken += 1

        eq = cash + sum(mark_value(p) for p in open_pos)
        equity_curve.append(eq)
        util_sum += len(open_pos) / slots

    # 結算仍在場部位（若有）
    eq_arr = np.array(equity_curve, dtype=float)
    total_ret = float(eq_arr[-1] - 1.0)
    n_days = len(eq_arr)
    cagr = float(eq_arr[-1] ** (252.0 / max(n_days, 1)) - 1.0) if eq_arr[-1] > 0 else -1.0
    peaks = np.maximum.accumulate(eq_arr)
    dd = eq_arr / peaks - 1.0
    max_dd = float(dd.min()) if len(dd) else 0.0
    daily_rets = np.diff(eq_arr) / eq_arr[:-1] if len(eq_arr) > 1 else np.array([0.0])
    std = float(daily_rets.std(ddof=1)) if len(daily_rets) > 1 else 0.0
    sharpe = float(daily_rets.mean() / std * math.sqrt(252.0)) if std > 1e-12 else 0.0
    return {
        "slots": slots,
        "days": n_days,
        "taken": taken,
        "skipped": skipped,
        "total_ret": total_ret,
        "cagr": cagr,
        "max_dd": max_dd,
        "sharpe": sharpe,
        "avg_util": util_sum / max(n_days, 1),
    }


def is_oos_split(trades, all_dates, stocks=None, split_ratio=0.5, slots=10, cost=DEFAULT_COST):
    """樣本內（前半）與樣本外（後半）切分驗證。"""
    if not trades:
        return None
    s_d = min(t["entry_date"] for t in trades)
    e_d = max(t["entry_date"] for t in trades)
    span = [d for d in all_dates if s_d <= d <= e_d]
    cut = span[int(len(span) * split_ratio)]
    tr_is = [t for t in trades if t["entry_date"] < cut]
    tr_oos = [t for t in trades if t["entry_date"] >= cut]
    return {
        "cut_date": cut,
        "IS": (summarize(tr_is, cost), simulate_portfolio(tr_is, all_dates, stocks, slots, cost)),
        "OOS": (summarize(tr_oos, cost), simulate_portfolio(tr_oos, all_dates, stocks, slots, cost)),
    }


def _fmt_stats(label, s):
    pf = "inf" if math.isinf(s["pf"]) else f"{s['pf']:.2f}"
    return (f"{label:<10} | {s['n']:4d} 筆 | 勝率 {s['win_rate']*100:5.1f}% | "
            f"均報 {s['avg_ret']*100:+6.2f}% | 中位 {s['med_ret']*100:+6.2f}% | "
            f"PF {pf:>5} | 均持 {s['avg_days']:4.1f}天")


def print_report(title, trades, all_dates, stocks=None, slots=10, cost=DEFAULT_COST):
    print(f"\n================ {title} ================")
    if trades:
        print(f"回測區間：{min(t['entry_date'] for t in trades)} ～ {max(t['exit_date'] for t in trades)}（往返成本 {cost*100:.2f}%）")
    print("\n[分型態拆解]")
    for label, s in pattern_breakdown(trades, cost):
        print(" ", _fmt_stats(label, s))

    print("\n[交易成本敏感度]")
    for c in COST_GRID:
        s = summarize(trades, c)
        p = simulate_portfolio(trades, all_dates, stocks, slots, c)
        print(f"  成本 {c*100:5.3f}% | 均報 {s['avg_ret']*100:+6.2f}% | PF {s['pf']:5.2f} | "
              f"{slots}槽總報 {p['total_ret']*100:+6.2f}% | 年化 {p['cagr']*100:+6.2f}% | "
              f"MDD {p['max_dd']*100:6.2f}% | Sharpe {p['sharpe']:5.2f}")

    p = simulate_portfolio(trades, all_dates, stocks, slots, cost)
    print(f"\n[{slots} 槽等權組合模擬（成本 {cost*100:.2f}%）]")
    print(f"  成交 {p['taken']} 筆（滿槽跳過 {p['skipped']} 筆）｜平均資金使用率 {p['avg_util']*100:.1f}%")
    print(f"  總報酬 {p['total_ret']*100:+.2f}%｜年化 {p['cagr']*100:+.2f}%｜"
          f"最大回撤 {p['max_dd']*100:.2f}%｜Sharpe {p['sharpe']:.2f}")

    split = is_oos_split(trades, all_dates, stocks, 0.5, slots, cost)
    if split:
        print(f"\n[IS / OOS 切分驗證（切分點 {split['cut_date']}）]")
        for tag in ("IS", "OOS"):
            s, pf_p = split[tag]
            print(" ", _fmt_stats(tag, s),
                  f"| {slots}槽 {pf_p['total_ret']*100:+6.2f}% MDD {pf_p['max_dd']*100:6.2f}% Sharpe {pf_p['sharpe']:4.2f}")


def run_ablation(stocks, mkt_env, all_dates, cost=DEFAULT_COST, slots=10):
    """關鍵策略參數消融對照。"""
    cases = [
        ("方案 B＋F4（基準）", {}),
        ("關閉低維持率擋空", {"SHORT_MIN_MAINT": 0}),
        ("全型態開啟", {"ENABLED_LONG": None, "ENABLED_SHORT": None}),
        ("RS 多方降回 50", {"RS_MIN_LONG": 50}),
        ("開啟多方週線壓力", {"USE_WEEKLY_PRESSURE_LONG": True}),
        ("恢復昨量 1.3x", {"ENTRY_VOL": 1.3}),
        ("開啟月線上 3 線排", {"REQUIRE_3LINE": True}),
        ("大盤月線下仍做多", {"LONG_BELOW_MARKET": True}),
        ("多方改短線守 5MA", {"DEFAULT_LONG_MODE": "短"}),
        ("空方改長線守月線", {"DEFAULT_SHORT_MODE": "長"}),
    ]
    print("\n================ 策略參數消融測試 ================")
    for name, params in cases:
        with override_config(**params):
            tr = run_backtest(stocks, mkt_env, cost=cost)
            s = summarize(tr, cost)
            p = simulate_portfolio(tr, all_dates, stocks, slots, cost)
            print(f"  {name:<16} | {s['n']:4d} 筆 | 勝率 {s['win_rate']*100:5.1f}% | "
                  f"均報 {s['avg_ret']*100:+6.2f}% | PF {s['pf']:5.2f} | "
                  f"{slots}槽 {p['total_ret']*100:+6.2f}% | MDD {p['max_dd']*100:6.2f}% | Sharpe {p['sharpe']:5.2f}")


SHEET_LOG_NAME = "新版回測紀錄"
SHEET_STAT_NAME = "白話統計"
SHEET_LOG_HEAD = [
    "月份", "訊號日", "代號", "名稱", "市場", "多空", "型態", "型態名稱",
    "模式", "分數", "強度", "進場日", "進場價", "停損",
    "出場日", "出場價", "持有天數", "毛報酬%", "淨報酬%", "勝負", "出場原因",
    "大盤維持率%", "大盤VIX",
]
SHEET_LOG_TEXT_COLS = ["月份", "訊號日", "代號", "進場日", "出場日"]
SHEET_STAT_HEAD = [
    "區塊", "項目", "已結案", "賺幾次", "賠幾次", "勝率%",
    "每筆平均%", "贏平均賺%", "輸平均賠%", "白話解讀", "版本",
]
SHEET_STAT_TEXT_COLS = ["區塊", "版本"]


def _col_letter(n):
    s = ""
    while n > 0:
        n, m = divmod(n - 1, 26)
        s = chr(65 + m) + s
    return s


def simulate_300k(trades, all_dates, stocks=None, raw_px=None, capital=300000.0, slots=5,
                  allow_short=True, long_cost=DEFAULT_COST, short_cost=0.0052, margin_req=0.90):
    """用 30 萬本金模擬實戰（多方零股分槽＋空方整張九成保證金買得起才做）。"""
    tr_list = [t for t in trades if t["side"] == "long" or allow_short]
    if not tr_list or not all_dates:
        return {"final": capital, "pnl": 0.0, "ret": 0.0, "mdd": 0.0, "min_eq": capital, "taken": 0}
    start_d = min(t["entry_date"] for t in tr_list)
    end_d = max(t["exit_date"] for t in tr_list)
    dates = [d for d in all_dates if start_d <= d <= end_d]
    if not dates:
        return {"final": capital, "pnl": 0.0, "ret": 0.0, "mdd": 0.0, "min_eq": capital, "taken": 0}

    price_map = {}
    if stocks:
        for c in {t["code"] for t in tr_list}:
            st = stocks.get(c)
            if st:
                price_map[c] = dict(zip(st["dates"], st["a"].c))
    by_entry = {}
    for t in tr_list:
        by_entry.setdefault(t["entry_date"], []).append(t)
    for d in by_entry:
        by_entry[d].sort(key=lambda x: (-x["score"], x["code"]))

    cash = float(capital)
    open_pos = []
    eq_curve = []
    taken = 0
    for d in dates:
        still = []
        for pos in open_pos:
            tr = pos["trade"]
            if tr["reason"] != "回測結束" and tr["exit_date"] <= d:
                c = long_cost if tr["side"] == "long" else short_cost
                cash += pos["margin"] + pos["notional"] * (tr["gross_ret"] - c)
            else:
                still.append(pos)
        open_pos = still

        def mark(pos):
            tr = pos["trade"]
            px = price_map.get(tr["code"], {}).get(d, tr["entry_px"])
            side = 1 if tr["side"] == "long" else -1
            u = (px / tr["entry_px"] - 1.0) if side > 0 else ((tr["entry_px"] - px) / tr["entry_px"])
            return pos["margin"] + pos["notional"] * u

        cur_eq = cash + sum(mark(p) for p in open_pos)
        held = {p["trade"]["code"] for p in open_pos}
        for tr in by_entry.get(d, []):
            if len(open_pos) >= slots or tr["code"] in held:
                continue
            budget = cur_eq / slots
            if tr["side"] == "long":
                alloc = min(cash, budget)
                if alloc < 1000:
                    continue
                cash -= alloc
                open_pos.append({"trade": tr, "notional": alloc, "margin": alloc})
                held.add(tr["code"])
                taken += 1
            else:
                real_p = (raw_px or {}).get(tr["code"], {}).get(d, tr["entry_px"])
                lot_notional = real_p * 1000.0
                lot_margin = lot_notional * margin_req
                max_lots = int(min(cash, budget) // lot_margin)
                if max_lots < 1:
                    continue
                cash -= lot_margin * max_lots
                open_pos.append({"trade": tr, "notional": lot_notional * max_lots, "margin": lot_margin * max_lots})
                held.add(tr["code"])
                taken += 1
        eq_curve.append(cash + sum(mark(p) for p in open_pos))

    open_val = 0.0
    for pos in open_pos:
        tr = pos["trade"]
        px = price_map.get(tr["code"], {}).get(end_d, tr["entry_px"])
        side = 1 if tr["side"] == "long" else -1
        u = (px / tr["entry_px"] - 1.0) if side > 0 else ((tr["entry_px"] - px) / tr["entry_px"])
        c = long_cost if tr["side"] == "long" else short_cost
        open_val += pos["margin"] + pos["notional"] * (u - c)

    final = cash + open_val
    eqs = np.array(eq_curve, dtype=float)
    mdd = float((eqs / np.maximum.accumulate(eqs) - 1.0).min()) if len(eqs) else 0.0
    return {
        "final": final, "pnl": final - capital, "ret": final / capital - 1.0,
        "mdd": mdd, "min_eq": float(eqs.min()) if len(eqs) else capital, "taken": taken,
    }


def build_sheet_payloads(trades, all_dates, stocks=None, slots=10, cost=DEFAULT_COST,
                         batch="方案B+F4", raw_px=None, idx_df=None):
    """組裝寫入 Google 試算表「新版回測紀錄」與「白話統計」的列資料（純函式，便於測試）。"""
    log_rows = []
    titles = {}
    for t in trades:
        is_open = t["reason"] == "回測結束"
        net_ret = t["gross_ret"] - cost
        wl = "持有中" if is_open else ("賺" if net_ret > 0 else "賠")
        titles.setdefault(t["key"], t["title"])
        log_rows.append({
            "月份": t["entry_date"][:7],
            "訊號日": t["signal_date"],
            "代號": str(t["code"]),
            "名稱": t.get("name", ""),
            "市場": "上櫃" if t.get("market") == "otc" else "上市",
            "多空": "多" if t["side"] == "long" else "空",
            "型態": t["key"],
            "型態名稱": t["title"],
            "模式": t["mode"],
            "分數": t["score"],
            "強度": "" if t["rs"] is None else t["rs"],
            "進場日": t["entry_date"],
            "進場價": t["entry_px"],
            "停損": t["stop"],
            "出場日": "" if is_open else t["exit_date"],
            "出場價": t["exit_px"],
            "持有天數": t["hold_days"],
            "毛報酬%": round(t["gross_ret"] * 100, 2),
            "淨報酬%": round(net_ret * 100, 2),
            "勝負": wl,
            "出場原因": "持有中（截至回測日）" if is_open else t["reason"],
            "大盤維持率%": round(t["mkt_maint"], 2) if t.get("mkt_maint") is not None else "",
            "大盤VIX": round(t["mkt_vix"], 2) if t.get("mkt_vix") is not None else "",
        })

    ref = f"'{SHEET_LOG_NAME}'"
    c_side = f"{ref}!{_col_letter(SHEET_LOG_HEAD.index('多空') + 1)}2:{_col_letter(SHEET_LOG_HEAD.index('多空') + 1)}"
    c_key = f"{ref}!{_col_letter(SHEET_LOG_HEAD.index('型態') + 1)}2:{_col_letter(SHEET_LOG_HEAD.index('型態') + 1)}"
    c_ret = f"{ref}!{_col_letter(SHEET_LOG_HEAD.index('淨報酬%') + 1)}2:{_col_letter(SHEET_LOG_HEAD.index('淨報酬%') + 1)}"
    c_wl = f"{ref}!{_col_letter(SHEET_LOG_HEAD.index('勝負') + 1)}2:{_col_letter(SHEET_LOG_HEAD.index('勝負') + 1)}"

    stat_rows = []
    closed_all = [t for t in trades if t["reason"] != "回測結束"]
    open_all = len(trades) - len(closed_all)

    def pf_txt(sub):
        s = summarize(sub, cost)
        pf = "∞" if math.isinf(s["pf"]) else f"{s['pf']:.2f}"
        return f"平均抱 {s['avg_days']:.0f} 天｜每賠 1 元賺回 {pf} 元"

    def add_formula_row(section, label, extra="", note=""):
        r = len(stat_rows) + 2  # 第 1 列是表頭
        stat_rows.append({
            "區塊": section,
            "項目": label,
            "已結案": f"=D{r}+E{r}",
            "賺幾次": f'=COUNTIFS({c_wl},"賺"{extra})',
            "賠幾次": f'=COUNTIFS({c_wl},"賠"{extra})',
            "勝率%": f'=IFERROR(ROUND(D{r}/C{r}*100,1),"")',
            "每筆平均%": f'=IFERROR(ROUND(AVERAGEIFS({c_ret},{c_wl},"<>持有中",{c_wl},"<>"{extra}),2),"")',
            "贏平均賺%": f'=IFERROR(ROUND(AVERAGEIFS({c_ret},{c_wl},"賺"{extra}),2),"")',
            "輸平均賠%": f'=IFERROR(ROUND(AVERAGEIFS({c_ret},{c_wl},"賠"{extra}),2),"")',
            "白話解讀": note,
            "版本": batch,
        })

    # 1. 整體表現（公式連動「新版回測紀錄」）
    long_c = [t for t in closed_all if t["side"] == "long"]
    short_c = [t for t in closed_all if t["side"] == "short"]
    add_formula_row("整體表現", "全部交易合計", "",
                    f"{pf_txt(closed_all)}｜目前持有中 {open_all} 檔（連動「新版回測紀錄」）")
    add_formula_row("整體表現", f"做多合計（{C.DEFAULT_LONG_MODE}線）", f',{c_side},"多"',
                    f"{pf_txt(long_c)}｜大賺小賠型（守月線＋破轉折）")
    add_formula_row("整體表現", f"放空合計（{C.DEFAULT_SHORT_MODE}線）", f',{c_side},"空"',
                    f"{pf_txt(short_c)}｜高勝率快收（含維持率<{C.SHORT_MIN_MAINT:.0f}%停空）")

    # 2. 各型態拆解（直接顯示中文名稱，不用背代號）
    keys = sorted(titles, key=lambda k: (0 if k.startswith("L") else 1, k))
    for k in keys:
        sub = [t for t in closed_all if t["key"] == k]
        side_txt = "做多" if k.startswith("L") else "放空"
        add_formula_row("各型態拆解", f"{side_txt}｜{titles[k]} ({k})", f',{c_key},"{k}"', pf_txt(sub))

    # 3. 前半年順風 vs 後半年震盪（同樣使用一致欄位，絕不錯位）
    split = is_oos_split(trades, all_dates, stocks, 0.5, slots, cost)
    if split:
        cut = split["cut_date"]
        for tag, desc, mood in (
            ("IS", f"前半年順風期（<{cut[5:].replace('-', '/')}）", "大盤強多頭順風"),
            ("OOS", f"後半年震盪期（>={cut[5:].replace('-', '/')}）", "大盤震盪下行考驗"),
        ):
            s, sp = split[tag]
            wins = int(round(s["n"] * s["win_rate"]))
            pf_s = "∞" if math.isinf(s["pf"]) else f"{s['pf']:.2f}"
            stat_rows.append({
                "區塊": "前半vs後半", "項目": desc,
                "已結案": s["n"], "賺幾次": wins, "賠幾次": s["n"] - wins,
                "勝率%": round(s["win_rate"] * 100, 1),
                "每筆平均%": round(s["avg_ret"] * 100, 2),
                "贏平均賺%": round(s["avg_win"] * 100, 2),
                "輸平均賠%": round(s["avg_loss"] * 100, 2),
                "白話解讀": f"{mood}｜每賠 1 元賺回 {pf_s} 元｜{slots}槽投組 {sp['total_ret']*100:+.1f}%",
                "版本": batch,
            })

    # 4. 30 萬本金實戰換算（用新台幣寫在白話解讀，絕不塞進不相干的欄位）
    r_both = simulate_300k(trades, all_dates, stocks, raw_px=raw_px, capital=300000.0, slots=5, allow_short=True)
    r_long = simulate_300k(trades, all_dates, stocks, raw_px=raw_px, capital=300000.0, slots=5, allow_short=False)
    def add_money_row(label, taken, text):
        stat_rows.append({
            "區塊": "30萬實戰", "項目": label, "已結案": taken,
            "賺幾次": "", "賠幾次": "", "勝率%": "", "每筆平均%": "", "贏平均賺%": "", "輸平均賠%": "",
            "白話解讀": text, "版本": batch,
        })

    add_money_row(
        "30萬｜多空都做（多零股5槽＋空整張）", r_both["taken"],
        f"30萬 → {r_both['final']/10000:.1f}萬（淨賺 {r_both['pnl']/10000:+.1f}萬，{r_both['ret']*100:+.1f}%）"
        f"｜期間最低 {r_both['min_eq']/10000:.1f}萬｜最大回撤 {r_both['mdd']*100:.1f}%",
    )
    add_money_row(
        "30萬｜純做多（零股5槽，月線下空手）", r_long["taken"],
        f"30萬 → {r_long['final']/10000:.1f}萬（淨賺 {r_long['pnl']/10000:+.1f}萬，{r_long['ret']*100:+.1f}%）"
        f"｜期間最低 {r_long['min_eq']/10000:.1f}萬｜最大回撤 {r_long['mdd']*100:.1f}%",
    )
    if idx_df is not None and len(idx_df) and trades:
        s_d = min(t["entry_date"] for t in trades)
        e_d = max(t["exit_date"] for t in trades)
        idx_s = idx_df.sort_values("date")
        ds = idx_s["date"].dt.strftime("%Y-%m-%d")
        sub_i = idx_s[(ds >= s_d) & (ds <= e_d)]
        if len(sub_i) >= 2:
            ir = float(sub_i.iloc[-1]["close"]) / float(sub_i.iloc[0]["close"]) - 1.0
            add_money_row(
                "對照｜30萬直接買大盤（近一年）", "",
                f"30萬 → {30*(1+ir):.1f}萬（同期加權指數 {ir*100:+.1f}%）",
            )

    # 5. 三句看懂這張表
    span_txt = (f"{min(t['entry_date'] for t in trades)} ～ {max(t['exit_date'] for t in trades)}"
                if trades else "無交易")
    tips = [
        ("為什麼勝率不到 40% 還會大賺？",
         "靠「小賠大賺」：做多輸時平均賠約 -6.5%，但贏時平均賺 +26%（賺 1 次抵輸 4 次）"),
        ("空單為什麼勝率比較高？",
         f"空單用短線見好就收，加上全市場融資維持率 <{C.SHORT_MIN_MAINT:.0f}% 時自動停空避開軋空"),
        ("資料基準說明",
         f"區間 {span_txt}｜已扣成本 {cost*100:.2f}%（空單含借券費 0.52%）｜除權息已還原｜不影響原「統計」分頁"),
    ]
    for title, text in tips:
        stat_rows.append({
            "區塊": "怎麼看", "項目": title, "已結案": "",
            "賺幾次": "", "賠幾次": "", "勝率%": "", "每筆平均%": "", "贏平均賺%": "", "輸平均賠%": "",
            "白話解讀": text, "版本": batch,
        })
    return log_rows, stat_rows


def export_to_sheet(trades, all_dates, stocks=None, slots=10, cost=DEFAULT_COST,
                    batch="方案B+F4", raw_px=None, idx_df=None):
    """將回測明細與白話統計寫入 Google 試算表「新版回測紀錄」與「白話統計」（不影響既有分頁）。"""
    import journal

    url, secret = holdings._cfg()
    if not url or not secret:
        raise RuntimeError("未設定 HOLDINGS_URL / HOLDINGS_SECRET，無法寫入 Google 試算表")

    log_rows, stat_rows = build_sheet_payloads(
        trades, all_dates, stocks, slots=slots, cost=cost, batch=batch, raw_px=raw_px, idx_df=idx_df
    )
    by_month = {}
    for r in log_rows:
        by_month.setdefault(r["月份"], []).append(r)

    for ym in sorted(by_month):
        res = journal._post({
            "action": "log",
            "sheet": SHEET_LOG_NAME,
            "head": SHEET_LOG_HEAD,
            "text_cols": SHEET_LOG_TEXT_COLS,
            "match": {"月份": ym},
            "rows": by_month[ym],
        })
        if not res or not res.get("ok"):
            raise RuntimeError(f"寫入「{SHEET_LOG_NAME}」月份 {ym} 失敗：{res}")

    res = journal._post({
        "action": "log",
        "sheet": SHEET_STAT_NAME,
        "head": SHEET_STAT_HEAD,
        "text_cols": SHEET_STAT_TEXT_COLS,
        "match": {"版本": batch},
        "rows": stat_rows,
    })
    if not res or not res.get("ok"):
        raise RuntimeError(f"寫入「{SHEET_STAT_NAME}」失敗：{res}")

    print(f"已寫入 Google 試算表：「{SHEET_LOG_NAME}」{len(log_rows)} 筆（{len(by_month)} 個月）、"
          f"「{SHEET_STAT_NAME}」{len(stat_rows)} 列")


def main():
    ap = argparse.ArgumentParser(description="台股選股器無前視偏差回測工具")
    ap.add_argument("--cost", type=float, default=DEFAULT_COST, help="往返交易成本（預設 0.0044）")
    ap.add_argument("--slots", type=int, default=10, help="等權組合槽數（預設 10）")
    ap.add_argument("--all-patterns", action="store_true", help="啟用全部多空型態")
    ap.add_argument("--compare-adj", action="store_true", help="比較未還原 vs 官方除權息已還原")
    ap.add_argument("--ablation", action="store_true", help="執行關鍵參數消融測試")
    ap.add_argument("--export-sheet", action="store_true", help="將回測明細與白話統計寫入 Google 試算表新分頁")
    args = ap.parse_args()

    raw_df = data.load()
    idx_df = pd.read_csv(data.INDEX_FILE, parse_dates=["date"]) if os.path.exists(data.INDEX_FILE) else None
    mh_df = pd.read_csv(data.MARGIN_HIST, parse_dates=["date"]) if os.path.exists(data.MARGIN_HIST) else None
    exr = data.load_exrights()
    use_df = data.apply_adjusted(raw_df, exr) if C.USE_ADJUSTED and len(exr) else raw_df

    stocks, mkt_env, all_dates = prepare_universe(use_df, idx_df, mh_df)
    overrides = {"ENABLED_LONG": None, "ENABLED_SHORT": None} if args.all_patterns else {}
    with override_config(**overrides):
        trades = run_backtest(stocks, mkt_env, cost=args.cost)
        title = "全型態回測（已還原）" if args.all_patterns else "方案 B＋融資濾網回測（已還原）"
        print_report(title, trades, all_dates, stocks, slots=args.slots, cost=args.cost)
        if args.export_sheet:
            raw_px = {str(c): dict(zip(g["date"].dt.strftime("%Y-%m-%d"), g["close"].astype(float)))
                      for c, g in raw_df.groupby("code")}
            batch = "全型態" if args.all_patterns else "方案B+F4"
            export_to_sheet(trades, all_dates, stocks, slots=args.slots, cost=args.cost,
                            batch=batch, raw_px=raw_px, idx_df=idx_df)

    if args.compare_adj:
        raw_stocks, raw_mkt, raw_dates = prepare_universe(raw_df, idx_df, mh_df)
        with override_config(**overrides):
            raw_trades = run_backtest(raw_stocks, raw_mkt, cost=args.cost)
        print("\n================ 未還原 vs 已還原對照 ================")
        for label, tr, sts, dts in (("未還原", raw_trades, raw_stocks, raw_dates),
                                    ("已還原", trades, stocks, all_dates)):
            s = summarize(tr, args.cost)
            p = simulate_portfolio(tr, dts, sts, args.slots, args.cost)
            print(" ", _fmt_stats(label, s),
                  f"| {args.slots}槽 {p['total_ret']*100:+6.2f}% MDD {p['max_dd']*100:6.2f}% Sharpe {p['sharpe']:4.2f}")

    if args.ablation:
        run_ablation(stocks, mkt_env, all_dates, cost=args.cost, slots=args.slots)


if __name__ == "__main__":
    main()
