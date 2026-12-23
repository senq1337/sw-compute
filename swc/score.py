"""Who is smart: copy-PnL scoring of every wallet's entries (method agreed 24.10, tiers agreed 6.12).

Copy-PnL: what you would make entering after the wallet. Copy price = price `delay` after its first real buy.
  win    = from the copy price the token makes 2x before it drops -50% (you don't hold through -70%);
  runner = after the win it goes on to 5x (you free-roll the rest);
  a price point only counts if it held for ~30 s (one sandwich print can't make a win or a stop).
Rates are compared with the base rate of all entries in the same band, with the Wilson lower bound, so 3/3 on
three trades is not "100%". A wallet must also hold up in the second half of its window and at a 15 min delay.

Junk filters: entries in the launch block (bundles, whitelisted snipes) are not scored; "spray" wallets that buy a
big share of all launches are dropped; wins must come from >= 3 different deployers (else it is a dev's cabal);
dev-linked entries (wallet funded by the token's deployer) do not count.
"""
from __future__ import annotations

import bisect
import math
from collections import defaultdict

import numpy as np

SUSTAIN_S = 30
ENTRY_MIN_USD = 1000.0
ENTRY_MIN_SHARE = 0.003      # entry counts from $1k or 0.3% of mcap, whichever is smaller
TRENCH_MAX_MC = 300_000      # trencher scoring: entries up to this mcap
MID_LO, MID_HI = 100_000, 1_000_000
MID_TARGET = 10_000_000


def wilson_lb(k: int, n: int, z: float = 1.64) -> float:
    if n == 0:
        return 0.0
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    r = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (c - r) / d)


class Path:
    """Price path of one token in time (seconds), with 'held for SUSTAIN_S' versions for upside and stops."""

    def __init__(self, ts: list[float], px: list[float], *, max_gap=120):
        o = np.argsort(ts, kind='stable')
        self.T = np.asarray(ts, dtype=np.float64)[o]
        self.P = np.asarray(px, dtype=np.float64)[o]
        if len(self.T):
            # Confirm at the later print, never using a future sample beyond the horizon.
            j = np.searchsorted(self.T, self.T - SUSTAIN_S, side='right') - 1
            valid = (j >= 0) & (self.T - self.T[j] <= max_gap)
            self.max_gap = max_gap
            earlier = self.P[j]
            self.S = np.where(valid, np.minimum(self.P, earlier), 0.0)   # upside that held
            self.U = np.where(valid, np.maximum(self.P, earlier), np.inf)   # downside that held

    def at(self, t: float):
        i = int(np.searchsorted(self.T, t, side='right')) - 1
        return float(self.P[i]) if i >= 0 else None

    def peak_after(self, t: float, until: float) -> float:
        i = int(np.searchsorted(self.T, t, side='left'))
        e = int(np.searchsorted(self.T, until, side='right'))
        return float(self.S[i:e].max()) if e > i else 0.0

    def outcome(self, t_entry: float, delay: float, horizon: float, win=2.0, stop=0.5, runner=5.0):
        if not len(self.T):
            return None
        ct = t_entry + delay
        i = int(np.searchsorted(self.T, ct, side='right'))
        if i == 0:
            return None
        cp = float(self.P[i - 1])
        if cp <= 0 or ct - self.T[i - 1] > self.max_gap:
            return None
        e = int(np.searchsorted(self.T, ct + horizon, side='right'))
        if e <= i:   # nobody traded after the copy: the token died
            return {'cp': cp, 'win': False, 'runner': False, 'peak': 1.0}
        i = max(i, int(np.searchsorted(self.T, ct + SUSTAIN_S)))
        if i >= e:
            return {'cp': cp, 'win': False, 'runner': False, 'peak': 1.0}
        S, U = self.S[i:e], self.U[i:e]
        hit = np.flatnonzero(S >= win * cp)
        st = np.flatnonzero(U <= stop * cp)
        w = int(hit[0]) if len(hit) else None
        s = int(st[0]) if len(st) else None
        won = w is not None and (s is None or w < s)
        return {'cp': cp, 'win': won, 'runner': bool(won and float(S[w:].max()) >= runner * cp), 'peak': float(S.max()) / cp}


def entries_from_trades(trades, mc_at, launch_ts):
    """First real buy per (wallet, token). trades: iterable of (token, wallet, side, ts, usd, block, launch_block).
    mc_at(token, ts) -> mcap. Returns list of dicts."""
    first = {}
    for token, wallet, side, ts, usd, block, lblock, *valuation in trades:
        if side != 1:
            continue
        k = (wallet, token)
        if k in first:
            continue
        mc = valuation[0] if valuation else mc_at(token, ts)
        if not mc:
            continue
        if usd < min(ENTRY_MIN_USD, ENTRY_MIN_SHARE * mc):
            continue
        first[k] = {'wallet': wallet, 'token': token, 'ts': ts, 'usd': usd, 'mc': mc,
                    'launch_block': block <= lblock, 'age_s': ts - launch_ts.get(token, ts)}
    return list(first.values())


def score_wallets(entries, paths, deployer, supply_usd, launches_by_day, now, *,
                  delay=300.0, delay2=900.0, horizon=72 * 3600, min_n=8, window_days=45):
    """entries: from entries_from_trades. paths: token -> Path (quote price). supply_usd: token -> usd per quote unit
    times supply (mcap = price * supply_usd[token]). Returns (wallet rows, base rates)."""
    scored = []
    for e in entries:
        if e['ts'] < now - window_days * 86400 or e['ts'] + max(delay, delay2) + horizon > now:
            continue
        if e['wallet'] == deployer.get(e['token']) or e['mc'] <= 0:
            continue
        if e['launch_block']:
            continue                      # bundles / whitelist snipes in the launch block
        if e['mc'] > TRENCH_MAX_MC:
            continue
        p = paths.get(e['token'])
        if p is None:
            continue
        o1 = p.outcome(e['ts'], delay, horizon)
        if o1 is None:
            continue
        o2 = p.outcome(e['ts'], delay2, horizon) or {'win': False, 'runner': False}
        scored.append({**e, 'win': o1['win'], 'runner': o1['runner'], 'peak': o1['peak'], 'win2': o2['win']})
    if not scored:
        return [], {}
    base = sum(x['win'] for x in scored) / len(scored)
    base2 = sum(x['win2'] for x in scored) / len(scored)
    base_run = sum(x['runner'] for x in scored) / len(scored)
    by = defaultdict(list)
    for x in scored:
        by[x['wallet']].append(x)
    total_launches = sum(launches_by_day.values()) or 1
    rows = []
    for w, xs in by.items():
        xs.sort(key=lambda x: x['ts'])
        n = len(xs)
        k = sum(x['win'] for x in xs)
        k2 = sum(x['win2'] for x in xs)
        run = sum(x['runner'] for x in xs)
        lb = wilson_lb(k, n)
        days = {int(x['ts'] // 86400) for x in xs}
        launches_seen = sum(launches_by_day.get(d, 0) for d in days) or 1
        half = [x for x in xs if x['ts'] >= now - window_days * 43200]
        k_half = sum(x['win'] for x in half)
        win_devs = {deployer.get(x['token']) for x in xs if x['win']}
        hits = sorted((x for x in xs if x['win']), key=lambda x: -x['peak'])[:5]
        rows.append({
            'wallet': w, 'n': n, 'wins': k, 'runners': run, 'rate': k / n, 'wilson': lb, 'edge': lb - base,
            'rate15': k2 / n, 'holdout_n': len(half), 'rate_half2': k_half / max(1, len(half)), 'devs': len(win_devs - {None}),
            'share': n / launches_seen, 'med_mc': float(np.median([x['mc'] for x in xs])),
            'med_usd': float(np.median([x['usd'] for x in xs])), 'last_ts': xs[-1]['ts'],
            'early': sum(x['age_s'] < 60 for x in xs) / n,
            'hits': [{'token': x['token'], 'mc': round(x['mc']), 'x': round(x['peak'], 1)} for x in hits],
        })
    for r in rows:
        flags = []
        if r['share'] > 0.25 and r['n'] > 30:
            flags.append('spray')
        if r['devs'] < 3 and r['wins'] >= 3:
            flags.append('one-dev')
        if now - r['last_ts'] > 7 * 86400:
            flags.append('stale')
        r['flags'] = flags
        r['qualified'] = (r['n'] >= min_n and r['wins'] >= 3 and r['edge'] > 0.04 and r['devs'] >= 3
                          and 2 <= r['holdout_n'] < r['n'] and r['rate_half2'] > base and r['rate15'] > base2 and not flags)
        # one number for ranking: edge over the base, plus a little for runners (he free-rolls)
        r['score'] = round(100 * (r['edge'] + 0.5 * (r['runners'] / r['n'] - base_run)), 1)
    rows.sort(key=lambda r: -r['score'])
    return rows, {'base': base, 'base15': base2, 'base_run': base_run, 'entries': len(scored)}


def midcappers(entries, peak_mc, holds, min_hits=2, *, peak_after):
    """Wallets that bought $100k-$1M into tokens that later reached $10M+, at least `min_hits` times,
    and still held part when the token was at 3x their entry. holds(wallet, token, entry_ts, mc) -> bool."""
    by = defaultdict(list)
    for e in entries:
        if MID_LO <= e['mc'] <= MID_HI and peak_mc.get(e['token'], 0) >= MID_TARGET and not e['launch_block']:
            peak = peak_after(e['token'], e['ts'])
            if peak >= MID_TARGET:
                by[e['wallet']].append({**e, 'peak_after': peak})
    rows = []
    for w, xs in by.items():
        held = [x for x in xs if holds(w, x['token'], x['ts'], x['mc'])]
        toks = {x['token'] for x in xs}
        rows.append({'wallet': w, 'hits': len(toks), 'held': len({x['token'] for x in held}),
                     'list': [{'token': x['token'], 'mc': round(x['mc']), 'peak': round(x['peak_after'])} for x in xs],
                     'qualified': len(toks) >= min_hits and len({x['token'] for x in held}) >= 1,
                     'last_ts': max(x['ts'] for x in xs)})
    rows.sort(key=lambda r: (-r['hits'], -r['held']))
    return rows
