#!/usr/bin/env python3
"""Recon 2: decode Pons launch / curve / graduation events and measure daily volumes. Read-only."""
import json, os, time, urllib.request, urllib.error
from collections import Counter

BS_KEY = os.environ.get('BLOCKSCOUT_API_KEY', '').strip()
CG_KEY = os.environ.get('COINGECKO_KEY', '').strip()
RPC = 'https://rpc.mainnet.chain.robinhood.com'
FACTORY = '0xe33e9e479df8802cb0866d5d05258bec4cf62948'
LAUNCH = '0xdcacba5e347ae7abd91cb519eb877af8fa7774e347b85dd3ddcd24a2ba8cdf37'
CURVE = '0x050127283e2e465250540aff8354e11c291f0695'
CURVE_TRADE = '0xec36bf571f136799e8dc0b0b8bea4b04d8bd3d43de838aab0d5fc21d4cbfc455'
PM = '0x8366a39cc670b4001a1121b8f6a443a643e40951'
INIT_V4 = '0xdd466e674ea557f56295e2d0218a125ea4b4f0f6f3307b95f85e6110838d6438'
SWAP_V4 = '0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f'
TRANSFER = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'
FOOMS = '0x749216618ac66ea41ee4cabf5229d83d74f04586'
T0 = time.time()


def say(*a):
    s = ' '.join(str(x) for x in a)
    for k in (BS_KEY, CG_KEY):
        if k:
            s = s.replace(k, '***')
    print(s, flush=True)


def http(url, data=None, headers=None):
    h = {'User-Agent': 'Mozilla/5.0 sw-recon', 'Accept': 'application/json'}
    h.update(headers or {})
    body = json.dumps(data).encode() if data is not None else None
    if body is not None:
        h['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=body, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'replace')[:400]
    except Exception as e:
        return 0, str(e)[:200]


def rpc(method, params):
    for i in range(6):
        st, j = http(RPC, {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
        if isinstance(j, dict) and 'result' in j:
            return j['result']
        if st in (429, 0) or st >= 500:
            time.sleep(2 * (i + 1))
            continue
        raise RuntimeError(f'{method}: {st} {str(j)[:300]}')
    raise RuntimeError(f'{method}: gave up')


def words(data):
    d = data[2:]
    return [d[i:i + 64] for i in range(0, len(d), 64)]


def show_words(ws):
    out = []
    for w in ws:
        v = int(w, 16)
        if w.startswith('0' * 24) and v > 10 ** 20:
            out.append('0x' + w[24:])
        elif v >= 1 << 255:
            out.append(v - (1 << 256))
        else:
            out.append(v)
    return out


def logs(frm, to, **flt):
    return rpc('eth_getLogs', [{'fromBlock': hex(frm), 'toBlock': hex(to), **flt}])


def section(n):
    say(f'\n## {n}  (t+{time.time() - T0:.0f}s)')


def main():
    head = int(rpc('eth_blockNumber', []), 16)
    section('1. launch events (last ~2000 blocks)')
    lg = logs(head - 20000, head, address=FACTORY, topics=[LAUNCH])
    for l in lg[-3:]:
        say(' topics', [t[-40:] for t in l['topics'][1:]], 'data', show_words(words(l['data'])), 'block', int(l['blockNumber'], 16), 'tx', l['transactionHash'][:14])
    tokens = ['0x' + l['topics'][1][-40:] for l in lg]
    say('launches in 20000 blocks:', len(lg))

    section('2. curve trade events: decode against the token transfer in the same tx')
    cl = logs(head - 3000, head, address=CURVE)
    say('curve logs in 3000 blocks (~5 min):', len(cl), Counter(l['topics'][0][:12] for l in cl).most_common(6))
    trades = [l for l in cl if l['topics'][0] == CURVE_TRADE]
    for l in trades[-4:]:
        rc = rpc('eth_getTransactionReceipt', [l['transactionHash']])
        tx = rpc('eth_getTransactionByHash', [l['transactionHash']])
        tr = [(x['address'][:12], '0x' + x['topics'][1][-40:][:10], '0x' + x['topics'][2][-40:][:10], int(x['data'], 16))
              for x in rc['logs'] if x['topics'][0] == TRANSFER and len(x['topics']) == 3]
        say(' trade topics', [t[-40:][:10] for t in l['topics'][1:]], 'data', show_words(words(l['data'])),
            '| tx value', int(tx['value'], 16), 'to', tx['to'][:12], '| transfers', tr)
    other = [l for l in cl if l['topics'][0] != CURVE_TRADE][:4]
    for l in other:
        say(' other', l['topics'][0][:14], [t[-40:][:10] for t in l['topics'][1:]], show_words(words(l['data'])))

    section('3. FOOMS: v4 Initialize (currency indexed) and first swaps of its pools')
    b0 = 71584917
    ini = []
    for pos in (2, 3):
        t = [INIT_V4, None, None, None]
        t[pos] = '0x' + '0' * 24 + FOOMS[2:]
        ini += logs(b0, b0 + 3_000_000, address=PM, topics=t)
    for l in ini[:4]:
        ws = show_words(words(l['data']))
        say(' init id', l['topics'][1][:18], 'c0', l['topics'][2][-40:][:10], 'c1', l['topics'][3][-40:][:10], 'data(fee,tickSpacing,hooks,sqrtP,tick)', ws, 'block', int(l['blockNumber'], 16))
    say('FOOMS pools initialized:', len(ini))
    if ini:
        first = sorted(ini, key=lambda l: int(l['blockNumber'], 16))[0]
        sw = logs(int(first['blockNumber'], 16), int(first['blockNumber'], 16) + 50000, address=PM, topics=[SWAP_V4, first['topics'][1]])
        for l in sw[:3]:
            rc = rpc('eth_getTransactionReceipt', [l['transactionHash']])
            tr = [(x['address'][:12], '0x' + x['topics'][1][-40:][:10], '0x' + x['topics'][2][-40:][:10], int(x['data'], 16))
                  for x in rc['logs'] if x['topics'][0] == TRANSFER and len(x['topics']) == 3]
            say(' swap sender', l['topics'][2][-40:][:10], 'data(a0,a1,sqrtP,liq,tick,fee)', show_words(words(l['data'])), '| transfers', tr)
        say('swaps in first 50000 blocks of first pool:', len(sw))

    section('4. graduation: curve events in the FOOMS launch window by topic')
    cw = logs(b0, b0 + 3000, address=CURVE)
    say(Counter(l['topics'][0][:14] for l in cw))
    for l in cw:
        if l['topics'][0] not in (CURVE_TRADE,) and l['topics'][0][:10] not in ('0xe4b7e48f',):
            say(' ', l['topics'][0][:14], [t[-40:][:10] for t in l['topics'][1:]], show_words(words(l['data'])), int(l['blockNumber'], 16))

    section('5. daily volumes (extrapolated)')
    span = 30000
    c = logs(head - span, head, address=CURVE, topics=[CURVE_TRADE])
    i4 = logs(head - span, head, address=PM, topics=[INIT_V4])
    s4 = logs(head - 3000, head, address=PM, topics=[SWAP_V4])
    per_day = 86400 / 0.1 / span
    say(f'curve trades/day ~{len(c) * per_day:,.0f}; v4 inits/day ~{len(i4) * per_day:,.0f}; v4 swaps/day ~{len(s4) * 86400 / 0.1 / 3000:,.0f}')
    hooks = Counter('0x' + words(l['data'])[2][24:] for l in i4)
    say('v4 init hooks (top):', hooks.most_common(5))

    section('6. totalSupply of a few Pons tokens; newest GT pools by dex')
    for t in tokens[-3:] + [FOOMS]:
        ts = int(rpc('eth_call', [{'to': t, 'data': '0x18160ddd'}, 'latest']), 16)
        say(' ', t, 'supply', ts / 1e18)
    st, j = http('https://api.coingecko.com/api/v3/onchain/networks/robinhood/new_pools?page=1', headers={'x-cg-demo-api-key': CG_KEY})
    if isinstance(j, dict):
        say('new pools by dex:', Counter(p['relationships']['dex']['data']['id'] for p in j.get('data', [])))
    for page in (1, 2):
        st, j = http(f'https://api.coingecko.com/api/v3/onchain/networks/robinhood/pools?page={page}&sort=h24_tx_count_desc', headers={'x-cg-demo-api-key': CG_KEY})
        if isinstance(j, dict):
            say(f'busiest pools p{page} by dex:', Counter(p['relationships']['dex']['data']['id'] for p in j.get('data', [])))
        time.sleep(2.5)
    say(f'done {time.time() - T0:.0f}s')


if __name__ == '__main__':
    main()
