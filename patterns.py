"""進場位置判斷，加上做多／做空的排除條件。

流程：
  find_setups(a, t)  → 第 t 天收盤後，明天可能出現的進場位置（只差最後一根進場 K）
  evaluate(a, t, rs) → 算出明天的觸發條件、套用排除條件、打分數，回傳多方／空方各一筆（或 None）
  confirmed_today(a, rs) → 昨天的預備名單，今天收盤是否已經走出進場 K
"""
import math

import numpy as np

import config as C
from indicators import BEAR, BULL, RANGE, TREND_NAME, position

LONG = {
    "L1": "打底完成突破",
    "L2": "回後買上漲",
    "L3": "突破盤整上頸線",
    "L4": "橫盤／一字底突破",
    "L5": "突破大量黑K",
    "L6": "ABC修正突破切線",
    "L7": "假跌破真上漲",
}
SHORT = {
    "S1": "盤頭確認",
    "S2": "彈後空下跌",
    "S3": "跌破盤整下頸線",
    "S4": "跌破橫盤／一字底",
    "S5": "反彈後跌破紅K低點",
    "S6": "假突破真下跌",
}
TITLES = {**LONG, **SHORT}
# 同一天同一邊有好幾個位置時，先用排在前面的（轉折、突破優先）
ORDER = ["L1", "L6", "L7", "L3", "L4", "L5", "L2", "S1", "S6", "S3", "S4", "S5", "S2"]


# ------------------------------------------------------------------
# 小工具
# ------------------------------------------------------------------
def f2(x):
    """價格顯示用：最多兩位小數。"""
    return f"{round(float(x), 2):g}"


def tick(p):
    """台股升降單位。"""
    if p < 10:
        return 0.01
    if p < 50:
        return 0.05
    if p < 100:
        return 0.1
    if p < 500:
        return 0.5
    if p < 1000:
        return 1.0
    return 5.0


def tick_below(p):
    """往下跳一檔的升降單位（修正 10/50/100/500/1000 交界減一檔）。"""
    if p <= 10:
        return 0.01
    if p <= 50:
        return 0.05
    if p <= 100:
        return 0.1
    if p <= 500:
        return 0.5
    if p <= 1000:
        return 1.0
    return 5.0


def round_up(p):
    t = tick(p)
    return round(math.ceil(p / t - 1e-9) * t, 2)


def round_down(p):
    t = tick(p)
    return round(math.floor(p / t + 1e-9) * t, 2)


def step_down(p):
    """往下退一檔（正確處理階梯交界，如 100.0 -> 99.9、50.0 -> 49.95、500.0 -> 499.5）。"""
    return round_down(round(p - tick_below(p), 2))


def step_up(p):
    """往上進一檔。"""
    return round_up(round(p + tick(p), 2))


def group(a, t):
    """第 t 天所在的轉折群：(狀態 1=均線上／-1=均線下, 群的第一根)。"""
    from indicators import visible
    last = visible(a.pivots, t)
    if not last:
        return None, 0
    p = last[-1]
    start = p.cross if 0 <= p.cross <= t else p.conf
    return (1 if p.kind == "L" else -1), start


def box(a, t, lookback=60):
    """盤整區：最近兩個頭、兩個底都在 lookback 天內 → (上頸線, 下頸線, 起點)。"""
    hs = [p for p in a.heads(t) if p.idx >= t - lookback][-2:]
    ls = [p for p in a.lows(t) if p.idx >= t - lookback][-2:]
    if len(hs) < 2 or len(ls) < 2:
        return None
    upper = max(p.price for p in hs)
    lower = min(p.price for p in ls)
    if lower <= 0:
        return None
    width = upper / lower - 1
    if not (C.BOX_MIN_WIDTH <= width <= C.BOX_MAX_WIDTH):
        return None
    start = min(p.idx for p in hs + ls)
    return upper, lower, start


def flat_window(a, t, max_n=10):
    """K 線橫盤：結尾在第 t 天、最長的橫盤天數（至少 FLAT_DAYS 天）。"""
    best = None
    for n in range(C.FLAT_DAYS, max_n + 1):
        s = t - n + 1
        if s < 1:
            break
        hi, lo = a.h[s:t + 1].max(), a.l[s:t + 1].min()
        if hi / lo - 1 <= C.FLAT_MAX_WIDTH:
            best = (n, float(hi), float(lo))
        else:
            break
    return best


def tangle_window(a, t):
    """一字底／一字橫盤：近 TANGLE_DAYS 天大多數時候 5、10、20 日線糾結。"""
    n = C.TANGLE_DAYS
    if t < n + 20:
        return None
    s = t - n + 1
    if len(a.tangled_arr) > t:
        days = int(a.tangled_arr[s:t + 1].sum())
    else:
        days = sum(a.tangled(i) for i in range(s, t + 1))
    if days < n * 0.7:
        return None
    hi, lo = a.h[s:t + 1].max(), a.l[s:t + 1].min()
    if hi / lo - 1 > C.TANGLE_WIDTH:
        return None
    return n, float(hi), float(lo)


def drawdown_from_high(a, t, n=120):
    s = max(0, t - n)
    return 1 - a.c[t] / a.h[s:t + 1].max()


def rise_from_low(a, t, n=120):
    s = max(0, t - n)
    return a.c[t] / a.l[s:t + 1].min() - 1


def had_trend(a, t, kind, n=60):
    return bool((a.trend[max(0, t - n):t + 1] == kind).any())


# ------------------------------------------------------------------
# 進場位置
# ------------------------------------------------------------------
def _vol_req(key):
    """依 config 決定進場量能門檻，回傳 (need_vol, vol_mode, need_vol_ma5)。
    vol_mode 支援 "none" / "ma5" / "both"（以及單獨設 ENTRY_VOL 時的 "prev"）。"""
    if not key.startswith("L"):
        return 0, "none", 0
    p_req = C.ENTRY_VOL or 0
    m_req = (C.ENTRY_VOL_L5_MA5 if key == "L5" else C.ENTRY_VOL_MA5) or 0
    if p_req > 0 and m_req > 0:
        return p_req, "both", m_req
    if m_req > 0:
        return m_req, "ma5", m_req
    if p_req > 0:
        return p_req, "prev", 0
    return 0, "none", 0


def find_setups(a, t):
    """回傳 [(key, level, stop, need_vol, note)]。level = 型態本身要突破／跌破的價位（沒有就 None）。"""
    out = []
    c, h, l = a.c, a.h, a.l
    tr = a.trend[t]
    st, gs = group(a, t)
    H, L = a.heads(t), a.lows(t)
    ma5, ma20, ma60 = a.ma[5][t], a.ma[20][t], a.ma[60][t]
    bx = box(a, t)

    # ---------- 多方 ----------
    # L1 打底完成：空頭下跌低檔，底不再破，明天突破頸線（最近的頭）→ 多頭確認
    if tr != BULL and len(L) >= 2 and len(H) >= 1 and had_trend(a, t, BEAR) and drawdown_from_high(a, t) >= 0.2:
        l0, l1 = L[-2], L[-1]
        neck = [p.price for p in H if p.idx > l0.idx]
        if l1.price >= l0.price * 0.97 and neck and not a.ma_down(20, t):
            lvl = max(neck)
            if c[t] < lvl:
                out.append(("L1", lvl, lvl * (1 - C.STOP_BUFFER), _vol_req("L1")[0],
                            f"頸線 {f2(lvl)}，底 {f2(l0.price)}→{f2(l1.price)}"))

    # L2 回後買上漲：多頭回檔，不破前低、不破月線，明天站回 5 日線
    if tr == BULL and st == -1 and c[t] < ma5 and L and a.ma_up(20, t):
        pull_low = float(l[gs:t + 1].min())
        if pull_low > L[-1].price and (c[gs:t + 1] >= a.ma[20][gs:t + 1]).all():
            out.append(("L2", None, pull_low, _vol_req("L2")[0],
                        f"回檔低點 {f2(pull_low)}，前低 {f2(L[-1].price)}"))

    # L3 突破盤整上頸線／L7 假跌破真上漲（獨立分離）
    if tr == RANGE and bx and not a.ma_down(20, t) and (c[t] > ma60 or a.ma_up(60, t)):
        upper, lower, s = bx
        if lower <= c[t] < upper and not (had_trend(a, t, BEAR) and drawdown_from_high(a, t) >= 0.2):
            out.append(("L3", upper, upper * (1 - C.STOP_BUFFER), _vol_req("L3")[0],
                        f"上頸線 {f2(upper)}／下頸線 {f2(lower)}"))
            w_s = max(s, t - 5)
            if (c[w_s:t] < lower).any() or l[t] < lower:
                fake_lo = float(l[w_s:t + 1].min())
                out.append(("L7", None, fake_lo, _vol_req("L7")[0],
                            f"假跌破下頸線 {f2(lower)} 後站回，低點 {f2(fake_lo)}"))

    # L4 K 線橫盤（多頭中）或一字底（均線糾結）突破
    tw = tangle_window(a, t)
    fw = flat_window(a, t)
    if tw:
        n, hi, lo = tw
        out.append(("L4", hi, lo, _vol_req("L4")[0], f"底部狹幅盤整 {n} 天，{f2(lo)}–{f2(hi)}"))
    elif fw and tr == BULL:
        n, hi, lo = fw
        out.append(("L4", hi, lo, _vol_req("L4")[0], f"K線橫盤 {n} 天，{f2(lo)}–{f2(hi)}"))

    # L5 突破大量黑K（3 日內）／強勢股回檔 1～2 天續攻
    if tr == BULL or (c[t] > ma20 and a.ma_up(20, t)):
        for k in range(t, max(t - C.REBOUND_DAYS, 1), -1):
            kb = a.kbar(k)
            if not (kb["black"] and kb["chg"] < 0):
                continue
            big = a.vol_ratio(k) >= C.BIG_VOL and (l[k] < l[k - 1] or c[k] < a.ma[5][k])
            strong = c[k - 1] / c[max(0, k - 11)] - 1 >= 0.10
            if (big or strong) and (c[k:t + 1] <= h[k]).all():
                out.append(("L5", float(h[k]), float(l[k:t + 1].min()), _vol_req("L5")[0],
                            f"{'大量' if big else ''}黑K高點 {f2(h[k])}（{'今天' if k == t else f'{t - k} 天前'}）"))
                break

    # L6 ABC 修正突破下降切線：多頭（月線向上）修正出頭頭低、底底低，明天突破切線
    if a.ma_up(20, t) and c[t] >= ma20:
        recent = [p for p in H if p.idx >= t - 60]
        if len(recent) >= 2:
            A = max(recent, key=lambda p: p.price)
            after = [p for p in recent if p.idx > A.idx and p.price < A.price]
            lows_after = [p for p in L if p.idx > A.idx]
            if after and len(lows_after) >= 2 and lows_after[-1].price < lows_after[-2].price:
                B = after[-1]
                if B.idx - A.idx >= 5:
                    slope = (B.price - A.price) / (B.idx - A.idx)
                    line = A.price + slope * (np.arange(t + 2) - A.idx)
                    if (c[A.idx + 1:t + 1] <= line[A.idx + 1:t + 1] * 1.01).all():
                        lvl = float(line[t + 1])
                        if c[t] < lvl:
                            out.append(("L6", lvl, lows_after[-1].price, _vol_req("L6")[0],
                                        f"切線 {f2(A.price)}→{f2(B.price)}，明天約 {lvl:.2f}"))

    # ---------- 空方 ----------
    # S1 盤頭確認：多頭上漲高檔，頭不再過高，明天跌破頸線（最近的底）→ 空頭確認
    if tr != BEAR and len(H) >= 2 and len(L) >= 1 and had_trend(a, t, BULL) and rise_from_low(a, t) >= 0.2:
        h0, h1 = H[-2], H[-1]
        neck = [p.price for p in L if p.idx > h0.idx]
        if h1.price <= h0.price * 1.03 and neck and not a.ma_up(20, t):
            lvl = min(neck)
            if c[t] > lvl:
                out.append(("S1", lvl, lvl * (1 + C.STOP_BUFFER), 0,
                            f"頸線 {f2(lvl)}，頭 {f2(h0.price)}→{f2(h1.price)}"))

    # S2 彈後空下跌：空頭反彈，不過前高、不過月線，明天跌破 5 日線
    if tr == BEAR and st == 1 and c[t] > ma5 and H and a.ma_down(20, t):
        bounce_hi = float(h[gs:t + 1].max())
        if bounce_hi < H[-1].price and (c[gs:t + 1] <= a.ma[20][gs:t + 1]).all():
            out.append(("S2", None, bounce_hi, 0, f"反彈高點 {f2(bounce_hi)}，前高 {f2(H[-1].price)}"))

    # S3 跌破盤整下頸線／S6 假突破真下跌（獨立分離）
    if tr == RANGE and bx and not a.ma_up(20, t) and (c[t] < ma60 or a.ma_down(60, t)):
        upper, lower, s = bx
        if lower < c[t] <= upper and not (had_trend(a, t, BULL) and rise_from_low(a, t) >= 0.2):
            out.append(("S3", lower, lower * (1 + C.STOP_BUFFER), 0,
                        f"下頸線 {f2(lower)}／上頸線 {f2(upper)}"))
            w_s = max(s, t - 5)
            if (c[w_s:t] > upper).any() or h[t] > upper:
                fake_hi = float(h[w_s:t + 1].max())
                out.append(("S6", None, fake_hi, 0,
                            f"假突破上頸線 {f2(upper)} 後跌回，高點 {f2(fake_hi)}"))

    # S4 跌破一字底（均線糾結）／空頭中的 K 線橫盤
    if tw:
        n, hi, lo = tw
        out.append(("S4", lo, hi, 0, f"狹幅盤整 {n} 天，{f2(lo)}–{f2(hi)}"))
    elif fw and tr == BEAR:
        n, hi, lo = fw
        out.append(("S4", lo, hi, 0, f"K線橫盤 {n} 天，{f2(lo)}–{f2(hi)}"))

    # S5 空頭紅K反彈 1～2 天後，黑K跌破紅K低點
    if tr == BEAR:
        reds = [k for k in (t, t - 1) if a.kbar(k)["red"] and a.c[k] > a.c[k - 1]]
        if reds and t - 2 >= 0 and not (a.kbar(t - 2)["red"] and a.c[t - 2] > a.c[t - 3]):
            k = min(reds)
            if (c[k:t + 1] >= l[k]).all():
                out.append(("S5", float(l[k]), float(h[k:t + 1].max()), 0, f"反彈紅K低點 {f2(l[k])}"))

    return out


# ------------------------------------------------------------------
# 明天的觸發價
# ------------------------------------------------------------------
def trigger(a, t, side, level):
    """做多：明天收盤要站上 5 日線、突破今天高點、漲 2% 以上、過型態價位，取最高的。
    做空：反過來取最低的。"""
    ma5_need = float(a.c[t - 3:t + 1].mean())  # 明天收盤 >= 前 4 天收盤平均 ⇔ 站上明天的 5 日線
    if side > 0:
        p = max(a.h[t], ma5_need, a.c[t] * (1 + C.ENTRY_MIN_CHG), level or 0)
        return round_up(float(p))
    p = min(a.l[t], ma5_need, a.c[t] * (1 - C.ENTRY_MIN_CHG), level if level is not None else math.inf)
    return round_down(float(p))


# ------------------------------------------------------------------
# 排除條件
# ------------------------------------------------------------------
def next_ma(a, t, n, price):
    """明天收盤＝price 時，明天的 n 日均線。"""
    return (float(a.c[t - n + 2:t + 1].sum()) + price) / n


def aligned_tomorrow(a, t, side, price):
    """明天收盤＝price 時，5、10、20 日線是否 3 線多排（空排）且方向向上（向下）；
    再加上季線也同向就是 4 線。回傳 (3線, 4線)。"""
    m = {n: next_ma(a, t, n, price) for n in (5, 10, 20, 60)}
    now = {n: float(a.ma[n][t]) for n in (5, 10, 20, 60)}
    if side > 0:
        three = m[5] > m[10] > m[20] and all(m[n] > now[n] for n in (5, 10, 20)) and price > m[20]
        four = three and m[20] > m[60] and m[60] > now[60]
    else:
        three = m[5] < m[10] < m[20] and all(m[n] < now[n] for n in (5, 10, 20)) and price < m[20]
        four = three and m[20] < m[60] and m[60] < now[60]
    return three, four


def below_ma20(a, t, trig):
    """明天收在觸發價時，仍在明天的月線下（個股月線下短多）。"""
    return C.LONG_BELOW_MA20 and trig < next_ma(a, t, 20, trig)


def stop_plan(side, trig, level, method):
    """依型態設停損；不足 STOP_MIN 自動放寬至下限，超過 STOP_MAX 依 STOP_OVER_CAP 夾在上限或改固定 STOP_PCT。
    回傳 (停損價, 說明)。"""
    if level is not None and level > 0:
        # 突破點剛好就是觸發價時，停損放在下面一檔（做空放上面一檔），避免收在進場價就出場
        if side > 0 and level >= trig:
            level = step_down(trig)
        if side < 0 and level <= trig:
            level = step_up(trig)
        dist = (trig - level) / trig if side > 0 else (level - trig) / trig
        if 0 <= dist < C.STOP_MIN:
            floor = trig * (1 - C.STOP_MIN) if side > 0 else trig * (1 + C.STOP_MIN)
            return (round_down(floor) if side > 0 else round_up(floor)), f"{method}（放寬至 {C.STOP_MIN:.0%}）"
        if C.STOP_MIN <= dist <= C.STOP_MAX:
            return (round_down(level) if side > 0 else round_up(level)), method
        if dist > C.STOP_MAX and C.STOP_OVER_CAP:
            cap = trig * (1 - C.STOP_MAX) if side > 0 else trig * (1 + C.STOP_MAX)
            return (round_down(cap) if side > 0 else round_up(cap)), f"{method}（上限 {C.STOP_MAX:.0%}）"
    fixed = trig * (1 - C.STOP_PCT) if side > 0 else trig * (1 + C.STOP_PCT)
    return (round_down(fixed) if side > 0 else round_up(fixed)), f"固定 {C.STOP_PCT:.0%}"


STOP_METHOD = {
    "L1": "頸線停損", "L2": "轉折低點", "L3": "頸線緩衝", "L4": "橫盤下緣", "L5": "回檔低點", "L6": "轉折低點",
    "L7": "假跌破低點", "S1": "頸線停損", "S2": "轉折高點", "S3": "頸線緩衝", "S4": "橫盤上緣", "S5": "反彈高點",
    "S6": "假突破高點",
}


def _divergence(a, t, side):
    """量價背離：價格 3 天往同方向走，量卻縮。"""
    c, v = a.c, a.v
    price = c[t] > c[t - 3] if side > 0 else c[t] < c[t - 3]
    return price and v[t - 2:t + 1].mean() < v[t - 5:t - 2].mean()


def rules_long(a, t, key, trig):
    """回傳違反的排除條件（空的＝通過）。"""
    bad = []
    c, ma20 = a.c, a.ma[20][t]
    kb = a.kbar(t)
    m20 = next_ma(a, t, 20, trig)
    under_m20 = trig < m20
    if under_m20 and not C.LONG_BELOW_MA20:
        bad.append("盤底還沒突破月線")
    if a.up_streak(t) >= 2:
        bad.append("明天是上漲第3根以上，勿追高")
    bias = c[t] / ma20 - 1
    spread = a.ma[5][t] / ma20 - 1
    if _divergence(a, t, 1) and a.k[t] >= C.KD_HIGH and bias >= C.BIAS_MAX and spread >= C.MA_SPREAD_MAX:
        bad.append("量價背離＋KD高檔＋乖離過大＋均線開口大")
    if C.USE_WEEKLY_PRESSURE_LONG:
        above = [x for x in a.w_heads_at(t) if x > trig]
        if above and min(above) / trig - 1 <= C.WEEKLY_PRESSURE:
            bad.append(f"週線壓力 {f2(min(above))} 不到 5%")
    if key in ("L2", "L5") and a.trend[t] != BULL:
        bad.append("回檔已跌破前低")
    if a.trend[t] == BEAR and key not in ("L1", "L4", "L6"):
        bad.append("一般空頭的反彈")
    if under_m20:
        if C.LONG_BELOW_MA20:
            # 月線下短多：5 日線要站上 10 日線、而且向上
            m5, m10 = next_ma(a, t, 5, trig), next_ma(a, t, 10, trig)
            if not (m5 > m10 and m5 > a.ma[5][t]):
                bad.append("月線下短多：5 日線還沒站上 10 日線向上")
    elif C.REQUIRE_3LINE:
        if key not in ("L1", "L4", "L6", "L7") and not aligned_tomorrow(a, t, 1, trig)[0]:
            bad.append("進場時均線還不是 3 線多排向上")
    else:
        if key in ("L2", "L5") and not (m20 > ma20):
            bad.append("進場時月線還沒向上")
    if a.high_zone[t] and c[t] / c[t - 5] - 1 >= 0.15 and kb["long_red"] and a.vol_ratio(t) >= C.BIG_VOL:
        bad.append("連續急漲的大量長紅K高檔")
    # 高檔爆量長上影線是壓力，離高點不到 5% 先等
    for k in range(max(1, t - 20), t + 1):
        if a.high_zone[k] and a.vol_ratio(k) >= C.HUGE_VOL and a.kbar(k)["upper_ratio"] >= 0.5:
            if a.h[k] > trig and a.h[k] / trig - 1 < C.SHADOW_PRESSURE:
                bad.append(f"上方 {f2(a.h[k])} 有爆量長上影線壓力")
                break
    # 高檔連 2 日爆量，回檔連 3 黑，回後買上漲不進
    if key == "L2":
        st, gs = group(a, t)
        for k in range(max(1, gs - 10), gs + 1):
            if a.high_zone[k] and a.vol_ratio(k) >= C.HUGE_VOL and a.vol_ratio(k - 1) >= C.HUGE_VOL:
                blacks = [a.kbar(j)["black"] for j in range(k + 1, t + 1)]
                run = max((len(s) for s in "".join("b" if x else " " for x in blacks).split()), default=0)
                if run >= 3:
                    bad.append("高檔連2日爆量、回檔連3黑")
                    break
    return bad


def rules_short(a, t, key, trig):
    bad = []
    c, ma20 = a.c, a.ma[20][t]
    kb = a.kbar(t)
    m20 = next_ma(a, t, 20, trig)
    if trig > m20:
        bad.append("盤頭還沒跌破月線")
    if a.down_streak(t) >= 2:
        bad.append("明天是下跌第3根以上，勿殺低")
    bias = c[t] / ma20 - 1
    spread = a.ma[5][t] / ma20 - 1
    if _divergence(a, t, -1) and a.k[t] <= C.KD_LOW and bias <= -C.BIAS_MAX and spread <= -C.MA_SPREAD_MAX:
        bad.append("量價背離＋KD低檔＋乖離過大＋均線開口大")
    if C.USE_WEEKLY_PRESSURE_SHORT:
        below = [x for x in a.w_lows_at(t) if x < trig]
        if below and 1 - max(below) / trig <= C.WEEKLY_PRESSURE:
            bad.append(f"週線支撐 {f2(max(below))} 不到 5%")
    if key in ("S2", "S5") and a.trend[t] != BEAR:
        bad.append("反彈已突破前高")
    if a.trend[t] == BULL and key not in ("S1", "S4"):
        bad.append("一般多頭的回檔")
    if trig <= m20:
        if C.REQUIRE_3LINE:
            if key not in ("S1", "S4", "S6") and not aligned_tomorrow(a, t, -1, trig)[0]:
                bad.append("進場時均線還不是 3 線空排向下")
        else:
            if key in ("S2", "S5") and not (m20 < ma20):
                bad.append("進場時月線還沒向下")
    if a.low_zone[t] and 1 - c[t] / c[t - 5] >= 0.15 and kb["long_black"] and a.vol_ratio(t) >= C.BIG_VOL:
        bad.append("連續急跌的大量長黑K低檔")
    return bad


# ------------------------------------------------------------------
# 打分數（排序用，0～100）
# ------------------------------------------------------------------
def score(a, t, side, key, pos, rs, gap, vol_recent, vol_today, three=False, four=False):
    s = 50.0
    ma20 = a.ma[20][t]
    slope = a.ma[20][t] / a.ma[20][t - 5] - 1
    bias = a.c[t] / ma20 - 1
    if side > 0:
        s += {"初升段": 15, "主升段": 5}.get(pos["name"], 0)
        s += 10 if (a.bull_aligned(t) or four) else (5 if three else 0)
        s += max(0.0, min(10.0, slope * 200))
        s -= max(0.0, min(15.0, (bias - 0.08) * 100))
        s += max(0.0, min(10.0, (rs - 50) / 5)) if rs is not None else 0
        s += 3 if a.osc[t] > a.osc[t - 1] else 0
        s += 2 if a.k[t] > a.k[t - 1] else 0
        tags = {x for x, _ in vol_recent}
        s += 5 if "換手量" in tags else 0
        s += 3 if "止跌量" in tags else 0
        s -= 8 if "出貨量" in vol_today and a.high_zone[t] else 0
        s += 3 if key == "L7" else 0
    else:
        s += {"初跌段": 15, "主跌段": 5}.get(pos["name"], 0)
        s += 10 if (a.bear_aligned(t) or four) else (5 if three else 0)
        s += max(0.0, min(10.0, -slope * 200))
        s -= max(0.0, min(15.0, (-bias - 0.08) * 100))
        s += max(0.0, min(10.0, (50 - rs) / 5)) if rs is not None else 0
        s += 3 if a.osc[t] < a.osc[t - 1] else 0
        s += 2 if a.k[t] < a.k[t - 1] else 0
        tags = {x for x, _ in vol_recent}
        s -= 5 if "止跌量" in tags or "搶反彈量" in tags else 0
        s += 3 if key == "S6" else 0
    s -= max(0.0, min(8.0, gap * 100))
    return int(round(max(0.0, min(100.0, s))))


# ------------------------------------------------------------------
# 組合：一檔股票、一天 → 多方／空方各一筆
# ------------------------------------------------------------------
def _checks(a, t, side, key, pos, vol_today, vol_recent, bad):
    tr = a.trend[t]
    want = BULL if side > 0 else BEAR
    reversal = key in ("L1", "L6", "S1")
    trend_ok = tr == want or (reversal and tr != -want) or key in ("L3", "L4", "L7", "S3", "S4", "S6")
    aligned = a.bull_aligned(t) if side > 0 else a.bear_aligned(t)
    ma20_ok = a.ma_up(20, t) if side > 0 else a.ma_down(20, t)
    k_dir = "向上" if a.k[t] > a.k[t - 1] else "向下"
    osc_dir = "增加" if a.osc[t] > a.osc[t - 1] else "減少"
    tags = vol_today + [f"{x}（{-w}天前）" for x, w in vol_recent]
    return [
        {"step": "趨勢", "ok": bool(trend_ok), "text": TREND_NAME[tr] + ("（轉折中）" if reversal and tr != want else "")},
        {"step": "均線", "ok": bool(ma20_ok), "text": ("四線多排" if side > 0 else "四線空排") if aligned
            else ("月線上揚" if a.ma_up(20, t) else "月線下彎" if a.ma_down(20, t) else "月線走平")},
        {"step": "位階", "ok": not pos["late"], "text": f"{pos['name']}（第{pos['wave']}波，{pos['gain']:+.0%}）"},
        {"step": "成交量", "ok": True, "text": "、".join(tags) if tags else "量平"},
        {"step": "指標", "ok": True, "text": f"K {a.k[t]:.0f} {k_dir}，MACD柱{osc_dir}（參考）"},
        {"step": "排除條件", "ok": not bad, "text": "通過" if not bad else "；".join(bad)},
    ]


def evaluate(a, t, rs=None, vol_info=None):
    """回傳 {"long": dict|None, "short": dict|None, "excluded": [dict]}。"""
    from indicators import volume_tags

    if vol_info is None:
        vol_info = volume_tags(a.o, a.h, a.l, a.c, a.v, a.vbase, a.trend, t, a.high_zone, a.low_zone)
    vol_today, vol_recent = vol_info
    setups = find_setups(a, t)
    setups.sort(key=lambda s: ORDER.index(s[0]))
    res = {"long": None, "short": None, "excluded": []}
    for key, level, stop, _nv, note in setups:
        side = 1 if key.startswith("L") else -1
        enabled = C.ENABLED_LONG if side > 0 else C.ENABLED_SHORT
        if enabled is not None and key not in enabled:
            continue
        slot = "long" if side > 0 else "short"
        if res[slot] is not None:
            continue
        trig = trigger(a, t, side, level)
        gap = trig / a.c[t] - 1 if side > 0 else 1 - trig / a.c[t]
        if gap > C.MAX_GAP:
            continue
        pos = position(a.c, a.h, a.l, a.pivots20, t, side)
        bad = rules_long(a, t, key, trig) if side > 0 else rules_short(a, t, key, trig)
        if pos["late"]:
            bad.append(f"位階：{pos['name']}不做")
        if rs is not None and side > 0 and rs < C.RS_MIN_LONG and not (C.EXEMPT_RS_REVERSAL and key == "L1"):
            bad.append(f"強度 {rs} 太弱，做多要強勢股")
        if rs is not None and side < 0 and rs > C.RS_MAX_SHORT and not (C.EXEMPT_RS_REVERSAL and key == "S1"):
            bad.append(f"強度 {rs} 太強，做空要弱勢股")
        need_vol, vol_mode, need_vol_ma5 = _vol_req(key)
        fixed = trig * (1 - C.STOP_PCT) if side > 0 else trig * (1 + C.STOP_PCT)
        use, method = stop_plan(side, trig, stop, STOP_METHOD.get(key, "型態停損"))
        three, four = aligned_tomorrow(a, t, side, trig)
        if side > 0 and below_ma20(a, t, trig):
            term = "月線下短多"
        elif four:
            term = "4 線" + ("多" if side > 0 else "空") + "排，可做長線"
        elif three:
            term = "3 線" + ("多" if side > 0 else "空") + "排"
        else:
            term = "短線"
        item = {
            "side": slot,
            "key": key,
            "title": TITLES[key],
            "note": note,
            "close": round(float(a.c[t]), 2),
            "trigger": trig,
            "gap_pct": round(float(gap) * 100, 2),
            "need_vol": need_vol,
            "vol_mode": vol_mode,
            "need_vol_ma5": need_vol_ma5,
            "vol5": int(round(float(a.v[t - 4:t + 1].mean()))),
            "vol_ref": int(round(float(a.v[t]))),   # 明天的「昨日量」：做多要 >= need_vol 倍
            "term": term,
            "ref": {  # 盤中檢查要用的數字
                "k": round(float(a.k[t]), 2),
                "low_n1": round(float(a.l[t - C.KD_N + 2:t + 1].min()), 2),
                "high_n1": round(float(a.h[t - C.KD_N + 2:t + 1].max()), 2),
                "ma20": round(float(a.ma[20][t]), 2),
            },
            "stop": {
                "use": use,          # 建議停損（依型態，下限 STOP_MIN、上限 STOP_MAX）
                "method": method,
                "fixed": round_down(fixed) if side > 0 else round_up(fixed),
                "trend": round(float(stop), 2) if stop else None,
            },
            "position": pos["name"],
            "trend": TREND_NAME[a.trend[t]],
            "rs": rs,
            "score": score(a, t, side, key, pos, rs, gap, vol_recent, vol_today, three=three, four=four),
            "checks": _checks(a, t, side, key, pos, vol_today, vol_recent, bad),
        }
        if bad:
            item["why"] = bad
            res["excluded"].append(item)
        else:
            res[slot] = item
    return res


def entry_bar_ok(a, t, side, trig, need_vol, vol_mode=None, need_vol_ma5=0):
    """第 t 天這根 K 是不是合格的進場 K（收盤確認）。回傳 (是否合格, 不合格原因)。"""
    kb = a.kbar(t)
    why = []
    if side > 0:
        if a.c[t] < trig:
            why.append("收盤沒到觸發價")
        if not kb["solid_red"]:
            why.append("不是漲 2% 以上的實體紅K")
        if kb["up_black"]:
            why.append("價漲的黑K")
        if kb["upper_ratio"] > C.MAX_SHADOW:
            why.append("上影線超過一半")
    else:
        if a.c[t] > trig:
            why.append("收盤沒到觸發價")
        if not kb["solid_black"]:
            why.append("不是跌 2% 以上的實體黑K")
        if kb["down_red"]:
            why.append("價跌的紅K")
        if kb["lower_ratio"] > C.MAX_SHADOW:
            why.append("下影線超過一半")
    if vol_mode == "none":
        pass
    elif vol_mode == "ma5":
        req = need_vol_ma5 or need_vol
        v5 = float(a.vbase[t]) if a.vbase[t] and not np.isnan(a.vbase[t]) else 0.0
        if req and v5 > 0 and a.v[t] < req * v5:
            why.append(f"量只有 5 日均量的 {a.v[t] / v5:.1f} 倍，要 {req} 倍")
    elif vol_mode == "both":
        if need_vol and a.v[t] < need_vol * a.v[t - 1]:
            why.append(f"量只有昨天的 {a.v[t] / max(a.v[t - 1], 1):.1f} 倍，要 {need_vol} 倍")
        req_m = need_vol_ma5 or need_vol
        v5 = float(a.vbase[t]) if a.vbase[t] and not np.isnan(a.vbase[t]) else 0.0
        if req_m and v5 > 0 and a.v[t] < req_m * v5:
            why.append(f"量只有 5 日均量的 {a.v[t] / v5:.1f} 倍，要 {req_m} 倍")
    elif need_vol and a.v[t] < need_vol * a.v[t - 1]:
        why.append(f"量只有昨天的 {a.v[t] / max(a.v[t - 1], 1):.1f} 倍，要 {need_vol} 倍")
    return not why, why


def confirmed_today(a, rs=None, rs_prev=None):
    """昨天收盤後的預備名單裡，今天收盤已經走出合格進場 K 的。"""
    t = a.t
    if t < 2:
        return []
    from indicators import analyze

    out = []
    rs_y = rs if rs_prev is None else rs_prev
    y = evaluate(analyze(a.df.iloc[:t]), t - 1, rs_y)  # 用到昨天為止的資料，跟昨晚的名單一致
    for slot in ("long", "short"):
        it = y[slot]
        if not it:
            continue
        side = 1 if slot == "long" else -1
        ok, _ = entry_bar_ok(a, t, side, it["trigger"], it["need_vol"],
                             it.get("vol_mode"), it.get("need_vol_ma5", 0))
        if ok:
            entry_px = float(a.c[t])
            use, method = stop_plan(side, entry_px, it["stop"].get("trend"), STOP_METHOD.get(it["key"], "型態停損"))
            stop_k = float(a.l[t]) if side > 0 else float(a.h[t])
            fixed = entry_px * (1 - C.STOP_PCT) if side > 0 else entry_px * (1 + C.STOP_PCT)
            out.append({**it, "close": round(entry_px, 2), "entry": round(entry_px, 2),
                        "chg_pct": round((entry_px / a.c[t - 1] - 1) * 100, 2),
                        "stop": {**it["stop"], "use": use, "method": method,
                                 "fixed": round_down(fixed) if side > 0 else round_up(fixed),
                                 "kline": round(stop_k, 2)}})
    return out
