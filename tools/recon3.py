#!/usr/bin/env python3
"""Recon 3: how a fresh Pons launch trades now (v4 hook vs the old curve contract), when the old curve went quiet,
JSON-RPC batch support, Elysium PoolManager. Read-only."""
import json, time, urllib.request, urllib.error
from collections import Counter

RPC = 'https://rpc.mainnet.chain.robinhood.com'
ELY = 'https://rpc-elysium-mainnet.t.conduit.xyz'
FACTORY = '0xe33e9e479df8802cb0866d5d05258bec4cf62948'
LAUNCH = '0xdcacba5e347ae7abd91cb519eb877af8fa7774e347b85dd3ddcd24a2ba8cdf37'
CURVE = '0x050127283e2e465250540aff8354e11c291f0695'
PM = '0x8366a39cc670b4001a1121b8f6a443a643e40951'
INIT_V4 = '0xdd466e674ea557f56295e2d0218a125ea4b4f0f6f3307b95f85e6110838d6438'
SWAP_V4 = '0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f'
TRANSFER = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'


def post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={'Content-Type': 'application/json', 'User-Agent': 'sw-recon'})
    for i in range(6):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503):
                time.sleep(2 * (i + 1))
                continue
            return {'error': f'http {e.code} {e.read()[:200]}'}
        except Exception as e:
            time.sleep(2)
            err = str(e)
    return {'error': 'gave up'}


def rpc(method, params, url=RPC):
    j = post(url, {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
    if 'result' not in j:
        raise RuntimeError(f'{method}: {str(j)[:300]}')
    return j['result']


def logs(frm, to, url=RPC, **flt):
    return rpc('eth_getLogs', [{'fromBlock': hex(frm), 'toBlock': hex(to), **flt}], url)


def main():
    head = int(rpc('eth_blockNumber', []), 16)
    print('== recent launch receipts')
    lg = logs(head - 30000, head, address=FACTORY, topics=[LAUNCH])
    for l in lg[-2:]:
        rc = rpc('eth_getTransactionReceipt', [l['transactionHash']])
        tok = '0x' + l['topics'][1][-40:]
        print(' token', tok, 'tx to', rc['to'])
        for x in rc['logs']:
            print('   ', x['address'], x['topics'][0][:14], [t[-40:][:12] for t in x['topics'][1:]], (len(x['data']) - 2) // 64)
        # pools of this token and their swaps
        ini = logs(int(l['blockNumber'], 16) - 5, head, address=PM, topics=[INIT_V4, None, '0x' + '0' * 24 + tok[2:]]) + \
              logs(int(l['blockNumber'], 16) - 5, head, address=PM, topics=[INIT_V4, None, None, '0x' + '0' * 24 + tok[2:]])
        ids = [x['topics'][1] for x in ini]
        print('  pools', len(ids), 'hooks', Counter('0x' + x['data'][2 + 64 * 2 + 24:2 + 64 * 3] for x in ini))
        if ids:
            sw = logs(int(l['blockNumber'], 16), head, address=PM, topics=[SWAP_V4, ids])
            tr = logs(int(l['blockNumber'], 16), head, address=tok, topics=[TRANSFER])
            print('  swaps', len(sw), 'transfers', len(tr), 'old-curve logs mentioning it: n/a')
    print('== old curve activity by age (30000-block windows)')
    for days in (1, 5, 10, 20, 30, 40, 50, 60):
        b = head - int(days * 864000)
        n = len(logs(b, b + 30000, address=CURVE))
        f = len(logs(b, b + 30000, address=FACTORY, topics=[LAUNCH]))
        i4 = logs(b, b + 30000, address=PM, topics=[INIT_V4])
        hk = Counter('0x' + x['data'][2 + 64 * 2 + 24:2 + 64 * 3] for x in i4).most_common(3)
        print(f' {days}d ago: old-curve logs {n}, pons launches {f}, v4 inits {len(i4)} top hooks {hk}')
    print('== JSON-RPC batch')
    j = post(RPC, [{'jsonrpc': '2.0', 'id': i, 'method': 'eth_blockNumber', 'params': []} for i in range(20)])
    print(' batch of 20 ->', type(j).__name__, len(j) if isinstance(j, list) else str(j)[:200])
    print('== Elysium v4 PoolManager (Kleos notes: 0x5fb015a49f5b35073f9ce01c2adb287a75f89600)')
    eh = int(rpc('eth_blockNumber', [], ELY), 16)
    epm = '0x5fb015a49f5b35073f9ce01c2adb287a75f89600'
    ei = logs(eh - 200000, eh, ELY, address=epm, topics=[INIT_V4])
    es = logs(eh - 20000, eh, ELY, address=epm, topics=[SWAP_V4])
    print(f' inits in 200k blocks (~5.8h): {len(ei)}; swaps in 20k blocks (~35m): {len(es)}; hooks {Counter("0x" + x["data"][2 + 64 * 2 + 24:2 + 64 * 3] for x in ei).most_common(4)}')
    q = Counter('0x' + x['topics'][2][-40:] for x in ei) + Counter('0x' + x['topics'][3][-40:] for x in ei)
    print(' most common pool currencies:', q.most_common(4))


if __name__ == '__main__':
    main()
