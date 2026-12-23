import unittest

from engines.quantum.expansion_europe_study import observations,paired_execution,SYMBOLS
from engines.quantum.expansion_europe_geometry import graph_case,induced_graph


class EuropeanPaperStudy(unittest.TestCase):
    def test_price_from_full_later_bar_and_late_signal_is_excluded(self):
        bars=[[s,i*300,str(100+i),i*300] for i in range(7) for s in SYMBOLS]
        data={"through":1800,"candles":bars}
        observed,_=observations(data)
        r=next(row for row in observed if row["entry"]==1200)
        self.assertEqual(r["exit"],1500)
        self.assertAlmostEqual(r["returns"][0],10000*(105/104-1))
        self.assertEqual(r["returns"][1],0)
        for row in bars:
            if row[1]==900 and row[0]=="BTC":
                row[3]=1200
        observed,excluded=observations(data)
        self.assertFalse(any(row["entry"]==1200 for row in observed))
        self.assertGreater(excluded["input_reported_after_entry_deadline"],0)

    def test_entry_price_availability_is_part_of_training_maturity(self):
        bars=[[s,i*300,str(100+i),i*300] for i in range(7) for s in SYMBOLS]
        for row in bars:
            if row[1]==1200 and row[0]=="BTC":
                row[3]=1690
        rows,_=observations({"through":1800,"candles":bars})
        entry=next(row for row in rows if row["entry"]==1200)
        self.assertEqual(entry["known"],1690)
        self.assertGreater(entry["known"],entry["exit"])

    def test_rejects_both_arms_when_any_required_depth_is_missing(self):
        def boundary(t,size="1"):
            b=dict(bid="99",ask="100",bid_size=size,ask_size=size,bid_at=t,ask_at=t,received_at=t)
            return dict(at=t,books={s:dict(b) for s in SYMBOLS})
        row=dict(entry=300,exit=600,active=[True,False]*4)
        picks=dict(first=[0],other=[2])
        both={"books":{"300":boundary(300),"600":boundary(600)}}
        a=paired_execution(both,[row],picks)
        self.assertEqual(a["executable_pairs"],1)
        self.assertEqual(a["results"]["first"]["net_chf"],a["results"]["other"]["net_chf"])
        self.assertGreater(a["results"]["first"]["fees_chf"],0)
        both["books"]["600"]["books"]["BTC"]["bid_size"]="0.001"
        b=paired_execution(both,[row],picks)
        self.assertEqual(b["executable_pairs"],0)
        self.assertEqual(b["excluded_for_depth"],1)
        self.assertIsNone(b["results"])
        del both["books"]["600"]
        self.assertEqual(paired_execution(both,[row],picks)["missing_book_pairs"],1)

    def test_disconnected_loss_graph_fits_without_spurious_rydberg_edges(self):
        e=[[0,2],[1,3],[4,6]]
        graph=graph_case({"labels":[f"s{i}" for i in range(8)],"edges":e})
        self.assertEqual(induced_graph(graph["positions_um"],graph["interaction_radius_um"]),{tuple(x) for x in e})
        self.assertEqual((graph["exact"]["size"],graph["closest_pair_um"]),(5,7.0))


class EuropeanCentreExport(unittest.TestCase):
    def test_weekly_source_must_have_been_recorded_before_cutoff(self):
        import json
        from contextlib import closing
        from pathlib import Path
        import sqlite3
        import tempfile
        from engines.quantum.expansion_europe_export import freeze_weekly
        from engines.quantum.strategic import SYMBOL
        with tempfile.TemporaryDirectory() as directory:
            p=Path(directory)/"weekly.sqlite3"
            with closing(sqlite3.connect(p)) as db, db:
                db.execute("CREATE TABLE strategic_proposals(input_hash,week_end,known_at,recorded_at,specs)")
                s=json.dumps({SYMBOL:{"energies":[0]*8,"beta":.1,"gamma":.3,"probabilities":[.125]*8,
                                      "private_field":"do not export"}})
                db.executemany("INSERT INTO strategic_proposals VALUES(?,?,?,?,?)",
                               [("known",10,20,21,s),("backfill",15,22,40,s)])
            frozen=freeze_weekly(p,25)
            self.assertEqual(frozen["input_hash"],"known")
            self.assertNotIn("private_field",frozen["spec"])
            with self.assertRaises(ValueError):freeze_weekly(p,20)
