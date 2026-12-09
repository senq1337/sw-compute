#!/usr/bin/env python3
"""One-off recon before building the pipeline. Read-only. Prints facts, never secrets.

What it answers:
  A. do the secrets work (D1 via Cloudflare API, Blockscout PRO, CoinGecko demo) and which D1 is alpha-mirror's;
  B. how Robinhood tokens are born (Pons factory, its event) and how a curve trade looks in a receipt;
  C. first Fooms minters (RPC, since public Blockscout blocks runners);
  D. GeckoTerminal dex ids / top pools on robinhood, elysium, hyperliquid;
  E. fomo data: api.fomoapi.io;
  F. Elysium Kleos board; HyperCore candleSnapshot depth.
"""
import json, os, sys, time, urllib.parse, urllib.request, urllib.error
from collections import Counter

T0 = time.time()
CF_TOKEN = os.environ.get('CF_D1_TOKEN', '').strip()
CF_ACC = os.environ.get('CLOUDFLARE_ACCOUNT_ID', '').strip()
BS_KEY = os.environ.get('BLOCKSCOUT_API_KEY', '').strip()
CG_KEY = os.environ.get('COINGECKO_KEY', '').strip()
RH_RPC = 'https://rpc.mainnet.chain.robinhood.com'
ELY_RPC = 'https://rpc-elysium-mainnet.t.conduit.xyz'
TRANSFER = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'
FOOMS = '0x749216618ac66ea41ee4cabf5229d83d74f04586'
FOOMS_NFT = '0xe9212e3ad53fe79c9fde2211e7980492edd75901'
SECRETS = [CF_TOKEN, BS_KEY, CG_KEY]


def say(*a):
    s = ' '.join(str(x) for x in a)
    for sec in SECRETS:  # belt and braces: never print a secret, even inside an echoed url
        if sec:
            s = s.replace(sec, '***')
    print(s, flush=True)


def http(url, data=None, headers=None, method=None, timeout=40):
    h = {'User-Agent': 'Mozilla/5.0 sw-recon', 'Accept': 'application/json'}
    h.update(headers or {})
    body = json.dumps(data).encode() if data is not None else None
    if body is not None:
        h['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=body, headers=h, method=method or ('POST' if body is not None else 'GET'))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'replace')[:800]
    except Exception as e:
        return 0, str(e)[:300]


def jget(url, **kw):
    st, txt = http(url, **kw)
    try:
        return st, json.loads(txt)
    except Exception:
        return st, txt[:300]


def rpc(url, method, params):
    for i in range(5):
        st, j = jget(url, data={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
        if st == 429 or st == 0 or st >= 500:
            time.sleep(2 * (i + 1))
            continue
        if isinstance(j, dict) and 'result' in j:
            return j['result']
        raise RuntimeError(f'{method}: {st} {str(j)[:200]}')
    raise RuntimeError(f'{method}: gave up ({st})')


def section(name):
    say(f'\n## {name}  (t+{time.time() - T0:.0f}s)')


def guard(fn):
    def run(*a):
        try:
            return fn(*a)
        except Exception as e:
            say(f'FAIL {type(e).__name__}: {e}')
    return run


@guard
def d1():
    section('A1. secrets present')
    say({n: bool(os.environ.get(n)) for n in ('CF_D1_TOKEN', 'CLOUDFLARE_ACCOUNT_ID', 'BLOCKSCOUT_API_KEY', 'COINGECKO_KEY')})
    section('A2. D1 via Cloudflare API')
    hd = {'Authorization': f'Bearer {CF_TOKEN}'}
    st, j = jget(f'https://api.cloudflare.com/client/v4/accounts/{CF_ACC}/d1/database', headers=hd)
    if st != 200:
        say('list dbs', st, str(j)[:300])
        return
    dbs = [(d['name'], d['uuid']) for d in j['result']]
    say('databases:', [n for n, _ in dbs])
    db = next((u for n, u in dbs if n == 'alpha-mirror'), None)
    if not db:
        return
    for sql in ("SELECT name FROM sqlite_master WHERE type='table'",
                "SELECT chain, count(*) n, max(peak_mc/mc0) best FROM calls GROUP BY chain",
                "SELECT symbol, ca, mc0, peak_mc FROM calls WHERE chain='robinhood' ORDER BY peak_mc/mc0 DESC LIMIT 8"):
        st, j = jget(f'https://api.cloudflare.com/client/v4/accounts/{CF_ACC}/d1/database/{db}/query', headers=hd, data={'sql': sql})
        res = j['result'][0]['results'] if st == 200 else j
        say(sql[:60], '->', json.dumps(res)[:900])


@guard
def blockscout():
    section('A3/B1. Blockscout PRO: FOOMS token, its creator and the creation tx')
    base = 'https://api.blockscout.com/4663/api/v2'
    q = f'?apikey={BS_KEY}'
    st, j = jget(f'{base}/addresses/{FOOMS}{q}')
    say('address', st, {k: j.get(k) for k in ('creator_address_hash', 'creation_transaction_hash', 'is_contract')} if isinstance(j, dict) else j)
    if not isinstance(j, dict):
        return None
    ctx = j.get('creation_transaction_hash')
    st, t = jget(f'{base}/transactions/{ctx}{q}')
    if isinstance(t, dict):
        say('creation tx: from', (t.get('from') or {}).get('hash'), 'to', (t.get('to') or {}).get('hash'), 'method', t.get('method'), 'block', t.get('block_number') or t.get('block'))
        return {'factory': (t.get('to') or {}).get('hash'), 'tx': ctx, 'block': t.get('block_number') or t.get('block')}
    say('tx', st, str(t)[:300])


@guard
def factory_events(info):
    section('B2. creation receipt (events) and the factory event rate')
    if not info:
        return
    rc = rpc(RH_RPC, 'eth_getTransactionReceipt', [info['tx']])
    for l in rc['logs']:
        say('  log', l['address'], l['topics'][0], 'topics', len(l['topics']), 'data words', (len(l['data']) - 2) // 64)
    fac = (info['factory'] or '').lower()
    ev = Counter(l['topics'][0] for l in rc['logs'] if l['address'].lower() == fac)
    say('factory', fac, 'events in creation tx', dict(ev))
    head = int(rpc(RH_RPC, 'eth_blockNumber', []), 16)
    # launches in the last ~24h from the factory (address-filtered getLogs has no fixed range cap)
    span = int(86400 / 0.1)
    lg = []
    b = head - span
    while b < head:
        e = min(head, b + 2_000_000)
        try:
            lg += rpc(RH_RPC, 'eth_getLogs', [{'fromBlock': hex(b), 'toBlock': hex(e), 'address': fac}])
            b = e + 1
        except RuntimeError as er:
            say('  getLogs', str(er)[:160])
            break
    c = Counter(l['topics'][0] for l in lg)
    say(f'factory logs last 24h: {len(lg)}; by topic0 {dict(c.most_common(6))}')
    return {'factory': fac, 'head': head, 'sample': lg[-3:]}


@guard
def curve_trades():
    section('B3. FOOMS early trades: receipts of the first transfers after launch (curve events)')
    base = 'https://api.blockscout.com/4663/api'
    st, j = jget(f'{base}?module=account&action=tokentx&contractaddress={FOOMS}&sort=asc&page=1&offset=40&apikey={BS_KEY}')
    rows = j.get('result') if isinstance(j, dict) else None
    if not isinstance(rows, list):
        say('tokentx', st, str(j)[:300])
        return
    say('early transfers', len(rows), 'from/to counts', Counter(r['from'][:10] for r in rows).most_common(4))
    seen = set()
    for r in rows[5:40]:
        h = r['hash']
        if h in seen:
            continue
        seen.add(h)
        rc = rpc(RH_RPC, 'eth_getTransactionReceipt', [h])
        say(f' tx {h[:12]} from {rc["from"][:12]} to {rc["to"][:12] if rc.get("to") else None} logs {len(rc["logs"])}')
        for l in rc['logs']:
            say('   ', l['address'], l['topics'][0][:18], len(l['topics']), (len(l['data']) - 2) // 64,
                [t[-40:][:10] for t in l['topics'][1:]])
        if len(seen) >= 4:
            break


@guard
def fooms_minters():
    section('C. first Fooms minters via RPC')
    target = 1790274681  # 2026-09-24 18:31:21 UTC, first mint seen 22.10
    head = int(rpc(RH_RPC, 'eth_blockNumber', []), 16)
    lo, hi = 1, head
    while hi - lo > 2000:
        mid = (lo + hi) // 2
        ts = int(rpc(RH_RPC, 'eth_getBlockByNumber', [hex(mid), False])['timestamp'], 16)
        if ts < target:
            lo = mid
        else:
            hi = mid
    start = lo - 20000
    zero = '0x' + '0' * 64
    lg = rpc(RH_RPC, 'eth_getLogs', [{'fromBlock': hex(start), 'toBlock': hex(start + 400000), 'address': FOOMS_NFT,
                                      'topics': [TRANSFER, zero]}])
    ws = []
    for l in lg:
        w = '0x' + l['topics'][2][-40:]
        if w not in ws:
            ws.append(w)
    say(f'block of first mint ~{lo}; mints in window {len(lg)}, distinct minters {len(ws)}; first 5: {ws[:5]}')


@guard
def gecko():
    section('D. GeckoTerminal (CoinGecko demo key)')
    base = 'https://pro-api.coingecko.com/api/v3/onchain' if False else 'https://api.coingecko.com/api/v3/onchain'
    hd = {'x-cg-demo-api-key': CG_KEY}
    for net in ('robinhood', 'elysium', 'hyperliquid', 'hyperevm'):
        st, j = jget(f'{base}/networks/{net}/dexes?page=1', headers=hd)
        dex = [d['id'] for d in j.get('data', [])] if isinstance(j, dict) else j
        say(f'{net} dexes:', dex)
        st, j = jget(f'{base}/networks/{net}/pools?page=1&sort=h24_volume_usd_desc', headers=hd)
        if isinstance(j, dict) and j.get('data'):
            say(f'{net} top pools:', '; '.join(f'{p["attributes"]["name"]} fdv ${float(p["attributes"].get("fdv_usd") or 0):,.0f} '
                                              f'mc ${float(p["attributes"].get("market_cap_usd") or 0):,.0f} '
                                              f'{p["relationships"]["dex"]["data"]["id"]} {p["attributes"]["pool_created_at"][:10]}'
                                              for p in j['data'][:12]))
        else:
            say(net, 'pools', st, str(j)[:200])
        time.sleep(2.5)


@guard
def fomo():
    section('E. fomo data')
    for url in (f'https://api.fomoapi.io/v2/token/{FOOMS}/devs',
                f'https://api.fomoapi.io/v2/token/{FOOMS}',
                'https://api.fomoapi.io/',
                'https://fomo.family/api/health'):
        st, txt = http(url)
        say(url, st, txt[:400].replace('\n', ' '))


@guard
def elysium():
    section('F1. Elysium: Kleos board, ElysPump')
    for url in ('https://thekleos.xyz/api/board?view=meta', 'https://thekleos.xyz/api/pads?view=meta'):
        st, j = jget(url)
        if isinstance(j, (list, dict)):
            items = j if isinstance(j, list) else (j.get('tokens') or j.get('data') or j.get('items') or [])
            keys = sorted(items[0].keys()) if items and isinstance(items[0], dict) else list(j)[:20] if isinstance(j, dict) else []
            say(url, st, 'items', len(items), 'keys', keys)
        else:
            say(url, st, str(j)[:200])


@guard
def hypercore():
    section('F2. HyperCore candleSnapshot depth (1m)')
    now = int(time.time() * 1000)
    st, j = jget('https://api.hyperliquid.xyz/info', data={'type': 'candleSnapshot', 'req': {
        'coin': 'PURR/USDC', 'interval': '1m', 'startTime': now - 40 * 86400 * 1000, 'endTime': now - 39 * 86400 * 1000}})
    say('1m candles 40 days back:', st, len(j) if isinstance(j, list) else str(j)[:200])
    st, j = jget('https://api.hyperliquid.xyz/info', data={'type': 'candleSnapshot', 'req': {
        'coin': 'PURR/USDC', 'interval': '5m', 'startTime': now - 40 * 86400 * 1000, 'endTime': now}})
    say('5m candles over 40 days:', st, len(j) if isinstance(j, list) else str(j)[:200],
        'first', time.strftime('%m-%d', time.gmtime(j[0]['t'] / 1000)) if isinstance(j, list) and j else '-')
    st, j = jget('https://api.hyperliquid.xyz/info', data={'type': 'spotMeta'})
    toks = j.get('tokens', []) if isinstance(j, dict) else []
    say('spot tokens', len(toks), 'keys', sorted(toks[0].keys()) if toks else '-')
    st, d = jget('https://api.hyperliquid.xyz/info', data={'type': 'tokenDetails', 'tokenId': toks[-1]['tokenId']}) if toks else (0, None)
    say('tokenDetails of newest:', st, {k: d.get(k) for k in ('name', 'deployTime', 'deployer', 'circulatingSupply', 'markPx', 'totalSupply')} if isinstance(d, dict) else str(d)[:200])


def main():
    d1()
    info = blockscout()
    factory_events(info)
    curve_trades()
    fooms_minters()
    gecko()
    fomo()
    elysium()
    hypercore()
    say(f'\ndone {time.time() - T0:.0f}s')


if __name__ == '__main__':
    main()
