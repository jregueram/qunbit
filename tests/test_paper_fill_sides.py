import unittest
from decimal import Decimal

from market_replay.paper_fill_sides import attempt_status, core_selection, frozen_values_match, quote_side, vote_status


class FillSideTests(unittest.TestCase):
    def test_unknown_side_is_invalid(self):
        self.assertEqual(quote_side({"bid":"1","ask":"2"}, "unknown", Decimal(2), 5), "invalid")

    def test_malformed_quote_is_invalid(self):
        for key in ("bid", "ask"):
            book = {"bid":"1", "ask":"2", key:"malformed"}
            self.assertEqual(quote_side(book, "buy", Decimal(2), 5), "invalid")

    def test_scanner_side_is_compared_to_the_booked_side(self):
        chosen = {"asset":"BTC", "side":"sell"}
        row = dict(cid=4,cycle_at=7.,scan_at=7.,outcome="filled")
        self.assertEqual(core_selection(chosen,row,"BTC","buy",7.), "conflict")
        self.assertEqual(core_selection(chosen,row,"ETH","sell",7.), "conflict")
        self.assertEqual(core_selection(chosen,row,"BTC","sell",7.), "same_instant")
        self.assertEqual(core_selection(chosen,row,"BTC","sell",6.), "clock_conflict")
        self.assertEqual(core_selection(None,row,"BTC","sell",7.), "missing")

    def test_eligible_vote_has_to_precede_execution_and_survive_it(self):
        vote = dict(asset="venue:BTC",side="buy",decision_at=12.,expires_at=30.)
        self.assertEqual(vote_status(vote, "venue:BTC", "buy", 20.), "prior")
        self.assertEqual(vote_status(vote, "venue:BTC", "buy", 12.), "same_instant")
        for at in (11.,30.,31.):
            self.assertEqual(vote_status(vote, "venue:BTC", "buy", at), "outside_valid_time")
        self.assertEqual(vote_status(vote, "other:BTC", "buy", 20.), "identity_conflict")
        self.assertEqual(vote_status(vote, "venue:BTC", "sell", 20.), "identity_conflict")

    def test_attempt_clock_cannot_replace_the_decision_clock(self):
        row = dict(id="r1", market="A", side="buy", status="executed", at=40.)
        for at, result in [(40.0000005,"within_one_microsecond"), (40.00001,"earlier"), (39.999,"later")]:
            self.assertEqual(attempt_status(row,"r1","A","buy",at),result)
        self.assertEqual(attempt_status(row,"r2","A","buy",40.), "identity_or_status_conflict")
        self.assertEqual(attempt_status(None,"r1","A","buy",40.), "missing")

    def test_original_unit_and_cent_counts_and_book_must_agree(self):
        row = dict(side="buy",at=12.,units=100,gross=175,fee=5)
        book = {"bid":"0.9","ask":"1.0"}
        fill = dict(saldo="EUR",lado="buy",hora=12.,unidades_minimas=100,bruto_centimos=175,
                    comision_centimos=5,libro_chf=book)
        self.assertTrue(frozen_values_match(fill,row,"EUR",book))
        for key in ("units","gross","fee"):
            self.assertFalse(frozen_values_match(fill,{**row,key:row[key]+1},"EUR",book))
        self.assertFalse(frozen_values_match(fill,row,"EUR",{**book,"ask":"1.1"}))

    def test_price_direction_and_dated_provenance_are_separate(self):
        book = dict(bid="0.99",ask="1.01",bid_at=60.,ask_at=60.,received_at=61.)
        for side,good,bad in (("buy","1.02","1"),("sell","0.98","1")):
            self.assertEqual(quote_side(book,side,Decimal(good),65.),"compatible_fresh")
            self.assertEqual(quote_side(book,side,Decimal(good),125.),"compatible_time_unverified")
            self.assertEqual(quote_side(book,side,Decimal(bad),65.),"price_on_wrong_side")


if __name__ == "__main__":
    unittest.main()
