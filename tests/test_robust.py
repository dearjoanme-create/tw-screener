"""資料抓取的穩定性測試。執行：python -m tests.test_robust"""
import datetime as dt
import json
import os
import tempfile
from unittest import mock

import numpy as np
import pandas as pd

import data
import line_push
import scan


def days_between(a, n):
    out, d = [], a
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


DAYS = days_between(dt.date(2026, 6, 1), 30)
TODAY = DAYS[-1]


def tse_rows(day):
    return [[day, "1101", "台泥", "tse", 30, 31, 29, 30 + day.day / 10, 5000]]


def otc_rows(day):
    return [[day, "6488", "環球晶", "otc", 400, 410, 395, 400 + day.toordinal() % 1000, 2000]]


def yahoo_frame(names, days):
    rows = [[d, c, n, "otc", 1, 1, 1, 100 + d.toordinal() % 1000, 3] for c, n in names.items() for d in days]
    return data._frame(rows)


def env(tmp):
    return [mock.patch.object(data, "DATA_FILE", os.path.join(tmp, "data", "p.csv.gz")),
            mock.patch.object(data.time, "sleep"),
            mock.patch.object(data.config, "HISTORY_DAYS", 30)]


def run(patches, fn):
    for p in patches:
        p.start()
    try:
        return fn()
    finally:
        for p in reversed(patches):
            p.stop()


def test_backfill_uses_yahoo_for_otc_history():
    with tempfile.TemporaryDirectory() as tmp:
        tpex_days, yahoo_days = [], []

        def fake_tpex(day, tries=3):
            tpex_days.append(day)
            return otc_rows(day)

        def fake_yahoo(names, days):
            yahoo_days.extend(days)
            return yahoo_frame(names, days)

        p = env(tmp) + [
            mock.patch.object(data, "fetch_twse", side_effect=lambda d: tse_rows(d) if d in DAYS else []),
            mock.patch.object(data, "fetch_tpex", side_effect=fake_tpex),
            mock.patch.object(data, "fetch_yahoo_otc", side_effect=fake_yahoo),
        ]
        df, _ = run(p, lambda: data.update(TODAY))
        assert tpex_days == [TODAY], tpex_days  # 櫃買中心只用來抓今天
        assert set(yahoo_days) == set(DAYS[:-1])  # 其他日子都用 Yahoo
        otc = df[df.market == "otc"]
        assert otc.date.nunique() == len(DAYS) and otc.close.nunique() == len(DAYS)
        print("回補：上櫃歷史走 Yahoo、今天走櫃買中心 OK")


def test_purge_bad_otc_and_refill():
    with tempfile.TemporaryDirectory() as tmp:
        # 模擬舊版抓錯的資料：上櫃每天都一樣
        rows = []
        for d in DAYS:
            rows += tse_rows(d)
            rows += [[d, "6488", "環球晶", "otc", 814, 820, 800, 814, 7652.7]]
        p = env(tmp)
        run(p, lambda: data.save(data._frame(rows)))
        p = env(tmp) + [
            mock.patch.object(data, "fetch_twse", side_effect=lambda d: []),
            mock.patch.object(data, "fetch_tpex", side_effect=AssertionError("不該呼叫")),
            mock.patch.object(data, "fetch_yahoo_otc", side_effect=yahoo_frame),
        ]
        df, _ = run(p, lambda: data.update(TODAY))
        otc = df[df.market == "otc"].sort_values("date")
        assert otc.close.nunique() == len(DAYS), otc.close.unique()
        assert otc.name.iloc[0] == "環球晶"
        print("錯誤的上櫃資料已刪除、用 Yahoo 補回 OK")


def test_today_tpex_duplicate_rejected():
    with tempfile.TemporaryDirectory() as tmp:
        rows = []
        for d in DAYS[:-1]:
            rows += tse_rows(d) + otc_rows(d)
        run(env(tmp), lambda: data.save(data._frame(rows)))
        stale = otc_rows(DAYS[-2])
        stale = [[TODAY] + r[1:] for r in stale]  # 櫃買中心回傳昨天的資料
        used = []
        p = env(tmp) + [
            mock.patch.object(data, "fetch_twse", side_effect=lambda d: tse_rows(d)),
            mock.patch.object(data, "fetch_tpex", return_value=stale),
            mock.patch.object(data, "fetch_yahoo_otc", side_effect=lambda n, ds: used.extend(ds) or yahoo_frame(n, ds)),
        ]
        df, _ = run(p, lambda: data.update(TODAY))
        assert used == [TODAY]
        last = df[(df.market == "otc") & (df.date == pd.Timestamp(TODAY))]
        assert float(last.close.iloc[0]) == 100 + TODAY.toordinal() % 1000
        print("今天的上櫃資料跟昨天一樣 → 改用 Yahoo OK")


def test_incremental_save():
    saves = []
    with tempfile.TemporaryDirectory() as tmp:
        real = data.save
        many = days_between(dt.date(2026, 1, 5), 65)
        p = env(tmp) + [
            mock.patch.object(data.config, "HISTORY_DAYS", 65),
            mock.patch.object(data, "fetch_twse", side_effect=lambda d: tse_rows(d) if d in many else []),
            mock.patch.object(data, "fetch_tpex", return_value=[]),
            mock.patch.object(data, "fetch_yahoo_otc", return_value=pd.DataFrame(columns=data.COLS)),
            mock.patch.object(data, "save", side_effect=lambda df: (saves.append(df.date.nunique()), real(df))),
        ]
        run(p, lambda: data.update(many[-1]))
    assert saves[:3] == [20, 40, 60], saves
    print("每 20 天存檔一次 OK", saves)


def test_yahoo_parser():
    idx = pd.to_datetime(["2026-06-01", "2026-06-02", "2026-06-03"])
    cols = pd.MultiIndex.from_product([["6488.TWO", "5347.TWO"], ["Open", "High", "Low", "Close", "Adj Close", "Volume"]])
    vals = np.array([[1, 2, 0.5, 1.5, 1.5, 2_000_000, 10, 11, 9, 10.5, 10.5, 0]] * 3, float)
    raw = pd.DataFrame(vals, index=idx, columns=cols)
    with mock.patch("yfinance.download", return_value=raw), mock.patch.object(data.time, "sleep"):
        out = data.fetch_yahoo_otc({"6488": "環球晶", "5347": "世界"}, {dt.date(2026, 6, 2), dt.date(2026, 6, 3)})
    assert len(out) == 2 and set(out.code) == {"6488"}  # 5347 量為 0 → 丟掉
    assert out.volume.iloc[0] == 2000 and out.name.iloc[0] == "環球晶"
    print("Yahoo 資料解析 OK")


def test_push_failure_still_saves():
    with tempfile.TemporaryDirectory() as d:
        rows = []
        for day in DAYS:
            rows += tse_rows(day)
        df = data._frame(rows)
        out = os.path.join(d, "docs", "candidates.json")
        fake = mock.Mock(status_code=401, text='{"message":"Authentication failed"}')
        with mock.patch.object(scan, "OUT", out), \
             mock.patch.object(scan.data, "update", return_value=(df, True)), \
             mock.patch.object(scan.data, "update_index", return_value=pd.DataFrame(columns=data.INDEX_COLS)), \
             mock.patch.object(scan.data, "update_chips", return_value=pd.DataFrame(columns=data.CHIPS_COLS)), \
             mock.patch.object(scan.data, "update_industry", return_value={}), \
             mock.patch.object(scan.data, "update_margin_hist", return_value=None), \
             mock.patch.object(scan.data, "update_exrights", return_value=pd.DataFrame(columns=data.EXRIGHTS_COLS)), \
             mock.patch.object(scan.config, "PUSH_EVENING", True), \
             mock.patch.dict(os.environ, {"LINE_CHANNEL_ACCESS_TOKEN": "x", "LINE_USER_ID": "U1"}), \
             mock.patch.object(line_push.requests, "post", return_value=fake), \
             mock.patch("sys.argv", ["scan.py"]):
            try:
                scan.main()
                raise AssertionError("應該要以錯誤結束")
            except SystemExit as e:
                assert e.code == 1
        assert json.load(open(out))["data_date"] == TODAY.isoformat()
        print("LINE 失敗：資料照樣存檔、並標示失敗 OK")


def test_save_precision_and_exrights():
    # save() 不再用 %.4g 截斷高價股精度
    with tempfile.TemporaryDirectory() as tmp:
        rows = [[TODAY, "2330", "台積電", "tse", 1025.5, 1035.5, 1020.0, 1030.5, 12345.678]]
        p = env(tmp)
        run(p, lambda: data.save(data._frame(rows)))
        loaded = run(p, data.load)
        assert float(loaded["close"].iloc[0]) == 1030.5 and float(loaded["open"].iloc[0]) == 1025.5
        assert abs(float(loaded["volume"].iloc[0]) - 12345.678) < 1e-6

    # TWSE / TPEX 除權息解析（含 id_kind 精確找「權/息」）
    fake_twse = {
        "stat": "OK",
        "fields": ["資料日期", "股票代號", "股票名稱", "除權息前收盤價", "除權息參考價", "權值+息值", "權/息"],
        "data": [["115年07月01日", "2330", "台積電", "1,000.00", "995.00", "5.0", "息"],
                 ["115年07月01日", "0050", "ETF", "100.00", "98.00", "2.0", "息"]],
    }
    fake_tpex = {
        "stat": "OK",
        "tables": [{
            "fields": ["除權息日期", "代號", "名稱", "除權息前收盤價", "除權息參考價", "權值", "息值", "權值+息值", "權/息"],
            "data": [["115/07/02", "6488", "環球晶", "400.00", "390.00", "0", "10", "10", "除息"]],
        }],
    }
    with mock.patch.object(data.requests, "get", return_value=mock.Mock(json=lambda: fake_twse)):
        r1 = data.fetch_exrights_twse(dt.date(2026, 7, 1), dt.date(2026, 7, 10))
    assert len(r1) == 1 and r1[0] == [dt.date(2026, 7, 1), "2330", "tse", 1000.0, 995.0, "息"], r1
    with mock.patch.object(data.requests, "get", return_value=mock.Mock(json=lambda: fake_tpex)):
        r2 = data.fetch_exrights_tpex(dt.date(2026, 7, 1), dt.date(2026, 7, 10))
    assert len(r2) == 1 and r2[0] == [dt.date(2026, 7, 2), "6488", "otc", 400.0, 390.0, "除息"], r2

    # apply_adjusted：上市正常除息；上櫃 Yahoo 已配股分割避免雙重除權；最新一日因子 = 1.0
    d1, d2, d3 = dt.date(2026, 6, 30), dt.date(2026, 7, 1), dt.date(2026, 7, 2)
    raw = data._frame([
        [d1, "2330", "台積電", "tse", 100.0, 102.0, 99.0, 100.0, 1000],
        [d2, "2330", "台積電", "tse", 95.0, 96.0, 94.0, 95.0, 1000],
        [d3, "2330", "台積電", "tse", 95.0, 97.0, 95.0, 96.0, 1000],
        # 上櫃股票 Yahoo 歷史：官方前收 100、除權息參考價 49（配股 1:1＋配息 2），Yahoo 已先把 d1 除權成 50
        [d1, "6488", "環球晶", "otc", 50.0, 51.0, 49.5, 50.0, 500],
        [d2, "6488", "環球晶", "otc", 49.0, 50.0, 48.5, 49.0, 500],
        [d3, "6488", "環球晶", "otc", 49.0, 50.5, 49.0, 50.0, 500],
    ])
    exr = pd.DataFrame([
        [pd.Timestamp(d2), "2330", "tse", 100.0, 95.0, "息"],
        [pd.Timestamp(d2), "6488", "otc", 100.0, 49.0, "除權息"],
    ], columns=data.EXRIGHTS_COLS)
    adj = data.apply_adjusted(raw, exr)
    t_sub = adj[adj["code"] == "2330"].sort_values("date")["close"].tolist()
    o_sub = adj[adj["code"] == "6488"].sort_values("date")["close"].tolist()
    assert t_sub == [95.0, 95.0, 96.0], t_sub        # 上市 d1 還原為 95，最新日維持 96
    assert o_sub == [49.0, 49.0, 50.0], o_sub        # 上櫃只乘 49/50=0.98，不雙重除權，最新日維持 50
    print("save() 精度與除權息還原 OK")


def test_vix_and_full_market_maint():
    # _margin_all_lots 與 fetch_twse_close_all 均須納入 ETF，確保全市場融資維持率準確
    fields = ["代號", "名稱", "買進", "賣出", "現金償還", "前日餘額", "今日餘額"]
    rows = [["0050", "元大台灣50", "0", "0", "0", "100", "1,000"], ["2330", "台積電", "0", "0", "0", "50", "500"]]
    lots = data._margin_all_lots(fields, rows)
    assert lots["0050"][1] == 1000.0 and lots["2330"][1] == 500.0, lots

    fake_idx = {"stat": "OK", "tables": [{"fields": ["證券代號", "收盤價"],
                                          "data": [["0050", "180.00"], ["2330", "1,000.00"]]}]}
    with mock.patch.object(data.requests, "get", return_value=mock.Mock(json=lambda: fake_idx)):
        cl = data.fetch_twse_close_all(dt.date(2026, 12, 4))
    assert cl == {"0050": 180.0, "2330": 1000.0}, cl

    # 期交所台指 VIX 月檔／單日檔解析
    fake_vix_m = "日期 時間 指數\n20261203\t13450000\t\t\t39.95\t\t39.90\n20261204\t13450000\t\t\t42.77\t\t42.76\n"
    with mock.patch.object(data.requests, "get", return_value=mock.Mock(status_code=200, text=fake_vix_m)):
        vm = data.fetch_vix_month(dt.date(2026, 12, 1))
    assert vm == {dt.date(2026, 12, 3): 39.95, dt.date(2026, 12, 4): 42.77}, vm

    fake_vix_d = "20261204\t13444500\t\t42.74\n20261204\t13450000\t\t42.77\n20261204\tLast 1 min AVG\t\t42.76\n"
    with mock.patch.object(data.requests, "get", return_value=mock.Mock(status_code=200, text=fake_vix_d)):
        vd = data.fetch_vix_day(dt.date(2026, 12, 4))
    assert vd == 42.77, vd
    print("全市場融資維持率（含 ETF）與台指 VIX 解析 OK")


def test_backtest_sheet_export():
    import backtest as B
    import holdings
    import journal

    trades = [
        {"code": "2330", "name": "台積電", "market": "twse", "side": "long", "key": "L2", "title": "突破盤整",
         "mode": "長", "score": 80, "rs": 85, "signal_date": "2026-01-05", "entry_date": "2026-01-06",
         "exit_date": "2026-01-20", "entry_px": 100.0, "exit_px": 120.0, "stop": 95.0, "stop_method": "型態停損",
         "hold_days": 10, "gross_ret": 0.20, "net_ret": 0.20 - 0.0044, "reason": "跌破月線",
         "mkt_maint": 170.5, "mkt_vix": 22.1},
        {"code": "2317", "name": "鴻海", "market": "twse", "side": "short", "key": "S2", "title": "跌破盤整",
         "mode": "短", "score": 70, "rs": 30, "signal_date": "2026-02-02", "entry_date": "2026-02-03",
         "exit_date": "2026-02-10", "entry_px": 100.0, "exit_px": 105.0, "stop": 105.0, "stop_method": "型態停損",
         "hold_days": 5, "gross_ret": -0.05, "net_ret": -0.05 - 0.0044, "reason": "碰停損",
         "mkt_maint": 165.0, "mkt_vix": 25.0},
        {"code": "6190", "name": "萬泰科", "market": "otc", "side": "long", "key": "L2", "title": "突破盤整",
         "mode": "長", "score": 75, "rs": 78, "signal_date": "2026-02-09", "entry_date": "2026-02-10",
         "exit_date": "2026-02-12", "entry_px": 50.0, "exit_px": 51.0, "stop": 47.5, "stop_method": "型態停損",
         "hold_days": 2, "gross_ret": 0.02, "net_ret": 0.02 - 0.0044, "reason": "回測結束",
         "mkt_maint": 169.0, "mkt_vix": 30.0},
    ]
    all_dates = ["2026-01-05", "2026-01-06", "2026-01-20", "2026-02-02", "2026-02-03", "2026-02-10", "2026-02-12"]
    log_rows, stat_rows = B.build_sheet_payloads(trades, all_dates, cost=0.0044)
    assert len(log_rows) == 3
    assert log_rows[0]["勝負"] == "賺" and log_rows[0]["淨報酬%"] == 19.56 and log_rows[0]["市場"] == "上市"
    assert log_rows[1]["勝負"] == "賠" and log_rows[1]["多空"] == "空"
    assert log_rows[2]["勝負"] == "持有中" and log_rows[2]["出場日"] == "" and log_rows[2]["市場"] == "上櫃"
    # 驗證公式欄位對齊（F=多空, G=型態, S=淨報酬%, T=勝負）與白話統計欄位
    assert stat_rows[0]["區塊"] == "整體表現" and stat_rows[0]["項目"] == "全部交易合計"
    assert "'新版回測紀錄'!T2:T" in stat_rows[0]["賺幾次"]
    assert stat_rows[1]["項目"].startswith("做多合計") and "'新版回測紀錄'!F2:F,\"多\"" in stat_rows[1]["賺幾次"]
    assert any("L2" in r["項目"] and "'新版回測紀錄'!G2:G,\"L2\"" in r["賺幾次"] for r in stat_rows)
    assert any(r["區塊"] == "30萬實戰" and "30萬 →" in r["白話解讀"] for r in stat_rows)

    posted = []
    with mock.patch.object(holdings, "_cfg", return_value=("https://example.invalid", "sec")), \
         mock.patch.object(journal, "_post", side_effect=lambda body: posted.append(body) or {"ok": True}):
        B.export_to_sheet(trades, all_dates, cost=0.0044)
    # 兩個月份（2026-01, 2026-02）+ 一張白話統計分頁 = 3 次呼叫
    assert len(posted) == 3
    assert [p["sheet"] for p in posted] == [B.SHEET_LOG_NAME, B.SHEET_LOG_NAME, B.SHEET_STAT_NAME]
    assert [p["match"] for p in posted[:2]] == [{"月份": "2026-01"}, {"月份": "2026-02"}]
    assert posted[2]["match"] == {"版本": "方案B+F4"}
    print("回測試算表匯出格式與公式 OK")


def test_short_cover_and_availability():
    import scan

    ref = dt.date(2026, 12, 4)
    # 證交所 BFI84U rwd 格式（含停券中、近期、過期）
    twse_rwd = {
        "stat": "OK",
        "data": [
            ["2330", "台積電", "115.12.02", "115.12.07", "除息"],
            ["2630", "亞航", "115.12.12", "115.12.17", "股東會"],
            ["1101", "台泥", "115.11.20", "115.11.25", "除權息"],  # 已過期
        ],
    }
    c_twse = data.parse_short_cover_twse(twse_rwd, ref)
    assert "1101" not in c_twse
    assert c_twse["2330"]["active"] is True and c_twse["2330"]["cover_date"] == "2026-12-02"
    assert c_twse["2630"]["active"] is False and c_twse["2630"]["days_left"] == 8

    # 證交所 OpenAPI 7 碼民國日＋櫃買中心 tpex_margin_trading_term
    c_open = data.parse_short_cover_twse(
        [{"Code": "2317", "StartDate": "1151210", "EndDate": "1151215", "Reason": "除息"}], ref
    )
    assert c_open["2317"]["cover_date"] == "2026-12-10" and c_open["2317"]["days_left"] == 6
    c_tpex = data.parse_short_cover_tpex(
        [{"SecuritiesCompanyCode": "6190", "ShortSaleSuspensionStartDate": "1151215",
          "ShortSaleSuspensionEndDate": "1151218", "Reason": ""}], ref
    )
    assert c_tpex["6190"]["cover_date"] == "2026-12-15" and c_tpex["6190"]["reason"] == "停券回補"

    # chips_summary 應帶出融資／融券餘額、可空參考餘額、券資比
    chips_df = pd.DataFrame([
        {"date": "2026-12-03", "code": "2630", "foreign": -10, "trust": 0, "dealer": 0, "total": -10,
         "margin": 80.0, "short": 50.0, "short_ok": 1},
        {"date": "2026-12-04", "code": "2630", "foreign": -20, "trust": 0, "dealer": 0, "total": -20,
         "margin": 80.0, "short": 55.0, "short_ok": 1},
    ])
    cs = data.chips_summary(chips_df)["2630"]
    assert cs["margin_bal"] == 80 and cs["short_bal"] == 55 and cs["short_avail"] == 25
    assert cs["short_ratio"] == 68.8

    # 空方候選股保留在名單、附帶紅字警語；晚間訊息不重複大盤融資段
    warns = scan.short_warnings(cs, c_twse["2630"])
    assert any("12/12 強制回補" in w for w in warns) and any("可空餘額僅 25 張" in w for w in warns)
    ev = {"level": "續抱", "text": "沒有碰到停損，續抱", "notes": []}
    ev2 = scan._apply_cover_to_advice(ev, {"cover_date": "2026-12-06", "end_date": "2026-12-10",
                                           "reason": "除息", "days_left": 2, "active": False})
    assert ev2["level"] == "出場" and "強制回補倒數 2 天" in ev2["text"]

    msg = scan.message(
        {"long": [], "short": [], "confirmed": []},
        {"close": 40963.46, "chg_pct": -2.57, "label": "空頭確認", "capital": "4 成",
         "allow_long": True, "allow_short": False,
         "margin": {"amt": 4369.81, "chg5": 68.1, "hot": False, "maint": 169.67, "vix": 42.77,
                    "washout": "清洗充分", "verdict": "做多偏有利", "level": "good", "date": "2026-12-04"}},
        dt.date(2026, 12, 4),
    )
    assert "維持率 169.7%" not in msg  # 晚間不推融資維持率（整合於隔天 13:00）
    print("停券預告表、券源餘額與警語 OK")


if __name__ == "__main__":
    test_yahoo_parser()
    test_backfill_uses_yahoo_for_otc_history()
    test_purge_bad_otc_and_refill()
    test_today_tpex_duplicate_rejected()
    test_incremental_save()
    test_push_failure_still_saves()
    test_save_precision_and_exrights()
    test_vix_and_full_market_maint()
    test_backtest_sheet_export()
    test_short_cover_and_availability()
    print("\n穩定性測試通過 ✅")


def test_share_push():
    import line_push
    calls = []
    d_calls = []

    def fake(url, headers=None, json=None, timeout=30):
        if "discord.invalid" in url:
            d_calls.append(json["content"])
            return mock.Mock(status_code=204, text="")
        calls.append(json["to"])
        return mock.Mock(status_code=200, text="")

    env = {"LINE_CHANNEL_ACCESS_TOKEN": "t", "LINE_USER_ID": "Uowner", "LINE_SHARE_IDS": "Ufriend, Uowner",
           "DISCORD_WEBHOOK_URL": "https://discord.invalid/api/webhooks/1/x"}
    with mock.patch.dict(os.environ, env), mock.patch.object(line_push.requests, "post", side_effect=fake):
        # 私人訊息（share=False）：只推 LINE 給自己，不發 Discord
        assert line_push.push("private") and calls == ["Uowner"] and d_calls == []
        calls.clear()
        # 13:00 確認通知（share=True）：同步推 LINE 給朋友 + 發 Discord
        assert line_push.push("public", share=True) and calls == ["Uowner", "Ufriend"] and d_calls == ["public"]
        calls.clear()
        d_calls.clear()
        # 預覽（share=False, discord=True）：LINE 只推自己 + 同步測試 Discord
        long_msg = "\n".join(f"line-{i:03d}-" + "x" * 40 for i in range(60))
        assert line_push.push(long_msg, share=False, discord=True) and calls == ["Uowner"] and len(d_calls) >= 2
        assert all(len(c) <= line_push.DISCORD_MAX_LEN for c in d_calls)
    print("推播給朋友與 Discord 同步（含長文分段、私人不進 Discord）OK")


test_share_push()
