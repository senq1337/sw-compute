#!/usr/bin/env python3
"""Recon 4: ABIs of the Pons factory / per-token curve / v4 hook (Blockscout PRO), event topic hashes,
chain-wide volume of curve trades by topic0. Read-only."""
import json, os, time, urllib.request, urllib.error

BS = 'https://api.blockscout.com/4663/api/v2'
KEY = os.environ.get('BLOCKSCOUT_API_KEY', '').strip()
RPC = 'https://rpc.mainnet.chain.robinhood.com'
CURVE_TRADE = '0xec36bf571f136799e8dc0b0b8bea4b04d8bd3d43de838aab0d5fc21d4cbfc455'
ADDRS = {'factory': '0xe33e9e479df8802cb0866d5d05258bec4cf62948', 'curve (ff9b token)': '0x68d866422c2ee998d64335478642a588d34f92fe',
         'pons hook': '0x4e3468951d49f2eea976ed0d6e75ffcb44a9a544', 'hook b496': '0xb496109611aafb4f4b3792fff19f7bc80e5d65cc',
         'fee thing 7ed5': '0x7ed598bcef8bd9edd8c97a195c6d13f40801ec7e'}


def get(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'sw-recon', 'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {'error': e.code}


def rpc(method, params):
    req = urllib.request.Request(RPC, data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).encode(),
                                 headers={'Content-Type': 'application/json', 'User-Agent': 'sw-recon'})
    for i in range(6):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                j = json.loads(r.read().decode())
                if 'result' in j:
                    return j['result']
                raise RuntimeError(str(j)[:300])
        except urllib.error.HTTPError as e:
            time.sleep(2 * (i + 1))
    raise RuntimeError('gave up')


def keccak_sig(sig):
    try:
        from Crypto.Hash import keccak  # pycryptodome is usually on the runner image? fall back below
        k = keccak.new(digest_bits=256)
        k.update(sig.encode())
        return '0x' + k.hexdigest()
    except Exception:
        return None


def main():
    for name, a in ADDRS.items():
        j = get(f'{BS}/smart-contracts/{a}?apikey={KEY}')
        print(f'== {name} {a}: verified={j.get("is_verified")} name={j.get("name")} impl={[i.get("address") for i in (j.get("implementations") or [])]}')
        abi = j.get('abi') or []
        impls = j.get('implementations') or []
        if not abi and impls:
            j2 = get(f'{BS}/smart-contracts/{impls[0].get("address") or impls[0].get("address_hash")}?apikey={KEY}')
            abi = j2.get('abi') or []
            print('   impl name', j2.get('name'))
        for e in abi:
            if e.get('type') == 'event':
                sig = f'{e["name"]}({",".join(i["type"] for i in e["inputs"])})'
                print('   event', sig, 'indexed:', [i['name'] for i in e['inputs'] if i.get('indexed')], 'all:', [i['name'] for i in e['inputs']], keccak_sig(sig) or '')
        fns = [e['name'] for e in abi if e.get('type') == 'function' and e.get('stateMutability') in ('view', 'pure')]
        print('   views:', fns[:40])
        time.sleep(0.3)
    head = int(rpc('eth_blockNumber', []), 16)
    for days in (0, 7, 30):
        b = head - days * 864000 - 30000
        n = rpc('eth_getLogs', [{'fromBlock': hex(b), 'toBlock': hex(b + 29999), 'topics': [CURVE_TRADE]}])
        print(f'chain-wide curve trades in 30000 blocks, {days}d ago: {len(n)}; distinct curves {len({x["address"] for x in n})}')


if __name__ == '__main__':
    main()
