import unittest
from unittest.mock import patch
from swc.calibrate import report, profiles, metrics, DAY

class Calibrate(unittest.TestCase):
    def row(self, **kw):
        return dict(wallet='a', n=8, wins=4, devs=3, rate=.5, edge=.03, rate15=.25,
                    holdout_n=2, rate_half2=.5, flags=[], qualified=False) | kw

    def test_tiers_and_flags(self):
        rows = [self.row(), self.row(wallet='b', edge=-.05),
                self.row(wallet='c', flags=['spray']), self.row(wallet='d', devs=2),
                self.row(wallet='e', qualified=True)]
        p = profiles(rows, {'base': .15, 'base15': .08})
        self.assertEqual([r['wallet'] for r in p['smart']], ['a','e'])
        self.assertEqual([r['wallet'] for r in p['watch']], ['a','b','e'])
        self.assertEqual([r['wallet'] for r in p['elite']], ['e'])

    def test_empty_and_unseen_metrics(self):
        self.assertIsNone(metrics([self.row()], [])['rate5'])
        m = metrics([self.row()], [self.row(n=4, wins=1), self.row(wallet='other')])
        self.assertEqual((m['selected'], m['returning'], m['entries'], m['wins5']), (1,1,4,1))

    @patch('swc.calibrate.score_wallets', return_value=([], {}))
    def test_chronological_split(self, score):
        now=100*DAY
        split=85*DAY
        rows=[dict(token='old', ts=split+1),dict(token='new', ts=split+2)]
        report(rows, {}, {}, {}, {}, now, 45, {'old':split-1, 'new':split+1})
        self.assertEqual(score.call_args_list[0].args[5], split)
        self.assertEqual(score.call_args_list[0].kwargs['window_days'], 30)
        self.assertEqual(score.call_args_list[1].args[0], [rows[1]])
        self.assertEqual(score.call_args_list[1].kwargs['window_days'], 15)
