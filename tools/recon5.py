#!/usr/bin/env python3
"""Recon 5: can Blockscout PRO serve the minute watcher for Robinhood? JSON-RPC eth_getLogs with an OR-list in topic2,
credits per call (x-credits-remaining header). Read-only. Prints no secrets."""
import json, os, urllib.request, urllib.error
KEY = os.environ.get('BLOCKSCOUT_API_KEY', '').strip()
T = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'
ws = ['0xe5e702641ea86f4ae6cc3cdaed2b886f976be044', '0x4123ffc81579e38dfff74b75d8bdf21c41e62237', '0xb150c003a824ab1bbbd43f35f217eb973cd28c55'] * 70

def call(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={'Content-Type': 'application/json', 'User-Agent': 'sw-recon'})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, dict(r.headers), r.read().decode()[:600]
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode()[:300]

for path in ('/api/eth-rpc', '/json-rpc', '/api/v2/eth-rpc'):
    url = f'https://api.blockscout.com/4663{path}?apikey={KEY}'
    st, h, b = call(url, {'jsonrpc': '2.0', 'id': 1, 'method': 'eth_blockNumber', 'params': []})
    print(path, 'blockNumber', st, {k: v for k, v in h.items() if 'credit' in k.lower()}, b[:120])
    if st == 200 and 'result' in b:
        head = int(json.loads(b)['result'], 16)
        for n in (3, 60, 210):
            st, h, b = call(url, {'jsonrpc': '2.0', 'id': 2, 'method': 'eth_getLogs', 'params': [{'fromBlock': hex(head - 600), 'toBlock': hex(head), 'topics': [T, None, ['0x' + '0' * 24 + w[2:] for w in ws[:n]]]}]})
            try:
                j = json.loads(b) if len(b) < 600 else None
            except Exception:
                j = None
            print(f'  getLogs or{n} 600 blocks:', st, {k: v for k, v in h.items() if 'credit' in k.lower()}, b[:160].replace(KEY, '***'))
        st, h, b = call(url, [{'jsonrpc': '2.0', 'id': 0, 'method': 'eth_blockNumber', 'params': []}, {'jsonrpc': '2.0', 'id': 1, 'method': 'eth_blockNumber', 'params': []}])
        print('  batch:', st, b[:100])
