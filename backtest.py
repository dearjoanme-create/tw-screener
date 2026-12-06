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
        stocks[code] = {"a": a, "dates": dates, "rs": rs_arr, "vol5": vol5, "market": str(g["market"].iloc[-1])}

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
            allow_long, allow_short, long_counter = market_allows(mkt_env.get(d_sig))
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


def main():
    ap = argparse.ArgumentParser(description="台股選股器無前視偏差回測工具")
    ap.add_argument("--cost", type=float, default=DEFAULT_COST, help="往返交易成本（預設 0.0044）")
    ap.add_argument("--slots", type=int, default=10, help="等權組合槽數（預設 10）")
    ap.add_argument("--all-patterns", action="store_true", help="啟用全部多空型態")
    ap.add_argument("--compare-adj", action="store_true", help="比較未還原 vs 官方除權息已還原")
    ap.add_argument("--ablation", action="store_true", help="執行關鍵參數消融測試")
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
