import sqlite3
import unittest
from turso_jobs import REQUEUE_SQL, CYCLE_SCHEMA, CYCLE_TRIGGER


class ParallelFollowupTests(unittest.TestCase):

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
        CREATE TABLE clip_jobs(
          id INTEGER PRIMARY KEY,
          platform TEXT, stream_id TEXT, channel TEXT,
          status TEXT, attempts INTEGER,
          output_dir TEXT, error_message TEXT,
          created_at TEXT, started_at TEXT, finished_at TEXT
        );
        CREATE TABLE worker_runs(
          job_id INTEGER, pid INTEGER, started_at TEXT,
          heartbeat_at TEXT, deadline_at REAL,
          exit_code INTEGER, ended_at TEXT, log_path TEXT
        );
        CREATE TABLE job_reservations(
          platform TEXT, stream_id TEXT, owner TEXT
        );
        CREATE TABLE clips(
          clip_id TEXT, platform TEXT, stream_id TEXT
        );
        CREATE TABLE clip_review(
          clip_id TEXT, quality_status TEXT
        );
        CREATE TABLE clip_media(clip_id TEXT);

        INSERT INTO clip_jobs VALUES
          (1,'twitch','101','first','running',1,
           'out1',NULL,'old','now',NULL),
          (2,'twitch','102','second','completed',1,
           'out2',NULL,'old','old','done');

        INSERT INTO worker_runs VALUES
          (1,111,'now','now',999999,NULL,NULL,'log1'),
          (2,222,'old','old',999999,0,'done','log2');

        INSERT INTO job_reservations VALUES
          ('twitch','101','pilot'),
          ('twitch','102','pilot');
        """)
        self.db.execute(CYCLE_SCHEMA)
        self.db.execute(CYCLE_TRIGGER)

    def requeue(self, limit=2):
        return self.db.execute(
            REQUEUE_SQL,
            (2,"102","second",1,limit,"pilot","pilot")
        ).fetchall()

    def test_parallel_followup(self):
        self.assertEqual(self.requeue(), [(2,2)])
        self.assertEqual(self.db.execute(
            "SELECT job_id,attempt,status,exit_code "
            "FROM recording_cycles"
        ).fetchall(), [(2,1,"completed",0)])
        self.assertEqual(self.db.execute(
            "SELECT job_id FROM worker_runs"
        ).fetchall(), [(1,)])
        self.assertEqual(self.db.execute(
            "SELECT stream_id FROM job_reservations"
        ).fetchall(), [("101",)])
        self.assertEqual(self.requeue(), [])

    def test_single_worker(self):
        self.assertEqual(self.requeue(1), [])

    def test_third_job(self):
        self.db.execute("""
        INSERT INTO clip_jobs VALUES
          (3,'twitch','103','third','queued',0,
           NULL,NULL,'now',NULL,NULL)
        """)
        self.assertEqual(self.requeue(), [])

    def test_duplicate_channel(self):
        self.db.execute(
            "UPDATE clip_jobs SET channel='second' WHERE id=1"
        )
        self.assertEqual(self.requeue(), [])

    def test_foreign_owner(self):
        self.db.execute(
            "UPDATE job_reservations SET owner='other' "
            "WHERE stream_id='101'"
        )
        self.assertEqual(self.requeue(), [])

    def test_missing_reservation(self):
        self.db.execute(
            "DELETE FROM job_reservations WHERE stream_id='101'"
        )
        self.assertEqual(self.requeue(), [])

    def test_orphan(self):
        self.db.execute(
            "INSERT INTO job_reservations "
            "VALUES('twitch','999','pilot')"
        )
        self.assertEqual(self.requeue(), [])


if __name__ == "__main__":
    unittest.main()
