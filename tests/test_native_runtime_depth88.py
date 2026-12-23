from decimal import Decimal as D
from paper_trading.native_execution_depth import liquidation_equity
from paper_trading.native_currency import NativeInputError
from test_native_execution_depth88 import L2Execution

class RuntimeDepth(L2Execution):
    def test_risk_depth_mark_and_missing(self):
        _,_,q,depth=self.buy()
        with self.e.transaction() as db:
            with self.assertRaisesRegex(NativeInputError,'native_risk_depth_missing'):
                liquidation_equity(db,{(q.venue,q.market):q},{},self.now)
            mark=liquidation_equity(db,{(q.venue,q.market):q},
              {(q.venue,q.market):(depth,self.p,self.rules)},self.now)
            self.assertGreater(mark,D(0))
            self.assertLess(mark,self.e._valuation(db,{(q.venue,q.market):q},self.now,None)[0])
    def test_risk_depth_respects_consumed_levels(self):
        _,_,q,depth=self.buy()
        sale=self.e.quote(q,'sell','1',self.p,depth=depth,**self.rules)
        self.a.authorize('request02',sale['ticket_id'],self.signal(sale))
        self.e.execute('request02',sale['ticket_id'],q,self.p,depth=depth,**self.rules)
        from dataclasses import replace
        shallow=replace(depth,bids=(depth.bids[0],))
        q=replace(q,book=shallow.top(self.now))
        with self.e.transaction() as db:
            with self.assertRaisesRegex(NativeInputError,'native_depth_consumed_or_insufficient_l2'):
                liquidation_equity(db,{(q.venue,q.market):q},
                  {(q.venue,q.market):(shallow,self.p,self.rules)},self.now)

    def test_initial_depth_gate_requires_current_and_projected_depth(self):
        from pathlib import Path
        from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
        from paper_trading.native_epoch_rehearsal import cash_conversion,install_rehearsal
        from paper_trading.native_cutover_preflight import read_snapshot
        from paper_trading.native_cutover_plan import plan_cutover
        from test_native_epoch_rehearsal88 import fixture,Cross,row,NOW
        path=Path(self.temp.name)/'gate'/'cutover-rehearsal88'/'paper_v2.sqlite3'
        fixture(path);source=read_snapshot(path);cross=Cross()
        plan=plan_cutover(source,now=NOW,usd_chf=cross,
             cash_receipt=cash_conversion(source,row(),cross,NOW),quotes={},depth_books={})
        self.assertTrue(plan['risk']['new_buys_blocked'])
        install_rehearsal(path,source,plan)
        a=NativeRehearsalAuthority(path,account_scope='gate-test',clock=lambda:self.now)
        e=a.executor;q,depth=self.make_depth()
        t=e.quote(q,'buy','2',self.p,depth=depth,**self.rules)
        self.assertIsNone(a.authorize('blocked01',t['ticket_id'],self.signal(t))['grant'])
        marks={(q.venue,q.market):(depth,self.p,self.rules)}
        t=e.quote(q,'buy','2',self.p,depth=depth,**self.rules)
        self.assertIsNotNone(a.authorize('allowed01',t['ticket_id'],self.signal(t),depth_marks=marks)['grant'])
        with self.assertRaises(NativeInputError):
            e.execute('allowed01',t['ticket_id'],q,self.p,depth=depth,depth_marks={},**self.rules)
        self.assertEqual(e.verify()['fills'],0)
        e.execute('allowed01',t['ticket_id'],q,self.p,depth=depth,depth_marks=marks,**self.rules)
        self.assertEqual(e.verify()['fills'],1)
