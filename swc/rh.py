"""Robinhood Chain collector: every Pons launch in the window, who bought/sold it and at what price. Read-only.

How a Pons token trades (checked on chain 9.12.2026, ABIs from Blockscout):
  * PonsV2LaunchFactory emits TokenLaunched(token, curve, deployer, pairToken, configId, graduationThreshold).
    Each token gets its own bonding curve; the curve emits CurveBuy(buyer, recipient, quoteIn, tokensOut, fee, tax)
    and CurveSell(seller, recipient, tokensIn, quoteOut, fee, tax). Quote is USDG (6 decimals) or WETH.
    All curves share the event signatures, so one chain-wide getLogs by topic0 returns every curve trade.
  * On graduation the factory emits PoolGraduated(token, ...) and a Uniswap v4 pool is initialized in the same tx.
    From then on trades are v4 Swap events on the PoolManager (amounts from the swapper's side: + = received).
    The buyer is whoever ends the tx with more tokens (token Transfer logs, net per tx), so routers and
    aggregators (e.g. 0xe5e7…, a contract that receives from the PoolManager all day) net to zero and drop out.
  * PonsV2MemeHook launches (PoolRegistered(poolId, memecoin, quote, creator)) skip the curve: v4 from the start.

Everything lands in a local sqlite cache (kept between runs by actions/cache), so a daily run only adds new blocks.
"""
from __future__ import annotations

import bisect
import sqlite3
import time

from swc.net import RPC, NetError

CHAIN = 'robinhood'
RPC_URL = 'https://rpc.mainnet.chain.robinhood.com'
FACTORY = '0x7ed598bcef8bd9edd8c97a195c6d13f40801ec7e'      # PonsV2LaunchFactory
MEME_HOOK = '0xb496109611aafb4f4b3792fff19f7bc80e5d65cc'    # PonsV2MemeHook
PM = '0x8366a39cc670b4001a1121b8f6a443a643e40951'           # Uniswap v4 PoolManager
USDG = '0x5fc5360d0400a0fd4f2af552add042d716f1d168'
WETH = '0x0bd7d308f8e1639fab988df18a8011f41eacad73'
ETH = '0x0000000000000000000000000000000000000000'
QUOTES = {USDG: 6, WETH: 18, ETH: 18}

T_LAUNCHED = '0x8d4aad4953d0ca700d468f3753aa14432d1b35b43ec6409f051fb6aa43a89607'
T_GRADUATED = '0x0a44ef75df69c534f43cd6c1aa3ef8983065fe5fe79ef9e79f6494e6f258c259'
T_REGISTERED = '0x01bf263a1db1652580721573296e1a1fa70b3d4c87f61d02a69c4e1109d2d573'
T_CURVE_BUY = '0xec36bf571f136799e8dc0b0b8bea4b04d8bd3d43de838aab0d5fc21d4cbfc455'
T_CURVE_SELL = '0x8113d738abdcb6b38357e9d53a54a7157861a09031b453651f0fe7fe151f59df'
T_INIT = '0xdd466e674ea557f56295e2d0218a125ea4b4f0f6f3307b95f85e6110838d6438'
T_SWAP = '0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f'
T_TRANSFER = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'

BLOCK_S = 0.1          # measured 0.1004 s/block; exact times come from anchors
CHAIN_SPAN = 30000     # getLogs without address: the RPC allows at most 30k blocks
HORIZON_S = 72 * 3600  # how long after launch a token is followed (trencher scoring)
LONG_S = 7 * 86400     # followed longer once it passed $1M (midcap scoring)

SCHEMA = """
CREATE TABLE IF NOT EXISTS cursor (k TEXT PRIMARY KEY, v INTEGER);
CREATE TABLE IF NOT EXISTS anchors (block INTEGER PRIMARY KEY, ts INTEGER);
CREATE TABLE IF NOT EXISTS tokens (token TEXT PRIMARY KEY, curve TEXT, deployer TEXT, quote TEXT, block INTEGER,
  src TEXT, grad_block INTEGER, pool TEXT, supply REAL, symbol TEXT, v4_done INTEGER DEFAULT 0, peak_mc REAL);
CREATE INDEX IF NOT EXISTS tokens_curve ON tokens(curve);
CREATE TABLE IF NOT EXISTS trades (token TEXT, block INTEGER, tx TEXT, wallet TEXT, side INTEGER, qty REAL, quote REAL,
  src TEXT);
CREATE INDEX IF NOT EXISTS trades_token ON trades(token, block);
CREATE INDEX IF NOT EXISTS trades_wallet ON trades(wallet);
CREATE TABLE IF NOT EXISTS prices (token TEXT, block INTEGER, px REAL);   -- quote per token, from every trade/swap
CREATE INDEX IF NOT EXISTS prices_token ON prices(token, block);
CREATE TABLE IF NOT EXISTS inits (pool TEXT PRIMARY KEY, c0 TEXT, c1 TEXT, hooks TEXT, block INTEGER, tx TEXT);
CREATE INDEX IF NOT EXISTS inits_tx ON inits(tx);
CREATE TABLE IF NOT EXISTS grads (token TEXT PRIMARY KEY, block INTEGER, tx TEXT);
"""


def topic_addr(t: str) -> str:
    return '0x' + t[-40:].lower()


def words(data: str) -> list[int]:
    d = data[2:]
    return [int(d[i:i + 64], 16) for i in range(0, len(d), 64)]


def signed(v: int) -> int:
    return v - (1 << 256) if v >= 1 << 255 else v


class Collector:
    def __init__(self, db_path: str, log=print):
        self.db = sqlite3.connect(db_path)
        self.db.executescript(SCHEMA)
        if 'decimals' not in {r[1] for r in self.db.execute('PRAGMA table_info(tokens)')}:
            with self.db:
                self.db.execute('ALTER TABLE tokens ADD COLUMN decimals INTEGER')
                self.db.execute('UPDATE tokens SET peak_mc=NULL')
        self.rpc = RPC(RPC_URL, gap=0.25, name='rh')
        self.log = log
        self.stats = {}

    # ---------- helpers
    def cur(self, k, default=None):
        r = self.db.execute('SELECT v FROM cursor WHERE k=?', (k,)).fetchone()
        return r[0] if r else default

    def set_cur(self, k, v):
        self.db.execute('INSERT OR REPLACE INTO cursor VALUES (?,?)', (k, v))

    def bump(self, k, n=1):
        self.stats[k] = self.stats.get(k, 0) + n

    def anchors(self, frm: int, to: int, every: int = 300_000):
        """Block timestamps every ~8h of blocks; ts_of() interpolates between them."""
        have = {b for (b,) in self.db.execute('SELECT block FROM anchors WHERE block BETWEEN ? AND ?', (frm - every, to + every))}
        want = [b for b in list(range(frm - frm % every, to, every)) + [to] if b not in have and b > 0]
        for i in range(0, len(want), 20):
            part = want[i:i + 20]
            res = self.rpc.batch([('eth_getBlockByNumber', [hex(b), False]) for b in part])
            for b, r in zip(part, res):
                if isinstance(r, dict) and r:
                    self.db.execute('INSERT OR REPLACE INTO anchors VALUES (?,?)', (b, int(r['timestamp'], 16)))
        self.db.commit()
        self._anchor_cache = None

    def ts_of(self, block: int) -> float:
        if not getattr(self, '_anchor_cache', None):
            self._anchor_cache = self.db.execute('SELECT block, ts FROM anchors ORDER BY block').fetchall()
        a = self._anchor_cache
        i = bisect.bisect_left(a, (block, -1))
        if i < len(a) and a[i][0] == block:
            return a[i][1]
        if i == 0:
            b1, t1 = a[0]
            return t1 - (b1 - block) * BLOCK_S
        if i >= len(a):
            b0, t0 = a[-1]
            return t0 + (block - b0) * BLOCK_S
        (b0, t0), (b1, t1) = a[i - 1], a[i]
        return t0 + (t1 - t0) * (block - b0) / max(1, b1 - b0)

    def block_at(self, ts: float) -> int:
        if not getattr(self, '_anchor_cache', None):
            self._anchor_cache = self.db.execute('SELECT block, ts FROM anchors ORDER BY block').fetchall()
        a = self._anchor_cache
        for (b0, t0), (b1, t1) in zip(a, a[1:]):
            if t0 <= ts <= t1:
                return int(b0 + (b1 - b0) * (ts - t0) / max(1, t1 - t0))
        b, t = a[-1] if ts > a[-1][1] else a[0]
        return int(b + (ts - t) / BLOCK_S)

    # ---------- streams that cover the whole window
    def stream(self, name: str, frm: int, to: int, flt: dict, span: int, handle, batch=8):
        """Resumable scan: the cursor moves after every chunk, so a run cut by the time budget continues next time."""
        start = max(frm, (self.cur(name) or frm - 1) + 1)
        if start > to:
            return
        t = time.time()

        def on_chunk(lo, hi, logs):
            handle(logs)
            self.set_cur(name, hi)
            self.bump(f'logs_{name}', len(logs))
            if time.time() - t > 30:
                self.db.commit()
        self.rpc.scan(start, to, flt, span, batch=batch, on_chunk=on_chunk)
        self.db.commit()

    def _launches(self, logs):
        for l in logs:
            t0 = l['topics'][0]
            if t0 == T_LAUNCHED:
                w = words(l['data'])
                token, curve, dep = (topic_addr(x) for x in l['topics'][1:4])
                quote = '0x' + format(w[0], '040x')
                self.db.execute('INSERT OR IGNORE INTO tokens (token, curve, deployer, quote, block, src) VALUES (?,?,?,?,?,?)',
                                (token, curve, dep, quote, int(l['blockNumber'], 16), 'curve'))
                self.bump('launches')
            elif t0 == T_GRADUATED:
                token = topic_addr(l['topics'][1])
                self.db.execute('INSERT OR REPLACE INTO grads VALUES (?,?,?)', (token, int(l['blockNumber'], 16), l['transactionHash']))
                self.bump('graduations')

    def _registered(self, logs):
        for l in logs:
            pool = l['topics'][1]
            w = l['data'][2:]
            meme, quote, creator = ('0x' + w[i * 64 + 24:(i + 1) * 64] for i in range(3))
            b = int(l['blockNumber'], 16)
            # a curve token that graduated into a MemeHook pool keeps its launch block; new hook launches start here
            self.db.execute('INSERT OR IGNORE INTO tokens (token, curve, deployer, quote, block, src) VALUES (?,?,?,?,?,?)',
                            (meme, None, creator, quote, b, 'hook'))
            self.db.execute('UPDATE tokens SET pool=COALESCE(pool, ?), grad_block=COALESCE(grad_block, ?) WHERE token=?', (pool, b, meme))
            self.bump('hook_pools')

    def _inits(self, logs):
        rows = []
        for l in logs:
            w = l['data'][2:]
            hooks = '0x' + w[2 * 64 + 24:3 * 64]
            rows.append((l['topics'][1], topic_addr(l['topics'][2]), topic_addr(l['topics'][3]), hooks,
                         int(l['blockNumber'], 16), l['transactionHash']))
        self.db.executemany('INSERT OR IGNORE INTO inits VALUES (?,?,?,?,?,?)', rows)

    def _curve_trades(self, logs):
        curves = {}
        rows, px = [], []
        for l in logs:
            c = l['address'].lower()
            if c not in curves:
                r = self.db.execute('SELECT token, quote FROM tokens WHERE curve=?', (c,)).fetchone()
                curves[c] = r
            r = curves[c]
            if not r:
                self.bump('curve_unknown')
                continue
            token, quote = r
            qd = QUOTES.get(quote, 18)
            w = words(l['data'])
            b = int(l['blockNumber'], 16)
            if l['topics'][0] == T_CURVE_BUY:
                wallet = topic_addr(l['topics'][2])           # recipient gets the tokens
                qty, q = w[1] / 1e18, w[0] / 10 ** qd
                side = 1
            else:
                wallet = topic_addr(l['topics'][1])           # seller gives the tokens
                qty, q = w[0] / 1e18, w[1] / 10 ** qd
                side = -1
            if qty <= 0:
                continue
            rows.append((token, b, l['transactionHash'], wallet, side, qty, q, 'curve'))
            px.append((token, b, q / qty))
        self.db.executemany('INSERT INTO trades VALUES (?,?,?,?,?,?,?,?)', rows)
        self.db.executemany('INSERT INTO prices VALUES (?,?,?)', px)
        self.bump('curve_trades', len(rows))

    def collect_window(self, frm: int, to: int):
        """Launches, graduations, hook pools, all v4 inits and every curve trade in [frm, to]."""
        self.anchors(frm, to)
        self.stream('launches', frm, to, {'address': FACTORY, 'topics': [[T_LAUNCHED, T_GRADUATED]]}, 2_000_000, self._launches, batch=4)
        self.stream('hookreg', frm, to, {'address': MEME_HOOK, 'topics': [T_REGISTERED]}, 2_000_000, self._registered, batch=4)
        self.stream('inits', frm, to, {'address': PM, 'topics': [T_INIT]}, 500_000, self._inits, batch=4)
        self.stream('curve', frm, to, {'topics': [[T_CURVE_BUY, T_CURVE_SELL]]}, CHAIN_SPAN, self._curve_trades, batch=8)
        self._link_graduations()

    def _link_graduations(self):
        """Graduation pool = the v4 pool initialized in the PoolGraduated tx (FOOMS has 75 pools; the rest are junk)."""
        rows = self.db.execute('''SELECT g.token, g.block, i.pool FROM grads g JOIN inits i ON i.tx = g.tx
                                  WHERE (i.c0 = g.token OR i.c1 = g.token)''').fetchall()
        for token, b, pool in rows:
            self.db.execute('UPDATE tokens SET grad_block=?, pool=COALESCE(pool, ?) WHERE token=?', (b, pool, token))
        self.db.commit()
        self.bump('graduations_linked', len(rows))

    # ---------- per token: the v4 phase
    def v4_candidates(self, head: int, limit: int):
        """Tokens with a v4 pool whose follow window is not fully collected yet. Curve tokens that never graduated
        are complete from the chain-wide curve stream alone."""
        return self.db.execute('''SELECT token, block, grad_block, pool, quote FROM tokens
                                  WHERE pool IS NOT NULL AND v4_done < 2 ORDER BY block LIMIT ?''', (limit,)).fetchall()

    def collect_v4(self, head: int, time_budget: float, max_tokens: int = 100000):
        t0 = time.time()
        todo = self.v4_candidates(head, max_tokens)
        done = 0
        for token, lb, gb, pool, quote in todo:
            if time.time() - t0 > time_budget:
                break
            ts0 = self.ts_of(lb)
            # follow 72h; tokens that passed $1M are followed for 7 days (midcap entries happen later)
            peak = self.db.execute('SELECT peak_mc FROM tokens WHERE token=?', (token,)).fetchone()[0] or 0
            horizon = LONG_S if peak >= 1_000_000 else HORIZON_S
            end = min(head, self.block_at(ts0 + horizon))
            start = (self.cur(f'v4:{token}') or (gb or lb) - 1) + 1
            if start <= end:
                self._v4_range(token, pool, quote, start, end)
                self.set_cur(f'v4:{token}', end)
            # done=1: 72h collected; done=2: final (7d if it was big, else 72h)
            closed = end >= self.block_at(ts0 + horizon) - 1
            if closed:
                self._update_peak(token)
                peak = self.db.execute('SELECT peak_mc FROM tokens WHERE token=?', (token,)).fetchone()[0] or 0
                if not peak:
                    self.bump('v4_unvalued')
                elif horizon == HORIZON_S and peak >= 1_000_000:
                    self.db.execute('UPDATE tokens SET v4_done=1 WHERE token=?', (token,))  # extend to 7 days next time
                else:
                    self.db.execute('UPDATE tokens SET v4_done=2 WHERE token=?', (token,))
            done += 1
            if done % 20 == 0:
                self.db.commit()
        self.db.commit()
        self.bump('v4_tokens', done)
        return done, len(todo)

    def _v4_range(self, token, pool, quote, start, end):
        """Swaps of the token's graduation pool + token transfers -> trades and prices."""
        ini = self.db.execute('SELECT c0, c1 FROM inits WHERE pool=?', (pool,)).fetchone()
        if not ini:
            return
        c0, c1 = ini
        tok_is0 = c0 == token
        q = c1 if tok_is0 else c0
        qd = QUOTES.get(q)
        if qd is None or token not in (c0, c1) or q != quote:
            return
        swaps, transfers = [], []
        self.rpc.scan(start, end, {'address': PM, 'topics': [T_SWAP, pool]}, 2_000_000, batch=4,
                      on_chunk=lambda lo, hi, lg: swaps.extend(lg))
        self.rpc.scan(start, end, {'address': token, 'topics': [T_TRANSFER]}, 2_000_000, batch=4,
                      on_chunk=lambda lo, hi, lg: transfers.extend(lg))
        self.bump('v4_swaps', len(swaps))
        self.bump('v4_transfers', len(transfers))
        px_by_tx, px = {}, []
        for l in swaps:
            w = l['data'][2:]
            a0, a1 = signed(int(w[:64], 16)), signed(int(w[64:128], 16))
            at, aq = (a0, a1) if tok_is0 else (a1, a0)
            if at == 0 or aq == 0:
                continue
            p = (abs(aq) / 10 ** qd) / (abs(at) / 1e18)
            b = int(l['blockNumber'], 16)
            px.append((token, b, p))
            px_by_tx[l['transactionHash']] = p
        self.db.executemany('INSERT INTO prices VALUES (?,?,?)', px)
        # net token delta per address per tx; only txs that touched the pool count as trades
        by_tx = {}
        for l in transfers:
            if len(l['topics']) != 3:
                continue
            h = l['transactionHash']
            if h not in px_by_tx:
                continue
            v = int(l['data'], 16) / 1e18
            frm, to = topic_addr(l['topics'][1]), topic_addr(l['topics'][2])
            d = by_tx.setdefault(h, [int(l['blockNumber'], 16), {}])[1]
            d[frm] = d.get(frm, 0) - v
            d[to] = d.get(to, 0) + v
        rows = []
        skip = {PM, ETH, token, MEME_HOOK}
        for h, (b, d) in by_tx.items():
            p = px_by_tx[h]
            for a, v in d.items():
                if a in skip or abs(v) < 1e-9:
                    continue
                rows.append((token, b, h, a, 1 if v > 0 else -1, abs(v), abs(v) * p, 'v4'))
        self.db.executemany('INSERT INTO trades VALUES (?,?,?,?,?,?,?,?)', rows)
        self.bump('v4_trades', len(rows))

    def _update_peak(self, token):
        row = self.db.execute('SELECT quote, supply, decimals FROM tokens WHERE token=?', (token,)).fetchone()
        factor = valuation_factor(*row) if row else None
        if factor:
            self.db.execute('UPDATE tokens SET peak_mc=(SELECT MAX(px) FROM prices WHERE token=?) * ? WHERE token=?',
                            (token, factor, token))

    def fill_supply(self, tokens, *, deadline=None):
        """Checkpoint each response. Reduce request size only on explicit batch limits."""
        if deadline is None:
            deadline = time.monotonic() + 180
        old = getattr(self.rpc, 'deadline', None)
        self.rpc.deadline = deadline
        i, size, filled = 0, 8, 0
        try:
            while i < len(tokens) and time.monotonic() < deadline:
                part = tokens[i:i + size]
                calls = [('eth_call', [{'to': t, 'data': sel}, 'latest']) for t in part
                         for sel in ('0x18160ddd', '0x313ce567', '0x95d89b41')]
                try:
                    res = self.rpc.batch(calls)
                except NetError as err:
                    if size > 1 and any(x in str(err).lower() for x in ('http 413', 'too many items', 'batch size')):
                        size //= 2
                        self.bump('batch_reduced')
                        continue
                    raise
                if len(res) != len(calls):
                    raise NetError('short supply batch')
                with self.db:
                    for j, t in enumerate(part):
                        sup, dec, sym = res[3*j:3*j+3]
                        raw, d = uint(sup), uint(dec)
                        if not raw or d is None or d > 36:
                            self.bump('supply_missing')
                            continue
                        label = decode_string(sym) if isinstance(sym, str) else None
                        self.db.execute('UPDATE tokens SET supply=?, decimals=?, symbol=COALESCE(?,symbol) WHERE token=?',
                                        (raw / 10**d, d, label, t))
                        filled += 1
                        self.bump('supply_ok')
                i += len(part)
                if all(isinstance(v, NetError) for v in res):
                    raise NetError('all supply calls failed')
        finally:
            self.rpc.deadline = old
        return filled


def uint(value):
    if isinstance(value, str) and value.startswith('0x') and 2 < len(value) <= 66:
        if all(c in '0123456789abcdefABCDEF' for c in value[2:]):
            return int(value, 16)
    return None


def valuation_factor(quote, supply, decimals):
    # Historical prices use quote per 10**18 raw units. Supply is in display units.
    # A spot ETH price would leak today's rate into historical entries.
    if quote == USDG and supply and supply > 0 and decimals is not None and 0 <= decimals <= 36:
        return supply * 10.0 ** (decimals - 18)
    return None


def decode_string(h: str) -> str | None:
    try:
        b = bytes.fromhex(h[2:])
        if len(b) >= 64:
            n = int.from_bytes(b[32:64], 'big')
            return b[64:64 + n].decode('utf-8', 'replace')[:24]
        return b.rstrip(b'\x00').decode('utf-8', 'replace')[:24] or None
    except Exception:
        return None
