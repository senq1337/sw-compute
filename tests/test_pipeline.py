"""Offline test: fake Pons launches and curve trades -> entries -> scores. No network."""
import os, random, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from swc import rh
from swc.main import build, holds_fn
from swc.score import score_wallets, midcappers, wilson_lb

def t(a): return '0x' + '0' * 24 + a[2:]
def w(*xs): return '0x' + ''.join(format(x, '064x') for x in xs)

def main():
    random.seed(1)
    db = tempfile.mktemp(suffix='.db')
    c = rh.Collector(db)
    now = time.time()
    b0, t0 = 1_000_000, now - 40 * 86400
    for i in range(0, 40 * 864000 + 1, 100_000):
        c.db.execute('INSERT INTO anchors VALUES (?,?)', (b0 + i, t0 + i * 0.1))
    smart = '0x' + 'aa' * 20
    spray = '0x' + 'bb' * 20
    devs = ['0x' + format(k, '040x') for k in range(1, 8)]
    logs, trades = [], []
    for k in range(60):
        tok = '0x' + format(1000 + k, '040x'); curve = '0x' + format(5000 + k, '040x')
        lb = b0 + k * 500_000
        logs.append({'topics': [rh.T_LAUNCHED, t(tok), t(curve), t(devs[k % 7])], 'data': w(int(rh.USDG, 16), 1, 1), 'blockNumber': hex(lb), 'transactionHash': '0x' + format(k, '064x')})
        good = k % 3 == 0
        px = 1e-5  # usdg per token -> mc $10k at 1e9 supply
        blk = lb + 10
        def trade(wallet, side, usd, b, p):
            qty = usd / p
            topic = rh.T_CURVE_BUY if side > 0 else rh.T_CURVE_SELL
            d = w(int(usd * 1e6), int(qty * 1e18), 0, 0) if side > 0 else w(int(qty * 1e18), int(usd * 1e6), 0, 0)
            trades.append({'address': curve, 'topics': [topic, t(wallet), t(wallet)], 'data': d, 'blockNumber': hex(b), 'transactionHash': '0x' + format(random.getrandbits(64), '064x')})
        # smart buys early on every token; spray too; price then goes up (good) or down
        trade(smart, 1, 1500, blk + 100, px)
        trade(spray, 1, 1200, blk + 120, px)
        for j in range(1, 200):
            px = px * (1.02 if good else 0.985)
            trade('0x' + format(random.getrandbits(40), '040x'), 1, 50, blk + 120 + j * 1000, px)
    c._launches(logs)
    c.db.execute('UPDATE tokens SET supply=1e9, decimals=18')
    c._curve_trades(trades)
    c.db.commit()
    toks, paths, mult, peak, entries, dep, by_day = build(c, now, 40)
    rows, base = score_wallets(entries, paths, dep, mult, by_day, now, window_days=40)
    r = {x['wallet']: x for x in rows}
    print('base', base)
    print('smart', {k: r[smart][k] for k in ('n', 'wins', 'rate', 'wilson', 'edge', 'qualified', 'flags')})
    assert r[smart]['n'] == 60 and r[smart]['wins'] == 20
    assert wilson_lb(3, 3) < 0.6 < wilson_lb(30, 40) + 0.2
    print('ok')

if __name__ == '__main__':
    import unittest
    main()
    suite = unittest.defaultTestLoader.discover(os.path.dirname(__file__), pattern="test_[cqs]*.py")
    if not unittest.TextTestRunner().run(suite).wasSuccessful():
        sys.exit(1)
