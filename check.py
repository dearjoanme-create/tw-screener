"""盤中執行：抓前一晚預備名單的即時報價，看今天是不是正在走出合格的進場 K。
  10:55 → 預警（還早，僅供參考）＋持股提醒，只推給你
  13:00 → 確認（離收盤 30 分鐘，可以準備下單），也推給 LINE_SHARE_IDS 裡的人；
          持股有出場／警示時，另外推一則只給你
  12:00～12:59 執行的（測試或手動補跑）算「盤中」，不會影響 13:00 的確認
進場以「收盤確認」為準，盤中結果仍要看 13:30 收盤價。

預警、確認這兩個時段，同一天各只推一次，所以外部定時器和 GitHub 排程可以同時開著當備援。
手動重跑：python check.py --force
"""
import datetime as dt
import json
import math
import os
import sys
import time
from zoneinfo import ZoneInfo

import pandas as pd
import requests

import config as C
import holdings
import journal
import line_push
from indicators import next_k

TW = ZoneInfo("Asia/Taipei")
DOCS = os.path.join(os.path.dirname(__file__), "docs")
MIS = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
HEADERS = {"User-Agent": "Mozilla/5.0 (tw-screener)", "Referer": "https://mis.twse.com.tw/stock/index.jsp"}
TRADING_MIN = 265  # 09:00～13:25 連續交易的分鐘數（13:25～13:30 是收盤集合競價）


def _f(s):
    try:
        x = float(str(s).split("_")[0])
        return x if x > 0 else None
    except (TypeError, ValueError):
        return None


MIS_TRIES = 4             # 證交所連線被切斷時，最多重試幾次
MIS_WAIT = (3, 8, 15)     # 每次重試前等幾秒


def _fetch_mis_once(stocks):
    """向證交所 MIS 抓一次即時報價。連線失敗直接丟出例外。"""
    s = requests.Session()
    s.headers.update(HEADERS)
    s.get("https://mis.twse.com.tw/stock/index.jsp", timeout=20)  # 先拿 cookie
    out = {}
    for i in range(0, len(stocks), 50):
        batch = stocks[i:i + 50]
        ex_ch = "|".join(f"{m}_{c}.tw" for c, m in batch)
        r = s.get(MIS, params={"ex_ch": ex_ch, "json": "1", "delay": "0",
                               "_": int(time.time() * 1000)}, timeout=20)
        for q in r.json().get("msgArray", []):
            price = _f(q.get("z")) or _f(q.get("b")) or _f(q.get("a"))  # 沒成交就用買價
            out[q["c"]] = {
                "price": price,
                "open": _f(q.get("o")),
                "high": _f(q.get("h")),
                "low": _f(q.get("l")),
                "prev": _f(q.get("y")),
                "vol": _f(q.get("v")) or 0,  # 累計成交量（張）
                "date": q.get("d"),
                "time": q.get("t"),
            }
        time.sleep(1)
    return out


def _yahoo_symbol(code, market):
    if code == "t00":
        return "^TWII"
    return f"{code}.TWO" if market == "otc" else f"{code}.TW"


def _fetch_yahoo(stocks):
    """備援：用 Yahoo 的 1 分鐘 K 拼出今天的開高低收量。報價可能延遲幾分鐘。"""
    import yfinance as yf

    sym = {_yahoo_symbol(c, m): c for c, m in stocks}
    raw = yf.download(list(sym), period="5d", interval="1m", group_by="ticker",
                      auto_adjust=False, prepost=False, threads=True, progress=False)
    if raw is None or raw.empty:
        return {}
    out = {}
    for t, code in sym.items():
        try:
            sub = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
        except KeyError:
            continue
        sub = sub.dropna(subset=["Close"])
        if sub.empty:
            continue
        idx = sub.index.tz_convert(TW) if sub.index.tz is not None else sub.index.tz_localize(TW)
        sub = sub.set_axis(idx)
        last_day = idx[-1].date()
        today, before = sub[idx.date == last_day], sub[idx.date < last_day]
        out[code] = {
            "price": float(today["Close"].iloc[-1]),
            "open": float(today["Open"].iloc[0]),
            "high": float(today["High"].max()),
            "low": float(today["Low"].min()),
            "prev": float(before["Close"].iloc[-1]) if len(before) else None,
            "vol": float(today["Volume"].fillna(0).sum()) / 1000.0,  # 股 → 張
            "date": last_day.strftime("%Y%m%d"),
            "time": idx[-1].strftime("%H:%M:%S"),
            "src": "yahoo",
        }
    return out


def fetch_quotes(stocks):
    """stocks: [(code, market)] → ({code: quote}, 來源)。
    先試證交所（最多 MIS_TRIES 次），一直被切斷就改用 Yahoo。兩邊都失敗回傳 ({}, "")。"""
    for n in range(1, MIS_TRIES + 1):
        try:
            got = _fetch_mis_once(stocks)
            if got:
                if n > 1:
                    print(f"證交所報價：第 {n} 次才連上")
                return got, "證交所"
            print(f"證交所報價：第 {n} 次沒有回傳資料")
        except Exception as e:  # noqa: BLE001
            print(f"證交所報價：第 {n} 次失敗（{type(e).__name__}: {e}）")
        if n < MIS_TRIES:
            time.sleep(MIS_WAIT[min(n - 1, len(MIS_WAIT) - 1)])
    print("證交所一直連不上，改用 Yahoo 報價")
    try:
        got = _fetch_yahoo(stocks)
        if got:
            return got, "Yahoo"
        print("Yahoo 也沒有回傳資料")
    except Exception as e:  # noqa: BLE001
        print(f"Yahoo 報價也失敗（{type(e).__name__}: {e}）")
    return {}, ""


TW_VOL_CURVE = (
    (0, 0.00), (5, 0.08), (15, 0.18), (30, 0.28), (60, 0.42),
    (90, 0.52), (115, 0.59), (150, 0.68), (180, 0.74), (210, 0.80),
    (240, 0.86), (265, 0.93), (270, 1.00),
)


def vol_fraction(elapsed):
    """台股 U 型分時累積量佔比（開盤與尾盤量較大，盤中較平），回傳 (0, 1]。"""
    m = max(1.0, min(float(elapsed), 270.0))
    for (m0, f0), (m1, f1) in zip(TW_VOL_CURVE, TW_VOL_CURVE[1:]):
        if m <= m1:
            return f0 + (f1 - f0) * (m - m0) / (m1 - m0)
    return 1.0


def quote_elapsed(q, now):
    """計算報價對應的開盤已經過分鐘數，優先採用當日 q["time"]（避免報價延遲造成推估偏差）。"""
    if q and q.get("date") == now.strftime("%Y%m%d") and q.get("time"):
        parts = str(q["time"]).strip().split(":")
        try:
            hh, mm = int(parts[0]), int(parts[1])
            ss = int(parts[2]) if len(parts) > 2 else 0
            e = hh * 60 + mm + ss / 60.0 - 9 * 60
            return max(1.0, min(e, 270.0))
        except (ValueError, IndexError):
            pass
    return max(1.0, min(float((now.hour * 60 + now.minute) - 9 * 60), 270.0))


def slot_of(now):
    """依執行時間分時段：12 點前預警、12 點那一小時算盤中、13 點後確認。"""
    if now.hour < 12:
        return "預警"
    if now.hour == 12:
        return "盤中"
    return "確認"


def judge(r, q, elapsed):
    """一檔預備股，用目前報價判斷今天的 K 棒是否合格。回傳 (狀態, 未符合的條件, 預估量, 參考)。
    KD 只當參考，不擋進場。"""
    side = 1 if r["side"] == "long" else -1
    price, op = q["price"], q["open"] or q["price"]
    hi, lo = q["high"] or price, q["low"] or price
    prev = q["prev"] or r["close"]
    proj = q["vol"] / vol_fraction(elapsed)
    rng = hi - lo
    chg = price / prev - 1
    miss = []
    if side > 0:
        reached = price >= r["trigger"]
        touched = hi >= r["trigger"]
        if chg < C.ENTRY_MIN_CHG:
            miss.append(f"今天{'漲' if chg >= 0 else '跌'} {abs(chg):.1%}，要漲 2% 以上")
        if price <= op:
            miss.append("目前收黑K（要收紅K）")
        if rng > 0 and (hi - max(op, price)) / rng > C.MAX_SHADOW:
            miss.append("上影線太長（衝上去又被賣下來）")
    else:
        reached = price <= r["trigger"]
        touched = lo <= r["trigger"]
        if chg > -C.ENTRY_MIN_CHG:
            miss.append(f"今天{'跌' if chg < 0 else '漲'} {abs(chg):.1%}，要跌 2% 以上")
        if price >= op:
            miss.append("目前收紅K（要收黑K）")
        if rng > 0 and (min(op, price) - lo) / rng > C.MAX_SHADOW:
            miss.append("下影線太長（跌下去又被買回來）")
    notes = []
    ref = r.get("ref") or {}
    if "k" in ref:
        k2 = next_k(ref["k"], ref["low_n1"], ref["high_n1"], price, lo, hi)
        if side > 0 and k2 <= ref["k"]:
            notes.append("KD 還沒轉強")
        if side < 0 and k2 >= ref["k"]:
            notes.append("KD 還沒轉弱")
    vmode = r.get("vol_mode")
    need_vol = r.get("need_vol") or 0
    need_ma5 = r.get("need_vol_ma5") or 0
    base = r.get("vol_ref")  # 昨天的量（新版）；舊名單沒有就用 5 日均量
    if vmode != "none" and (need_vol or need_ma5):
        if vmode == "ma5":
            req = need_ma5 or need_vol
            if req and proj < req * r["vol5"]:
                miss.append(f"量能不夠（預估只有平常的 {proj / max(r['vol5'], 1):.1f} 倍，要 {req} 倍）")
        elif vmode == "both":
            if need_vol and base and proj < need_vol * base:
                miss.append(f"量能不夠（預估 {int(proj):,} 張，要昨天的 {need_vol} 倍 {int(need_vol * base):,} 張）")
            if need_ma5 and proj < need_ma5 * r["vol5"]:
                miss.append(f"量能不夠（預估只有平常的 {proj / max(r['vol5'], 1):.1f} 倍，要 {need_ma5} 倍）")
        elif need_vol:
            if base:
                if proj < need_vol * base:
                    miss.append(f"量能不夠（預估 {int(proj):,} 張，要昨天的 {need_vol} 倍 {int(need_vol * base):,} 張）")
            elif proj < need_vol * r["vol5"]:
                miss.append(f"量能不夠（預估只有平常的 {proj / max(r['vol5'], 1):.1f} 倍，要 {need_vol} 倍）")
    if reached and not miss:
        status = "成形"
    elif reached:
        status = "價到條件不足"
    elif touched:
        status = "曾到拉回"
    else:
        status = "未到"
    return status, miss, proj, notes


def _fmt_n(x):
    return f"{float(x):,.2f}".rstrip("0").rstrip(".")


def market_block(mkt, data_date=""):
    """大盤與融資維持率／VIX 摘要（專為 LINE 窄版寬度斷行設計，不切斷中文詞）。"""
    if not mkt or (mkt.get("close") is None and not mkt.get("margin")):
        return []
    tag = f" {data_date[5:].replace('-', '/')} 收盤" if data_date else ""
    out = [f"\n【大盤與籌碼】{tag}"]
    if mkt.get("close") is not None:
        chg = f"（{mkt['chg_pct']:+.2f}%）" if mkt.get("chg_pct") is not None else ""
        out.append(f"大盤 {_fmt_n(mkt['close'])}{chg}")
        row2 = []
        if mkt.get("label"):
            row2.append(f"趨勢：{mkt['label']}")
        if mkt.get("capital"):
            row2.append(f"建議 {mkt['capital']}")
        if row2:
            out.append("｜".join(row2))
    mg = mkt.get("margin")
    if mg:
        chg5 = "" if mg.get("chg5") is None else f"（5日 {mg['chg5']:+,.0f} 億{'・過熱' if mg.get('hot') else ''}）"
        out.append(f"融資：{mg['amt']:,.0f} 億{chg5}")
        mv = []
        if mg.get("maint") is not None:
            mv.append(f"維持率 {mg['maint']:.1f}%")
        if mg.get("vix") is not None:
            mv.append(f"VIX {mg['vix']:.2f}")
        if mv:
            out.append("｜".join(mv))
        if mg.get("washout"):
            out.append(f"籌碼：{mg['washout']}")
        if mg.get("verdict"):
            icon = {"good": "🟢", "bad": "🔴", "warn": "🟡"}.get(mg.get("level"), "⚪")
            out.append(f"{icon} {mg['verdict']}")
    sides = [s for s in ("long", "short") if mkt.get(f"allow_{s}", True)]
    env = "多空都看" if len(sides) == 2 else "只看多方" if sides == ["long"] else "只看空方" if sides == ["short"] else "觀望"
    extra = ""
    if mkt.get("long_counter") and "long" in sides:
        extra += "（逆大盤短多）"
    if mkt.get("short_blocked_maint"):
        extra += f"\n⚠️ 維持率<{C.SHORT_MIN_MAINT:.0f}%，停推空方防軋空"
    out.append(f"環境：{env}{extra}")
    if mkt.get("choppy"):
        er_txt = f"（ER {mkt['er']:.2f}）" if mkt.get("er") is not None else ""
        out.append(f"⚠️ 盤勢震盪雙巴{er_txt}")
        out.append("建議減倉（2～3 槽）、多單改短線")
    return out


def cover_alert(h, short_cover, today_date):
    """檢查庫存空單是否接近強制回補日；回傳 (level, text) 或 None。"""
    if h.get("side", "long") != "short":
        return None
    cover = (short_cover or {}).get(h["code"])
    if not cover or not cover.get("cover_date"):
        return None
    try:
        sd = dt.date.fromisoformat(cover["cover_date"])
        ed = dt.date.fromisoformat(cover.get("end_date") or cover["cover_date"])
    except ValueError:
        return None
    if ed < today_date:
        return None
    days_left = max(0, (sd - today_date).days)
    active = sd <= today_date <= ed
    if not active and days_left > C.SHORT_COVER_HOLD_DAYS:
        return None
    c_md = cover["cover_date"][5:].replace("-", "/")
    reason = cover.get("reason") or "停券回補"
    if active:
        return "出場", f"停券中（最後回補 {c_md}，{reason}），務必確認已回補"
    if days_left <= 3:
        return "出場", f"強制回補倒數 {days_left} 天（{c_md}，{reason}），收盤前務必回補"
    return "警示", f"{c_md} 強制回補（剩 {days_left} 天，{reason}），留意回補日"


def _tw_tick_ceil(price):
    """依台股升降單位無條件進位到合法掛單價位（供空單觸價回補單直接輸入券商 APP）。"""
    p = float(price)
    step = 0.01 if p < 10 else 0.05 if p < 50 else 0.1 if p < 100 else 0.5 if p < 500 else 1.0 if p < 1000 else 5.0
    v = math.ceil(round(p / step, 6)) * step
    return round(v, 2)


def message(now, slot, groups, total, why="", mkt=None, data_date=""):
    """盤中通知：先結論 → 大盤與籌碼 → 分區列出可進場／不進場清單（適配 LINE 窄版寬度）。"""
    ok, near, back = groups["成形"], groups["價到條件不足"], groups["曾到拉回"]
    title = {"預警": "盤中預警", "盤中": "盤中檢查", "確認": "收盤前確認"}[slot]
    if slot == "確認":
        verdict = (f"{len(ok)} 檔可以進場，收盤前下單；其他先不動" if ok
                   else "今天沒有可以進場的股票，不用動作")
        ok_head = "【✅ 可以進場】收盤前下單"
    else:
        verdict = (f"目前 {len(ok)} 檔符合條件，13:00 再確認，先不用下單" if ok
                   else "目前沒有符合條件的股票，13:00 再看")
        ok_head = "【✅ 目前符合】13:00 再確認"
    if total == 0:
        verdict = "今天沒有需要檢查的股票，不用動作"
    lines = [f"⏰ {now:%m/%d %H:%M} {title}", f"📌 結論：{verdict}"]
    lines += market_block(mkt, data_date)
    if total == 0:
        return lines + ([why] if why else [])

    def mode_lbl(x):
        t = x.get("term") or ""
        if "短" in t:
            return "短線"
        if "長" in t:
            return "長線"
        m = C.DEFAULT_LONG_MODE if x["side"] == "long" else C.DEFAULT_SHORT_MODE
        return f"{m}線"

    def head(x):
        return f"{x['code']} {x['name']}｜{'做多' if x['side'] == 'long' else '放空'}（{mode_lbl(x)}）"

    if ok:
        lines.append(f"\n{ok_head}")
        for idx, x in enumerate(ok, 1):
            word = "突破" if x["side"] == "long" else "跌破"
            stop_str = f"停損 {x['stop']:g}" + (f"（{x['stop_method']}）" if x.get("stop_method") else "")
            lines += [
                f"{idx}. {head(x)}",
                f"   {x['title']}｜現 {x['price']:g}（{word} {x['trigger']:g}）",
                f"   {stop_str}",
            ]
            if x["side"] == "short":
                trig_px = _tw_tick_ceil(x["stop"])
                lines.append(f"   觸價單：≥ {trig_px:g} 券買市價（防軋空）")
            for w in x.get("short_warn") or []:
                lines.append(f"   {w}")
            if x.get("note"):
                lines.append(f"   參考：{x['note']}")
    if near:
        lines.append("\n【⚠️ 價到條件不足】先不進場")
        for x in near:
            lines += [f"• {head(x)}｜{x['title']}", f"  原因：{'、'.join(x['miss'])}"]
            for w in x.get("short_warn") or []:
                lines.append(f"  {w}")
    if back:
        lines.append("\n【↩️ 曾到拉回】不進場")
        for x in back:
            lines += [f"• {head(x)}", f"  {x['title']}｜現 {x['price']:g}（觸發 {x['trigger']:g}）"]
    rest = total - len(ok) - len(near) - len(back)
    if rest > 0:
        lines.append(f"\n其餘 {rest} 檔還沒到觸發價")
        lines.append("以 13:30 收盤價為準" if slot == "確認" else "量能是用目前成交量推估全天，早盤通常偏高")
    else:
        lines.append("\n以 13:30 收盤價為準" if slot == "確認" else "\n量能是用目前成交量推估全天，早盤通常偏高")
    return lines


def main():
    force = "--force" in sys.argv
    now = dt.datetime.now(TW)
    with open(os.path.join(DOCS, "candidates.json"), encoding="utf-8") as f:
        cand = json.load(f)
    if cand["data_date"] >= now.strftime("%Y-%m-%d"):
        print("預備名單是今天收盤後才產生的，不是給今天用的，跳過。")
        return
    slot = slot_of(now)

    path = os.path.join(DOCS, "checks.json")
    try:
        with open(path, encoding="utf-8") as f:
            checks = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        checks = {"runs": []}
    if checks.get("for_data_date") != cand["data_date"]:
        checks = {"for_data_date": cand["data_date"], "runs": []}
    if not force and slot != "盤中" and any(x.get("slot") == slot for x in checks["runs"]):
        print(f"今天的「{slot}」已經推過了，跳過（避免重複通知）。要重跑請加 --force")
        return

    mkt = cand.get("market") or {}
    short_cover = cand.get("short_cover") or {}
    sides = [s for s in ("long", "short") if mkt.get(f"allow_{s}", True)]
    items = [r for s in sides for r in cand.get(s, [])]
    held = holdings.fetch()  # 持股只推給你：10:55 併入預警；13:00 另發一則（只在有出場／警示時）
    why = ""
    if not items:  # 沒有股票要檢查也照樣推一則，才分得出「沒事」和「壞掉」
        side_name = {"long": "多方", "short": "空方"}
        if len(sides) == 1:
            other = "short" if sides[0] == "long" else "long"
            why = (f"大盤在月線{'上只看多方' if sides[0] == 'long' else '下只看空方'}，"
                   f"{side_name[sides[0]]}預備 0 檔")
            n = len(cand.get(other, []))
            if n:
                why += f"（{side_name[other]} {n} 檔逆大盤，未檢查）"
        else:
            why = "多方、空方預備都是 0 檔"

    want = {r["code"]: r["market"] for r in items}
    want.setdefault("t00", "tse")  # 加權指數，用來判斷今天有沒有開盤
    for h in held or []:
        want.setdefault(h["code"], h.get("market") or "tse")
    quotes, src = fetch_quotes(list(want.items()))
    if not quotes:
        # 兩個報價來源都失敗：通知你一次（同一時段只通知一次），不記錄時段，讓備援排程還能再試
        failed = checks.setdefault("failed", [])
        print("::error::證交所和 Yahoo 都抓不到即時報價")
        if slot not in failed:
            failed.append(slot)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(checks, f, ensure_ascii=False, indent=1)
            line_push.push(f"⚠️ {now:%m/%d %H:%M} 盤中{slot}失敗\n"
                           "證交所和 Yahoo 都抓不到即時報價，這次沒有檢查結果。\n"
                           "GitHub 的備援排程稍後會再試一次；如果沒收到，請自己看盤。", share=False)
        sys.exit(1)
    today = now.strftime("%Y%m%d")
    if not any(q["date"] == today for q in quotes.values()):
        print("今天沒有開盤（假日或颱風假），跳過。")
        return

    run = {"time": now.strftime("%H:%M"), "slot": slot, "results": []}
    groups = {"成形": [], "價到條件不足": [], "曾到拉回": []}
    for r in items:
        q = quotes.get(r["code"])
        if not q or not q["price"]:
            continue
        status, miss, proj, notes = judge(r, q, quote_elapsed(q, now))
        row = {"code": r["code"], "name": r["name"], "side": r["side"], "title": r["title"],
               "trigger": r["trigger"], "price": q["price"], "status": status, "miss": miss,
               "proj_vol": int(proj), "stop": r["stop"].get("use") or r["stop"]["fixed"],
               "stop_method": r["stop"].get("method", ""), "note": "、".join(notes), "term": r.get("term", ""),
               "short_warn": r.get("short_warn") or []}
        run["results"].append(row)
        if status in groups:
            groups[status].append(row)

    alerts, status = [], []
    lv_rank = {"出場": 3, "減碼": 2, "警示": 1, "續抱": 0}
    for h in held or []:
        q = quotes.get(h["code"])
        cov = cover_alert(h, short_cover, now.date())
        if q and q["price"]:
            got = holdings.live_check(h, q["price"])
            if cov and got:
                top = cov[0] if lv_rank[cov[0]] >= lv_rank[got[0]] else got[0]
                got = (top, f"{cov[1]}；{got[1]}")
            elif cov:
                got = cov
            if got:
                alerts.append((got, h, q["price"]))
            status.append((got or ("續抱", ""), h, q["price"]))
        elif cov:
            alerts.append((cov, h, None))
            status.append((cov, h, None))
        else:
            status.append((("警示", "抓不到即時報價"), h, None))
    alerts.sort(key=lambda x: x[0][0] != "出場")
    order = {"出場": 0, "減碼": 1, "警示": 2, "續抱": 3}
    status.sort(key=lambda x: order.get(x[0][0], 9))

    def daily_lines():
        """13:00 每天的庫存狀況：有狀況的排前面，每檔分兩行清楚呈現。"""
        out = []
        for (level, text), h, price in status:
            side = 1 if h.get("side", "long") == "long" else -1
            entry = float(h["price"])
            adv = h.get("advice") or {}
            stop = float(h.get("stop") or adv.get("stop") or entry * (1 - C.STOP_PCT * side))
            head = f"{holdings.ICON.get(level, '')}{h['code']} {h.get('name', '')} {'多' if side > 0 else '空'}"
            if price is None:
                out.append(f"{head}｜{text}")
                continue
            g = (price / entry - 1) * side * 100
            out.append(f"{head}｜現 {price:g}（{g:+.1f}%）")
            out.append(f"  停損 {stop:g}｜{text or '續抱'}")
        return out

    def hold_lines():
        out = []
        for (level, text), h, price in alerts:
            side = "多" if h.get("side", "long") == "long" else "空"
            px = f" 現{price:g}" if price is not None else ""
            out.append(f"{holdings.ICON[level]}{h['code']} {h.get('name', '')} {side}{px}｜{text}")
        return out

    share = slot == "確認"  # 13:00 確認也推給 LINE_SHARE_IDS，所以不放持股
    if items and not run["results"]:
        why = "抓不到即時報價，請到網頁或 GitHub Actions 看看"
    lines = message(now, slot, groups, len(run["results"]), why, mkt=mkt, data_date=cand.get("data_date", ""))
    run["source"] = src
    if lines and src == "Yahoo":
        lines.insert(1, "ℹ️ 證交所連不上，這次用 Yahoo 報價（可能延遲幾分鐘），下單前請再看一下現價")
    if lines and held and not share:
        block = [f"\n【📋 持股提醒】{len(held)} 檔"] + (hold_lines() or ["都沒有碰到停損、停利條件，續抱"])
        lines[2:2] = block  # 放在結論下面
    url = line_push.dashboard_url()
    if lines and url:
        lines.append(f"完整清單：{url}")

    # 持股是私人資料，不寫進 checks.json（網頁是公開的）
    checks["runs"].append(run)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(checks, f, ensure_ascii=False, indent=1)

    try:
        journal.log_check(now.strftime("%Y-%m-%d"), run, cand["data_date"])  # 寫進你的 Google 試算表
    except Exception as e:  # noqa: BLE001
        print(f"紀錄表更新失敗（不影響通知）：{type(e).__name__} {e}")

    ok = True
    quiet = slot == "預警" and not C.PUSH_WARNING and not force
    if quiet:
        print("10:55 預警不推 LINE（C.PUSH_WARNING = False），網頁和試算表已更新。")
    elif lines:
        ok = line_push.push("\n".join(lines), share=share)
    if share and held and C.PUSH_HOLDINGS_DAILY:
        n_bad = sum(1 for (lv, _), _, _ in status if lv in ("出場", "減碼", "警示"))
        private = [
            f"📋 庫存 {now:%m/%d %H:%M}（只有你收到）",
            (f"📌 {n_bad} 檔要注意，收盤 13:30 前處理" if n_bad else "📌 都沒有碰到停損、停利，續抱"),
            "",
        ] + daily_lines()
        ok = line_push.push("\n".join(private), share=False) and ok
    elif share and alerts:
        private = [
            f"📋 持股提醒 {now:%H:%M}（只有你收到）",
            "收盤 13:30 前還來得及處理：",
            "",
        ] + hold_lines()
        ok = line_push.push("\n".join(private), share=False) and ok
    if not ok:
        sys.exit(1)  # 讓 GitHub 顯示紅叉提醒你，但資料已經存好了


def preview_last_day():
    """用最近一個交易日收盤資料試發一則 13:00 合併融資訊息（僅推給自己、不寫入 checks.json 或紀錄表）。"""
    import pandas as pd
    import data
    import market
    import scan

    raw = data.load()
    dates = sorted(raw["date"].unique())
    if len(dates) < 2:
        raise RuntimeError("歷史資料不足 2 天，無法產生預覽")
    d_prev, d_last = pd.Timestamp(dates[-2]), pd.Timestamp(dates[-1])

    idx = pd.read_csv(data.INDEX_FILE, parse_dates=["date"]) if os.path.exists(data.INDEX_FILE) else None
    mh = pd.read_csv(data.MARGIN_HIST, parse_dates=["date"]) if os.path.exists(data.MARGIN_HIST) else None
    mkt = None
    if idx is not None and len(idx):
        idx_p = idx[idx["date"] <= d_prev]
        mkt = market.status(idx_p)
        mg = market.margin_status(mh[mh["date"] <= d_prev], idx_p, mkt) if (mh is not None and mkt) else None
        if mkt is not None:
            market.apply_margin_filter(mkt, mg)

    exr = data.load_exrights()
    df_use = data.apply_adjusted(raw, exr) if C.USE_ADJUSTED and len(exr) else raw
    df_p = df_use[df_use["date"] <= d_prev]
    chips = data.load_chips()
    chips_p = chips[chips["date"] <= d_prev.strftime("%Y-%m-%d")] if chips is not None and len(chips) else None
    markets_p = df_p[df_p["date"] == d_prev].set_index("code")["market"].to_dict()
    short_ok = data.shortable_from(chips_p, markets_p)
    try:
        short_cover = data.fetch_short_cover(d_prev.date())
    except Exception:  # noqa: BLE001
        short_cover = {}
    res_p = scan.screen(df_p, d_prev, short_ok, {
        "chips": data.chips_summary(chips_p), "industry": {}, "short_cover": short_cover,
    })

    sides = [s for s in ("long", "short") if not mkt or mkt.get(f"allow_{s}", True)]
    items = [r for s in sides for r in res_p[s]]
    f_rows = raw[raw["date"] == d_last].set_index("code")
    p_rows = raw[raw["date"] == d_prev].set_index("code")
    groups = {"成形": [], "價到條件不足": [], "曾到拉回": []}
    checked = 0
    for r in items:
        c = r["code"]
        if c not in f_rows.index or c not in p_rows.index:
            continue
        fr, pr = f_rows.loc[c], p_rows.loc[c]
        q = {"price": float(fr["close"]), "open": float(fr["open"]), "high": float(fr["high"]),
             "low": float(fr["low"]), "prev": float(pr["close"]), "vol": float(fr["volume"]),
             "date": d_last.strftime("%Y%m%d"), "time": "13:30:00"}
        st, miss, proj, notes = judge(r, q, elapsed=1.0)
        checked += 1
        row = {"code": c, "name": r["name"], "side": r["side"], "title": r["title"],
               "trigger": r["trigger"], "price": q["price"], "status": st, "miss": miss,
               "proj_vol": int(proj), "stop": r["stop"].get("use") or r["stop"]["fixed"],
               "stop_method": r["stop"].get("method", ""), "note": "、".join(notes),
               "term": r.get("term", ""), "short_warn": r.get("short_warn") or []}
        if st in groups:
            groups[st].append(row)

    now = dt.datetime(d_last.year, d_last.month, d_last.day, 13, 0, tzinfo=TW)
    lines = message(now, "確認", groups, checked, mkt=mkt, data_date=d_prev.strftime("%Y-%m-%d"))
    lines.insert(1, "🧪 測試預覽（以上週交易日行情模擬，僅推給你）")
    url = line_push.dashboard_url()
    if url:
        lines.append(f"完整清單：{url}")

    ok = line_push.push("\n".join(lines), share=False, discord=True)
    held = holdings.fetch()
    if held and C.PUSH_HOLDINGS_DAILY:
        status = []
        lv_rank = {"出場": 3, "減碼": 2, "警示": 1, "續抱": 0}
        for h in held:
            cov = cover_alert(h, short_cover, d_last.date())
            px = float(f_rows.loc[h["code"]]["close"]) if h["code"] in f_rows.index else None
            if px is not None:
                got = holdings.live_check(h, px)
                if cov and got:
                    top = cov[0] if lv_rank[cov[0]] >= lv_rank[got[0]] else got[0]
                    got = (top, f"{cov[1]}；{got[1]}")
                elif cov:
                    got = cov
                status.append((got or ("續抱", ""), h, px))
            elif cov:
                status.append((cov, h, None))
            else:
                status.append((("警示", "最近交易日無收盤價"), h, None))
        order = {"出場": 0, "減碼": 1, "警示": 2, "續抱": 3}
        status.sort(key=lambda x: order.get(x[0][0], 9))
        n_bad = sum(1 for (lv, _), _, _ in status if lv in ("出場", "減碼", "警示"))
        priv = [
            f"📋 庫存 {now:%m/%d %H:%M}（測試預覽，只有你收到）",
            (f"📌 {n_bad} 檔要注意，收盤 13:30 前處理" if n_bad else "📌 都沒有碰到停損、停利，續抱"),
            "",
        ]
        for (level, text), h, price in status:
            side = 1 if h.get("side", "long") == "long" else -1
            entry = float(h["price"])
            adv = h.get("advice") or {}
            stop = float(h.get("stop") or adv.get("stop") or entry * (1 - C.STOP_PCT * side))
            head = f"{holdings.ICON.get(level, '')}{h['code']} {h.get('name', '')} {'多' if side > 0 else '空'}"
            if price is None:
                priv.append(f"{head}｜{text}")
                continue
            g = (price / entry - 1) * side * 100
            priv.append(f"{head}｜現 {price:g}（{g:+.1f}%）")
            priv.append(f"  停損 {stop:g}｜{text or '續抱'}")
        ok = line_push.push("\n".join(priv), share=False) and ok
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    if "--preview" in sys.argv:
        preview_last_day()
    else:
        main()
