"""Network clients: JSON-RPC (paced, batched, adaptive getLogs), Blockscout PRO, CoinGecko demo, Cloudflare D1.

Everything here is read-only towards chains. Secrets come from env and are never printed: `redact()` scrubs them
from any text that might reach the (public) Actions log.
"""
from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.request

UA = {'User-Agent': 'Mozilla/5.0 sw-compute', 'Accept': 'application/json'}
_SECRETS = [os.environ.get(k, '').strip() for k in ('CF_D1_TOKEN', 'BLOCKSCOUT_API_KEY', 'COINGECKO_KEY')]


def redact(s: str) -> str:
    s = str(s)
    for k in _SECRETS:
        if k:
            s = s.replace(k, '***')
    return s


class NetError(Exception):
    pass


def _open(url: str, body=None, headers=None, timeout=60):
    h = dict(UA)
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=data, headers=h, method='POST' if data is not None else 'GET')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:2000]
    except Exception as e:  # timeouts, resets
        return 0, str(e).encode()[:300]


class Paced:
    """Keeps at least `gap` seconds between requests; backs off harder after 429."""

    def __init__(self, gap: float):
        self.gap = gap
        self.last = 0.0
        self.calls = 0

    def wait(self):
        d = self.last + self.gap - time.time()
        if d > 0:
            time.sleep(d)
        self.last = time.time()
        self.calls += 1


class RPC:
    """JSON-RPC with pacing and JSON-RPC batches (Robinhood's public RPC answers a list for a list)."""

    def __init__(self, url: str, gap: float = 0.25, name: str = 'rpc'):
        self.url, self.name = url, name
        self.p = Paced(gap)
        self.errors = 0

    def _post(self, body, tries=8):
        deadline = getattr(self, 'deadline', None)
        if deadline is not None:
            tries = min(tries, 3)
        for i in range(tries):
            if deadline is not None and time.monotonic() + self.p.gap >= deadline:
                raise NetError('rpc budget exhausted')
            self.p.wait()
            timeout = 60 if deadline is None else min(12, max(0.1, deadline - time.monotonic()))
            st, raw = _open(self.url, body, timeout=timeout)
            if st == 200:
                try:
                    return json.loads(raw)
                except Exception:
                    pass
            if st in (429, 0) or st >= 500:
                self.errors += 1
                wait = min(60, 2 ** i + random.random())
                if i + 1 == tries or (deadline is not None and time.monotonic() + wait >= deadline):
                    break
                time.sleep(wait)
                continue
            raise NetError(f'{self.name} http {st}')
        raise NetError(f'{self.name}: gave up after {tries} tries')

    def call(self, method, params):
        j = self._post({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
        if 'error' in j:
            raise NetError(f'{method}: {j["error"]}')
        return j['result']

    def batch(self, calls: list[tuple[str, list]]):
        """Returns results in order; an item that errored comes back as NetError (not raised)."""
        if not calls:
            return []
        body = [{'jsonrpc': '2.0', 'id': i, 'method': m, 'params': p} for i, (m, p) in enumerate(calls)]
        j = self._post(body)
        if not isinstance(j, list):
            msg = str(j).lower()
            if any(k in msg for k in ('too many items', 'batch limit', 'batch size', 'batch too large')):
                raise NetError('batch size exceeded')
            raise NetError('unexpected batch response')
        by = {x.get('id'): x for x in j if isinstance(x, dict)}
        if len(by) != len(j):
            raise NetError('invalid batch ids')
        out = []
        for i in range(len(calls)):
            x = by.get(i) or {}
            out.append(x['result'] if 'result' in x else NetError(str(x.get('error'))))
        return out

    def head(self) -> int:
        return int(self.call('eth_blockNumber', []), 16)

    def logs(self, frm, to, **flt):
        return self.call('eth_getLogs', [{'fromBlock': hex(frm), 'toBlock': hex(to), **flt}])

    def scan(self, frm: int, to: int, flt: dict, span: int, batch: int = 8, on_chunk=None):
        """getLogs over [frm, to] in chunks of `span` blocks, several chunks per HTTP batch.
        A chunk that overflows (too many logs / range too big) is split in halves and retried; chunks are reported
        to on_chunk(lo, hi, logs) strictly in block order, so the caller can checkpoint after each one."""
        from collections import deque
        q = deque()
        b = frm
        while b <= to:
            q.append((b, min(to, b + span - 1)))
            b += span
        while q:
            part = [q.popleft() for _ in range(min(batch, len(q)))]
            res = self.batch([('eth_getLogs', [{'fromBlock': hex(lo), 'toBlock': hex(hi), **flt}]) for lo, hi in part])
            for i, ((lo, hi), r) in enumerate(zip(part, res)):
                if isinstance(r, NetError):
                    msg = str(r).lower()
                    if hi > lo and any(k in msg for k in ('limit', 'range', 'too many', 'exceed', 'size', 'response', 'spans')):
                        for c in reversed(part[i + 1:]):  # not reported yet: back to the queue, in order
                            q.appendleft(c)
                        mid = (lo + hi) // 2
                        q.appendleft((mid + 1, hi))
                        q.appendleft((lo, mid))
                        break
                    raise r
                if on_chunk:
                    on_chunk(lo, hi, r)


class Blockscout:
    """Blockscout PRO (api.blockscout.com/<chain>): 20 credits per call, 100k/day shared with play-monitor."""

    def __init__(self, chain_id: int, budget: int = 400):
        self.base = f'https://api.blockscout.com/{chain_id}'
        self.key = os.environ.get('BLOCKSCOUT_API_KEY', '').strip()
        self.p = Paced(0.25)
        self.left = budget  # calls we allow ourselves this run

    def get(self, path: str, params: dict | None = None):
        if not self.key or self.left <= 0:
            return None
        self.left -= 1
        q = dict(params or {})
        q['apikey'] = self.key
        url = f'{self.base}{path}?' + '&'.join(f'{k}={v}' for k, v in q.items())
        for i in range(4):
            self.p.wait()
            st, raw = _open(url)
            if st == 200:
                try:
                    return json.loads(raw)
                except Exception:
                    return None
            if st in (429, 0) or st >= 500:
                time.sleep(2 * (i + 1))
                continue
            return None
        return None


class CoinGecko:
    """CoinGecko demo key (30 req/min, 10k/month shared with alpha-mirror): only a handful of calls per run."""

    def __init__(self, budget: int = 40):
        self.key = os.environ.get('COINGECKO_KEY', '').strip()
        self.p = Paced(2.2)
        self.left = budget

    def get(self, path: str):
        if self.left <= 0:
            return None
        self.left -= 1
        h = {'x-cg-demo-api-key': self.key} if self.key else {}
        for i in range(3):
            self.p.wait()
            st, raw = _open('https://api.coingecko.com/api/v3' + path, headers=h)
            if st == 200:
                return json.loads(raw)
            if st == 429:
                time.sleep(20)
                continue
            return None
        return None


class D1:
    """Cloudflare D1 over the HTTP API (token with D1 Edit only). Finds the alpha-mirror database by name."""

    def __init__(self, name: str = 'alpha-mirror'):
        self.token = os.environ.get('CF_D1_TOKEN', '').strip()
        self.acc = os.environ.get('CLOUDFLARE_ACCOUNT_ID', '').strip()
        self.h = {'Authorization': f'Bearer {self.token}'}
        self.db = None
        if self.token and self.acc:
            st, raw = _open(f'https://api.cloudflare.com/client/v4/accounts/{self.acc}/d1/database', headers=self.h)
            if st == 200:
                self.db = next((d['uuid'] for d in json.loads(raw)['result'] if d['name'] == name), None)

    def q(self, sql: str, params: list | None = None):
        if not self.db:
            raise NetError('d1: not configured')
        body = {'sql': sql}
        if params:
            body['params'] = params
        for i in range(4):
            st, raw = _open(f'https://api.cloudflare.com/client/v4/accounts/{self.acc}/d1/database/{self.db}/query', body, self.h)
            if st == 200:
                data = json.loads(raw)
                if not data.get('success') or not data.get('result') or not data['result'][0].get('success'):
                    raise NetError('d1 statement failed')
                return data['result'][0].get('results', [])
            if st in (429, 0) or st >= 500:
                time.sleep(3 * (i + 1))
                continue
            raise NetError(f'd1 http {st}')
        raise NetError('d1: gave up')
