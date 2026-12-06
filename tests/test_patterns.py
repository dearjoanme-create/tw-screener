"""用人工做出來的走勢測試選股規則。執行：python -m tests.test_patterns"""
import datetime as dt
import json
from unittest import mock

import numpy as np
import pandas as pd

import data
import market
import patterns as P
import scan
from indicators import visible, BEAR, BULL, RANGE, analyze, kd, next_k, turning_waves, sma
# 人工走勢的回檔段，5 日線通常會掉到 10 日線下面；測型態本身時先略過「3 線多排」這一關，另外單獨測
SKIP_ALIGN = mock.patch.object(P, "aligned_tomorrow", lambda *a: (True, False))

from tests.charts import (add_bar, big_black, bottom_base, build, bull_box, downtrend_rebound, flat, mirror,
                          tangle, uptrend_pullback)


def test_turning_waves_follow_book():
    # 取點原則：跌破 5 日線取正價群（含當天）最高點；突破 5 日線取負價群（含當天）最低點
    df = build(flat(20) + [(6, 0.10), (4, -0.06), (6, 0.10), (4, -0.06)])
    h, l, c = (df[k].to_numpy(float) for k in ("high", "low", "close"))
    ma5 = sma(c, 5)
    piv, _, _ = turning_waves(h, l, c, ma5)
    kinds = [p.kind for p in piv]
    assert all(a != b for a, b in zip(kinds, kinds[1:])), "頭、底要交錯出現"
    for p in piv:
        above = c[:p.conf] > ma5[:p.conf]
        # 這一群從上一次穿越開始，到確認那天為止
        start = max([q.conf for q in piv if q.conf < p.conf], default=4)
        seg = slice(start, p.conf + 1)
        if p.kind == "H":
            assert p.price == h[seg].max() and c[p.conf] < ma5[p.conf]
        else:
            assert p.price == l[seg].min() and c[p.conf] > ma5[p.conf]
        assert above is not None
    print("轉折波取點 OK：", [(p.kind, round(p.price, 2)) for p in piv[-4:]])


def test_trend_six_words():
    assert analyze(uptrend_pullback()).trend[-1] == BULL      # 頭頭高、底底高
    assert analyze(downtrend_rebound()).trend[-1] == BEAR     # 頭頭低、底底低
    assert analyze(bull_box()).trend[-1] == RANGE             # 頭頭低、底底高（收斂）＝盤整
    print("趨勢判定 OK")


def test_kd_and_next_k():
    df = uptrend_pullback()
    h, l, c = (df[k].to_numpy(float) for k in ("high", "low", "close"))
    k, d = kd(h, l, c)
    assert 0 <= k.min() and k.max() <= 100
    # 盤中算出來的 K 值，要跟把那根 K 棒加進去重算的結果一樣
    o2, h2, l2, c2 = c[-1], c[-1] * 1.04, c[-1] * 0.995, c[-1] * 1.035
    full = add_bar(df, o2, h2, l2, c2, 2600)
    k_full, _ = kd(*(full[x].to_numpy(float) for x in ("high", "low", "close")))
    k2 = next_k(k[-1], l[-8:].min(), h[-8:].max(), c2, l2, h2)
    assert abs(k2 - k_full[-1]) < 1e-9, (k2, k_full[-1])
    print("KD(9,3) 與盤中 K 值推算 OK")


@SKIP_ALIGN
def test_long_setups():
    cases = {
        "L2": (uptrend_pullback(), "回後買上漲"),
        "L3": (bull_box(), "突破盤整上頸線"),
        "L1": (bottom_base(), "打底完成突破"),
        "L5": (big_black(), "突破大量黑K"),
        "L4": (tangle(), "底部狹幅盤整突破"),
    }
    for key, (df, name) in cases.items():
        a = analyze(df)
        got = [s[0] for s in P.find_setups(a, a.t)]
        assert key in got, (name, got)
    a = analyze(uptrend_pullback())
    r = P.evaluate(a, a.t, rs=80)["long"]
    assert r and r["key"] == "L2"
    # 觸發價：站上明天 5 日線、突破今天高點、漲 2% 以上，取最高，並對齊升降單位
    t = a.t
    need = max(a.h[t], a.c[t - 3:t + 1].mean(), a.c[t] * 1.02)
    assert r["trigger"] >= need and r["trigger"] - need < P.tick(need) + 1e-9
    assert r["stop"]["fixed"] <= r["trigger"] * 0.95 and r["stop"]["trend"] > 0
    # 回後買上漲：停損設在轉折波低點（不超過 10% 才用；不足 3% 自動放寬至 3%）
    assert r["stop"]["method"].startswith("轉折低點") and r["stop"]["use"] <= r["stop"]["trend"] + 1e-9
    assert r["need_vol"] == 0 and r["vol_mode"] == "none" and r["vol_ref"] == int(round(a.v[t]))
    print("多方進場位置 OK：", r["title"], r["trigger"], r["note"])


@SKIP_ALIGN
def test_short_setups_on_mirrored_charts():
    cases = {"S2": uptrend_pullback(), "S3": bull_box(), "S1": bottom_base(), "S5": big_black()}
    for key, df in cases.items():
        a = analyze(mirror(df))
        got = [s[0] for s in P.find_setups(a, a.t)]
        assert key in got, (key, got)
        # 方案 B 預設只啟用 S2/S5；全部開啟時四種都應通過
        r_planb = P.evaluate(a, a.t, rs=30)
        if key in P.C.ENABLED_SHORT:
            assert r_planb["short"] is not None, (key, r_planb["excluded"])
            assert r_planb["short"]["trigger"] < r_planb["short"]["close"]
        else:
            assert r_planb["short"] is None or r_planb["short"]["key"] in P.C.ENABLED_SHORT
        with mock.patch.object(P.C, "ENABLED_SHORT", None):
            r = P.evaluate(a, a.t, rs=30)
            assert r["short"] is not None, (key, r["excluded"])
            assert r["short"]["trigger"] < r["short"]["close"]
    print("空方進場位置 OK（多方圖上下翻轉）")


@SKIP_ALIGN
def test_rules():
    # 已經連漲 2 天，明天是第 3 根 → 勿追高
    df = bottom_base()
    c = df["close"].iloc[-1]
    df = add_bar(df, c, c * 1.012, c * 0.998, c * 1.01, 2000)
    df = add_bar(df, c * 1.01, c * 1.022, c * 1.008, c * 1.02, 2000)
    a = analyze(df)
    bad = P.rules_long(a, a.t, "L1", P.trigger(a, a.t, 1, None))
    assert any("上漲第3根" in x for x in bad), bad
    # 觸發價在明日月線下 → 盤底還沒突破月線
    a = analyze(uptrend_pullback())
    with mock.patch.object(P.C, "LONG_BELOW_MA20", False):
        assert any("盤底還沒突破月線" in x for x in P.rules_long(a, a.t, "L2", a.ma[20][a.t] * 0.95))
    # 月線下短多：觸發價在月線下也可以，但 5 日線要站上 10 日線向上
    bad = P.rules_long(a, a.t, "L2", a.ma[20][a.t] * 0.95)
    assert not any("盤底還沒突破月線" in x for x in bad)
    assert all("3 線多排" not in x for x in bad)
    # 上方有週線壓力：方案 B 預設關閉多方週線壓力；開啟時尊重手動覆寫 a.w_heads
    a.w_heads = [a.c[a.t] * 1.06]
    trig = P.trigger(a, a.t, 1, None)
    assert not any("週線壓力" in x for x in P.rules_long(a, a.t, "L2", trig))
    with mock.patch.object(P.C, "USE_WEEKLY_PRESSURE_LONG", True):
        assert any("週線壓力" in x for x in P.rules_long(a, a.t, "L2", trig))
    # 空頭的反彈不做多
    a = analyze(downtrend_rebound())
    assert any("空頭的反彈" in x for x in P.rules_long(a, a.t, "L3", a.c[a.t] * 1.03))
    # 多頭的回檔不做空
    a = analyze(uptrend_pullback())
    assert any("多頭的回檔" in x for x in P.rules_short(a, a.t, "S2", a.c[a.t] * 0.97))
    # 強度：做多要強勢股
    a = analyze(uptrend_pullback())
    res = P.evaluate(a, a.t, rs=20)
    assert res["long"] is None and any("強度" in w for e in res["excluded"] for w in e["why"])
    print("排除條件 OK")


@SKIP_ALIGN
def test_entry_bar_and_confirmed_today():
    df = uptrend_pullback()
    a = analyze(df)
    y = P.evaluate(a, a.t, rs=80)["long"]
    c = df["close"].iloc[-1]
    close = max(y["trigger"], c * 1.03)
    good = add_bar(df, c * 1.001, close * 1.003, c * 0.998, close, 2600)
    conf = P.confirmed_today(analyze(good), rs=80)
    assert conf and conf[0]["key"] == "L2" and conf[0]["entry"] == round(close, 2), conf
    # 價漲的黑K不進場（開高走低）
    bad = add_bar(df, close * 1.01, close * 1.02, c * 0.999, close, 2600)
    ok, why = P.entry_bar_ok(analyze(bad), len(bad) - 1, 1, y["trigger"], y["need_vol"])
    assert not ok and any("黑K" in w for w in why), why
    # 上影線超過一半
    shadow = add_bar(df, c * 1.001, close * 1.06, c * 0.998, close, 2600)
    ok, why = P.entry_bar_ok(analyze(shadow), len(shadow) - 1, 1, y["trigger"], y["need_vol"])
    assert not ok and any("上影線" in w for w in why), why
    print("進場 K 判斷、今日已確認 OK")


def test_market_status():
    idx = uptrend_pullback().drop(columns="volume")
    m = market.status(idx)
    assert m["trend"] == "多頭" and m["allow_long"] and not m["allow_short"], m
    down_idx = mirror(idx.assign(volume=1)).drop(columns="volume")
    m = market.status(down_idx)
    assert m["trend"] == "空頭" and m["allow_short"] and not m["allow_long"] and not m["long_counter"], m
    with mock.patch.object(market.C, "LONG_BELOW_MARKET", True):
        m2 = market.status(down_idx)
        assert m2["allow_short"] and m2["allow_long"] and m2["long_counter"], m2
    print("大盤狀態 OK：", m["label"], m["capital"])


def test_index_parser():
    fake = {"stat": "OK", "fields": ["日期", "開盤指數", "最高指數", "最低指數", "收盤指數"],
            "data": [["115/11/03", "27,001.10", "27,200.50", "26,900.00", "27,150.25"],
                     ["115/11/04", "27,150.00", "27,300.00", "27,000.00", "27,010.00"]]}
    with mock.patch.object(data.requests, "get", return_value=mock.Mock(json=lambda: fake)):
        rows = data.fetch_index_month(dt.date(2026, 11, 1))
    assert rows[0][0] == dt.date(2026, 11, 3) and rows[0][4] == 27150.25 and len(rows) == 2
    print("加權指數解析 OK")


def test_parser():
    fields = ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價", "最高價", "最低價", "收盤價"]
    rows = [
        ["2330", "台積電", "30,123,456", "1", "1", "1,010.00", "1,025.00", "1,005.00", "1,020.00"],
        ["0050", "元大台灣50", "1,000,000", "1", "1", "100", "101", "99", "100"],
        ["1234", "沒成交", "0", "0", "0", "--", "--", "--", "--"],
    ]
    out = data._rows_from_table(fields, rows, "2026-10-28", "tse")
    assert len(out) == 1 and out[0][1] == "2330" and out[0][7] == 1020.0 and abs(out[0][8] - 30123.456) < 1e-6
    print("行情解析 OK")


def test_random_charts_do_not_crash():
    rng = np.random.default_rng(0)
    n_long = n_short = 0
    for s in range(150):
        r = rng.normal(0, 0.02, 320) + np.repeat(rng.normal(0, 0.004, 9), 40)[:320]
        df = build([(1, x) for x in r], seed=s)
        df["volume"] = 2000 * np.exp(rng.normal(0, 0.3, 320))
        a = analyze(df)
        res = P.evaluate(a, a.t, rs=int(rng.integers(0, 100)))
        n_long += res["long"] is not None
        n_short += res["short"] is not None
        P.confirmed_today(a, 50)
        json.dumps(res, ensure_ascii=False)  # 要能存成網頁資料
    print(f"150 檔隨機走勢：多方 {n_long}、空方 {n_short}")


@SKIP_ALIGN
def test_screen_end_to_end():
    frames = []
    for code, df in [("1101", uptrend_pullback()), ("2201", mirror(uptrend_pullback())),
                     ("3301", bull_box()), ("4401", bottom_base())]:
        df = df.copy()
        df["code"], df["name"], df["market"] = code, f"測試{code}", "tse"
        frames.append(df)
    all_df = pd.concat(frames)
    with mock.patch.object(scan, "rs_rank", return_value={"1101": 90, "2201": 10, "3301": 80, "4401": 70}):
        res = scan.screen(all_df, all_df["date"].max())
    assert any(r["code"] == "1101" and r["key"] == "L2" for r in res["long"]), res["long"]
    assert any(r["code"] == "2201" for r in res["short"]), res["short"]
    idx = uptrend_pullback().drop(columns="volume")
    mkt = market.status(idx)
    msg = scan.message(res, mkt, all_df["date"].max())
    print(msg)
    assert "多方預備" in msg and "空方預備" not in msg  # 大盤在月線上只推多方
    json.dumps(res, ensure_ascii=False)


@SKIP_ALIGN
def test_shortable():
    # 證交所格式：融資、融券各有一欄「次一營業日限額」，最後是註記
    f = ["代號", "名稱", "買進", "賣出", "現金償還", "前日餘額", "今日餘額", "次一營業日限額",
         "買進", "賣出", "現券償還", "前日餘額", "今日餘額", "次一營業日限額", "資券互抵", "註記"]
    rows = [["2330", "台積電"] + ["1"] * 5 + ["1,000"] + ["1"] * 5 + ["1,000", "0", ""],
            ["1101", "台泥"] + ["1"] * 5 + ["1,000"] + ["1"] * 5 + ["1,000", "0", "X"],   # 停止融券
            ["2002", "中鋼"] + ["1"] * 5 + ["1,000"] + ["1"] * 5 + ["0", "0", ""],        # 融券限額 0
            ["0050", "ETF"] + ["1"] * 5 + ["1,000"] + ["1"] * 5 + ["1,000", "0", ""]]
    got = {k: v[0] for k, v in data._margin_table(f, rows).items()}
    assert got == {"2330": True, "1101": False, "2002": False}, got
    assert data._margin_table(f, rows)["2330"][1:] == (1.0, 1.0)  # 融資、融券今日餘額
    # 櫃買格式：券限額、備註
    f2 = ["代號", "名稱", "前資餘額", "資買", "資賣", "現償", "資餘額", "資屬證金", "資使用率", "資限額",
          "前券餘額", "券賣", "券買", "券償", "券餘額", "券屬證金", "券使用率", "券限額", "資券相抵", "備註"]
    rows2 = [["6488", "環球晶"] + ["1"] * 15 + ["500", "0", ""], ["5347", "世界"] + ["1"] * 15 + ["0", "0", ""]]
    assert {k: v[0] for k, v in data._margin_table(f2, rows2).items()} == {"6488": True, "5347": False}

    # 選股：不能融券的空方移到「被排除」；抓不到資料（None）就不過濾
    df = mirror(uptrend_pullback()).copy()
    df["code"], df["name"], df["market"] = "2201", "測試", "tse"
    last = df["date"].max()
    with mock.patch.object(scan, "rs_rank", return_value={"2201": 10}):
        res = scan.screen(df, last, {"tse": {"2201": False}, "otc": None})
        assert not res["short"] and any(scan.NO_SHORT in e["why"] for e in res["excluded"])
        res = scan.screen(df, last, {"tse": None, "otc": None})
        assert res["short"]
        msg = scan.message(res, market.status(mirror(uptrend_pullback()).drop(columns="volume")), last,
                           {"tse": None, "otc": None})
        assert "融券資料抓不到" in msg
    print("可融券過濾 OK")


def test_chips():
    # 證交所三大法人（單位：股 → 張）
    f = ["證券代號", "證券名稱", "外陸資買進股數(不含外資自營商)", "外陸資賣出股數(不含外資自營商)",
         "外陸資買賣超股數(不含外資自營商)", "外資自營商買賣超股數", "投信買進股數", "投信賣出股數", "投信買賣超股數",
         "自營商買賣超股數", "三大法人買賣超股數"]
    rows = [["2330", "台積電", "1", "1", "1,500,000", "0", "1", "1", "200,000", "-50,000", "1,650,000"]]
    assert data._insti_table(f, rows)["2330"] == (1500.0, 200.0, -50.0, 1650.0)
    # 籌碼摘要與可融券
    d = pd.bdate_range(end="2026-11-06", periods=5)
    ch = pd.DataFrame([[x, "2330", 100, 10, 0, 110 if i else -5, 1000 + i * 50, 10, 1] for i, x in enumerate(d)]
                      + [[d[-1], "__tse__", None, None, None, None, None, None, 1]], columns=data.CHIPS_COLS)
    s = data.chips_summary(ch)["2330"]
    assert s["streak"] == 4 and s["total"] == 435 and abs(s["margin_chg"] - 0.2) < 1e-9, s
    ok = data.shortable_from(ch, {"2330": "tse", "1101": "tse", "6488": "otc"})
    assert ok["tse"] == {"2330": True, "1101": False} and ok["otc"] is None, ok
    print("籌碼解析 OK")


def test_holdings_rules():
    import holdings as HD
    df = uptrend_pullback()
    a = analyze(df)
    t = a.t
    entry_day = df["date"].iloc[t - 25].strftime("%Y-%m-%d")
    # 進場後漲超過 10%，今天收盤在 5 日線下 → 停利
    r = HD.evaluate(a, {"code": "1101", "side": "long", "price": a.c[t] / 1.15, "date": entry_day, "mode": "短"})
    assert r["level"] == "出場" and "收盤跌破 5 日線" in r["text"] and "停利" in r["text"], r
    # 漲幅未達 10%、跌破 5 日線 → 續抱
    r = HD.evaluate(a, {"code": "1101", "side": "long", "price": a.c[t] / 1.04, "date": entry_day, "mode": "短"})
    assert r["level"] in ("續抱", "警示") and any("跌破 5 日線續抱" in x for x in [r["text"]] + r["notes"]), r
    # 跌破停損
    r = HD.evaluate(a, {"code": "1101", "side": "long", "price": a.c[t] * 1.08, "date": entry_day, "mode": "短"})
    assert r["level"] == "出場" and "停損" in r["text"], r
    # 長線：沒跌破月線續抱
    r = HD.evaluate(a, {"code": "1101", "side": "long", "price": a.c[t] / 1.04, "date": entry_day, "mode": "長"})
    assert r["level"] in ("續抱", "警示") and "月線" in r["text"] + "".join(r["notes"]), r
    # 放空：多頭圖上放空 → 已轉多頭回補
    r = HD.evaluate(a, {"code": "1101", "side": "short", "price": a.c[t] * 1.02, "date": entry_day, "mode": "短"})
    assert r["level"] == "出場", r
    # 盤中檢查
    h = {"code": "1101", "side": "long", "price": 100, "mode": "短", "advice": {"stop": 95, "sum4": 460}}
    assert HD.live_check(h, 94)[0] == "出場"
    assert HD.live_check(h, 112)[0] == "出場"        # +12%，5 日線 =(460+112)/5=114.4 → 跌破停利
    assert HD.live_check(h, 96)[0] == "警示"
    assert HD.live_check(h, 103) is None
    lines = HD.push_section([r], {"1101": "台泥"})
    assert "持股檢查" in lines[0]
    print("持股規則 OK")


@SKIP_ALIGN
def test_screen_with_context():
    frames = []
    for code, df in [("1101", uptrend_pullback()), ("1102", bull_box()), ("1103", bottom_base()),
                     ("2201", mirror(uptrend_pullback()))]:
        df = df.copy()
        df["code"], df["name"], df["market"] = code, f"測試{code}", "tse"
        frames.append(df)
    all_df = pd.concat(frames)
    ind = {"1101": "水泥", "1102": "水泥", "1103": "水泥", "2201": "食品"}
    chips = {"1101": {"days": 5, "foreign": 800.0, "trust": 50.0, "total": 900.0, "streak": 3, "margin_chg": 0.02}}
    with mock.patch.object(scan, "rs_rank", return_value={"1101": 90, "1102": 80, "1103": 70, "2201": 10}), \
         mock.patch.object(scan, "sector_rank", return_value={"水泥": (1, 30), "食品": (30, 30)}):
        res = scan.screen(all_df, all_df["date"].max(), None, {"chips": chips, "industry": ind, "held": ["1101"]})
    r = next(x for x in res["long"] if x["code"] == "1101")
    steps = {c["step"]: c for c in r["checks"]}
    assert steps["籌碼"]["ok"] and steps["類股"]["ok"] and "水泥" in r["sector"], r["checks"]
    assert set(res["records"]) == {"1101", "1102", "1103", "2201"} and "1101" in res["analyses"]
    rec = res["records"]["1101"]
    assert rec["setups"] and rec["chips"].startswith("法人") and "第 1 強" in rec["sector"]
    json.dumps(res["records"], ensure_ascii=False)
    print("籌碼、類股、個股摘要 OK")


def test_holdings_new_rules():
    import holdings as HD
    df = uptrend_pullback()
    a = analyze(df)
    t = a.t
    entry_day = df["date"].iloc[t - 25].strftime("%Y-%m-%d")
    # 自訂停損（依型態）優先於固定 5%
    r = HD.evaluate(a, {"code": "1", "side": "long", "price": a.c[t] * 1.02, "date": entry_day, "mode": "短",
                        "stop": a.c[t] * 1.01})
    assert r["level"] == "出場" and r["stop"] == round(a.c[t] * 1.01, 2), r
    # 中線：守 10 日線，漲超過 10% 且跌破 10 日線才停利
    m10 = a.ma[10][t]
    r = HD.evaluate(a, {"code": "1", "side": "long", "price": a.c[t] / 1.15, "date": entry_day, "mode": "中"})
    if a.c[t] < m10:
        assert r["level"] == "出場" and "10 日線" in r["text"], r
    else:
        assert r["level"] != "出場" or "10 日線" not in r["text"], r
    # 放空停利門檻 10%：獲利 6% 站上 5 日線 → 續抱，不回補
    am = analyze(mirror(df))
    tm = am.t
    if am.c[tm] > am.ma[5][tm]:
        r = HD.evaluate(am, {"code": "1", "side": "short", "price": am.c[tm] * 1.06, "date": entry_day, "mode": "短"})
        assert not any("停利回補" in x for x in [r["text"]] + r["notes"]), r
    # 盤中：放空獲利 6% 站上 5 日線不提醒、12% 才提醒；中線看 10 日線
    h = {"code": "1", "side": "short", "price": 100, "mode": "短", "advice": {"stop": 105, "sum4": 350}}
    assert HD.live_check(h, 94) is None
    assert HD.live_check(h, 89)[0] == "出場"        # 獲利 12%，站上 5 日線 (350+89)/5=87.8
    h = {"code": "1", "side": "long", "price": 100, "mode": "中", "advice": {"stop": 95, "sum4": 999, "sum9": 1035}}
    assert HD.live_check(h, 112)[0] == "出場" and "10 日線" in HD.live_check(h, 112)[1]   # 10 日線 =(1035+112)/10=114.7
    # 高檔爆量長黑（開高走低 5% 以上）→ 先賣一半；隔天再跌 → 全賣
    up = build(flat(60) + [(30, 0.40)])
    c0 = up["close"].iloc[-1]
    up = add_bar(up, c0 * 1.03, c0 * 1.035, c0 * 0.97, c0 * 0.975, 9000)
    a2 = analyze(up)
    entry = a2.c[a2.t] / 1.25
    r = HD.evaluate(a2, {"code": "1", "side": "long", "price": entry, "date": up["date"].iloc[-20].strftime("%Y-%m-%d"), "mode": "短"})
    assert r["level"] in ("減碼", "出場"), r
    c1 = up["close"].iloc[-1]
    up2 = add_bar(up, c1 * 0.995, c1 * 1.0, c1 * 0.97, c1 * 0.975, 3000)
    a3 = analyze(up2)
    r = HD.evaluate(a3, {"code": "1", "side": "long", "price": entry, "date": up["date"].iloc[-20].strftime("%Y-%m-%d"), "mode": "短"})
    assert r["level"] == "出場", r
    # 獲利目標：上方第 1 個壓力
    tgt = HD.pressure(a, t, a.c[t], 1)
    assert tgt is None or tgt[0] > a.c[t]
    print("持股新規則（自訂停損、中線、放空 10%、高檔爆量、目標）OK")


def test_long_below_market():
    import market
    idx = mirror(build(flat(60) + [(30, 0.2)]))  # 大盤在月線下且月線下彎
    m = market.status(idx)
    assert not m["above_ma20"] and not m["allow_long"] and not m["long_counter"] and m["allow_short"], m
    with mock.patch.object(market.C, "LONG_BELOW_MARKET", True):
        m2 = market.status(idx)
        assert m2["allow_long"] and m2["long_counter"] and m2["allow_short"], m2
    # 大盤剛跌破月線但月線還在上揚：SHORT_REQUIRE_MA20_DOWN = True 時不允許放空
    up_then_dip = build(flat(60) + [(25, 0.20), (1, -0.09)])
    m3 = market.status(up_then_dip)
    if not m3["above_ma20"] and m3["ma20_dir"] == "上揚":
        assert not m3["allow_short"], m3
    print("大盤濾網（月線下與月線下彎空方條件）OK")


def test_margin_status():
    import market
    days = pd.bdate_range("2026-01-01", periods=80)
    idx = pd.DataFrame({"date": days, "close": np.linspace(100, 120, 80)})
    amt = list(np.linspace(1000, 1100, 75)) + [1090, 1080, 1070, 1060, 1050]   # 最近 5 天融資減少
    mh = pd.DataFrame({"date": days, "margin_amt": amt, "margin_lots": 0, "maint": 170.0})
    r = market.margin_status(mh, idx, {"ma20_dir": "上揚"})
    assert r["chg5"] < 0 and r["level"] == "good" and "洗盤" in r["verdict"], r
    assert market.margin_status(mh, idx, {"ma20_dir": "下彎"})["level"] == "bad"

    # 洗盤判讀（清洗充分＋VIX 回落）與低維持率（< 160%）擋空方（F4）
    idx_dn = pd.DataFrame({"date": days, "close": list(np.linspace(120, 100, 80))})      # 距高點 -16.7%
    amt_dn = list(np.linspace(6000, 4200, 80))                                           # 距高點 -30.0%（跌幅大於指數）
    vix_s = [25.0] * 76 + [50.0, 48.0, 44.0, 42.0]                                       # 較近 5 日高點回落 16%
    mh_low = pd.DataFrame({"date": days, "margin_amt": amt_dn, "margin_lots": 0, "maint": 152.0, "vix": vix_s})
    mkt_bear = {"close": 100.0, "chg_pct": -1.0, "ma20": 108.0, "ma20_dir": "下彎", "label": "空頭確認",
                "capital": "4 成", "allow_long": False, "allow_short": True, "long_counter": False}
    mg_low = market.margin_status(mh_low, idx_dn, mkt_bear)
    assert mg_low["washout"] == "清洗充分（VIX已回落）" and mg_low["low_maint"] is True, mg_low
    market.apply_margin_filter(mkt_bear, mg_low)
    assert mkt_bear["allow_short"] is False and mkt_bear["short_blocked_maint"] is True, mkt_bear
    import check
    msg = scan.message({"long": [], "short": [], "confirmed": []}, mkt_bear, days[-1])
    assert "停推空方防軋空" in msg and "維持率 152.0%" not in msg, msg
    mb = "\n".join(check.market_block(mkt_bear, days[-1].strftime("%Y-%m-%d")))
    assert "維持率 152.0%" in mb and "VIX 42.00" in mb and "清洗充分（VIX已回落）" in mb and "停推空方防軋空" in mb, mb

    # 雙巴盤偵測（20 日效率比 ER < 0.25 且非四線多／空排）
    chop_px = [100.0 + (4.0 if i % 2 == 0 else -4.0) for i in range(90)]
    idx_chop = pd.DataFrame({"date": pd.bdate_range("2026-01-02", periods=90),
                             "open": chop_px, "high": [p + 1 for p in chop_px],
                             "low": [p - 1 for p in chop_px], "close": chop_px})
    st_chop = market.status(idx_chop)
    assert st_chop["choppy"] is True and st_chop["er"] < 0.25, st_chop
    up_px = list(np.linspace(100.0, 150.0, 90))
    idx_up = pd.DataFrame({"date": pd.bdate_range("2026-01-02", periods=90),
                           "open": up_px, "high": [p + 1 for p in up_px],
                           "low": [p - 1 for p in up_px], "close": up_px})
    st_up = market.status(idx_up)
    assert st_up["choppy"] is False and st_up["er"] >= 0.9, st_up
    print("大盤融資、台指 VIX、洗盤判讀、低維持率擋空與雙巴偵測 OK")


def test_alignment_and_stop_plan():
    # 均線 3 線多排：多頭一路上漲，明天收高 → 通過；回檔中 5 日線掉到 10 日線下 → REQUIRE_3LINE=True 時不通過
    up = build(flat(60) + [(40, 0.30)])
    a = analyze(up)
    assert P.aligned_tomorrow(a, a.t, 1, a.c[a.t] * 1.02)[0]
    down = analyze(mirror(up))
    assert P.aligned_tomorrow(down, down.t, -1, down.c[down.t] * 0.98)[0]
    assert not P.aligned_tomorrow(down, down.t, 1, down.c[down.t] * 1.02)[0]
    a = analyze(uptrend_pullback())
    trig = P.trigger(a, a.t, 1, None)
    assert not any("3 線多排" in x for x in P.rules_long(a, a.t, "L2", trig))  # REQUIRE_3LINE=False
    with mock.patch.object(P.C, "REQUIRE_3LINE", True):
        bad = P.rules_long(a, a.t, "L2", trig)
        assert any("3 線多排" in x for x in bad), bad
    # 停損：區間內用型態、不足 STOP_MIN 放寬至 3%、超過 STOP_MAX 依 STOP_OVER_CAP 夾在 10% 或退回固定 5%
    assert P.stop_plan(1, 100, 95, "轉折低點") == (95, "轉折低點")
    assert P.stop_plan(1, 100, 99, "突破點") == (97.0, "突破點（放寬至 3%）")
    assert P.stop_plan(1, 100, 85, "轉折低點") == (90.0, "轉折低點（上限 10%）")
    with mock.patch.object(P.C, "STOP_OVER_CAP", False):
        assert P.stop_plan(1, 100, 85, "轉折低點")[1] == "固定 5%"
    assert P.stop_plan(-1, 100, 104, "轉折高點") == (104, "轉折高點")
    assert P.stop_plan(-1, 100, 101, "跌破點") == (103.0, "跌破點（放寬至 3%）")
    assert P.stop_plan(-1, 100, 115, "轉折高點") == (110.0, "轉折高點（上限 10%）")
    print("均線排列、停損設法（下限 3%、上限 10%）OK")


def test_merge_flat_pivots():
    # K 線橫盤：5 日線上下穿越，小頭小底（差 3% 以內）只取 1 點
    df = build(flat(30) + [(8, 0.15)] + [(2, -0.012), (2, 0.012)] * 4 + [(6, 0.10)])
    h, l, c = (df[k].to_numpy(float) for k in ("high", "low", "close"))
    raw, _, _ = turning_waves(h, l, c, sma(c, 5))
    hist, _, _ = turning_waves(h, l, c, sma(c, 5), merge=0.03)
    merged = visible(hist, len(c) - 1)
    assert len(merged) < len(raw), (len(raw), len(merged))
    # 回測不偷看未來：合併前的某一天，看到的轉折點跟沒合併時一樣
    first = min(p.end for p in hist if p.end < 10 ** 9)
    assert [(p.idx, p.price) for p in visible(hist, first - 1)] == [(p.idx, p.price) for p in raw if p.conf <= first - 1]
    kinds = [p.kind for p in merged]
    assert all(x != y for x, y in zip(kinds, kinds[1:])), "合併後頭、底仍要交錯"
    print("橫盤轉折合併 OK：", len(raw), "→", len(merged))


def test_audit_bugfixes():
    import check
    import holdings as HD
    import journal

    # 1. 階梯交界減一檔
    assert P.step_down(10.0) == 9.99
    assert P.step_down(50.0) == 49.95
    assert P.step_down(100.0) == 99.9
    assert P.step_down(500.0) == 499.5
    assert P.step_down(1000.0) == 999.0
    assert P.step_up(99.9) == 100.0
    assert P.step_up(100.0) == 100.5

    # 2. L5 不因今天無量小黑K提前 break 而遮蔽昨天的大量黑K
    df = big_black()
    c_last = df["close"].iloc[-1]
    # 在原本大黑K後多加一天無量小黑K（仍在大黑K高點之下）
    df2 = add_bar(df, c_last * 1.001, c_last * 1.003, c_last * 0.996, c_last * 0.997, 800)
    a2 = analyze(df2)
    assert "L5" in [s[0] for s in P.find_setups(a2, a2.t)], P.find_setups(a2, a2.t)

    # 3. 週線壓力無前視偏差 & 排除未完成週K
    long_df = build([(15, 0.25), (10, -0.15), (15, 0.25), (10, -0.15), (15, 0.25), (10, -0.15),
                     (15, 0.25), (10, -0.15), (15, 0.25)], end="2026-11-04")  # 2026-11-04 是週三
    aw = analyze(long_df)
    # 早期日期不應該看到未來才確認的週線頭
    assert len(aw.w_heads_at(30)) <= len(aw.w_heads_at(aw.t))
    # 每個可見週線頭的 conf_day 都必須 <= 當日 epoch day
    for t_check in (40, 70, aw.t):
        d_cur = int(aw.days[t_check])
        expected = [p for p, idx_d, conf_d in aw._w_heads_piv if conf_d <= d_cur and idx_d >= d_cur - 365]
        assert aw.w_heads_at(t_check) == expected

    # 4. 放空報酬率統一為 (entry - price) / entry：100 放空漲到 110 → -10% 觸發絕對停損
    h_short = {"code": "2330", "side": "short", "price": 100.0, "mode": "短", "advice": {"stop": 115.0}}
    lv = HD.live_check(h_short, 110.0)
    assert lv is not None and lv[0] == "出場" and "10%" in lv[1], lv
    df_s = uptrend_pullback()
    as_ = analyze(df_s)
    r_s = HD.evaluate(as_, {"code": "2330", "side": "short", "price": as_.c[as_.t] / 1.10,
                            "date": df_s["date"].iloc[-10].strftime("%Y-%m-%d"), "mode": "短",
                            "stop": as_.c[as_.t] * 1.20})
    assert abs(r_s["gain"] - (-0.10)) < 1e-3 and r_s["level"] == "出場" and "10%" in r_s["text"], r_s
    # 確認 evaluate 輸出新增欄位（ma20, sum2, sum19, prev2_low, prev2_high）與預設模式
    r_def_l = HD.evaluate(as_, {"code": "2330", "side": "long", "price": as_.c[as_.t],
                                "date": df_s["date"].iloc[-5].strftime("%Y-%m-%d")})
    assert r_def_l["mode"] == P.C.DEFAULT_LONG_MODE
    for col in ("ma20", "sum2", "sum19", "prev2_low", "prev2_high"):
        assert col in r_def_l, col
    # live_check 支援長線守月線、20%+20% 守 10 日線、飆股守 3 日線與前 2 日高低點
    h_long_m = {"code": "1", "side": "long", "price": 100.0, "mode": "長",
                "advice": {"stop": 90.0, "sum19": 2000.0, "sum9": 1200.0}}
    assert HD.live_check(h_long_m, 102.0)[0] == "出場"  # 跌破月線 (2000+102)/20=105.1
    lv10 = HD.live_check(h_long_m, 130.0)               # 獲利 30%、乖離 22%，跌破 10 日線 133 → 停利
    assert lv10 is not None and lv10[0] == "出場" and "10 日線" in lv10[1], lv10
    assert HD.live_check(h_long_m, 135.0) is None       # 高於月線且高於 10 日線 133.5 → 續抱
    # L4 停損改用橫盤下緣 lo、L1 豁免 RS
    atg = analyze(tangle())
    l4 = next(s for s in P.find_setups(atg, atg.t) if s[0] == "L4")
    assert l4[2] < l4[1], l4
    ab = analyze(bottom_base())
    with mock.patch.object(P.C, "ENABLED_LONG", None):
        ev_l1 = P.evaluate(ab, ab.t, rs=10)
        assert not any("強度" in w for e in ev_l1["excluded"] if e["key"] == "L1" for w in e["why"])
    h_mom_s = {"code": "1", "side": "short", "price": 100.0, "mode": "飆",
               "advice": {"stop": 110.0, "sum2": 180.0, "prev2_high": 95.0}}
    assert HD.live_check(h_mom_s, 96.0)[0] == "出場"    # 突破前 2 日高點 95
    # _top_signal 用 HUGE_VOL (2.0x) 且有 k < 3 邊界保護；_engulf 有 k < 1 保護
    assert HD._top_signal(as_, 2, 1, 0.30) is False
    assert HD._engulf(as_, 0, 1) is False
    up = build(flat(60) + [(30, 0.40)])
    c0 = up["close"].iloc[-1]
    up_mid_vol = add_bar(up, c0 * 1.03, c0 * 1.035, c0 * 0.97, c0 * 0.975, 2800)  # 1.4x (>=BIG_VOL, <HUGE_VOL)
    amv = analyze(up_mid_vol)
    assert HD._top_signal(amv, amv.t, 1, 0.30) is False

    # 5. vol_mode ("none" / "ma5" / "both") 與 confirmed_today 重算 stop.use + rs_prev
    df_u = uptrend_pullback()
    au = analyze(df_u)
    with mock.patch.object(P.C, "ENTRY_VOL", 0), mock.patch.object(P.C, "ENTRY_VOL_MA5", 1.5):
        ev = P.evaluate(au, au.t, rs=80)["long"]
        assert ev["vol_mode"] == "ma5" and ev["need_vol"] == 1.5
        c_u = df_u["close"].iloc[-1]
        close = max(ev["trigger"], c_u * 1.03)
        low_v = add_bar(df_u, c_u * 1.001, close * 1.002, c_u * 0.998, close, 2200)  # < 1.5 * 2000
        ok, why = P.entry_bar_ok(analyze(low_v), len(low_v) - 1, 1, ev["trigger"], ev["need_vol"],
                                 ev["vol_mode"], ev["need_vol_ma5"])
        assert not ok and any("5 日均量" in w for w in why), why
    # confirmed_today 尊重 rs_prev
    c_u = df_u["close"].iloc[-1]
    ev0 = P.evaluate(au, au.t, rs=80)["long"]
    close = max(ev0["trigger"], c_u * 1.03)
    good_u = add_bar(df_u, c_u * 1.001, close * 1.002, c_u * 0.998, close, 2600)
    assert P.confirmed_today(analyze(good_u), rs=80, rs_prev=20) == []
    conf_ok = P.confirmed_today(analyze(good_u), rs=20, rs_prev=80)
    assert len(conf_ok) == 1 and conf_ok[0]["stop"]["use"] <= conf_ok[0]["entry"] * (1 - P.C.STOP_MIN) + P.tick(conf_ok[0]["entry"])

    # 6. check.py U 型分時量曲線與 quote_elapsed
    assert abs(check.vol_fraction(115) - 0.59) < 1e-9
    assert abs(check.vol_fraction(270) - 1.0) < 1e-9
    assert check.vol_fraction(30) > 30 / 270.0  # 開盤前 30 分鐘量能佔比高於線性
    now = dt.datetime(2026, 11, 5, 11, 0, tzinfo=check.TW)
    assert check.quote_elapsed({"date": "20261105", "time": "10:30:00"}, now) == 90.0
    assert check.quote_elapsed({"date": "20261104", "time": "10:30:00"}, now) == 120.0
    print("稽核修復與方案 B 專項測試 OK")


if __name__ == "__main__":
    test_long_below_market()
    test_margin_status()
    test_alignment_and_stop_plan()
    test_merge_flat_pivots()
    test_holdings_new_rules()
    test_chips()
    test_holdings_rules()
    test_screen_with_context()
    test_shortable()
    test_parser()
    test_index_parser()
    test_turning_waves_follow_book()
    test_trend_six_words()
    test_kd_and_next_k()
    test_long_setups()
    test_short_setups_on_mirrored_charts()
    test_rules()
    test_entry_bar_and_confirmed_today()
    test_market_status()
    test_random_charts_do_not_crash()
    test_screen_end_to_end()
    test_audit_bugfixes()
    print("\n全部測試通過 ✅")
