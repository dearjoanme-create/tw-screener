"""抓取上市（證交所）＋上櫃（櫃買中心）全市場日行情，並存成歷史資料檔。"""
import datetime as dt
import os
import re
import time

import pandas as pd
import requests

import config

DATA_FILE = os.path.join(os.path.dirname(__file__), "data", "prices.csv.gz")
HEADERS = {"User-Agent": "Mozilla/5.0 (tw-screener)"}
SLEEP = 3.5  # 證交所有流量限制，太快會被暫時封鎖 IP
TPEX_TIMEOUT = 20    # 櫃買中心每次連線最多等幾秒
SAVE_EVERY = 20      # 回補時每抓幾天就存檔一次
YAHOO_BATCH = 100    # Yahoo 每批抓幾檔

COLS = ["date", "code", "name", "market", "open", "high", "low", "close", "volume"]


def _num(s):
    s = str(s).replace(",", "").strip()
    if s in ("", "--", "---", "----", "X", "除權息", "除權", "除息"):
        return None
    s = re.sub(r"[^0-9.\-]", "", s)
    try:
        return float(s)
    except ValueError:
        return None


def _find_col(fields, *keywords, exclude=()):
    """在欄位名稱中找出包含關鍵字的那一欄，回傳索引。"""
    for i, f in enumerate(fields):
        f = str(f).replace(" ", "")
        if any(k in f for k in keywords) and not any(x in f for x in exclude):
            return i
    return None


def _is_common_stock(code):
    # 4 碼數字、不是 00 開頭（ETF）→ 一般股票
    return bool(re.fullmatch(r"[1-9]\d{3}", code))


def _rows_from_table(fields, data, day, market):
    ic = _find_col(fields, "證券代號", "代號")
    iname = _find_col(fields, "證券名稱", "名稱")
    io = _find_col(fields, "開盤")
    ih = _find_col(fields, "最高")
    il = _find_col(fields, "最低")
    iclose = _find_col(fields, "收盤")
    iv = _find_col(fields, "成交股數")
    if None in (ic, iname, io, ih, il, iclose, iv):
        return []
    rows = []
    for r in data:
        code = str(r[ic]).strip()
        if not _is_common_stock(code):
            continue
        o, h, l, c, v = (_num(r[i]) for i in (io, ih, il, iclose, iv))
        if None in (o, h, l, c) or not v:
            continue  # 當天沒成交
        rows.append([day, code, str(r[iname]).strip(), market, o, h, l, c, v / 1000.0])
    return rows


def fetch_twse(day: dt.date):
    """上市：證交所每日收盤行情（全部，不含權證/牛熊證）。"""
    url = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
    params = {"date": day.strftime("%Y%m%d"), "type": "ALLBUT0999", "response": "json"}
    j = requests.get(url, params=params, headers=HEADERS, timeout=30).json()
    if j.get("stat") != "OK":
        return []
    tables = j.get("tables") or []
    # 舊格式相容：fields9 / data9
    if not tables and "fields9" in j:
        tables = [{"fields": j["fields9"], "data": j["data9"]}]
    for t in tables:
        fields = t.get("fields") or []
        if _find_col(fields, "證券代號") is not None and _find_col(fields, "收盤") is not None:
            return _rows_from_table(fields, t.get("data") or [], day, "tse")
    return []


def _tpex_new(day, method):
    url = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQ"
    params = {"date": day.strftime("%Y/%m/%d"), "type": "EW", "response": "json"}
    if method == "post":
        r = requests.post(url, data=params, headers=HEADERS, timeout=TPEX_TIMEOUT)
    else:
        r = requests.get(url, params=params, headers=HEADERS, timeout=TPEX_TIMEOUT)
    j = r.json()
    for t in j.get("tables") or []:
        fields = t.get("fields") or []
        if _find_col(fields, "代號") is not None and _find_col(fields, "收盤") is not None:
            return _rows_from_table(fields, t.get("data") or [], day, "otc")
    return []


def _tpex_old(day):
    roc = f"{day.year - 1911}/{day.month:02d}/{day.day:02d}"
    url = "https://www.tpex.org.tw/web/stock/aftertrading/daily_close_quotes/stk_quote_result.php"
    j = requests.get(url, params={"l": "zh-tw", "d": roc, "se": "EW"}, headers=HEADERS, timeout=TPEX_TIMEOUT).json()
    data = j.get("aaData") or []
    if not data and j.get("tables"):
        t = j["tables"][0]
        return _rows_from_table(t.get("fields") or [], t.get("data") or [], day, "otc")
    # 舊版固定欄位：代號,名稱,收盤,漲跌,開盤,最高,最低,均價,成交股數,...
    fields = ["代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價", "成交股數"]
    return _rows_from_table(fields, [r[:9] for r in data], day, "otc")


def fetch_tpex(day: dt.date, tries=3):
    """上櫃：櫃買中心每日收盤行情。新版（POST/GET）、舊版輪流試，最多 tries 輪。"""
    errors = []
    for attempt in range(tries):
        for name, fn in (("新版POST", lambda: _tpex_new(day, "post")),
                         ("舊版", lambda: _tpex_old(day)),
                         ("新版GET", lambda: _tpex_new(day, "get"))):
            try:
                rows = fn()
                if rows:
                    return rows
                errors.append(f"{name}:無資料")
            except Exception as e:  # noqa: BLE001
                errors.append(f"{name}:{type(e).__name__}")
            time.sleep(2)
        if attempt + 1 < tries:
            time.sleep(SLEEP * (attempt + 2))  # 越失敗等越久
    print(f"{day} 上櫃資料抓取失敗（{', '.join(errors[-3:])}），下次執行會再補抓")
    return []


def fetch_day(day: dt.date, otc_tries=3, skip_otc=False):
    """抓某一天上市＋上櫃。回傳 DataFrame；休市回傳空表。"""
    rows = fetch_twse(day)
    time.sleep(SLEEP)
    if not rows:  # 上市沒資料 = 休市，上櫃就不用抓了
        return pd.DataFrame(columns=COLS)
    if not skip_otc:
        rows += fetch_tpex(day, tries=otc_tries)
        time.sleep(SLEEP)
    return _frame(rows)


def _frame(rows):
    df = pd.DataFrame(rows, columns=COLS)
    df["date"] = pd.to_datetime(df["date"])
    return df


def _otc_sig(rows_or_df):
    """一天上櫃資料的「指紋」：用來發現櫃買中心回傳的其實是別天的資料。"""
    if isinstance(rows_or_df, pd.DataFrame):
        t = rows_or_df[["code", "close", "volume"]].itertuples(index=False, name=None)
    else:
        t = ((r[1], r[7], r[8]) for r in rows_or_df)
    return hash(tuple(sorted((c, round(float(p), 2), round(float(v), 1)) for c, p, v in t)))


def purge_bad_otc(df):
    """刪掉『每天都一樣』的上櫃資料（舊版程式抓錯的），之後會改用 Yahoo 補回正確的。"""
    otc = df[df["market"] == "otc"]
    if otc.empty:
        return df
    sigs = otc.groupby("date").apply(_otc_sig)
    dup_dates = set(sigs[sigs.duplicated(keep=False)].index)
    if dup_dates:
        print(f"發現 {len(dup_dates)} 天的上櫃資料重複（日期錯誤），先刪除，稍後用 Yahoo 補正確資料")
        df = df[~((df["market"] == "otc") & (df["date"].isin(dup_dates)))]
    return df


def fetch_yahoo_otc(codes_names, days):
    """用 Yahoo 抓上櫃股票在指定日期的日K。codes_names: {代號: 名稱}，days: 日期集合"""
    import yfinance as yf

    if not codes_names or not days:
        return pd.DataFrame(columns=COLS)
    start = min(days) - dt.timedelta(days=3)
    end = max(days) + dt.timedelta(days=1)
    codes = sorted(codes_names)
    out = []
    for i in range(0, len(codes), YAHOO_BATCH):
        batch = codes[i:i + YAHOO_BATCH]
        tickers = [f"{c}.TWO" for c in batch]
        try:
            raw = yf.download(tickers, start=start.isoformat(), end=end.isoformat(), interval="1d",
                              group_by="ticker", auto_adjust=False, threads=True, progress=False)
        except Exception as e:  # noqa: BLE001
            print(f"Yahoo 第 {i // YAHOO_BATCH + 1} 批失敗：{e}")
            time.sleep(10)
            continue
        if raw is None or raw.empty:
            continue
        for c, t in zip(batch, tickers):
            try:
                sub = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
            except KeyError:
                continue
            sub = sub.dropna(subset=["Open", "High", "Low", "Close"])
            sub = sub[sub["Volume"] > 0]
            for ts, r in sub.iterrows():
                d = pd.Timestamp(ts).date()
                if d in days:
                    out.append([d, c, codes_names[c], "otc", float(r["Open"]), float(r["High"]),
                                float(r["Low"]), float(r["Close"]), float(r["Volume"]) / 1000.0])
        print(f"Yahoo 上櫃 {min(i + YAHOO_BATCH, len(codes))}/{len(codes)} 檔")
        time.sleep(2)
    return _frame(out) if out else pd.DataFrame(columns=COLS)


# ------------------------------------------------------------------
# 籌碼：三大法人買賣超、融資融券餘額、可不可以融券（第 2 階段）
# 每天存一份到 data/chips.csv，保留最近 CHIPS_DAYS 個交易日
# ------------------------------------------------------------------
CHIPS_FILE = os.path.join(os.path.dirname(__file__), "data", "chips.csv")
CHIPS_COLS = ["date", "code", "foreign", "trust", "dealer", "total", "margin", "short", "short_ok"]
CHIPS_DAYS = 20
STOP_SHORT_MARKS = ("X", "停券", "停止融券")  # 證交所註記：O 停止融資、X 停止融券


def _col_all(fields, must, exclude=()):
    """欄位名稱同時包含 must 裡全部關鍵字的第一欄。"""
    for i, f in enumerate(fields):
        f = str(f).replace(" ", "")
        if all(k in f for k in must) and not any(x in f for x in exclude):
            return i
    return None


def _cols_named(fields, word):
    return [i for i, f in enumerate(fields) if word in str(f).replace(" ", "")]


def _margin_table(fields, data):
    """融資融券餘額表 → {代號: (可不可以融券, 融資餘額張, 融券餘額張)}。
    不在表裡＝不是信用交易標的；融券限額是 0 或註記停止融券＝不能融券。"""
    ic = _find_col(fields, "代號")
    if ic is None:
        return {}
    names = [str(f).replace(" ", "") for f in fields]
    lim = [i for i, f in enumerate(names) if "券限額" in f]
    if not lim:  # 證交所：融資、融券各有一欄「次一營業日限額」，第二個是融券
        lim = [i for i, f in enumerate(names) if "限額" in f][1:2]
    bal = _cols_named(fields, "今日餘額")  # 證交所：第一個融資、第二個融券
    m_col = bal[0] if bal else _col_all(fields, ["資餘額"], exclude=("前",))
    s_col = bal[1] if len(bal) > 1 else _col_all(fields, ["券餘額"], exclude=("前",))
    note = _find_col(fields, "註記", "備註")
    out = {}
    for r in data:
        code = str(r[ic]).strip()
        if not _is_common_stock(code):
            continue
        ok = True
        if lim and len(r) > lim[0]:
            v = _num(r[lim[0]])
            if v is not None and v <= 0:
                ok = False
        if note is not None and len(r) > note and any(m in str(r[note]) for m in STOP_SHORT_MARKS):
            ok = False
        mb = _num(r[m_col]) if m_col is not None and len(r) > m_col else None
        sb = _num(r[s_col]) if s_col is not None and len(r) > s_col else None
        out[code] = (ok, mb, sb)
    return out


def fetch_margin_twse(day: dt.date):
    url = "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN"
    params = {"date": day.strftime("%Y%m%d"), "selectType": "ALL", "response": "json"}
    j = requests.get(url, params=params, headers=HEADERS, timeout=30).json()
    if j.get("stat") not in (None, "OK"):
        return {}
    for t in j.get("tables") or [{"fields": j.get("fields"), "data": j.get("data")}]:
        fields = t.get("fields") or []
        if _find_col(fields, "代號") is not None and len(t.get("data") or []) > 50:
            return _margin_table(fields, t["data"])
    return {}


TPEX_MARGIN_OLD = ["代號", "名稱", "前資餘額", "資買", "資賣", "現償", "資餘額", "資屬證金", "資使用率", "資限額",
                   "前券餘額", "券賣", "券買", "券償", "券餘額", "券屬證金", "券使用率", "券限額", "資券相抵", "備註"]


def fetch_margin_tpex(day: dt.date):
    tries = [
        ("https://www.tpex.org.tw/www/zh-tw/margin/balance",
         {"date": day.strftime("%Y/%m/%d"), "response": "json"}),
        ("https://www.tpex.org.tw/web/stock/margin_trading/margin_balance/margin_bal_result.php",
         {"l": "zh-tw", "o": "json", "d": f"{day.year - 1911}/{day.month:02d}/{day.day:02d}"}),
    ]
    for url, params in tries:
        try:
            j = requests.get(url, params=params, headers=HEADERS, timeout=TPEX_TIMEOUT).json()
        except Exception:  # noqa: BLE001
            continue
        for t in j.get("tables") or []:
            fields = t.get("fields") or []
            if _find_col(fields, "代號") is not None and len(t.get("data") or []) > 50:
                return _margin_table(fields, t["data"])
        data = j.get("aaData") or []
        if len(data) > 50:
            return _margin_table(TPEX_MARGIN_OLD, data)
        time.sleep(2)
    return {}


def _insti_table(fields, data):
    """三大法人買賣超表 → {代號: (外資, 投信, 自營商, 合計)}，單位：張。"""
    ic = _find_col(fields, "代號")
    cf = _col_all(fields, ["外", "買賣超"])
    ct = _col_all(fields, ["投信", "買賣超"])
    cd = _col_all(fields, ["自營商", "買賣超"], exclude=("外",))
    ca = _col_all(fields, ["三大法人", "買賣超"])
    if ic is None or ca is None:
        return {}
    out = {}
    for r in data:
        code = str(r[ic]).strip()
        if not _is_common_stock(code):
            continue
        vals = [(_num(r[i]) or 0) / 1000 if i is not None and len(r) > i else 0 for i in (cf, ct, cd, ca)]
        out[code] = tuple(round(x, 1) for x in vals)
    return out


def fetch_insti_twse(day: dt.date):
    url = "https://www.twse.com.tw/rwd/zh/fund/T86"
    params = {"date": day.strftime("%Y%m%d"), "selectType": "ALLBUT0999", "response": "json"}
    j = requests.get(url, params=params, headers=HEADERS, timeout=30).json()
    if j.get("stat") not in (None, "OK"):
        return {}
    for t in [{"fields": j.get("fields"), "data": j.get("data")}] + (j.get("tables") or []):
        if t.get("fields") and len(t.get("data") or []) > 50:
            got = _insti_table(t["fields"], t["data"])
            if got:
                return got
    return {}


def fetch_insti_tpex(day: dt.date):
    tries = [
        ("https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade",
         {"type": "Daily", "sect": "EW", "date": day.strftime("%Y/%m/%d"), "response": "json"}),
        ("https://www.tpex.org.tw/web/stock/3insti/daily_trade/3itrade_hedge_result.php",
         {"l": "zh-tw", "o": "json", "se": "EW", "t": "D", "d": f"{day.year - 1911}/{day.month:02d}/{day.day:02d}"}),
    ]
    for url, params in tries:
        try:
            j = requests.get(url, params=params, headers=HEADERS, timeout=TPEX_TIMEOUT).json()
        except Exception:  # noqa: BLE001
            continue
        for t in j.get("tables") or []:
            if t.get("fields") and len(t.get("data") or []) > 50:
                got = _insti_table(t["fields"], t["data"])
                if got:
                    return got
        data = j.get("aaData") or []
        if len(data) > 50 and len(data[0]) >= 24:
            # 舊版固定欄位：10 外資及陸資合計淨買、13 投信淨買、22 自營商合計淨買、23 三大法人合計
            out = {}
            for r in data:
                code = str(r[0]).strip()
                if _is_common_stock(code):
                    out[code] = tuple(round((_num(r[i]) or 0) / 1000, 1) for i in (10, 13, 22, 23))
            return out
        time.sleep(2)
    return {}


def load_chips():
    if os.path.exists(CHIPS_FILE):
        df = pd.read_csv(CHIPS_FILE, dtype={"code": str}, parse_dates=["date"])
        return df
    return pd.DataFrame(columns=CHIPS_COLS)


def update_chips(trade_dates, max_new=6):
    """補抓最近幾個交易日的籌碼（第一次會補 max_new 天，之後每天 1 天）。
    trade_dates：價格資料裡的交易日（由舊到新）。抓不到的部分留空，不影響選股。"""
    old = load_chips()
    # 融資融券表（證交所）抓到過的日子才算完成；晚上還沒公布的日子，下次執行會重抓
    have = set(old.loc[old["code"] == "__tse__", "date"].dt.date) if len(old) else set()
    want = [d for d in list(trade_dates)[-CHIPS_DAYS:] if d not in have][-max_new:]
    rows = []
    for d in want:
        parts = {}
        for name, fn in (("ti", fetch_insti_twse), ("oi", fetch_insti_tpex),
                         ("tm", fetch_margin_twse), ("om", fetch_margin_tpex)):
            try:
                parts[name] = fn(d)
            except Exception as e:  # noqa: BLE001
                print(f"{d} 籌碼 {name} 抓取失敗：{type(e).__name__}")
                parts[name] = {}
            time.sleep(SLEEP)
        insti = {**parts["ti"], **parts["oi"]}
        marg = {**parts["tm"], **parts["om"]}
        if not insti and not marg:
            print(f"{d} 籌碼資料還沒公布或抓不到，下次再補")
            continue
        for code in set(insti) | set(marg):
            f, t, de, tot = insti.get(code, (None,) * 4)
            ok, mb, sb = marg.get(code, (None, None, None))
            rows.append([pd.Timestamp(d), code, f, t, de, tot, mb, sb,
                         None if ok is None else int(ok)])
        # 有抓到融資融券表的市場，表上沒有的股票＝不是信用交易標的
        for mk, tab in (("tse", parts["tm"]), ("otc", parts["om"])):
            if tab:
                rows.append([pd.Timestamp(d), f"__{mk}__", None, None, None, None, None, None, 1])
    new = pd.DataFrame(rows, columns=CHIPS_COLS)
    df = pd.concat([old, new], ignore_index=True) if len(old) else new
    if not len(df):
        return df
    df = df.drop_duplicates(["date", "code"], keep="last")
    keep = sorted(df["date"].unique())[-CHIPS_DAYS:]
    df = df[df["date"].isin(keep)].sort_values(["date", "code"])
    os.makedirs(os.path.dirname(CHIPS_FILE), exist_ok=True)
    df.to_csv(CHIPS_FILE, index=False)
    return df.reset_index(drop=True)


def shortable_from(chips, markets):
    """{代號: True/False}，依最近一天有融資融券資料的表；某市場沒資料 → None（不過濾）。
    markets：{代號: "tse"/"otc"}。"""
    out = {"tse": None, "otc": None}
    if chips is None or not len(chips):
        return out
    for mk in ("tse", "otc"):
        flag = chips[chips["code"] == f"__{mk}__"]
        if not len(flag):
            continue
        d = flag["date"].max()
        day = chips[(chips["date"] == d) & chips["short_ok"].notna() & ~chips["code"].str.startswith("__")]
        ok = dict(zip(day["code"], day["short_ok"].astype(int) == 1))
        out[mk] = {c: ok.get(c, False) for c, m in markets.items() if m == mk}
    return out


def chips_summary(chips, n=5):
    """每檔近 n 天的籌碼摘要 → {代號: {...}}。"""
    if chips is None or not len(chips):
        return {}
    df = chips[~chips["code"].str.startswith("__")]
    dates = sorted(df["date"].unique())
    if not dates:
        return {}
    recent = df[df["date"].isin(dates[-n:])]
    out = {}
    for code, g in recent.groupby("code"):
        g = g.sort_values("date")
        tot = g["total"].dropna()
        streak = 0
        for x in reversed(tot.tolist()):
            if x > 0 and streak >= 0:
                streak += 1
            elif x < 0 and streak <= 0:
                streak -= 1
            else:
                break
        m = g["margin"].dropna()
        s = g["short"].dropna() if "short" in g.columns else pd.Series(dtype=float)
        mchg = (m.iloc[-1] / m.iloc[0] - 1) if len(m) >= 2 and m.iloc[0] > 0 else None
        m_bal = int(round(float(m.iloc[-1]))) if len(m) else None
        s_bal = int(round(float(s.iloc[-1]))) if len(s) else None
        avail = max(0, m_bal - (s_bal or 0)) if m_bal is not None else None
        s_ratio = round((s_bal or 0) / m_bal * 100, 1) if (m_bal is not None and m_bal > 0 and s_bal is not None) else None
        out[code] = {
            "days": int(len(g)),
            "foreign": round(float(g["foreign"].fillna(0).sum()), 1),
            "trust": round(float(g["trust"].fillna(0).sum()), 1),
            "total": round(float(g["total"].fillna(0).sum()), 1),
            "streak": streak,              # 三大法人連續買超（正）／賣超（負）幾天
            "margin_chg": None if mchg is None else round(float(mchg), 3),
            "margin_bal": m_bal,           # 最新融資餘額（張）
            "short_bal": s_bal,            # 最新融券餘額（張）
            "short_avail": avail,          # 全市場參考可空餘額（融資 − 融券，張）
            "short_ratio": s_ratio,        # 券資比（%）
        }
    return out


# ------------------------------------------------------------------
# 融券停券預告表（最後回補日：上市 BFI84U ＋ 上櫃 tpex_margin_trading_term）
# ------------------------------------------------------------------
def _parse_roc_date(val):
    """解析民國日期（115.12.02 / 115/12/02 / 1151202）或西元 YYYY-MM-DD → dt.date。"""
    s = str(val or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$", s)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.match(r"^(\d{2,3})[-/.](\d{1,2})[-/.](\d{1,2})$", s)
    if m:
        try:
            return dt.date(int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    digits = re.sub(r"\D", "", s)
    if len(digits) in (6, 7):
        y, mo, da = int(digits[:-4]) + 1911, int(digits[-4:-2]), int(digits[-2:])
        try:
            return dt.date(y, mo, da)
        except ValueError:
            return None
    return None


def _merge_cover(out, code, start_d, end_d, reason, ref_date):
    """將單筆停券預告併入 out，只保留尚未過期（end_d >= ref_date）且最近的一筆。"""
    code = str(code or "").strip()
    if not code or start_d is None:
        return
    end_d = end_d or start_d
    if end_d < ref_date:
        return
    days_left = max(0, (start_d - ref_date).days)
    active = start_d <= ref_date <= end_d
    rec = {
        "cover_date": start_d.isoformat(),
        "end_date": end_d.isoformat(),
        "reason": str(reason or "").strip() or "停券回補",
        "days_left": int(days_left),
        "active": bool(active),
    }
    prev = out.get(code)
    if prev is None or rec["cover_date"] < prev["cover_date"]:
        out[code] = rec


def parse_short_cover_twse(payload, ref_date=None):
    """解析證交所 BFI84U（rwd JSON 或 OpenAPI list）→ {代號: {cover_date, end_date, reason, days_left, active}}。"""
    ref = ref_date or dt.date.today()
    out = {}
    if isinstance(payload, list):
        for r in payload:
            _merge_cover(out, r.get("Code"), _parse_roc_date(r.get("StartDate")),
                         _parse_roc_date(r.get("EndDate")), r.get("Reason"), ref)
        return out
    if isinstance(payload, dict) and payload.get("stat") in (None, "OK"):
        for r in payload.get("data") or []:
            if len(r) >= 4:
                _merge_cover(out, r[0], _parse_roc_date(r[2]), _parse_roc_date(r[3]),
                             r[4] if len(r) > 4 else "", ref)
    return out


def parse_short_cover_tpex(rows, ref_date=None):
    """解析櫃買中心 tpex_margin_trading_term OpenAPI list → {代號: {...}}。"""
    ref = ref_date or dt.date.today()
    out = {}
    if not isinstance(rows, list):
        return out
    for r in rows:
        code = r.get("SecuritiesCompanyCode") or r.get("Code")
        sd = _parse_roc_date(r.get("ShortSaleSuspensionStartDate") or r.get("StartDate"))
        ed = _parse_roc_date(r.get("ShortSaleSuspensionEndDate") or r.get("EndDate"))
        _merge_cover(out, code, sd, ed, r.get("Reason"), ref)
    return out


def fetch_short_cover_twse(ref_date=None):
    ref = ref_date or dt.date.today()
    for url in (
        "https://www.twse.com.tw/rwd/zh/marginTrading/BFI84U?response=json",
        "https://openapi.twse.com.tw/v1/exchangeReport/BFI84U",
    ):
        try:
            r = requests.get(url, headers=HEADERS, timeout=20)
            if r.status_code == 200:
                got = parse_short_cover_twse(r.json(), ref)
                if got:
                    return got
        except Exception:  # noqa: BLE001
            continue
    return {}


def fetch_short_cover_tpex(ref_date=None):
    ref = ref_date or dt.date.today()
    try:
        r = requests.get("https://www.tpex.org.tw/openapi/v1/tpex_margin_trading_term",
                         headers=HEADERS, timeout=TPEX_TIMEOUT)
        if r.status_code == 200:
            return parse_short_cover_tpex(r.json(), ref)
    except Exception:  # noqa: BLE001
        pass
    return {}


def fetch_short_cover(ref_date=None):
    """抓上市＋上櫃融券停券預告表（最後回補日）。抓不到回傳空 dict，不影響選股。"""
    ref = ref_date or dt.date.today()
    out = {}
    for src in (fetch_short_cover_twse(ref), fetch_short_cover_tpex(ref)):
        for code, rec in src.items():
            prev = out.get(code)
            if prev is None or rec["cover_date"] < prev["cover_date"]:
                out[code] = rec
    return out


# ------------------------------------------------------------------
# 產業分類（類股強弱用），一週更新一次
# ------------------------------------------------------------------
INDUSTRY_FILE = os.path.join(os.path.dirname(__file__), "data", "industry.csv")
INDUSTRY_NAMES = {
    "01": "水泥", "02": "食品", "03": "塑膠", "04": "紡織纖維", "05": "電機機械", "06": "電器電纜",
    "08": "玻璃陶瓷", "09": "造紙", "10": "鋼鐵", "11": "橡膠", "12": "汽車", "14": "建材營造",
    "15": "航運", "16": "觀光餐旅", "17": "金融保險", "18": "貿易百貨", "19": "綜合", "20": "其他",
    "21": "化學", "22": "生技醫療", "23": "油電燃氣", "24": "半導體", "25": "電腦及週邊", "26": "光電",
    "27": "通信網路", "28": "電子零組件", "29": "電子通路", "30": "資訊服務", "31": "其他電子",
    "32": "文化創意", "33": "農業科技", "34": "電子商務", "35": "綠能環保", "36": "數位雲端",
    "37": "運動休閒", "38": "居家生活", "80": "管理股票",
}


def _industry_rows(items):
    out = {}
    for it in items or []:
        if not isinstance(it, dict):
            continue
        code = next((str(v).strip() for k, v in it.items() if "代號" in k or "CompanyCode" in k), None)
        ind = next((str(v).strip() for k, v in it.items() if "產業" in k or "IndustryCode" in k), None)
        if code and ind and _is_common_stock(code):
            ind = ind.zfill(2) if ind.isdigit() else ind
            out[code] = INDUSTRY_NAMES.get(ind, ind)
    return out


def update_industry(today: dt.date):
    """{代號: 產業名稱}。檔案一週內更新過就直接用。"""
    if os.path.exists(INDUSTRY_FILE):
        df = pd.read_csv(INDUSTRY_FILE, dtype=str)
        age = (dt.datetime.now().timestamp() - os.path.getmtime(INDUSTRY_FILE)) / 86400
        if age < 7 and len(df) > 500:
            return dict(zip(df["code"], df["industry"]))
    else:
        df = pd.DataFrame(columns=["code", "industry"])
    got = {}
    for url in ("https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
                "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"):
        try:
            got.update(_industry_rows(requests.get(url, headers=HEADERS, timeout=30).json()))
        except Exception as e:  # noqa: BLE001
            print(f"產業分類抓取失敗：{url.split('/')[2]} {type(e).__name__}")
        time.sleep(1)
    if len(got) > 500:
        df = pd.DataFrame(sorted(got.items()), columns=["code", "industry"])
        os.makedirs(os.path.dirname(INDUSTRY_FILE), exist_ok=True)
        df.to_csv(INDUSTRY_FILE, index=False)
    return dict(zip(df["code"], df["industry"]))


# ------------------------------------------------------------------
# 加權指數（判斷大盤多空、資金水位用）
# ------------------------------------------------------------------
INDEX_FILE = os.path.join(os.path.dirname(__file__), "data", "taiex.csv")
INDEX_COLS = ["date", "open", "high", "low", "close"]


def _roc_date(s):
    """'115/11/04' → date(2026, 11, 4)"""
    y, m, d = (int(x) for x in str(s).strip().split("/"))
    return dt.date(y + 1911 if y < 1911 else y, m, d)


def fetch_index_month(month: dt.date):
    """證交所：某個月每天的加權指數開高低收。"""
    url = "https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST"
    params = {"date": month.strftime("%Y%m01"), "response": "json"}
    j = requests.get(url, params=params, headers=HEADERS, timeout=30).json()
    if j.get("stat") != "OK":
        return []
    fields = j.get("fields") or []
    idx = [_find_col(fields, "日期"), _find_col(fields, "開盤"), _find_col(fields, "最高"),
           _find_col(fields, "最低"), _find_col(fields, "收盤")]
    if None in idx:
        return []
    rows = []
    for r in j.get("data") or []:
        vals = [_num(r[i]) for i in idx[1:]]
        if None in vals:
            continue
        rows.append([_roc_date(r[idx[0]])] + vals)
    return rows


def fetch_index_yahoo(start: dt.date, end: dt.date):
    import yfinance as yf

    raw = yf.download("^TWII", start=start.isoformat(), end=(end + dt.timedelta(days=1)).isoformat(),
                      interval="1d", auto_adjust=False, progress=False)
    if raw is None or raw.empty:
        return []
    if isinstance(raw.columns, pd.MultiIndex):
        raw.columns = raw.columns.get_level_values(0)
    raw = raw.dropna(subset=["Open", "High", "Low", "Close"])
    return [[pd.Timestamp(ts).date(), float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"])]
            for ts, r in raw.iterrows()]


def update_index(today: dt.date):
    """更新加權指數到 today。只重抓這個月和上個月，其他月份用存檔。抓不到就用 Yahoo。"""
    old = pd.DataFrame(columns=INDEX_COLS)
    if os.path.exists(INDEX_FILE):
        old = pd.read_csv(INDEX_FILE, parse_dates=["date"])
    have_months = set(old["date"].dt.strftime("%Y%m")) if len(old) else set()
    start = today - dt.timedelta(days=int(config.HISTORY_DAYS * 1.5) + 10)
    months, m = [], dt.date(start.year, start.month, 1)
    while m <= today:
        months.append(m)
        m = dt.date(m.year + (m.month == 12), m.month % 12 + 1, 1)
    recent = {months[-1].strftime("%Y%m"), months[-2].strftime("%Y%m") if len(months) > 1 else ""}
    todo = [m for m in months if m.strftime("%Y%m") not in have_months or m.strftime("%Y%m") in recent]
    rows, failed = [], False
    for m in todo:
        try:
            got = fetch_index_month(m)
            if not got and m.strftime("%Y%m") not in have_months:
                failed = True
            rows += got
        except Exception as e:  # noqa: BLE001
            print(f"加權指數 {m:%Y-%m} 抓取失敗：{type(e).__name__}")
            failed = True
        time.sleep(SLEEP)
    if failed:
        try:
            rows += fetch_index_yahoo(start, today)
            print("加權指數改用 Yahoo 補")
        except Exception as e:  # noqa: BLE001
            print(f"加權指數 Yahoo 也失敗：{e}")
    new = pd.DataFrame(rows, columns=INDEX_COLS)
    if len(new):
        new["date"] = pd.to_datetime(new["date"])
    df = pd.concat([old, new], ignore_index=True) if len(old) else new
    if not len(df):
        return df
    df = df.drop_duplicates("date", keep="last").sort_values("date")
    df = df[df["date"] >= pd.Timestamp(start)]
    os.makedirs(os.path.dirname(INDEX_FILE), exist_ok=True)
    df.to_csv(INDEX_FILE, index=False, float_format="%.2f")
    return df.reset_index(drop=True)


def load():
    if os.path.exists(DATA_FILE):
        df = pd.read_csv(DATA_FILE, dtype={"code": str}, parse_dates=["date"])
        return df
    return pd.DataFrame(columns=COLS)


def save(df):
    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    dates = sorted(df["date"].unique())[-config.HISTORY_DAYS:]
    df = df[df["date"].isin(dates)].sort_values(["code", "date"]).copy()
    for col in ("open", "high", "low", "close"):
        df[col] = df[col].round(2)
    df["volume"] = df["volume"].round(3)
    df.to_csv(DATA_FILE, index=False, compression="gzip")


def update(today: dt.date):
    """
    更新資料到 today。
    - 上市：證交所，每天一筆（第一次回補約 HISTORY_DAYS 天，每 SAVE_EVERY 天存檔一次）
    - 上櫃：當天的用櫃買中心（它只給得出最新一天）；歷史和缺漏的日子用 Yahoo 補
    回傳 (完整資料, today 是否為交易日)
    """
    df = load()
    before = len(df)
    # 先記下上櫃名單（就算價格是錯的，代號和名稱還是對的）
    otc_names = dict(zip(df.loc[df["market"] == "otc", "code"], df.loc[df["market"] == "otc", "name"]))
    df = purge_bad_otc(df)
    if len(df) != before:
        save(df)
        df = load()
    have = set(df["date"].dt.date) if len(df) else set()

    backfill = len(have) < config.HISTORY_DAYS * 0.9
    if backfill:
        start = today - dt.timedelta(days=int(config.HISTORY_DAYS * 1.5) + 10)
        print(f"歷史資料不足（目前 {len(have)} 天），開始回補（從 {start} 起）……")
    else:
        start = max(have) + dt.timedelta(days=1)

    todo = [start + dt.timedelta(days=i) for i in range((today - start).days + 1)]
    todo = [d for d in todo if d.weekday() < 5 and d not in have]
    print(f"上市需要抓 {len(todo)} 個工作日")

    new, unsaved = [], 0

    def flush():
        nonlocal df, new, unsaved
        if new:
            df = pd.concat([df] + new, ignore_index=True)
            df = df.drop_duplicates(["date", "code"], keep="last")
            save(df)
            df = load()
            print(f"—— 已存檔，目前共 {df['date'].nunique()} 個交易日 ——")
        new, unsaved = [], 0

    for i, d in enumerate(todo, 1):
        try:
            # 櫃買中心只抓得到最新一天，所以只有「今天」才向它要上櫃資料
            part = fetch_day(d, otc_tries=3, skip_otc=(d != today))
        except Exception as e:  # noqa: BLE001
            print(f"[{i}/{len(todo)}] {d} 抓取失敗：{e}")
            time.sleep(SLEEP * 3)
            continue
        if not len(part):
            print(f"[{i}/{len(todo)}] {d} 休市")
            continue
        n_otc = int((part["market"] == "otc").sum())
        print(f"[{i}/{len(todo)}] {d} 上市 {len(part) - n_otc} 檔" + (f"、上櫃 {n_otc} 檔" if n_otc else ""))
        new.append(part)
        unsaved += 1
        if unsaved >= SAVE_EVERY:
            flush()
    flush()

    # 今天的上櫃資料如果跟前一天一模一樣，代表櫃買中心給的是舊資料，丟掉改用 Yahoo
    if len(df):
        otc = df[df["market"] == "otc"]
        dates = sorted(otc["date"].unique())
        if len(dates) >= 2 and pd.Timestamp(today) == dates[-1]:
            if _otc_sig(otc[otc["date"] == dates[-1]]) == _otc_sig(otc[otc["date"] == dates[-2]]):
                print("今天櫃買中心給的上櫃資料跟前一天一樣，丟掉改用 Yahoo")
                df = df[~((df["market"] == "otc") & (df["date"] == dates[-1]))]
                save(df)
                df = load()

    # 上櫃缺漏的日子：一次用 Yahoo 補
    if len(df):
        have = set(df["date"].dt.date)
        otc = df[df["market"] == "otc"]
        missing = have - set(otc["date"].dt.date)
        if missing:
            names = {**otc_names, **dict(zip(otc["code"], otc["name"]))}
            if not names:  # 完全沒有上櫃名單：向櫃買中心要一次最新清單（只用代號和名稱）
                rows = fetch_tpex(today, tries=2)
                names = {r[1]: r[2] for r in rows}
            print(f"有 {len(missing)} 天缺上櫃資料，用 Yahoo 補 {len(names)} 檔……")
            part = fetch_yahoo_otc(names, missing)
            if len(part):
                print(f"Yahoo 補到 {part['date'].nunique()} 天、{part['code'].nunique()} 檔")
                new.append(part)
                flush()
            else:
                print("Yahoo 這次沒有補到資料，明天會再試")

    traded_today = len(df) > 0 and today in set(df["date"].dt.date)
    return df, traded_today


# ------------------------------------------------------------------
# 大盤融資（上市融資金額、全市場維持率）與台指 VIX：每天補到 data/margin_hist.csv
# ------------------------------------------------------------------
MARGIN_HIST = os.path.join(os.path.dirname(__file__), "data", "margin_hist.csv")
MARGIN_HIST_COLS = ["date", "margin_amt", "margin_lots", "maint", "vix"]


def _summary_amount(tables):
    """信用交易統計表裡「融資金額(仟元)」的今日餘額 → 億元。"""
    for t in tables:
        fields = [str(f).replace(" ", "") for f in (t.get("fields") or [])]
        if "今日餘額" not in fields:
            continue
        col = fields.index("今日餘額")
        for r in t.get("data") or []:
            if "融資金額" in str(r[0]):
                v = _num(r[col])
                return None if v is None else v / 1e5
    return None


def _margin_all_lots(fields, data):
    """全市場（含 ETF）融資今日餘額張數 → {代號: (True, 融資張, None)}，算全市場維持率用。"""
    ic = _find_col(fields, "代號")
    if ic is None:
        return {}
    bal = _cols_named(fields, "今日餘額")
    m_col = bal[0] if bal else _col_all(fields, ["資餘額"], exclude=("前",))
    if m_col is None:
        return {}
    out = {}
    for r in data or []:
        if len(r) <= max(ic, m_col):
            continue
        code = str(r[ic]).strip()
        mb = _num(r[m_col])
        if code and mb and mb > 0:
            out[code] = (True, mb, None)
    return out


def fetch_twse_close_all(day: dt.date):
    """上市全證券（含 ETF）收盤價 → {代號: 收盤價}，用來精算全市場融資維持率。"""
    url = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
    params = {"date": day.strftime("%Y%m%d"), "type": "ALLBUT0999", "response": "json"}
    j = requests.get(url, params=params, headers=HEADERS, timeout=30).json()
    if j.get("stat") != "OK":
        return {}
    tables = j.get("tables") or []
    if not tables and "fields9" in j:
        tables = [{"fields": j["fields9"], "data": j["data9"]}]
    out = {}
    for t in tables:
        fields = t.get("fields") or []
        ic = _find_col(fields, "證券代號", "代號")
        icl = _find_col(fields, "收盤")
        if ic is None or icl is None:
            continue
        for r in t.get("data") or []:
            if len(r) <= max(ic, icl):
                continue
            code = str(r[ic]).strip()
            px = _num(r[icl])
            if code and px and px > 0:
                out[code] = px
        if out:
            return out
    return out


def fetch_margin_summary(day):
    """回傳 (融資金額億元, {代號: (可融券, 融資張, 融券張)} 含 ETF)；還沒公布回傳 (None, {})。"""
    url = "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN"
    j = requests.get(url, params={"date": day.strftime("%Y%m%d"), "selectType": "ALL", "response": "json"},
                     headers=HEADERS, timeout=30).json()
    if j.get("stat") not in (None, "OK"):
        return None, {}
    tables = j.get("tables") or [{"fields": j.get("fields"), "data": j.get("data")}]
    per = {}
    for t in tables:
        if _find_col(t.get("fields") or [], "代號") is not None and len(t.get("data") or []) > 50:
            per = _margin_all_lots(t["fields"], t["data"])
            break
    return _summary_amount(tables), per


def fetch_vix_month(month: dt.date):
    """期交所官方台指 VIX 月檔（近 4 個月）→ {dt.date: 收盤 VIX}。"""
    url = f"https://www.taifex.com.tw/file/taifex/Dailydownload/vix/log2data/{month:%Y%m}new.txt"
    r = requests.get(url, headers=HEADERS, timeout=20)
    if r.status_code != 200 or "404" in r.text[:200]:
        return {}
    out = {}
    for ln in r.text.splitlines():
        parts = ln.strip().split()
        if len(parts) >= 3 and len(parts[0]) == 8 and parts[0].isdigit():
            try:
                d = dt.date(int(parts[0][:4]), int(parts[0][4:6]), int(parts[0][6:8]))
                v = float(parts[2])
                if v > 0:
                    out[d] = round(v, 2)
            except ValueError:
                continue
    return out


def fetch_vix_day(day: dt.date):
    """期交所官方台指 VIX 單日 15 秒檔 → 收盤 VIX（13:45 最後一筆），抓不到回傳 None。"""
    url = "https://www.taifex.com.tw/cht/7/getVixData"
    r = requests.get(url, params={"filesname": day.strftime("%Y%m%d")}, headers=HEADERS, timeout=20)
    if r.status_code != 200:
        return None
    val = None
    for ln in r.text.splitlines():
        parts = ln.strip().split()
        if len(parts) >= 3 and parts[0] == day.strftime("%Y%m%d") and parts[1].isdigit():
            try:
                v = float(parts[-1])
                if v > 0:
                    val = round(v, 2)
            except ValueError:
                continue
    return val


def update_margin_hist(prices, dates, max_new=5):
    """補最近幾天的上市融資金額、融資張數、全市場維持率（含 ETF）與台指 VIX。抓不到下次再補。"""
    old = pd.read_csv(MARGIN_HIST, parse_dates=["date"]) if os.path.exists(MARGIN_HIST) else pd.DataFrame(columns=MARGIN_HIST_COLS)
    if "vix" not in old.columns:
        old["vix"] = None
    have = set(old["date"].dt.date) if len(old) else set()
    want = [d for d in list(dates)[-15:] if d not in have][-max_new:]
    rows = []
    for d in want:
        try:
            amt, per = fetch_margin_summary(d)
        except Exception as e:  # noqa: BLE001
            print(f"{d} 大盤融資抓取失敗：{type(e).__name__}")
            amt, per = None, {}
        if amt is None:
            print(f"{d} 大盤融資還沒公布，下次再補")
            time.sleep(SLEEP)
            continue
        # 優先用全證券收盤（含 ETF）計算精確全市場融資維持率，失敗則退回普通股估算×換算係數
        close_all = {}
        try:
            time.sleep(SLEEP)
            close_all = fetch_twse_close_all(d)
        except Exception:  # noqa: BLE001
            close_all = {}
        if close_all:
            mv = sum((v[1] or 0) * 1000 * close_all[c] for c, v in per.items() if v[1] and c in close_all)
            maint = round(mv / (amt * 1e8) * 100, 2) if mv else None
        else:
            day = prices[prices["date"] == pd.Timestamp(d)].set_index("code")["close"]
            mv = sum((v[1] or 0) * 1000 * day.get(c) for c, v in per.items() if v[1] and c in day.index)
            maint = round(mv / (amt * 1e8) * 100 * config.MARGIN_MAINT_SCALE, 2) if mv else None
        rows.append({"date": pd.Timestamp(d), "margin_amt": round(amt, 2),
                     "margin_lots": int(sum(v[1] or 0 for v in per.values())),
                     "maint": maint, "vix": None})
        time.sleep(SLEEP)
    df = pd.concat([old, pd.DataFrame(rows)], ignore_index=True) if rows else old.copy()
    changed = bool(rows)
    if len(df):
        df["date"] = pd.to_datetime(df["date"])
        df = df.drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)
        # 補齊近期缺漏的台指 VIX（當月與上月）
        recent_missing = df.tail(45)
        miss_dates = set(recent_missing.loc[recent_missing["vix"].isna(), "date"].dt.date)
        if miss_dates:
            vix_map = {}
            months = sorted({dt.date(d.year, d.month, 1) for d in miss_dates})
            for m0 in months:
                try:
                    vix_map.update(fetch_vix_month(m0))
                except Exception as e:  # noqa: BLE001
                    print(f"台指 VIX {m0:%Y-%m} 抓取失敗：{type(e).__name__}")
                time.sleep(1)
            latest_d = max(miss_dates)
            if latest_d not in vix_map:
                try:
                    v_last = fetch_vix_day(latest_d)
                    if v_last is not None:
                        vix_map[latest_d] = v_last
                except Exception as e:  # noqa: BLE001
                    print(f"台指 VIX {latest_d} 單日抓取失敗：{type(e).__name__}")
            if vix_map:
                for i, d_ts in enumerate(df["date"]):
                    d_dt = d_ts.date()
                    if pd.isna(df.at[i, "vix"]) and d_dt in vix_map:
                        df.at[i, "vix"] = vix_map[d_dt]
                        changed = True
        if changed:
            cols = [c for c in MARGIN_HIST_COLS if c in df.columns]
            os.makedirs(os.path.dirname(MARGIN_HIST), exist_ok=True)
            df[cols].to_csv(MARGIN_HIST, index=False)
    return df


# ------------------------------------------------------------------
# 官方除權息表與歷史股價還原（存成 data/exrights.csv）
# ------------------------------------------------------------------
EXRIGHTS_FILE = os.path.join(os.path.dirname(__file__), "data", "exrights.csv")
EXRIGHTS_COLS = ["date", "code", "market", "pre_close", "ref_price", "kind"]


def _ex_date(s):
    """解析民國／西元除權息日期（如 '115年07月01日'、'115/07/01'、'2026-07-01'）。"""
    m = re.match(r"(\d{2,4})\D+(\d{1,2})\D+(\d{1,2})", str(s).strip())
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        return dt.date(y + 1911 if y < 1911 else y, mo, d)
    except ValueError:
        return None


def _exrights_rows(fields, data, market):
    id_date = _find_col(fields, "日期")
    id_code = _find_col(fields, "代號")
    id_pre = _find_col(fields, "前收盤價")
    id_ref = _find_col(fields, "參考價", exclude=("減除",))
    # 精確找「權/息」，避免被「除權息日期」「權值」「息值」等欄位誤中
    id_kind = next((i for i, f in enumerate(fields) if str(f).replace(" ", "") == "權/息"), None)
    if None in (id_date, id_code, id_pre, id_ref):
        return []
    out = []
    for r in data or []:
        if len(r) <= max(id_date, id_code, id_pre, id_ref):
            continue
        code = str(r[id_code]).strip()
        if not _is_common_stock(code):
            continue
        d = _ex_date(r[id_date])
        pre_c = _num(r[id_pre])
        ref_c = _num(r[id_ref])
        if d is None or not pre_c or not ref_c or pre_c <= 0 or ref_c <= 0:
            continue
        kind = str(r[id_kind]).strip() if id_kind is not None and len(r) > id_kind else ""
        out.append([d, code, market, round(pre_c, 4), round(ref_c, 4), kind])
    return out


def fetch_exrights_twse(start: dt.date, end: dt.date):
    """上市除權息計算結果表（證交所 TWT49U）。"""
    url = "https://www.twse.com.tw/rwd/zh/exRight/TWT49U"
    params = {"startDate": start.strftime("%Y%m%d"), "endDate": end.strftime("%Y%m%d"), "response": "json"}
    j = requests.get(url, params=params, headers=HEADERS, timeout=30).json()
    if j.get("stat") not in (None, "OK"):
        return []
    tables = j.get("tables") or [{"fields": j.get("fields"), "data": j.get("data")}]
    for t in tables:
        fields = t.get("fields") or []
        if _find_col(fields, "代號") is not None and _find_col(fields, "前收盤價") is not None:
            return _exrights_rows(fields, t.get("data") or [], "tse")
    return []


def fetch_exrights_tpex(start: dt.date, end: dt.date):
    """上櫃除權息計算結果表（櫃買中心 exDailyQ_result.php）。"""
    url = "https://www.tpex.org.tw/web/stock/exright/dailyquo/exDailyQ_result.php"
    params = {
        "l": "zh-tw",
        "d": f"{start.year - 1911}/{start.month:02d}/{start.day:02d}",
        "ed": f"{end.year - 1911}/{end.month:02d}/{end.day:02d}",
        "o": "json",
    }
    j = requests.get(url, params=params, headers=HEADERS, timeout=TPEX_TIMEOUT).json()
    for t in j.get("tables") or []:
        fields = t.get("fields") or []
        if _find_col(fields, "代號") is not None and _find_col(fields, "前收盤價") is not None:
            return _exrights_rows(fields, t.get("data") or [], "otc")
    data = j.get("aaData") or []
    if data:
        fields = ["除權息日期", "代號", "名稱", "除權息前收盤價", "除權息參考價", "權值", "息值", "權值+息值", "權/息"]
        return _exrights_rows(fields, data, "otc")
    return []


def load_exrights():
    if os.path.exists(EXRIGHTS_FILE):
        return pd.read_csv(EXRIGHTS_FILE, dtype={"code": str}, parse_dates=["date"])
    return pd.DataFrame(columns=EXRIGHTS_COLS)


def update_exrights(start: dt.date, end: dt.date):
    """更新上市＋上櫃除權息表至 data/exrights.csv。已有歷史時僅增量抓最近 14 天。"""
    old = load_exrights()
    if len(old) and old["date"].min().date() <= start + dt.timedelta(days=30):
        fetch_start = max(start, end - dt.timedelta(days=14))
    else:
        fetch_start = start
    rows = []
    cur = fetch_start
    while cur <= end:
        nxt = min(end, cur + dt.timedelta(days=180))
        for name, fn in (("TWSE", fetch_exrights_twse), ("TPEX", fetch_exrights_tpex)):
            try:
                rows += fn(cur, nxt)
            except Exception as e:  # noqa: BLE001
                print(f"除權息 {name} ({cur}..{nxt}) 抓取失敗：{type(e).__name__}")
            time.sleep(SLEEP)
        cur = nxt + dt.timedelta(days=1)
    if rows:
        new = pd.DataFrame(rows, columns=EXRIGHTS_COLS)
        new["date"] = pd.to_datetime(new["date"])
        df = pd.concat([old, new], ignore_index=True) if len(old) else new
        df = df.drop_duplicates(["date", "code"], keep="last").sort_values(["date", "code"]).reset_index(drop=True)
        os.makedirs(os.path.dirname(EXRIGHTS_FILE), exist_ok=True)
        df.to_csv(EXRIGHTS_FILE, index=False)
        return df
    return old


def apply_adjusted(df, exrights=None):
    """依官方除權息表將歷史 OHLC 往回還原（最新一日還原因子為 1.0，不改變最新收盤價）。
    上櫃歷史若由 Yahoo 補齊（已做過配股分割調整），自動偵測 abs(prev_c / pre_c - 1) > 0.02
    改用 ref_price / prev_c，避免雙重除權。"""
    import numpy as np

    if df is None or df.empty:
        return df
    if exrights is None:
        exrights = load_exrights()
    if exrights is None or exrights.empty:
        return df.copy()

    out = df.copy()
    ex = exrights.copy()
    ex["code"] = ex["code"].astype(str)
    ex["date"] = pd.to_datetime(ex["date"])

    # 按代號分組查詢除權息事件
    ev_by_code = {}
    for code, g in ex.sort_values("date").groupby("code"):
        ev_by_code[code] = list(zip(
            g["date"].to_numpy(dtype="datetime64[ns]"),
            g["pre_close"].to_numpy(float),
            g["ref_price"].to_numpy(float),
        ))

    o = out["open"].to_numpy(float, copy=True)
    h = out["high"].to_numpy(float, copy=True)
    l = out["low"].to_numpy(float, copy=True)
    c = out["close"].to_numpy(float, copy=True)
    dates_all = out["date"].to_numpy(dtype="datetime64[ns]")
    markets_all = out["market"].to_numpy() if "market" in out.columns else None

    codes_series = out["code"].astype(str)
    relevant = codes_series.isin(ev_by_code)
    if not relevant.any():
        return out

    # 僅對有除權息紀錄的股票計算還原因子
    idx_positions = np.flatnonzero(relevant.to_numpy())
    sub_codes = codes_series.iloc[idx_positions]
    for code, grp in pd.Series(idx_positions).groupby(sub_codes.to_numpy()):
        pos_arr = grp.to_numpy()
        d_sub = dates_all[pos_arr]
        order = np.argsort(d_sub)
        pos_arr = pos_arr[order]
        d_sub = d_sub[order]
        c_sub = c[pos_arr]
        mk = str(markets_all[pos_arr[-1]]) if markets_all is not None else ""
        factors = np.ones(len(pos_arr), dtype=float)
        changed = False
        for ev_d, pre_c, ref_c in ev_by_code[code]:
            if ev_d <= d_sub[0] or ev_d > d_sub[-1]:
                continue
            k = int(np.searchsorted(d_sub, ev_d))
            if k <= 0 or k >= len(pos_arr):
                continue
            prev_c = float(c_sub[k - 1])
            ratio = ref_c / pre_c
            if mk == "otc" and prev_c > 0 and abs(prev_c / pre_c - 1) > 0.02 and ref_c <= prev_c * 1.02:
                ratio = ref_c / prev_c
            if 0 < ratio <= 1.05:
                factors[:k] *= ratio
                changed = True
        if changed:
            o[pos_arr] = np.round(o[pos_arr] * factors, 2)
            h[pos_arr] = np.round(h[pos_arr] * factors, 2)
            l[pos_arr] = np.round(l[pos_arr] * factors, 2)
            c[pos_arr] = np.round(c[pos_arr] * factors, 2)

    out["open"], out["high"], out["low"], out["close"] = o, h, l, c
    return out
