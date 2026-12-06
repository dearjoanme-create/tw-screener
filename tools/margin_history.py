"""一次性：補抓上市融資歷史（每天的融資金額、融資張數、估算融資維持率），存到 data/margin_hist.csv。
可以重複執行，已經抓過的日子會跳過。給回測的融資濾網用。

融資維持率（估算）＝ Σ(每檔融資餘額張數 × 1000 × 當天收盤價) ÷ 融資金額
"""
import datetime as dt
import os
import sys
import time

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config  # noqa: E402
import data    # noqa: E402

OUT = data.MARGIN_HIST


def main():
    idx = pd.read_csv(data.INDEX_FILE, parse_dates=["date"])
    prices = pd.read_csv(data.DATA_FILE, dtype={"code": str}, parse_dates=["date"])
    prices = prices[prices["market"] == "tse"] if "market" in prices else prices
    close = prices.pivot_table(index="date", columns="code", values="close")
    old = pd.read_csv(OUT, parse_dates=["date"]) if os.path.exists(OUT) else pd.DataFrame(columns=data.MARGIN_HIST_COLS)
    if "vix" not in old.columns:
        old["vix"] = None
    have = set(old["date"].dt.date) if len(old) else set()
    rows, fails = [], 0
    for d in idx["date"]:
        if d.date() in have:
            continue
        try:
            amt, per = data.fetch_margin_summary(d.date())
        except Exception as e:  # noqa: BLE001
            print(d.date(), "抓取失敗", type(e).__name__)
            fails += 1
            time.sleep(10)
            continue
        if amt is None:
            print(d.date(), "沒有資料")
            time.sleep(4)
            continue
        lots = sum(v[1] or 0 for v in per.values())
        time.sleep(3)
        close_all = {}
        try:
            close_all = data.fetch_twse_close_all(d.date())
        except Exception:  # noqa: BLE001
            close_all = {}
        if close_all:
            mv = sum((v[1] or 0) * 1000 * close_all[c] for c, v in per.items() if v[1] and c in close_all)
            maint = round(mv / (amt * 1e8) * 100, 2) if amt and mv else None
        elif d in close.index:
            cl = close.loc[d]
            mv = sum((v[1] or 0) * 1000 * cl.get(code, float("nan")) for code, v in per.items()
                     if v[1] and pd.notna(cl.get(code)))
            maint = round(mv / (amt * 1e8) * 100 * config.MARGIN_MAINT_SCALE, 2) if amt and mv else None
        else:
            maint = None
        rows.append({"date": d.date(), "margin_amt": round(amt, 2), "margin_lots": int(lots),
                     "maint": maint, "vix": None})
        print(d.date(), f"融資 {amt:,.1f} 億，全市場維持率 {maint}", flush=True)
        time.sleep(4)  # 證交所限制：太快會被暫時封鎖
        if len(rows) % 20 == 0:
            save(old, rows)
    save(old, rows)
    print("完成，新增", len(rows), "天，失敗", fails, "次")


def save(old, rows):
    df = pd.concat([old, pd.DataFrame(rows)], ignore_index=True) if rows else old.copy()
    if not len(df):
        return
    df["date"] = pd.to_datetime(df["date"])
    df = df.drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)
    # 補近期台指 VIX
    recent_months = sorted({dt.date(d.year, d.month, 1) for d in df["date"].tail(90)})
    vix_map = {}
    for m0 in recent_months[-4:]:
        try:
            vix_map.update(data.fetch_vix_month(m0))
        except Exception:  # noqa: BLE001
            pass
    if vix_map:
        for i, d_ts in enumerate(df["date"]):
            if pd.isna(df.at[i, "vix"]) and d_ts.date() in vix_map:
                df.at[i, "vix"] = vix_map[d_ts.date()]
    df[data.MARGIN_HIST_COLS].to_csv(OUT, index=False)


if __name__ == "__main__":
    main()
