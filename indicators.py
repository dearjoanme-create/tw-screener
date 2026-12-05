"""技術分析的基本計算：均線、KD、MACD、轉折波、趨勢、位階、成交量標籤、週線支撐壓力。

每檔股票先用 analyze(df) 算一次，patterns.py 再拿結果判斷進場位置。"""
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

import config as C

BULL, RANGE, BEAR = 1, 0, -1
TREND_NAME = {BULL: "多頭", RANGE: "盤整", BEAR: "空頭"}


# ------------------------------------------------------------------
# 均線、KD、MACD
# ------------------------------------------------------------------
def sma(a, n):
    return pd.Series(a, dtype=float).rolling(n).mean().to_numpy()


def ema(a, n):
    return pd.Series(a, dtype=float).ewm(span=n, adjust=False).mean().to_numpy()


def kd(h, l, c, n=None, m=None):
    """台灣常用的 KD：K = 前K×(m-1)/m + RSV/m，D 同理，起始值 50。"""
    n = n or C.KD_N
    m = m or C.KD_M
    ll = pd.Series(l).rolling(n, min_periods=1).min().to_numpy()
    hh = pd.Series(h).rolling(n, min_periods=1).max().to_numpy()
    rng = hh - ll
    rsv = np.where(rng > 0, (c - ll) / np.where(rng > 0, rng, 1) * 100, 50.0)
    k = np.empty(len(c))
    d = np.empty(len(c))
    pk = pd_ = 50.0
    for i, r in enumerate(rsv):
        pk = pk * (m - 1) / m + r / m
        pd_ = pd_ * (m - 1) / m + pk / m
        k[i], d[i] = pk, pd_
    return k, d


def next_k(k_now, low_n1, high_n1, price, low_today=None, high_today=None):
    """明天（或盤中）收在 price 時的 K 值。low_n1/high_n1 = 前 n-1 天的最低/最高。"""
    lo = min(low_n1, price if low_today is None else min(low_today, price))
    hi = max(high_n1, price if high_today is None else max(high_today, price))
    rsv = 50.0 if hi <= lo else (price - lo) / (hi - lo) * 100
    m = C.KD_M
    return k_now * (m - 1) / m + rsv / m


def macd(c):
    dif = ema(c, C.MACD_FAST) - ema(c, C.MACD_SLOW)
    sig = ema(dif, C.MACD_SIGNAL)
    return dif, sig, dif - sig


# ------------------------------------------------------------------
# 轉折波
# ------------------------------------------------------------------
@dataclass
class Pivot:
    idx: int      # 高低點那根 K 棒
    kind: str     # "H" 頭、"L" 底
    price: float
    conf: int     # 在哪一根 K 棒確認（收盤跌破／突破均線那天）
    cross: int = -1  # 合併過的點：最後一次穿越均線那天（目前這一群的起點）
    end: int = 10 ** 9  # 從第幾根 K 棒起被合併掉（之後就不算）；回測時才不會偷看到未來


def visible(pivots, t):
    """第 t 天看得到的轉折點（已確認、還沒被合併掉），依時間排序。"""
    return sorted((p for p in pivots if p.conf <= t < p.end), key=lambda x: x.idx)


def turning_waves(h, l, c, ma, merge=0.0):
    """收盤在均線上方＝正價、下方＝負價。
    收盤跌破均線：正價群＋當天，取最高點（含上影線）當「頭」。
    收盤突破均線：負價群＋當天，取最低點（含下影線）當「底」。
    回傳 (轉折點清單, 目前狀態 1/-1, 目前這一群從第幾根開始)。"""
    pivots, hist, state, start = [], [], None, None
    for i in range(len(c)):
        if np.isnan(ma[i]):
            continue
        s = 1 if c[i] > ma[i] else (-1 if c[i] < ma[i] else state)
        if state is None:
            state, start = s, i
            continue
        if s is not None and s != state:
            if state == 1:
                j = start + int(np.argmax(h[start:i + 1]))
                pv = Pivot(j, "H", float(h[j]), i)
            else:
                j = start + int(np.argmin(l[start:i + 1]))
                pv = Pivot(j, "L", float(l[j]), i)
            pivots.append(pv)
            hist.append(pv)
            state, start = s, i
            if merge:
                _merge_flat(pivots, hist, merge)
    return (hist if merge else pivots), state, start


def _merge_flat(pivots, hist, width):
    """K 線橫盤時，5 日線上上下下穿來穿去，只在反轉時取 1 點：
    最後兩個轉折（一頭一底）高低差在 width 以內，就當作橫盤裡的小波動，
    拿掉這兩點，前面同類的點保留比較極端的那個（合併從當天起才生效，之前的日子看到的還是原本的點）。"""
    if len(pivots) < 3:
        return
    q, p = pivots[-2], pivots[-1]
    hi, lo = max(p.price, q.price), min(p.price, q.price)
    if lo <= 0 or hi / lo - 1 > width:
        return
    r = pivots[-3]  # 跟 p 同類
    now = p.conf
    better = (p.price > r.price) if p.kind == "H" else (p.price < r.price)
    del pivots[-2:]
    q.end = p.end = r.end = now  # 從今天起這幾點不算，換成合併後的點
    src = p if better else r
    pivots[-1] = Pivot(src.idx, src.kind, src.price, now, now)
    hist.append(pivots[-1])


def trend_series(c, pivots):
    """每一天的趨勢：從當天收盤往左，和最近的頭、底比較。
    多頭：底底高，且頭頭高（或收盤已經過前頭），收盤沒跌破最近的底。
    空頭：頭頭低，且底底低（或收盤已經破前底），收盤沒站上最近的頭。
    其他都是盤整。"""
    n = len(c)
    out = np.zeros(n, dtype=int)
    heads, lows = [], []
    events = sorted({p.conf for p in pivots} | {p.end for p in pivots if p.end < n})
    ei = 0
    for t in range(n):
        if ei < len(events) and events[ei] <= t:
            while ei < len(events) and events[ei] <= t:
                ei += 1
            vis = visible(pivots, t)
            heads = [x.price for x in vis if x.kind == "H"]
            lows = [x.price for x in vis if x.kind == "L"]
        if len(heads) < 2 or len(lows) < 2:
            continue
        h1, h0, l1, l0 = heads[-1], heads[-2], lows[-1], lows[-2]
        bull = l1 > l0 and (h1 > h0 or c[t] > h1) and c[t] >= l1
        bear = h1 < h0 and (l1 < l0 or c[t] < l1) and c[t] <= h1
        if bull and not bear:
            out[t] = BULL
        elif bear and not bull:
            out[t] = BEAR
    return out


def confirmed(pivots, t, kind=None):
    """第 t 天為止已經確認的轉折點。"""
    return [p for p in visible(pivots, t) if kind is None or p.kind == kind]


# ------------------------------------------------------------------
# 位階：初升段／主升段／末升段（空頭：初跌／主跌／末跌）
# ------------------------------------------------------------------
def position(c, h, l, pivots, t, side, lookback=150):
    """從近 lookback 天的最低點（做空看最高點）起算，用月線長期轉折波數創新高的波段有幾個。"""
    s = max(0, t - lookback)
    if side > 0:
        base_i = s + int(np.argmin(l[s:t + 1]))
        base = float(l[base_i])
        gain = c[t] / base - 1 if base > 0 else 0
        heads = [p for p in confirmed(pivots, t, "H") if p.idx > base_i]
        waves, last = 0, base
        for p in heads:
            if p.price >= last * (1 + C.WAVE_MIN):
                waves += 1
                last = p.price
        wave = waves + 1  # 進場會落在第幾波
        late = bool((wave >= C.LATE_WAVE and gain >= C.LATE_WAVE_GAIN) or gain >= C.LATE_GAIN)
        name = "末升段" if late else ("初升段" if wave == 1 else "主升段")
        return {"name": name, "wave": wave, "gain": round(float(gain), 3), "base": round(base, 2), "late": late}
    base_i = s + int(np.argmax(h[s:t + 1]))
    base = float(h[base_i])
    drop = 1 - c[t] / base if base > 0 else 0
    lows = [p for p in confirmed(pivots, t, "L") if p.idx > base_i]
    waves, last = 0, base
    for p in lows:
        if p.price <= last / (1 + C.WAVE_MIN):
            waves += 1
            last = p.price
    wave = waves + 1
    late = bool((wave >= C.LATE_WAVE and drop >= C.LATE_WAVE_GAIN * 0.6) or drop >= C.LATE_GAIN / 2)
    name = "末跌段" if late else ("初跌段" if wave == 1 else "主跌段")
    return {"name": name, "wave": wave, "gain": round(float(-drop), 3), "base": round(base, 2), "late": late}


# ------------------------------------------------------------------
# K 線
# ------------------------------------------------------------------
def kbar(o, h, l, c, prev_c):
    rng = h - l
    body = abs(c - o)
    upper = h - max(o, c)
    lower = min(o, c) - l
    chg = c / prev_c - 1 if prev_c else 0.0
    return {
        "chg": chg,
        "red": c > o,
        "black": c < o,
        "body_pct": body / prev_c if prev_c else 0.0,
        "upper_ratio": upper / rng if rng > 0 else 0.0,
        "lower_ratio": lower / rng if rng > 0 else 0.0,
        "solid_red": c > o and chg >= C.ENTRY_MIN_CHG,
        "solid_black": c < o and chg <= -C.ENTRY_MIN_CHG,
        "long_red": c > o and body / prev_c >= C.LONG_BODY if prev_c else False,
        "long_black": c < o and body / prev_c >= C.LONG_BODY if prev_c else False,
        "up_black": chg > 0 and c < o,      # 價漲的黑K（做多不進場）
        "down_red": chg < 0 and c > o,      # 價跌的紅K（做空不進場）
    }


# ------------------------------------------------------------------
# 成交量
# ------------------------------------------------------------------
def volume_tags(o, h, l, c, v, base, trend, t, high_zone, low_zone):
    """回傳 (今天的量, 近期重要的量)。base[i] = 第 i 天之前的 5 日均量（基本量）。"""
    def ratio(i):
        return v[i] / base[i] if base[i] and base[i] > 0 else 0.0

    today = []
    r = ratio(t)
    chg = c[t] / c[t - 1] - 1
    if r >= C.HUGE_VOL:
        today.append("爆大量")
    elif r >= C.BIG_VOL and chg > 0:
        today.append("攻擊量")
    if r >= C.BIG_VOL and chg > 0:
        today.append("進貨量")
    if r >= C.BIG_VOL and chg < 0:
        today.append("出貨量")
    if chg < 0 and 0 < r <= C.DRY_VOL:
        today.append("量縮")

    recent = []
    for k in range(max(1, t - 20), t):
        rk = ratio(k)
        ck = c[k] / c[k - 1] - 1
        after = slice(k + 1, t + 1)
        when = k - t  # 負數：幾天前
        if k >= t - 10 and ck < 0 and 0 < rk <= C.DRY_VOL and l[after].min() >= l[k]:
            recent.append(("止跌量", when))
        if rk >= C.BIG_VOL and high_zone[k]:
            brk = [j for j in range(k + 1, t + 1) if c[j] > h[k]]
            if brk:
                j = brk[0]
                if j - k <= 3:
                    recent.append(("換手量", when))
                elif c[k + 1:j].min() < c[k]:
                    recent.append(("調節量", when))
        if k >= t - 10 and rk >= C.BIG_VOL and trend[k] == BEAR and low_zone[k]:
            if l[after].min() >= l[k] and any(c[j] > o[j] and c[j] > h[j - 1] for j in range(k + 1, t + 1)):
                recent.append(("搶反彈量", when))
    # 同一種量只留最近一次
    seen, out = set(), []
    for tag, when in sorted(recent, key=lambda x: -x[1]):
        if tag not in seen:
            seen.add(tag)
            out.append((tag, when))
    return today, out


# ------------------------------------------------------------------
# 週線支撐壓力
# ------------------------------------------------------------------
def weekly_pivots(df):
    """用已收完的週K 5 週均線轉折波，回傳 (週線頭, 週線底)，每筆為 (price, idx_day, conf_day)。
    idx_day／conf_day 為該週週五的 epoch 天數，第 t 天只看 conf_day <= days[t] 且近一年內的轉折，避免前視偏差。"""
    w = (df.set_index("date")[["open", "high", "low", "close"]]
         .resample("W-FRI").agg({"open": "first", "high": "max", "low": "min", "close": "last"})
         .dropna())
    if len(w) < 12:
        return [], []
    # 最後一週若還沒收完（最後交易日早於該週週五），不納入計算
    last_d = pd.Timestamp(df["date"].iloc[-1])
    if w.index[-1] > last_d:
        w = w.iloc[:-1]
        if len(w) < 12:
            return [], []
    wh, wl, wc = (w[k].to_numpy(float) for k in ("high", "low", "close"))
    wdays = w.index.to_numpy(dtype="datetime64[D]").astype(np.int64)
    piv, _, _ = turning_waves(wh, wl, wc, sma(wc, 5))
    heads = [(p.price, int(wdays[p.idx]), int(wdays[p.conf])) for p in piv if p.kind == "H"]
    lows = [(p.price, int(wdays[p.idx]), int(wdays[p.conf])) for p in piv if p.kind == "L"]
    return heads, lows


def weekly_levels(df):
    """用週K的 5 週均線轉折波，回傳 (週線頭的價位, 週線底的價位)。"""
    heads, lows = weekly_pivots(df)
    if not len(df):
        return [], []
    last_day = int(pd.Timestamp(df["date"].iloc[-1]).to_numpy().astype("datetime64[D]").astype(np.int64))
    return (
        [p for p, idx_d, conf_d in heads if conf_d <= last_day and idx_d >= last_day - 365],
        [p for p, idx_d, conf_d in lows if conf_d <= last_day and idx_d >= last_day - 365],
    )


# ------------------------------------------------------------------
# 一次算完
# ------------------------------------------------------------------
@dataclass
class Analysis:
    df: pd.DataFrame
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    v: np.ndarray
    ma: dict
    k: np.ndarray
    d: np.ndarray
    dif: np.ndarray
    osc: np.ndarray
    vbase: np.ndarray           # 第 i 天之前的 5 日均量
    pivots: list
    pivots20: list              # 月線（20 日）長期轉折波，算位階用
    wave_state: int             # 目前在均線上(1)／下(-1)
    wave_start: int             # 目前這一群從第幾根開始
    trend: np.ndarray
    high_zone: np.ndarray
    low_zone: np.ndarray
    w_heads: list = field(default_factory=list)
    w_lows: list = field(default_factory=list)
    days: np.ndarray = field(default_factory=lambda: np.array([], dtype=np.int64))
    tangled_arr: np.ndarray = field(default_factory=lambda: np.array([], dtype=bool))
    _w_heads_piv: list = field(default_factory=list)
    _w_lows_piv: list = field(default_factory=list)
    _w_heads_orig: list = field(default_factory=list)
    _w_lows_orig: list = field(default_factory=list)

    @property
    def t(self):
        return len(self.c) - 1

    def heads(self, t=None):
        return confirmed(self.pivots, self.t if t is None else t, "H")

    def lows(self, t=None):
        return confirmed(self.pivots, self.t if t is None else t, "L")

    def w_heads_at(self, t=None):
        """第 t 天可見的近一年週線頭價位（無前視偏差）；若測試手動覆寫 w_heads 則保留覆寫值。"""
        if self.w_heads != self._w_heads_orig:
            return list(self.w_heads)
        t = self.t if t is None else t
        if not len(self.days):
            return list(self.w_heads)
        d = int(self.days[t])
        return [p for p, idx_d, conf_d in self._w_heads_piv if conf_d <= d and idx_d >= d - 365]

    def w_lows_at(self, t=None):
        """第 t 天可見的近一年週線底價位（無前視偏差）；若測試手動覆寫 w_lows 則保留覆寫值。"""
        if self.w_lows != self._w_lows_orig:
            return list(self.w_lows)
        t = self.t if t is None else t
        if not len(self.days):
            return list(self.w_lows)
        d = int(self.days[t])
        return [p for p, idx_d, conf_d in self._w_lows_piv if conf_d <= d and idx_d >= d - 365]

    def ma_at(self, n, t=None):
        return float(self.ma[n][self.t if t is None else t])

    def ma_up(self, n, t=None, days=1):
        t = self.t if t is None else t
        return self.ma[n][t] > self.ma[n][t - days]

    def ma_down(self, n, t=None, days=1):
        t = self.t if t is None else t
        return self.ma[n][t] < self.ma[n][t - days]

    def bull_aligned(self, t=None):
        """四線多排：5 > 10 > 20 > 60，而且都向上。"""
        t = self.t if t is None else t
        m = [self.ma[n][t] for n in C.MA_LIST]
        return all(a > b for a, b in zip(m, m[1:])) and all(self.ma_up(n, t) for n in C.MA_LIST)

    def bear_aligned(self, t=None):
        t = self.t if t is None else t
        m = [self.ma[n][t] for n in C.MA_LIST]
        return all(a < b for a, b in zip(m, m[1:])) and all(self.ma_down(n, t) for n in C.MA_LIST)

    def tangled(self, t=None, lines=(5, 10, 20)):
        """均線糾結：幾條均線彼此差距很小。"""
        t = self.t if t is None else t
        if lines == (5, 10, 20) and len(self.tangled_arr) > t:
            return bool(self.tangled_arr[t])
        m = [self.ma[n][t] for n in lines]
        mn = min(m)
        return bool(mn > 0 and max(m) / mn - 1 <= C.TANGLE_MAX)

    def kbar(self, t=None):
        t = self.t if t is None else t
        return kbar(self.o[t], self.h[t], self.l[t], self.c[t], self.c[t - 1])

    def vol_ratio(self, t=None):
        t = self.t if t is None else t
        b = self.vbase[t]
        return float(self.v[t] / b) if b and b > 0 else 0.0

    def up_streak(self, t=None):
        """到第 t 天為止連續收漲幾天。"""
        t = self.t if t is None else t
        n = 0
        while t - n >= 1 and self.c[t - n] > self.c[t - n - 1]:
            n += 1
        return n

    def down_streak(self, t=None):
        t = self.t if t is None else t
        n = 0
        while t - n >= 1 and self.c[t - n] < self.c[t - n - 1]:
            n += 1
        return n


def analyze(df, weekly=True):
    """df：一檔股票的日K（date, open, high, low, close, volume），依日期排序。"""
    df = df.sort_values("date").reset_index(drop=True)
    o, h, l, c, v = (df[k].to_numpy(float) for k in ("open", "high", "low", "close", "volume"))
    days = df["date"].to_numpy(dtype="datetime64[D]").astype(np.int64)
    ma = {n: sma(c, n) for n in C.MA_LIST}
    k, d = kd(h, l, c)
    dif, _, osc = macd(c)
    vbase = np.r_[np.nan, sma(v, 5)[:-1]]
    pivots, ws, wst = turning_waves(h, l, c, ma[5], merge=C.MERGE_WIDTH)
    pivots20, _, _ = turning_waves(h, l, c, ma[20])
    trend = trend_series(c, pivots)
    hi60 = pd.Series(h).rolling(60, min_periods=20).max().to_numpy()
    lo60 = pd.Series(l).rolling(60, min_periods=20).min().to_numpy()
    high_zone = c >= hi60 * C.HIGH_ZONE
    low_zone = c <= lo60 * C.LOW_ZONE
    m3 = np.vstack([ma[5], ma[10], ma[20]])
    mn3 = np.min(m3, axis=0)
    mx3 = np.max(m3, axis=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        tangled_arr = (mn3 > 0) & ((mx3 / mn3 - 1) <= C.TANGLE_MAX)
    w_hp, w_lp = weekly_pivots(df) if weekly else ([], [])
    last_day = int(days[-1]) if len(days) else 0
    wh = [p for p, idx_d, conf_d in w_hp if conf_d <= last_day and idx_d >= last_day - 365]
    wl = [p for p, idx_d, conf_d in w_lp if conf_d <= last_day and idx_d >= last_day - 365]
    return Analysis(df, o, h, l, c, v, ma, k, d, dif, osc, vbase, pivots, pivots20, ws, wst, trend,
                    high_zone, low_zone, wh, wl, days, tangled_arr, w_hp, w_lp, list(wh), list(wl))
