import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import highlight_scheduler as h
import maintenance as m


class ContinuousHighlightTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE clip_jobs(id INTEGER PRIMARY KEY,platform TEXT,stream_id TEXT,channel TEXT,status TEXT,attempts INTEGER);
            CREATE TABLE job_reservations(platform TEXT,stream_id TEXT,owner TEXT);
            CREATE TABLE streamers(platform TEXT,channel TEXT,enabled INTEGER);
            CREATE TABLE source_rights(channel TEXT PRIMARY KEY);
            INSERT INTO clip_jobs VALUES(1,'twitch','100','first','completed',1);
            INSERT INTO streamers VALUES('twitch','first',1);
            INSERT INTO source_rights VALUES('first');
        """)
        self.db.execute(m.SCHEMA)
        self.db.execute(m.INIT,(0,))
        h.prepare(self.execute)

    def execute(self, statements):
        return [self.db.execute(sql,params).fetchall() for sql,params in statements]

    def claim(self, now=1000):
        return h.claim(self.execute, lambda rows: rows, clock=lambda:now)

    def add(self, n, status="pending"):
        hid = f"{n:064x}"
        self.db.execute("INSERT INTO highlight_queue_v1 VALUES(?,1,1,'first','100',?,1,'remote','manifest',?,?)",
                        (hid,f"{n+100:064x}",status,f"2026-01-{n:02d}"))
        return hid

    def test_pilot_exhausted_does_not_limit_fresh_jobs(self):
        for n in range(1,6):
            hid = self.add(n,"completed")
            self.db.execute("INSERT INTO highlight_review_pilot_v1 VALUES(?)",(hid,))
        new = self.add(6)
        self.assertEqual(self.claim()[0],new)
        self.assertIsNone(self.claim())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM highlight_review_pilot_v1").fetchone()[0],5)

    def test_retry_respects_cooldown_and_attempt_limit(self):
        hid = self.add(1)
        token = self.claim()
        self.assertEqual(token[0],hid)
        self.assertEqual(h.failed(self.execute,token,"test",lambda rows:rows,clock=lambda:1000),"retry")
        self.assertIsNone(self.claim(1299))
        second = self.claim(1300)
        self.assertEqual(second[2],2)
        self.assertEqual(h.failed(self.execute,second,"test",lambda rows:rows,clock=lambda:1300),"retry")
        self.assertIsNone(self.claim(2199))
        third = self.claim(2200)
        self.assertEqual(third[2],3)
        self.assertEqual(h.failed(self.execute,third,"test",lambda rows:rows,clock=lambda:2200),"failed")
        self.assertIsNone(self.claim(9999))
        self.assertEqual(self.db.execute("SELECT status FROM highlight_queue_v1").fetchone(),("failed",))

    def test_editorial_hold_and_rights_remain_enforced(self):
        hid = self.add(1)
        other = self.add(2)
        self.db.execute("INSERT INTO editorial_hold_v1 VALUES(?,'REVIEW_AUDIO','old')",(hid,))
        self.db.execute("DELETE FROM source_rights")
        self.assertIsNone(self.claim())
        self.db.execute("INSERT INTO source_rights VALUES('first')")
        self.assertEqual(self.claim()[0],other)

    def test_maintenance_and_capture_still_block(self):
        hid = self.add(1)
        self.db.execute("UPDATE maintenance_v1 SET paused=1")
        self.assertIsNone(self.claim())
        self.db.execute("UPDATE production_mode_v1 SET enabled=1")
        self.db.execute("UPDATE clip_jobs SET status='running'")
        self.assertIsNone(self.claim())
        self.db.execute("UPDATE clip_jobs SET status='completed'")
        self.assertEqual(self.claim()[0],hid)
        self.assertIsNone(self.claim())
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO job_reservations VALUES('twitch','101','capture')")

    def test_idle_production_does_not_request_stop(self):
        self.db.execute("UPDATE maintenance_v1 SET paused=1")
        self.db.execute("UPDATE production_mode_v1 SET enabled=1")
        with tempfile.TemporaryDirectory() as d:
            db_path = str(Path(d)/"state.db")
            renderer = Mock(side_effect=AssertionError("No job"))
            result = h.run_one(db_path,execute=self.execute,decode=lambda rows:rows,
                               renderer=renderer,budget=lambda:True)
            self.assertEqual(result,"idle_or_reserved")
            renderer.assert_not_called()
            self.assertFalse(m.path(db_path,"request").exists())
            self.assertFalse(m.path(db_path,"safety").exists())
            self.assertEqual(self.db.execute(m.MODE_READ).fetchone(),(1,))

    def test_ram_guard_still_requests_safety_maintenance(self):
        self.add(1)
        with tempfile.TemporaryDirectory() as d:
            db_path = str(Path(d)/"state.db")
            with patch.object(h,"pending_record",return_value=("source",)), \
                 patch.object(h,"production_error_tail",return_value="ProductionMemoryError"):
                result = h.run_one(db_path,execute=self.execute,decode=lambda rows:rows,
                                   renderer=Mock(side_effect=RuntimeError("guard")),budget=lambda:True)
            self.assertEqual(result,"retry")
            self.assertTrue(m.path(db_path,"safety").exists())

    def test_budget_wait_does_not_stop_production(self):
        self.add(1)
        with tempfile.TemporaryDirectory() as d:
            db_path = str(Path(d)/"state.db")
            self.assertEqual(h.run_one(db_path,execute=self.execute,decode=lambda rows:rows,
                                      budget=lambda:False),"memory_wait")
            self.assertFalse(m.path(db_path,"request").exists())
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM highlight_attempts_v1").fetchone(),(0,))
