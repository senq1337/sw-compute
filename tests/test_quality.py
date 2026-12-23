"""Offline recovery, valuation, confirmation, and publication checks."""
import sqlite3
import time
import unittest
from unittest.mock import patch

from swc import rh
from swc.main import build, holds_fn, publish
from swc.net import NetError, RPC
from swc.score import Path, midcappers, score_wallets
from test_supply_recovery import FakeRPC


class Quality(unittest.TestCase):
    def setUp(self):
        self.c = rh.Collector(':memory:')
        self.addCleanup(self.c.db.close)
        self.c.db.execute('INSERT INTO anchors VALUES(10,100)')
        self.c.db.execute("INSERT INTO tokens(token,block,quote) VALUES('t',10,?)", (rh.USDG,))

    def test_partial(self):
        rpc = self.c.rpc
        with patch.object(rpc, 'batch', return_value=['0x100', NetError('revert'), '0x']):
            self.assertEqual(self.c.fill_supply(['t']), 0)
        self.assertIsNone(self.c.db.execute('SELECT supply FROM tokens').fetchone()[0])

    def test_budget(self):
        self.c.rpc = FakeRPC()
        self.assertEqual(self.c.fill_supply(['t'], deadline=time.monotonic()-1), 0)
        self.assertEqual(self.c.rpc.calls, 0)

    @patch('swc.net.time.sleep')
    @patch('swc.net._open', return_value=(429, b''))
    def test_throttle(self, request, sleep):
        with self.assertRaises(NetError):
            self.c.fill_supply(['t']*40)
        self.assertEqual(request.call_count, 3)
        self.assertIsNone(self.c.rpc.deadline)

    def test_valuation(self):
        self.c.db.execute("INSERT INTO prices VALUES('t',12,1e10)")
        self.c.db.execute("INSERT INTO trades VALUES('t',12,'tx','w',1,1,100,'curve')")
        self.assertFalse(build(self.c, 110, 1)[4])
        self.c._update_peak('t')
        self.assertIsNone(self.c.db.execute('SELECT peak_mc FROM tokens').fetchone()[0])
        for dec in (6, 8, 18):
            self.c.rpc = FakeRPC(decimals=dec)
            self.c.fill_supply(['t'])
            self.c.db.execute('UPDATE prices SET px=?', (0.01 * 10**(18-dec),))
            self.c.db.execute('UPDATE trades SET qty=?', (10000 * 10**(dec-18),))
            self.assertAlmostEqual(build(self.c, 110, 1)[4][0]['mc'], 12.34)
        for quote in (rh.WETH, 'unknown', None):
            self.c.db.execute('UPDATE tokens SET quote=?', (quote,))
            self.assertFalse(build(self.c, 110, 1)[4])

    def test_sustained(self):
        self.assertFalse(Path([0,31], [1,3]).outcome(0,0,120)['win'])
        p = Path([0,31,61], [1,3,3])
        self.assertFalse(p.outcome(0,0,60)['win'])
        self.assertTrue(p.outcome(0,0,61)['win'])
        self.assertFalse(Path([0,31,61,100,130], [1,.4,.4,3,3]).outcome(0,0,200)['win'])
        self.assertFalse(Path([0,31,600], [1,3,3]).outcome(0,0,800)['win'])

    def test_no_pre_entry_peak_or_phantom_hold(self):
        e = dict(wallet='w', token='t', mc=200000, launch_block=False, ts=100)
        self.assertFalse(midcappers([e], {'t': 2e7}, None, peak_after=lambda *_: 1e5))
        self.assertFalse(holds_fn(self.c, {'t': Path([0,30,120],[4,4,1])}, {'t':1})(None,'t',100,1))

    def test_no_censored_or_dev_entries(self):
        e = dict(wallet='w', token='t', mc=20000, launch_block=False, ts=100)
        for now, dev in [(150,'other'), (300000,'w'), (5000000,'other')]:
            self.assertEqual(score_wallets([e], {'t':object()}, {'t':dev}, {}, {}, now), ([], {}))


class Snapshot(unittest.TestCase):
    def test_failure_does_not_replace_active_rows(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        class Local:
            remaining = 100
            def q(self, sql, params=()):
                if sql.startswith('INSERT OR REPLACE INTO sw_stage'):
                    if not self.remaining:
                        raise NetError('simulated outage')
                    self.remaining -= 1
                return db.execute(sql,params).fetchall()
        d = Local()
        meta = {'test': {'ts': 20}}
        def row(w):
            return dict(wallet=w, chain='test', tier='trencher', qualified=True, updated=20)
        def active():
            return [r[0] for r in d.q('SELECT wallet FROM sw_wallets WHERE qualified=1')]
        publish(d, [row('old')], meta)
        d.remaining = 1
        with self.assertRaises(NetError):
            publish(d, [row(str(i)) for i in range(13)], meta)
        with self.assertRaises(ValueError):
            publish(d, [], meta)
        self.assertEqual(active(), ['old'])
        d.remaining = 3
        with self.assertRaises(NetError):
            publish(d, [row('dup'),row('dup')], meta)
        self.assertEqual(active(), ['old'])
        publish(d, [row('new')], meta)
        self.assertEqual(active(), ['new'])
