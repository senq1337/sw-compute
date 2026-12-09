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

url = f'https://api.blockscout.com/4663/json-rpc?apikey={KEY}'
st, h, b = call(url, {'jsonrpc': '2.0', 'id': 1, 'method': 'eth_blockNumber', 'params': []})
head = int(json.loads(b)['result'], 16)
w = '0x' + '0' * 24 + 'e5e702641ea86f4ae6cc3cdaed2b886f976be044'
for label, tp, span in (('single', w, 6000), ('array1', [w], 6000), ('array3', [w, '0x' + '0' * 64, '0x' + '1' * 64], 6000), ('nofilter', None, 50)):
    st, h, b = call(url, {'jsonrpc': '2.0', 'id': 2, 'method': 'eth_getLogs', 'params': [{'fromBlock': hex(head - span), 'toBlock': hex(head), 'topics': [T, None, tp] if tp else [T]}]})
    try:
        n = len(json.loads(b)['result'])
    except Exception:
        n = b[:200]
    print(label, span, st, h.get('x-credits-remaining') or h.get('X-Credits-Remaining'), 'logs', n)
# same through the public rpc for comparison
import time
req = urllib.request.Request('https://rpc.mainnet.chain.robinhood.com', data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'eth_getLogs', 'params': [{'fromBlock': hex(head - 6000), 'toBlock': hex(head), 'topics': [T, None, [w]]}]}).encode(), headers={'Content-Type': 'application/json', 'User-Agent': 'x'})
print('public rpc array1 6000:', len(json.loads(urllib.request.urlopen(req, timeout=60).read())['result']))
