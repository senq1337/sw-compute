"""Offline regression specs for the pinned sw-compute source, no RPC or secrets."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from swc.rh import Collector
from swc.net import NetError

class FakeRPC:
    def __init__(self, *, max_items=None, fail_after=None, decimals=18):
        self.max_items=max_items
        self.fail_after=fail_after
        self.decimals=decimals
        self.calls=0
    def batch(self,calls):
        self.calls+=1
        if self.max_items is not None and len(calls)>self.max_items:
            raise NetError("mock batch rejected: too many items")
        if self.fail_after is not None and self.calls>self.fail_after:
            raise NetError("mock unavailable after previous successful batch")
        result=[]
        for method,params in calls:
            assert method=="eth_call"
            selector=params[0]["data"]
            if selector=="0x18160ddd": result.append(hex(1234*10**self.decimals))
            elif selector=="0x313ce567": result.append(hex(self.decimals))
            elif selector=="0x95d89b41": result.append("0x"+"54455354".ljust(64,"0"))
            else: raise AssertionError(selector)
        return result

class SupplyRecovery(unittest.TestCase):
    def collector(self,path,n):
        c=Collector(str(path),log=lambda *x:None)
        tokens=["0x"+f"{i:040x}" for i in range(1,n+1)]
        c.db.executemany("INSERT INTO tokens(token) VALUES(?)",[(t,) for t in tokens]);c.db.commit()
        return c,tokens
    def test_supply_six_decimals_not_hardcoded_18(self):
        c,t=self.collector(":memory:",1)
        c.rpc=FakeRPC(decimals=6)
        c.fill_supply(t)
        self.assertEqual(c.db.execute("SELECT supply FROM tokens").fetchone()[0],1234)
        c.db.close()
    def test_successful_previous_batch_survives_later_rpc_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"rh.db"
            c,t=self.collector(path,81);c.rpc=FakeRPC(fail_after=1)
            try:c.fill_supply(t)
            except NetError:pass
            c.db.close()
            with sqlite3.connect(path) as db:
                n=db.execute("SELECT count(*) FROM tokens WHERE supply IS NOT NULL").fetchone()[0]
            self.assertGreater(n,0,"successful RPC batch must persist before later failure")
    def test_rpc_batch_limit_does_not_abort_all_supply_work(self):
        c,t=self.collector(":memory:",45)
        c.rpc=FakeRPC(max_items=12)
        try:c.fill_supply(t)
        except NetError:pass
        self.assertEqual(c.db.execute("SELECT count(*) FROM tokens WHERE supply IS NOT NULL").fetchone()[0],len(t))
        c.db.close()

if __name__=="__main__":unittest.main(verbosity=2)
