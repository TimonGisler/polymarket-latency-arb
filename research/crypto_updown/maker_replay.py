#!/usr/bin/env python3
"""Maker variant of #21c (owner's option 2, 2026-11-29): rest bids at the touch, pull them on Binance moves.

A quick feasibility replay on the compact recording `pmc`, not a fixed verdict test. Settings fixed before the first run:
- BTC 5m, running window only, while more than 60 s are left. Two resting bids, 10 shares each: on Up at Up's best bid and
  on Down at Down's best bid (= 1 - Up's best ask). Quote only at prices 0.05-0.95. Net position |Up - Down| <= 50 shares;
  pairs pay $1 at resolution. Held to the official gamma outcome.
- Every action (place, cancel, reprice) takes effect L ms after we decide it (our local receive time). Reprice when our
  price is no longer the best bid seen without us, at most once per 200 ms per side.
- Pull: when Binance BTCUSDT moved >= 2 bp within 1 s (at our receive time r), cancel the bid that move makes stale (up move:
  Down bid; down move: Up bid) effective r + L, and do not re-quote that side for 3 s from r.
- Queue: a new order sits behind the whole displayed size at its price when it goes live; queue ahead only shrinks by prints
  at that price, or to the displayed size when that size drops (cancels counted as ahead of us: a bit optimistic). A print
  through our price fills us fully up to the print size; a print at our price fills what is left after the queue ahead.
- Costs: maker pays no fee. Rebate reported separately: rebateRate x rate x p(1-p) per filled share, i.e. 100% of the
  pro-rata pool (optimistic upper bound). Fee rate per window from the meta stream (0.07 until 11-20, 0.05 from 11-21).
- Variants: L = 50, 100, 200, 350, 600, 1000 ms with the pull; L = 200 ms without the pull (plain quoting, like #31).
  Added after the first day (11-22) was seen, so exploratory: pull at >= 1 bp with L = 50 and 200 ms.
- Statistics: PnL per share and ROI on cost, bootstrap clustered by window, one-sided p; per day.

Run (pmbot image; ~1 core, < 1 GB):
  docker run --rm -m 900m --cpus 1 -v $PWD:/app -w /app pmbot python -u research/crypto_updown/maker_replay.py --days 20261121,...
Writes data/maker/<day>.parquet (fills), report: research/crypto_updown/out/maker_replay.json (with --report).
"""
import os as _os; ROOT = _os.path.abspath(_os.path.join(_os.path.dirname(__file__), "../.."))
import argparse, array, glob, gzip, heapq, json, sys
import numpy as np, pandas as pd
sys.path.insert(0, ROOT); sys.path.insert(0, _os.path.dirname(__file__))
from live_replay import lines, gamma_outcomes, LIVE

WIN = 300; MIN_LEFT = 60; SIZE = 10.0; NET = 50.0; BLOCK = 3000; MIN_GAP = 200
# (name, L ms, pull threshold bp or None)
VARIANTS = [("L50", 50, 2.0), ("L100", 100, 2.0), ("L200", 200, 2.0), ("L350", 350, 2.0), ("L600", 600, 2.0),
            ("L1000", 1000, 2.0), ("L200 no pull", 200, None), ("L50 pull 1bp", 50, 1.0), ("L200 pull 1bp", 200, 1.0)]
OUTD = ROOT + "/data/maker"


def bn_pulls(days):
    """Binance trades -> [(r, dir, |bp|)] for |1-s log return| >= the lowest pull threshold (every trade, no cooldown)"""
    T = array.array("q"); R = array.array("q"); P = array.array("d")
    for d in lines("bn", days):
        if d[1] == "BTCUSDT":
            R.append(d[0]); T.append(d[2]); P.append(d[3])
    T = np.frombuffer(T, dtype=np.int64); R = np.frombuffer(R, dtype=np.int64); P = np.frombuffer(P)
    o = np.argsort(T, kind="stable"); T, R, P = T[o], R[o], P[o]
    j = np.searchsorted(T, T - 1000, side="right") - 1
    ret = np.where(j >= 0, np.log(P / P[np.clip(j, 0, None)]), 0) * 1e4
    idx = np.nonzero(np.abs(ret) >= min(v[2] for v in VARIANTS if v[2]))[0]
    ev = sorted((int(R[i]), 1 if ret[i] > 0 else -1, float(abs(ret[i]))) for i in idx)
    print("bn trades", len(T), "pull triggers", len(ev), flush=True)
    return ev


class Side:
    """one resting bid: side +1 = Up bid (Up-book bid at p), -1 = Down bid (Up-book ask at 1-p)"""
    __slots__ = ("live", "p", "q", "qa", "want", "pend_t", "last_act", "block")

    def __init__(self):
        self.live = False; self.p = 0.0; self.q = 0.0; self.qa = 0.0
        self.want = None; self.pend_t = None; self.last_act = -10**15; self.block = -10**15


class Var:
    def __init__(self, name, L, pull):
        self.name, self.L, self.pull = name, L, pull
        self.reset(None)
        self.fills = []

    def reset(self, st):
        self.st = st; self.s = {1: Side(), -1: Side()}; self.net = 0.0


def lvl(book, side, p):
    """displayed size at our level: Up bid p -> bids[p]; Down bid p -> asks[1-p]"""
    return book[0].get(p, 0.0) if side > 0 else book[1].get(round(1 - p, 4), 0.0)


def best_bid(book, side):
    if side > 0:
        return max(book[0]) if book[0] else None
    return round(1 - min(book[1]), 4) if book[1] else None


def main(days):
    pulls = bn_pulls(days); pi = 0
    vs = [Var(*v) for v in VARIANTS]
    book = None; bst = None; books = {}; rate = {}; rr = {}
    for d in lines("meta", days):
        if "btc-updown-5m" in d.get("slug", ""):
            rate[d["start"]] = d["fee"]["rate"]; rr[d["start"]] = d["fee"].get("rebateRate", 0.2)

    def apply_pending(v, t):
        for sd, o in v.s.items():
            if o.pend_t is not None and o.pend_t <= t:
                o.pend_t = None
                if o.want is None:
                    o.live = False
                else:
                    o.live = True; o.p = o.want; o.q = SIZE; o.qa = lvl(book, sd, o.p) if book else 0.0

    def decide(v, t):
        """requote / cancel decisions at local time t, effective t + L"""
        if book is None or v.st != bst:
            return
        left = (bst + WIN) * 1000 - t
        for sd, o in v.s.items():
            if o.pend_t is not None or t - o.last_act < MIN_GAP:
                continue
            target = None
            if left > MIN_LEFT * 1000 and t >= o.block:
                bb = best_bid(book, sd)
                if bb is not None and 0.05 <= bb <= 0.95 and sd * v.net < NET:
                    target = bb
            cur = o.p if o.live else None
            if target == cur:
                continue
            o.want = target; o.pend_t = t + v.L; o.last_act = t

    def fill(v, sd, o, sh, t):
        sh = min(sh, o.q)
        if sh <= 1e-9:
            return
        o.q -= sh; v.net += sd * sh
        v.fills.append((v.name, bst, t, sd, o.p, sh, rate.get(bst, 0.07), rr.get(bst, 0.2)))
        if o.q <= 1e-9:
            o.live = False   # done; decide() places a fresh one

    for d in lines("pmc", days):
        r = d[1]; kind = d[0]; st = d[3]
        while pi < len(pulls) and pulls[pi][0] <= r:          # Binance pulls due before this row
            pr, dirn, mag = pulls[pi]; pi += 1
            for v in vs:
                if not v.pull or v.st is None or mag < v.pull:
                    continue
                apply_pending(v, pr)
                o = v.s[-dirn]                                 # up move -> Down bid is stale
                o.block = pr + BLOCK
                if o.live or o.pend_t is not None:
                    o.want = None; o.pend_t = pr + v.L; o.last_act = pr
        cw = r // 1000 // WIN * WIN
        if cw != bst:                                          # new running window: start flat
            bst = cw
            for v in vs:
                v.reset(cw)
            for old in [k for k in books if k < cw]:
                del books[old]
        if kind in ("s", "e"):
            books.pop(st, None)
            if st == bst:
                for v in vs:
                    v.reset(st)
            continue
        if kind == "b":
            books[st] = ({float(p): float(s) for p, s in d[4] if float(s) > 0}, {float(p): float(s) for p, s in d[5] if float(s) > 0})
        elif kind == "c":
            if st not in books:
                continue
            p = float(d[4]); s = float(d[5]); sb = books[st][0] if d[6] == "B" else books[st][1]
            if s > 0:
                sb[p] = s
            else:
                sb.pop(p, None)
        book = books.get(bst)
        if st != bst:
            continue
        if kind == "t" and book is not None:
            up, x, z, tk = d[4], float(d[5]), float(d[6]), d[7]
            hits_bids = (up == 1 and tk == "S") or (up == 0 and tk == "B")   # in Up-book terms
            y = x if up == 1 else round(1 - x, 4)                             # Up-book price hit
            for v in vs:
                apply_pending(v, r)
                o = v.s[1] if hits_bids else v.s[-1]
                sd = 1 if hits_bids else -1
                if not o.live:
                    continue
                ourY = o.p if sd > 0 else round(1 - o.p, 4)
                through = (y < ourY - 1e-9) if sd > 0 else (y > ourY + 1e-9)
                if through:
                    fill(v, sd, o, z, r)
                elif abs(y - ourY) < 1e-9:
                    rest = z - o.qa; o.qa = max(0.0, o.qa - z)
                    if rest > 0:
                        fill(v, sd, o, rest, r)
            continue
        if book is None:
            continue
        for v in vs:
            apply_pending(v, r)
            for sd, o in v.s.items():
                if o.live:
                    o.qa = min(o.qa, lvl(book, sd, o.p))
            decide(v, r)
    F = pd.DataFrame([f for v in vs for f in v.fills], columns=["variant", "start", "t", "side", "p", "sh", "rate", "rebate_rate"])
    _os.makedirs(OUTD, exist_ok=True)
    F.to_parquet(f"{OUTD}/{'_'.join(sorted(days))}.parquet", index=False)
    print("fills", F.groupby("variant").sh.agg(["count", "sum"]).to_dict(), flush=True)


def boot(g, n=2000, seed=0):
    """g: per-window pnl, cost -> roi, CI, one-sided p (clustered by window)"""
    rng = np.random.default_rng(seed); pn = g.pnl.values; c = g.cost.values; k = len(g)
    i = rng.integers(0, k, (n, k)); rs = pn[i].sum(1) / c[i].sum(1)
    return pn.sum() / c.sum(), np.percentile(rs, 2.5), np.percentile(rs, 97.5), float((rs <= 0).mean())


def report():
    F = pd.concat([pd.read_parquet(f) for f in sorted(glob.glob(OUTD + "/*.parquet"))])
    out = gamma_outcomes(sorted(F.start.unique().tolist()))
    F["up"] = F.start.map(out); F = F.dropna(subset=["up"])
    F["win"] = np.where(F.side > 0, F.up, 1 - F.up)
    F["cost"] = F.p * F.sh; F["pay"] = F.win * F.sh
    F["reb"] = F.rebate_rate * F.rate * F.p * (1 - F.p) * F.sh
    F["day"] = pd.to_datetime(F.start, unit="s").dt.strftime("%m-%d")
    res = {}
    for name, _, _ in VARIANTS:
        X = F[F.variant == name]
        if X.empty:
            continue
        row = {"fills": int(len(X)), "shares": round(float(X.sh.sum())), "windows": int(X.start.nunique())}
        for lab, extra in (("no_rebate", 0), ("rebate", 1)):
            g = X.assign(pnl=X.pay - X.cost + extra * X.reb).groupby("start")[["pnl", "cost"]].sum()
            roi, lo, hi, p = boot(g)
            row[lab] = {"pnl_usd": round(float(g.pnl.sum()), 2), "c_per_share": round(100 * float(g.pnl.sum() / X.sh.sum()), 2),
                        "roi": round(100 * roi, 2), "ci": [round(100 * lo, 2), round(100 * hi, 2)], "p": round(p, 4)}
        row["per_day_c_per_share_no_rebate"] = {dd: round(100 * float((Y.pay - Y.cost).sum() / Y.sh.sum()), 2) for dd, Y in X.groupby("day")}
        res[name] = row
        print(name, json.dumps(row), flush=True)
    json.dump(res, open(ROOT + "/research/crypto_updown/out/maker_replay.json", "w"), indent=1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--days", default=""); ap.add_argument("--report", action="store_true")
    a = ap.parse_args()
    if a.days:
        for day in a.days.split(","):
            print("day", day, flush=True); main({day})
    if a.report:
        report()
