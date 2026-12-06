import unittest
from backend.qwen_activity import plain_activity


class RecentActivityLanguage(unittest.TestCase):
    def test_sale_reports_cash_received_with_fee_and_separate_authorization(self):
        row=dict(side="sell",market_key="mexc:INXUSDT",origin="automatic",gross=1252,fee=10,
                 receipt='{"asset":"INX","quote_currency":"USDT","committee":{"qwen_final":{"pretrade_consensus":{"status":"timely","hp_opinion":"PASS"}}}}')
        title,body=plain_activity("market",row,"detalle","registro")
        self.assertEqual(title,"Qunbit vendió INX/USDT en MEXC")
        self.assertIn("12,42 CHF",body)
        self.assertIn("0,10 CHF",body)
        self.assertIn("El HP dio el visto bueno",body)
        self.assertNotIn("gan",body)

    def test_buy_and_manual_cash_and_pending_are_distinct(self):
        title,body=plain_activity("market",dict(side="buy",market_key="gate:BTC_USDT",origin="manual",gross=999,fee=5,receipt=None),"","")
        self.assertEqual(title,"Tu compra de BTC/USDT en Gate")
        self.assertIn("10,04 CHF",body)
        self.assertNotIn("El HP dio",body)
        title,body=plain_activity("decisions",{"body":'{"action":"pending","side":"buy","market":"gate:BTC_USDT"}'},"","")
        self.assertIn("posible compra",title)
        self.assertNotIn("compró",body)
