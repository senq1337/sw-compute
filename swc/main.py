"""Daily smart-wallet run: collect -> score -> publish to alpha-mirror's D1. Read-only on chain.

The Actions log of this public repo only gets counts and timings, never wallet addresses or lists:
the ranked list goes straight to D1 (private), where alpha-mirror reads it.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from collections import defaultdict

from swc import hl, rh
from swc.net import D1, Blockscout, CoinGecko, NetError, redact
from swc.score import Path, entries_from_trades, midcappers, score_wallets

T0 = time.time()


def say(*a):
    print(f'[{time.time() - T0:6.0f}s]', redact(' '.join(str(x) for x in a)), flush=True)


def eth_price(cg: CoinGecko) -> float:
    j = cg.get('/simple/price?ids=ethereum&vs_currencies=usd')
    try:
        return float(j['ethereum']['usd'])
    except Exception:
        return 3000.0


def build(col: rh.Collector, now: float, window_days: int):
    """Paths, mcaps and entries from the cache."""
    db = col.db
    toks = {t: (q, s or 1e9, b, d, sym) for t, q, s, b, d, sym in
            db.execute('SELECT token, quote, supply, block, deployer, symbol FROM tokens')}
    qusd = lambda q: 1.0 if q == rh.USDG else col.eth_usd
    mult = {t: qusd(q) * s for t, (q, s, b, d, sym) in toks.items()}   # mcap = price(quote) * mult
    launch_ts = {t: col.ts_of(b) for t, (q, s, b, d, sym) in toks.items()}
    deployer = {t: d for t, (q, s, b, d, sym) in toks.items()}
    paths = {}
    cur_tok, ts, px = None, [], []
    for token, block, p in db.execute('SELECT token, block, px FROM prices ORDER BY token, block'):
        if token != cur_tok:
            if cur_tok and ts:
                paths[cur_tok] = Path(ts, px)
            cur_tok, ts, px = token, [], []
        ts.append(col.ts_of(block))
        px.append(p)
    if cur_tok and ts:
        paths[cur_tok] = Path(ts, px)
    peak_mc = {t: float(p.P.max()) * mult.get(t, 1e9) for t, p in paths.items() if len(p.P)}

    def mc_at(token, t):
        p = paths.get(token)
        v = p.at(t) if p else None
        return v * mult.get(token, 1e9) if v else None

    rows = ((t, w, s, col.ts_of(b), q * qusd(toks.get(t, (rh.USDG,))[0]), b, toks.get(t, (0, 0, 0))[2])
            for t, w, s, b, q in db.execute('SELECT token, wallet, side, block, quote FROM trades ORDER BY block'))
    entries = entries_from_trades(rows, mc_at, launch_ts)
    by_day = defaultdict(int)
    for t, lt in launch_ts.items():
        by_day[int(lt // 86400)] += 1
    return toks, paths, mult, peak_mc, entries, deployer, by_day


def holds_fn(col: rh.Collector, paths, mult):
    """Did the wallet still hold part when the token first reached 3x its entry mcap? From its own trades."""
    def holds(wallet, token, ts, mc):
        p = paths.get(token)
        if not p:
            return False
        target = 3 * mc / mult.get(token, 1e9)
        idx = [i for i in range(len(p.T)) if p.T[i] > ts and p.S[i] >= target]
        if not idx:
            return True   # never reached 3x inside our window: can't say it dumped
        t3 = p.T[idx[0]]
        bal = 0.0
        for side, qty, block in col.db.execute('SELECT side, qty, block FROM trades WHERE token=? AND wallet=? ORDER BY block', (token, wallet)):
            if col.ts_of(block) > t3:
                break
            bal += side * qty
        return bal > 0
    return holds


def funders(bs: Blockscout, wallets: list[str]) -> dict:
    """First incoming token transfer and first incoming tx per wallet (who funded it). Shared funders that fund
    many of our wallets are infrastructure (bridges, the fomo relayer) and are not used for clustering."""
    out = {}
    for w in wallets:
        f = None
        j = bs.get('/api', {'module': 'account', 'action': 'txlist', 'address': w, 'sort': 'asc', 'page': 1, 'offset': 3})
        for t in (j or {}).get('result') or []:
            if isinstance(t, dict) and t.get('to', '').lower() == w and t.get('from'):
                f = t['from'].lower()
                break
        if not f:
            j = bs.get('/api', {'module': 'account', 'action': 'tokentx', 'address': w, 'sort': 'asc', 'page': 1, 'offset': 3})
            for t in (j or {}).get('result') or []:
                if isinstance(t, dict) and t.get('to', '').lower() == w and t.get('from'):
                    f = t['from'].lower()
                    break
        out[w] = f
    return out


FOOMS_NFT = '0xe9212e3ad53fe79c9fde2211e7980492edd75901'


def fooms_minters(col: rh.Collector, db_path: str) -> list[str]:
    """The 1111 Fooms minters (24.09.2026, 'smart table from X'), straight from the mint Transfers. Cached."""
    p = os.path.join(os.path.dirname(db_path), 'fooms.json')
    try:
        return json.load(open(p))
    except Exception:
        pass
    try:
        lg = col.rpc.logs(71_565_000, 71_985_000, address=FOOMS_NFT, topics=[rh.T_TRANSFER, '0x' + '0' * 64])
    except NetError as e:
        say('fooms minters not read:', e)
        return []
    ws = list(dict.fromkeys('0x' + l['topics'][2][-40:] for l in lg))
    json.dump(ws, open(p, 'w'))
    return ws


def sql_val(v):
    if v is None:
        return 'NULL'
    if isinstance(v, bool):
        return '1' if v else '0'
    if isinstance(v, (int, float)):
        return repr(round(v, 6) if isinstance(v, float) else v)
    return "'" + str(v).replace("'", "''") + "'"


def publish(d1: D1, rows: list[dict], meta: dict):
    d1.q('''CREATE TABLE IF NOT EXISTS sw_wallets (wallet TEXT, chain TEXT, tier TEXT, qualified INTEGER, score REAL,
            n INTEGER, wins INTEGER, runners INTEGER, rate REAL, wilson REAL, edge REAL, med_mc REAL, med_usd REAL,
            last_ts INTEGER, cluster TEXT, flags TEXT, hits TEXT, extra TEXT, updated INTEGER,
            PRIMARY KEY (wallet, chain, tier))''')
    d1.q('CREATE TABLE IF NOT EXISTS sw_meta (k TEXT PRIMARY KEY, v TEXT)')
    chains = sorted({r['chain'] for r in rows})
    for c in chains:
        d1.q('DELETE FROM sw_wallets WHERE chain=?', [c])
    cols = ['wallet', 'chain', 'tier', 'qualified', 'score', 'n', 'wins', 'runners', 'rate', 'wilson', 'edge', 'med_mc',
            'med_usd', 'last_ts', 'cluster', 'flags', 'hits', 'extra', 'updated']
    for i in range(0, len(rows), 40):
        vals = ','.join('(' + ','.join(sql_val(r.get(c)) for c in cols) + ')' for r in rows[i:i + 40])
        d1.q(f'INSERT OR REPLACE INTO sw_wallets ({",".join(cols)}) VALUES {vals}')
    for k, v in meta.items():
        d1.q('INSERT OR REPLACE INTO sw_meta VALUES (?, ?)', [k, json.dumps(v)])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--days', type=int, default=45)
    ap.add_argument('--budget-min', type=float, default=50)
    ap.add_argument('--db', default='cache/rh.db')
    ap.add_argument('--no-publish', action='store_true')
    a = ap.parse_args()
    os.makedirs(os.path.dirname(a.db), exist_ok=True)
    budget = a.budget_min * 60
    col = rh.Collector(a.db, log=say)
    cg = CoinGecko(budget=40)
    col.eth_usd = eth_price(cg)
    head = col.rpc.head()
    now = time.time()
    frm = head - int(a.days * 86400 / rh.BLOCK_S)
    say(f'robinhood head {head}, window {a.days}d from block {frm}, eth ${col.eth_usd:,.0f}')

    # 1. chain-wide streams (resumable)
    try:
        col.collect_window(frm, head)
    except NetError as e:
        say('collect_window stopped:', e)
    say('streams:', json.dumps(col.stats))
    # 2. v4 phase per graduated token, as much as the budget allows (the rest continues next run)
    left = budget - (time.time() - T0) - 8 * 60
    if left > 60:
        try:
            done, total = col.collect_v4(head, left)
            say(f'v4: {done} of {total} pending tokens')
        except NetError as e:
            say('collect_v4 stopped:', e)
    # 3. supply/symbol for tokens with real trading
    need = [t for (t,) in col.db.execute('''SELECT t.token FROM tokens t WHERE t.supply IS NULL AND
              (SELECT COUNT(*) FROM trades x WHERE x.token=t.token) >= 15''')]
    col.fill_supply(need[:4000])
    say(f'supply filled for {min(len(need), 4000)} tokens; rpc calls {col.rpc.p.calls}, retries {col.rpc.errors}')

    # 4. score
    toks, paths, mult, peak_mc, entries, deployer, by_day = build(col, now, a.days)
    for t, v in peak_mc.items():
        col.db.execute('UPDATE tokens SET peak_mc=? WHERE token=?', (v, t))
    col.db.commit()
    rows, base = score_wallets(entries, paths, deployer, mult, by_day, now, window_days=a.days)
    mids = midcappers(entries, peak_mc, holds_fn(col, paths, mult))
    say(f'tokens {len(toks)}, with prices {len(paths)}, >=$1M {sum(v >= 1e6 for v in peak_mc.values())}, '
        f'>=$10M {sum(v >= 1e7 for v in peak_mc.values())}; entries {len(entries)}; base {json.dumps({k: round(v, 3) for k, v in base.items()})}')
    q = [r for r in rows if r['qualified']]
    say(f'wallets scored {len(rows)}, qualified trenchers {len(q)}, midcap candidates {len(mids)}, qualified midcappers {sum(m["qualified"] for m in mids)}')

    # 5. funders of the ones that matter -> clusters (shared infra funders ignored)
    bs = Blockscout(4663, budget=600)
    top = [r['wallet'] for r in rows[:250]] + [m['wallet'] for m in mids[:50]]
    fund = funders(bs, list(dict.fromkeys(top)))
    cnt = defaultdict(int)
    for f in fund.values():
        if f:
            cnt[f] += 1
    cluster = {w: (f if f and cnt[f] <= 15 else w) for w, f in fund.items()}
    dev_set = set(deployer.values())
    say(f'funders checked {len(fund)}, shared funders {sum(1 for c in cnt.values() if c > 1)}, blockscout calls left {bs.left}')

    # 6. publish
    sym = {t: v[4] for t, v in toks.items()}
    out = []
    ts_now = int(now)
    for r in rows[:300]:
        w = r['wallet']
        fl = list(r['flags'])
        if fund.get(w) in dev_set or w in dev_set:
            fl.append('dev-linked')
        hits = [{**h, 'sym': sym.get(h['token']), 'peak_mc': round(peak_mc.get(h['token'], 0))} for h in r['hits']]
        out.append({'wallet': w, 'chain': 'robinhood', 'tier': 'trencher', 'qualified': bool(r['qualified'] and 'dev-linked' not in fl),
                    'score': r['score'], 'n': r['n'], 'wins': r['wins'], 'runners': r['runners'], 'rate': r['rate'],
                    'wilson': r['wilson'], 'edge': r['edge'], 'med_mc': r['med_mc'], 'med_usd': r['med_usd'],
                    'last_ts': int(r['last_ts']), 'cluster': cluster.get(w, w), 'flags': ','.join(fl),
                    'hits': json.dumps(hits), 'extra': json.dumps({'rate15': round(r['rate15'], 3), 'half2': round(r['rate_half2'], 3),
                                                                   'devs': r['devs'], 'share': round(r['share'], 3), 'early': round(r['early'], 2)}),
                    'updated': ts_now})
    for m in mids[:60]:
        w = m['wallet']
        fl = ['dev-linked'] if (fund.get(w) in dev_set or w in dev_set) else []
        lst = [{**x, 'sym': sym.get(x['token'])} for x in m['list']]
        out.append({'wallet': w, 'chain': 'robinhood', 'tier': 'midcap', 'qualified': bool(m['qualified'] and not fl),
                    'score': m['hits'] * 10 + m['held'], 'n': m['hits'], 'wins': m['held'], 'last_ts': int(m['last_ts']),
                    'cluster': cluster.get(w, w), 'flags': ','.join(fl), 'hits': json.dumps(lst), 'updated': ts_now})
    # 7. hyperliquid spot: the same people (same 0x) checked on their own HL spot buys
    fooms = fooms_minters(col, a.db)
    seeds = []
    if not a.no_publish:
        try:
            seeds = [x['address'] for x in D1().q("SELECT address FROM sw_seeds WHERE address LIKE '0x%'")]
        except Exception as e:
            say('seeds not read:', e)
    cands = list(dict.fromkeys([r['wallet'] for r in rows[:300]] + [m['wallet'] for m in mids[:60]] + seeds + fooms))
    hl_cache_p = os.path.join(os.path.dirname(a.db), 'hl.json')
    try:
        hl_cache = json.load(open(hl_cache_p))
    except Exception:
        hl_cache = {}
    left = budget - (time.time() - T0) - 3 * 60
    cap = max(0, int(left / 1.2) - 40)   # new userFills checks that fit in the budget (cached ones are free)
    todo = [w for w in cands if w in hl_cache] + [w for w in cands if w not in hl_cache][:cap]
    hl_rows, hl_base, hl_stats = hl.score_hl(todo, hl_cache, now, days=a.days)
    json.dump(hl_cache, open(hl_cache_p, 'w'))
    say(f'hyperliquid: candidates {len(cands)} (fooms {len(fooms)}, seeds {len(seeds)}), checked now {hl_stats.get("checked")}, '
        f'with spot buys {hl_stats.get("with_spot")}, scored {len(hl_rows)}, qualified {sum(r["qualified"] for r in hl_rows)}, base {round(hl_base.get("base", 0), 3)}')
    src_tag = {w: 'fooms' for w in fooms}
    src_tag.update({w: 'seed' for w in seeds})
    for o in out:
        if o['wallet'] in src_tag:
            ex = json.loads(o.get('extra') or '{}')
            ex['src'] = src_tag[o['wallet']]
            o['extra'] = json.dumps(ex)
    for r in hl_rows[:100]:
        out.append({'wallet': r['wallet'], 'chain': 'hyperliquid', 'tier': 'trencher', 'qualified': r['qualified'], 'score': r['score'],
                    'n': r['n'], 'wins': r['wins'], 'runners': r['runners'], 'rate': r['rate'], 'wilson': r['wilson'], 'edge': r['edge'],
                    'med_mc': r['med_mc'], 'med_usd': r['med_usd'], 'last_ts': int(r['last_ts']), 'cluster': cluster.get(r['wallet'], r['wallet']),
                    'flags': '', 'hits': json.dumps(r['hits']), 'extra': json.dumps({'src': src_tag.get(r['wallet'], 'robinhood-list')}), 'updated': ts_now})
    meta = {'hyperliquid': {'ts': ts_now, **hl_base, **hl_stats}, 'robinhood': {'ts': ts_now, 'days': a.days, 'tokens': len(toks), 'entries': len(entries), **base,
                          'qualified': sum(1 for o in out if o['qualified'] and o['tier'] == 'trencher'),
                          'midcap_qualified': sum(1 for o in out if o['qualified'] and o['tier'] == 'midcap'),
                          'stats': col.stats}}
    if a.no_publish:
        say('publish skipped')
    else:
        d1 = D1()
        publish(d1, out, meta)
        say(f'published {len(out)} rows to d1')
    say('done')


if __name__ == '__main__':
    main()
