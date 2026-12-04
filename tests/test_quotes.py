"""即時報價的重試、備援、失敗通知。執行：python -m tests.test_quotes"""
import datetime as dt
import json
import os
import tempfile
from unittest import mock

import numpy as np
import pandas as pd

import check

Q = {"price": 100.0, "open": 99, "high": 101, "low": 98, "prev": 99, "vol": 500, "date": "20261204", "time": "10:55:00"}


def test_retry_then_ok():
    calls = []

    def flaky(stocks):
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError("Connection reset by peer")
        return {"2330": Q}

    with mock.patch.object(check, "_fetch_mis_once", side_effect=flaky), mock.patch.object(check.time, "sleep"):
        got, src = check.fetch_quotes([("2330", "tse")])
    assert src == "證交所" and len(calls) == 3 and got["2330"]["price"] == 100
    print("證交所被切斷 2 次、第 3 次成功 OK")


def test_fallback_yahoo():
    with mock.patch.object(check, "_fetch_mis_once", side_effect=ConnectionError("reset")), \
         mock.patch.object(check, "_fetch_yahoo", return_value={"2330": dict(Q, src="yahoo")}), \
         mock.patch.object(check.time, "sleep"):
        got, src = check.fetch_quotes([("2330", "tse")])
    assert src == "Yahoo" and got["2330"]["price"] == 100
    print("證交所一直失敗 → 改用 Yahoo OK")


def test_yahoo_parser():
    # 兩天的 1 分鐘 K：昨天收 99，今天 09:00 開 100、最高 105、最低 98、最後 103
    y = pd.date_range("2026-12-03 09:00", periods=3, freq="min", tz="Asia/Taipei")
    t = pd.date_range("2026-12-04 09:00", periods=4, freq="min", tz="Asia/Taipei")
    idx = y.append(t).tz_convert("UTC")
    one = pd.DataFrame({"Open": [98, 98, 99, 100, 101, 102, 103], "High": [99, 99, 99, 101, 105, 103, 104],
                        "Low": [97, 97, 98, 99, 100, 98, 102], "Close": [98, 99, 99, 101, 104, 102, 103],
                        "Adj Close": [0] * 7, "Volume": [1000] * 7}, index=idx, dtype=float)
    raw = pd.concat({"2330.TW": one, "^TWII": one, "6488.TWO": one.assign(Close=np.nan)}, axis=1)
    with mock.patch("yfinance.download", return_value=raw) as dl:
        got = check._fetch_yahoo([("2330", "tse"), ("t00", "tse"), ("6488", "otc")])
    assert set(dl.call_args[0][0]) == {"2330.TW", "^TWII", "6488.TWO"}
    q = got["2330"]
    assert (q["open"], q["high"], q["low"], q["price"], q["prev"]) == (100, 105, 98, 103, 99), q
    assert q["vol"] == 4 and q["date"] == "20261204" and "t00" in got and "6488" not in got
    print("Yahoo 1 分鐘 K → 今天開高低收量 OK")


def test_both_fail_notifies_once():
    with tempfile.TemporaryDirectory() as d:
        with open(os.path.join(d, "candidates.json"), "w", encoding="utf-8") as f:
            json.dump({"data_date": "2026-12-03", "market": {}, "long": [], "short": []}, f)
        sent = []
        for _ in range(2):
            with mock.patch.object(check, "DOCS", d), \
                 mock.patch.object(check, "fetch_quotes", return_value=({}, "")), \
                 mock.patch.object(check.holdings, "fetch", return_value=None), \
                 mock.patch.object(check.line_push, "push", side_effect=lambda t, share=False: sent.append((t, share)) or True), \
                 mock.patch.object(check.dt, "datetime", wraps=dt.datetime) as m, \
                 mock.patch("sys.argv", ["check.py"]):
                m.now.return_value = dt.datetime(2026, 12, 4, 10, 55, tzinfo=check.TW)
                try:
                    check.main()
                    raise AssertionError("應該以錯誤結束")
                except SystemExit as e:
                    assert e.code == 1
        assert len(sent) == 1 and "失敗" in sent[0][0] and sent[0][1] is False, sent
        c = json.load(open(os.path.join(d, "checks.json")))
        assert c["failed"] == ["預警"] and not c["runs"]  # 沒記成功，備援排程還能再跑
    print("兩邊都失敗：只通知你一次、不擋備援排程 OK")


if __name__ == "__main__":
    test_retry_then_ok()
    test_fallback_yahoo()
    test_yahoo_parser()
    test_both_fail_notifies_once()
    print("\n報價測試通過 ✅")
