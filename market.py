"""大盤狀態與建議資金水位，以及今天要推多方還是空方。"""
import config as C
from indicators import BEAR, BULL, TREND_NAME, analyze, position


def status(idx_df):
    """idx_df：加權指數日K（date, open, high, low, close）。"""
    if idx_df is None or len(idx_df) < 80:
        return None
    df = idx_df.copy()
    df["volume"] = 1.0
    a = analyze(df, weekly=False)
    t = a.t
    c, ma20, ma60 = a.c[t], a.ma[20][t], a.ma[60][t]
    tr = a.trend[t]
    pos = position(a.c, a.h, a.l, a.pivots20, t, 1 if tr != BEAR else -1)
    H = a.heads(t)

    if tr == BULL:
        just = (a.trend[max(0, t - 5):t] != BULL).any()
        if pos["late"]:
            label, cap = "多頭末升段", "5 成"
        elif just:
            label, cap = "多頭確認", "3 成"
        elif a.bull_aligned(t):
            label, cap = "中長多頭（四線多排）", "6～8 成"
        elif c > ma20 and a.ma_up(20, t):
            label, cap = "多頭，站上月線", "4～5 成"
        else:
            label, cap = "多頭", "3 成"
    elif tr == BEAR:
        if c < ma60 and a.ma_down(60, t) and a.bear_aligned(t):
            label, cap = "長期空頭", "2 成"
        elif a.bear_aligned(t):
            label, cap = "中期空頭（四線空排）", "3 成"
        else:
            label, cap = "空頭確認", "4 成"
    else:
        if len(H) >= 2 and H[-1].price < H[-2].price:
            label, cap = "盤整，出現頭頭低", "5 成以內"
        else:
            label, cap = "盤整", "4 成"

    above = c > ma20
    short_env = (not above) and (a.ma_down(20, t) if C.SHORT_REQUIRE_MA20_DOWN else True)
    n_er = max(5, int(getattr(C, "CHOP_ER_DAYS", 20)))
    er = None
    if t >= n_er:
        path = float(abs(a.c[t - n_er + 1:t + 1] - a.c[t - n_er:t]).sum())
        if path > 0:
            er = round(abs(float(a.c[t] - a.c[t - n_er])) / path, 2)
    choppy = bool(er is not None and er < C.CHOP_ER_MAX and not a.bull_aligned(t) and not a.bear_aligned(t))
    return {
        "date": a.df["date"].iloc[t].strftime("%Y-%m-%d"),
        "close": round(float(c), 2),
        "chg_pct": round(float(c / a.c[t - 1] - 1) * 100, 2),
        "ma20": round(float(ma20), 2),
        "ma20_dir": "上揚" if a.ma_up(20, t) else "下彎" if a.ma_down(20, t) else "走平",
        "trend": TREND_NAME[tr],
        "label": label,
        "capital": cap,
        "above_ma20": bool(above),
        "allow_long": bool(above) or not C.MARKET_FILTER or C.LONG_BELOW_MARKET,
        "long_counter": bool(not above and C.MARKET_FILTER and C.LONG_BELOW_MARKET),  # 大盤在月線下還推的多方＝逆大盤短多
        "allow_short": bool(short_env) or not C.MARKET_FILTER,
        "er": er,
        "choppy": choppy,
    }


def margin_status(mh, idx, mkt=None):
    """大盤融資與台指 VIX 狀態判讀。
    mh：data/margin_hist.csv；idx：加權指數日K。
    - 融資過熱：融資離 60 天低點的漲幅大於指數漲幅
    - 洗盤判讀：指數距 120 日高點跌 5% 以上時，融資跌幅 >= 指數跌幅＝清洗充分，否則＝清洗中
    - 低維持率：全市場融資維持率 < SHORT_MIN_MAINT（預設 160%）時停推空方，避免空在斷頭地板"""
    if mh is None or len(mh) < 25:
        return None
    mh = mh.sort_values("date")
    m = mh.dropna(subset=["margin_amt"]).set_index("date")["margin_amt"]
    if len(m) < 25:
        return None
    ix = idx.sort_values("date").set_index("date")["close"]
    last = m.index[-1]
    chg1 = float(m.iloc[-1] - m.iloc[-2]) if len(m) >= 2 else None
    chg5 = float(m.iloc[-1] - m.iloc[-6]) if len(m) > 5 else None
    m_up = float(m.iloc[-1] / m.iloc[-60:].min() - 1)
    i60 = ix[ix.index <= last].iloc[-60:]
    i_up = float(i60.iloc[-1] / i60.min() - 1) if len(i60) else 0.0
    hot = m_up > i_up

    # 洗盤判讀（對齊波段高點：取近 120 日高點）
    m120 = m.iloc[-120:]
    i120 = ix[ix.index <= last].iloc[-120:]
    m_dd = float(m120.iloc[-1] / m120.max() - 1) if len(m120) else 0.0
    i_dd = float(i120.iloc[-1] / i120.max() - 1) if len(i120) else 0.0

    # 台指 VIX 與回落判讀（較近 5 日高點回落 >= 8%）
    vix_val, vix_drop = None, False
    if "vix" in mh.columns and mh["vix"].notna().any():
        vs = mh.dropna(subset=["vix"]).set_index("date")["vix"]
        vs = vs[vs.index <= last]
        if len(vs):
            vix_val = round(float(vs.iloc[-1]), 2)
            v_hi5 = float(vs.iloc[-5:].max())
            vix_drop = bool(len(vs) >= 2 and v_hi5 > 0 and vix_val < v_hi5 * 0.92)

    if i_dd <= -0.05:
        if m_dd <= i_dd:
            washout = "清洗充分（VIX已回落）" if vix_drop else "清洗充分"
        else:
            washout = "清洗中"
    else:
        washout = ""

    maint = None
    maint_min = None
    if "maint" in mh.columns and mh["maint"].notna().any():
        ms = mh.dropna(subset=["maint"]).set_index("date")["maint"]
        ms = ms[ms.index <= last]
        if len(ms):
            maint = round(float(ms.iloc[-1]), 2)
            lb = max(1, int(getattr(C, "SHORT_MAINT_LOOKBACK", 5)))
            maint_min = round(float(ms.iloc[-lb:].min()), 2)
    low_maint = bool(maint_min is not None and C.SHORT_MIN_MAINT > 0 and maint_min < C.SHORT_MIN_MAINT)

    up = (mkt or {}).get("ma20_dir") == "上揚"
    down = (mkt or {}).get("ma20_dir") == "下彎"
    if up and chg5 is not None and chg5 < 0:
        verdict, level = "做多有利（大盤向上、融資洗盤）", "good"
    elif down and low_maint:
        verdict, level = f"融資維持率低於 {C.SHORT_MIN_MAINT:.0f}%，籌碼已殺深、停推空方防軋空", "warn"
    elif down:
        verdict, level = "做多勝率較低（大盤月線下彎）", "bad"
    elif hot and maint is not None and maint >= 195:
        verdict, level = "融資過熱且維持率偏高，做多保守降檔", "warn"
    elif hot:
        verdict, level = "融資過熱，做多保守", "warn"
    elif up:
        verdict, level = "做多偏有利（融資沒有過熱）", "good"
    else:
        verdict, level = "中性", "neutral"
    return {
        "date": last.strftime("%Y-%m-%d"),
        "amt": round(float(m.iloc[-1]), 2),
        "chg1": None if chg1 is None else round(chg1, 2),
        "chg5": None if chg5 is None else round(chg5, 1),
        "hot": bool(hot),
        "maint": maint,
        "low_maint": low_maint,
        "idx_dd": round(i_dd * 100, 2),
        "margin_dd": round(m_dd * 100, 2),
        "washout": washout,
        "vix": vix_val,
        "vix_drop": vix_drop,
        "verdict": verdict,
        "level": level,
    }


def apply_margin_filter(mkt, mg):
    """套用融資濾網到大盤狀態：全市場融資維持率低於 SHORT_MIN_MAINT 時停推空方。"""
    if not mkt or not mg:
        return mkt
    mkt["margin"] = mg
    if C.MARKET_FILTER and mg.get("low_maint") and mkt.get("allow_short"):
        mkt["allow_short"] = False
        mkt["short_blocked_maint"] = True
    else:
        mkt["short_blocked_maint"] = False
    return mkt
