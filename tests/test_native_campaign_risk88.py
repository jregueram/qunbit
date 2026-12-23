import unittest
from decimal import Decimal as D
from paper_trading.native_currency import NativeInputError,NativeQuote,FeePolicy
from paper_trading.v2_market import Book
from paper_trading.native_campaign_risk import acquisition_cost,verified_cost
from paper_trading.native_signal_pipeline import policy_for
from test_native_epoch_execution88 import NativeExecution
from test_native_epoch_rehearsal88 import NOW
class Campaign(NativeExecution):
    def test_aggregate_cost_cap_not_only_order_cap(self):
        self.execute(self.ticket(quantity="2"))
        t=self.ticket("request02",quantity="2")
        with self.assertRaisesRegex(NativeInputError,"campaign_asset_limit"):self.execute(t,"request02")
        self.assertEqual(self.balances()[2],1)
    def test_fee_is_sealed_usd(self):
        policy=policy_for(self.plan,{"quote":"USD"},None,NOW)
        self.assertEqual(policy.minimum,D(self.plan["fee_minima"]["USD"]))
    def test_cost_receipt_usd(self):
        r=self.execute(self.ticket())
        self.assertEqual(verified_cost(r),D(r["fill"]["gross"])+D(r["fill"]["fee"]))
        r["cost_usd"]="0"
        with self.assertRaisesRegex(NativeInputError,"native_cost_receipt_mismatch"):verified_cost(r)
