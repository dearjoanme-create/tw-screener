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


if __name__ == "__main__":
    test_yahoo_parser()
    test_backfill_uses_yahoo_for_otc_history()
    test_purge_bad_otc_and_refill()
    test_today_tpex_duplicate_rejected()
    test_incremental_save()
    test_push_failure_still_saves()
    test_save_precision_and_exrights()
    test_vix_and_full_market_maint()
    print("\n穩定性測試通過 ✅")


def test_share_push():
    import line_push
    calls = []
    fake = lambda url, headers, json, timeout: calls.append(json["to"]) or mock.Mock(status_code=200)  # noqa: E731
    env = {"LINE_CHANNEL_ACCESS_TOKEN": "t", "LINE_USER_ID": "Uowner", "LINE_SHARE_IDS": "Ufriend, Uowner"}
    with mock.patch.dict(os.environ, env), mock.patch.object(line_push.requests, "post", side_effect=fake):
        assert line_push.push("hi") and calls == ["Uowner"]
        calls.clear()
        assert line_push.push("hi", share=True) and calls == ["Uowner", "Ufriend"]
    print("推播給朋友 OK")


test_share_push()
