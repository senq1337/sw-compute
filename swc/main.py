"""Daily smart-wallet run: collect -> score -> publish to alpha-mirror's D1. Read-only on chain.

The Actions log of this public repo only gets counts and timings, never wallet addresses or lists:
the ranked list goes straight to D1 (private), where alpha-mirror reads it.
"""
from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from collections import defaultdict

from swc import hl, rh
from swc.net import D1, Blockscout, NetError, redact
from swc.score import Path, entries_from_trades, midcappers, score_wallets

T0 = time.time()


def say(*a):
    print(f'[{time.time() - T0:6.0f}s]', redact(' '.join(str(x) for x in a)), flush=True)


def build(col: rh.Collector, now: float, window_days: int):
    """Paths, mcaps and entries from the cache."""
    db = col.db
    start = col.block_at(now - window_days * 86400)
    toks, mult = {}, {}
    for t, q, s, b, d, sym, decimals in db.execute(
            'SELECT token, quote, supply, block, deployer, symbol, decimals FROM tokens WHERE block>=?', (start,)):
        toks[t] = (q, s, b, d, sym)
        factor = rh.valuation_factor(q, s, decimals)
        if factor:
            mult[t] = factor
    launch_ts = {t: col.ts_of(b) for t, (q, s, b, d, sym) in toks.items()}
    deployer = {t: d for t, (q, s, b, d, sym) in toks.items()}
    paths = {}
    cur_tok, ts, px = None, [], []
    for token, block, p in db.execute('SELECT token, block, px FROM prices ORDER BY token, block'):
        if token not in mult or not p or p <= 0 or col.ts_of(block) > now:
            continue
        if token != cur_tok:
            if cur_tok and ts:
                paths[cur_tok] = Path(ts, px)
            cur_tok, ts, px = token, [], []
        ts.append(col.ts_of(block))
        px.append(p)
    if cur_tok and ts:
        paths[cur_tok] = Path(ts, px)
    peak_mc = {t: float(p.S.max()) * mult[t] for t, p in paths.items() if len(p.P)}

    def mc_at(token, t):
        p = paths.get(token)
        v = p.at(t) if p else None
        return v * mult[token] if v else None

    rows = ((t, w, side, col.ts_of(b), usd, b, toks[t][2], usd / qty * mult[t])
            for t, w, side, b, usd, qty in db.execute(
                'SELECT token, wallet, side, block, quote, qty FROM trades WHERE block>=? ORDER BY block', (start,))
            if t in paths and qty and qty > 0 and usd and usd > 0 and col.ts_of(b) <= now)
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
        target = 3 * mc / mult[token]
        idx = [i for i in range(len(p.T)) if p.T[i] > ts and p.S[i] >= target]
        if not idx:
            return False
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
    if not rows or set(meta) != set(chains):
        raise ValueError('incomplete snapshot')
    # Failed chunks leave only staged data. One statement switches every affected tier.
    generation = uuid.uuid4().hex
    d1.q('CREATE TABLE IF NOT EXISTS sw_stage AS SELECT *, CAST(NULL AS TEXT) AS generation FROM sw_wallets WHERE 0')
    d1.q('CREATE UNIQUE INDEX IF NOT EXISTS sw_stage_key ON sw_stage(generation,chain,tier,wallet)')
    cols = ['wallet', 'chain', 'tier', 'qualified', 'score', 'n', 'wins', 'runners', 'rate', 'wilson', 'edge', 'med_mc',
            'med_usd', 'last_ts', 'cluster', 'flags', 'hits', 'extra', 'updated']
    names = ','.join(cols)
    for i in range(0, len(rows), 12):
        vals = ','.join('(' + ','.join(sql_val(r.get(c)) for c in cols) + ',' + sql_val(generation) + ')'
                        for r in rows[i:i+12])
        d1.q(f'INSERT OR REPLACE INTO sw_stage ({names},generation) VALUES {vals}')
    n = d1.q('SELECT count(*) AS n FROM sw_stage WHERE generation=?', [generation])
    if not n or n[0]['n'] != len(rows):
        raise NetError('incomplete staging')
    old = ','.join('0' if c == 'qualified' else 'w.' + c for c in cols)
    d1.q(f"""INSERT OR REPLACE INTO sw_wallets ({names})
             SELECT {names} FROM sw_stage WHERE generation=?
             UNION ALL SELECT {old} FROM sw_wallets w WHERE w.qualified=1 AND
             w.chain IN (SELECT chain FROM sw_stage WHERE generation=?) AND NOT EXISTS
             (SELECT 1 FROM sw_stage s WHERE s.generation=? AND s.chain=w.chain AND s.tier=w.tier AND s.wallet=w.wallet)""",
         [generation] * 3)
    d1.q('DELETE FROM sw_stage WHERE generation=? OR updated<?', [generation, int(time.time()) - 86400])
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
    # A short no-publish dispatch replays the saved cache with bounded public metadata reads.
    replay = a.no_publish and a.budget_min <= 5
    deadline = time.monotonic() + budget
    complete = True
    if replay:
        head = col.cur('curve')
        if not head or not col.db.execute('SELECT 1 FROM anchors LIMIT 1').fetchone():
            raise SystemExit('replay requires a populated cache')
        now = col.ts_of(head)
        say(f'cache replay at block {head}, window {a.days}d, lag {int(time.time()-now)}s')
    else:
        head = col.rpc.head()
        now = time.time()
        frm = head - int(a.days * 86400 / rh.BLOCK_S)
        say(f'robinhood head {head}, window {a.days}d from block {frm}')
        col.rpc.deadline = deadline
        try:
            col.collect_window(frm, head)
            left = deadline - time.monotonic() - min(480, budget / 3)
            if left > 0:
                done, total = col.collect_v4(head, left)
                say(f'v4: {done} of {total} pending tokens')
                complete = done == total
            else:
                complete = False
        except NetError:
            col.db.rollback()
            complete = False
            say('collection interrupted, snapshot withheld')
        say('streams:', json.dumps(col.stats))
    if replay and a.budget_min == 0:
        from swc.calibrate import report
        toks, paths, mult, _, entries, deployer, by_day = build(col, now, a.days)
        result = report(entries, paths, deployer, mult, by_day, now, a.days,
                        {t: col.ts_of(v[2]) for t, v in toks.items()})
        say('calibration ' + json.dumps(result, sort_keys=True))
        say('publish skipped, cache-only calibration')
        return

    start = col.block_at(now - a.days * 86400)
    active = col.db.execute("""SELECT t.token, t.supply, t.decimals FROM tokens t
        WHERE t.quote=? AND t.block>=? AND
        EXISTS (SELECT 1 FROM trades x WHERE x.token=t.token LIMIT 1 OFFSET 14)
        ORDER BY t.block DESC""", (rh.USDG, start)).fetchall()
    need = [t for t, s, d in active if not s or d is None]
    try:
        col.fill_supply(need[:4000], deadline=deadline)
    except NetError:
        complete = False
        say('metadata request stopped, checkpoints saved')
    filled = col.stats.get('supply_ok', 0)
    missing = len(need) - filled
    say(f'USDG tokens with >=15 trades {len(active)}, newly valued {filled}, missing {missing}, '
        f'rpc calls {col.rpc.p.calls}, retries {col.rpc.errors}')
    complete = complete and bool(active) and missing == 0 and abs(time.time() - col.ts_of(head)) < 1800

    # 4. score
    toks, paths, mult, peak_mc, entries, deployer, by_day = build(col, now, a.days)
    for t, v in peak_mc.items():
        col.db.execute('UPDATE tokens SET peak_mc=? WHERE token=?', (v, t))
    col.db.commit()
    rows, base = score_wallets(entries, paths, deployer, mult, by_day, now, window_days=a.days)
    mids = midcappers(entries, peak_mc, holds_fn(col, paths, mult),
                      peak_after=lambda t, ts: paths[t].peak_after(ts + 30, now) * mult[t])
    say(f'tokens {len(toks)}, with prices {len(paths)}, >=$1M {sum(v >= 1e6 for v in peak_mc.values())}, '
        f'>=$10M {sum(v >= 1e7 for v in peak_mc.values())}; entries {len(entries)}; base {json.dumps({k: round(v, 3) for k, v in base.items()})}')
    q = [r for r in rows if r['qualified']]
    say(f"wallets >=8 entries {sum(r['n'] >= 8 for r in rows)}, >=3 winning developers "
        f"{sum(r['n'] >= 8 and r['devs'] >= 3 for r in rows)}, positive Wilson edge "
        f"{sum(r['n'] >= 8 and r['edge'] > .04 for r in rows)}")
    say(f'wallets scored {len(rows)}, qualified trenchers {len(q)}, midcap candidates {len(mids)}, qualified midcappers {sum(m["qualified"] for m in mids)}')

    # Historical v4 assignments and old curve recipients are research candidates only.
    # Require explicit release after validation, including the scheduled job.
    if a.no_publish or not complete or not rows or os.getenv('SW_RELEASE_RANKS') != '1':
        say('publish skipped, research only, no funder/HL/D1 requests')
        return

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
        if not fund.get(w):
            fl.append('unknown-funder')
        if fund.get(w) in dev_set or w in dev_set:
            fl.append('dev-linked')
        hits = [{**h, 'sym': sym.get(h['token']), 'peak_mc': round(peak_mc.get(h['token'], 0))} for h in r['hits']]
        out.append({'wallet': w, 'chain': 'robinhood', 'tier': 'trencher', 'qualified': bool(r['qualified'] and not fl),
                    'score': r['score'], 'n': r['n'], 'wins': r['wins'], 'runners': r['runners'], 'rate': r['rate'],
                    'wilson': r['wilson'], 'edge': r['edge'], 'med_mc': r['med_mc'], 'med_usd': r['med_usd'],
                    'last_ts': int(r['last_ts']), 'cluster': cluster.get(w, w), 'flags': ','.join(fl),
                    'hits': json.dumps(hits), 'extra': json.dumps({'rate15': round(r['rate15'], 3), 'half2': round(r['rate_half2'], 3),
                                                                   'devs': r['devs'], 'share': round(r['share'], 3), 'early': round(r['early'], 2)}),
                    'updated': ts_now})
    for m in mids[:60]:
        w = m['wallet']
        fl = ['dev-linked'] if (fund.get(w) in dev_set or w in dev_set) else []
        if not fund.get(w):
            fl.append('unknown-funder')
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
    meta = {'robinhood': {'ts': ts_now, 'days': a.days, 'tokens': len(toks), 'entries': len(entries), **base,
                          'qualified': sum(1 for o in out if o['chain'] == 'robinhood' and o['qualified'] and o['tier'] == 'trencher'),
                          'midcap_qualified': sum(1 for o in out if o['chain'] == 'robinhood' and o['qualified'] and o['tier'] == 'midcap'),
                          'stats': col.stats}}
    if hl_rows:
        meta['hyperliquid'] = {'ts': ts_now, **hl_base, **hl_stats}
    if a.no_publish:
        say('publish skipped')
    else:
        d1 = D1()
        publish(d1, out, meta)
        say(f'published {len(out)} rows to d1')
    say('done')


if __name__ == '__main__':
    main()
