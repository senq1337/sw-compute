"""Hyperliquid spot (HyperCore): score candidate wallets on their own spot buys. Read-only, public info API, no key.

Why only candidates: the API gives a coin's last 10 trades, nothing older, so "everyone who bought X early" can't be
pulled for free. What it does give: a wallet's last 2000 fills (userFills) and candles per coin (candleSnapshot,
5000 per call: 15m candles reach ~50 days back). So wallets found elsewhere (Robinhood scoring, seeds, Fooms
minters; same 0x addresses on HyperCore) are checked here, with the same copy rule: price `delay` after the buy
(on 15m candles, so the copy price is the close of the candle that contains buy+5min), 2x before -50% = win.
"""
from __future__ import annotations

import json
import time
from collections import defaultdict

from swc.net import Paced, _open
from swc.score import ENTRY_MIN_SHARE, ENTRY_MIN_USD, Path, wilson_lb

INFO = 'https://api.hyperliquid.xyz/info'


class HL:
    def __init__(self):
        self.p = Paced(1.1)    # userFills weighs 20 of the 1200/min per-ip budget
        self.calls = 0

    def info(self, body):
        for i in range(4):
            self.p.wait()
            self.calls += 1
            st, raw = _open(INFO, body)
            if st == 200:
                return json.loads(raw)
            time.sleep(5 * (i + 1))
        return None


def spot_names(hl: HL):
    """'@123' / 'PURR/USDC' -> base token info (name, index, tokenId)."""
    j = hl.info({'type': 'spotMeta'}) or {}
    toks = {t['index']: t for t in j.get('tokens', [])}
    out = {}
    for u in j.get('universe', []):
        base = toks.get(u['tokens'][0], {})
        out[u['name']] = {'name': base.get('name'), 'tokenId': base.get('tokenId')}
    return out


def score_hl(cands: list[str], cache: dict, now: float, days: int = 45, delay=300.0, horizon=72 * 3600):
    """cache: wallet -> {'checked': ts, 'fills': [...]} kept between runs (wallets without spot fills are re-checked
    weekly). Returns (rows, base, stats)."""
    hl = HL()
    names = spot_names(hl)
    since = now - days * 86400
    fills_by = {}
    checked = 0
    for w in cands:
        c = cache.get(w)
        fresh = c and now - c['checked'] < (86400 if c.get('fills') else 7 * 86400)
        if not fresh:
            j = hl.info({'type': 'userFillsByTime', 'user': w, 'startTime': int(since * 1000)}) or []
            spot = [f for f in j if isinstance(f, dict) and f.get('coin') in names and f.get('side') == 'B']
            cache[w] = c = {'checked': now, 'fills': [{'coin': f['coin'], 't': f['time'] / 1000, 'px': float(f['px']), 'sz': float(f['sz'])} for f in spot]}
            checked += 1
        if c.get('fills'):
            fills_by[w] = [f for f in c['fills'] if f['t'] >= since]
    coins = {f['coin'] for fs in fills_by.values() for f in fs}
    paths, supply = {}, {}
    for coin in coins:
        cs = hl.info({'type': 'candleSnapshot', 'req': {'coin': coin, 'interval': '15m', 'startTime': int(since * 1000), 'endTime': int(now * 1000)}}) or []
        if cs:
            # close at the end of each candle; high/low as held prices are too optimistic on 15m, so the close is used
            paths[coin] = Path([c['T'] / 1000 for c in cs], [float(c['c']) for c in cs], max_gap=901)
        tid = names.get(coin, {}).get('tokenId')
        if tid:
            d = hl.info({'type': 'tokenDetails', 'tokenId': tid}) or {}
            try:
                supply[coin] = float(d.get('circulatingSupply') or 0)
            except Exception:
                supply[coin] = 0.0
    entries = []
    for w, fs in fills_by.items():
        first = {}
        for f in sorted(fs, key=lambda f: f['t']):
            if f['coin'] in first:
                continue
            mc = f['px'] * supply.get(f['coin'], 0)
            usd = f['px'] * f['sz']
            if not mc or usd < min(ENTRY_MIN_USD, ENTRY_MIN_SHARE * mc):
                continue
            first[f['coin']] = {'wallet': w, 'token': f['coin'], 'ts': f['t'], 'usd': usd, 'mc': mc}
        entries += first.values()
    scored = []
    for e in entries:
        if e['ts'] + delay + horizon > now:
            continue
        p = paths.get(e['token'])
        o = p.outcome(e['ts'], delay, horizon) if p else None
        if o:
            scored.append({**e, **o})
    if not scored:
        return [], {}, {'checked': checked, 'calls': hl.calls, 'with_spot': len(fills_by)}
    base = sum(x['win'] for x in scored) / len(scored)
    by = defaultdict(list)
    for x in scored:
        by[x['wallet']].append(x)
    rows = []
    for w, xs in by.items():
        n, k = len(xs), sum(x['win'] for x in xs)
        lb = wilson_lb(k, n)
        hits = sorted((x for x in xs if x['win']), key=lambda x: -x['peak'])[:5]
        rows.append({'wallet': w, 'n': n, 'wins': k, 'runners': sum(x['runner'] for x in xs), 'rate': k / n, 'wilson': lb,
                     'edge': lb - base, 'med_mc': sorted(x['mc'] for x in xs)[n // 2], 'med_usd': sorted(x['usd'] for x in xs)[n // 2],
                     'last_ts': max(x['ts'] for x in xs),
                     'hits': [{'token': x['token'], 'sym': names.get(x['token'], {}).get('name'), 'mc': round(x['mc']), 'x': round(x['peak'], 1)} for x in hits],
                     'qualified': n >= 5 and k >= 2 and lb - base > 0.04 and now - max(x['ts'] for x in xs) < 14 * 86400,
                     'score': round(100 * (lb - base), 1)})
    rows.sort(key=lambda r: -r['score'])
    return rows, {'base': base, 'entries': len(scored)}, {'checked': checked, 'calls': hl.calls, 'with_spot': len(fills_by)}
