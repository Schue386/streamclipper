import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import maintenance as m


class SafetyMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=str(Path(self.tmp.name)/'db.sqlite')
        self.db=sqlite3.connect(':memory:')
        self.db.executescript("""
        CREATE TABLE highlight_attempts_v1(id TEXT PRIMARY KEY, owner TEXT,
            attempts INTEGER,state TEXT,retry_at INTEGER,error TEXT);
        CREATE TABLE highlight_queue_v1(id TEXT PRIMARY KEY,status TEXT);
        CREATE TABLE highlight_results_v1(id TEXT PRIMARY KEY);
        CREATE TABLE clip_jobs(status TEXT);
        """)
        self.sup=SimpleNamespace(active={},archive_busy=False,execute=True,maintenance_blocked=False)
        self.m=m.Maintenance(self.path)
        self.patcher=patch.object(m,'remote',self.remote)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.db.close()
        self.tmp.cleanup()

    def remote(self, statements):
        out=[]
        for sql,args in statements:
            rows=self.db.execute(sql,args).fetchall()
            out.append({'rows':[[{'type':'integer' if type(v) is int else 'text','value':str(v)} for v in row] for row in rows]})
        self.db.commit()
        return out

    def init_cloud(self,paused=1,production=1):
        self.remote([(m.SCHEMA,()),(m.INIT,(0,)),(m.MODE_SCHEMA,()),(m.MODE_INIT,())])
        self.db.execute('UPDATE maintenance_v1 SET paused=?',(paused,))
        self.db.execute('UPDATE production_mode_v1 SET enabled=?',(production,))
        self.db.commit()

    def add_claim(self,attempts=1):
        self.db.execute("INSERT INTO highlight_queue_v1 VALUES('id','pending')")
        self.db.execute("INSERT INTO highlight_attempts_v1 VALUES('id','owner',?,'running',0,'')",(attempts,))
        self.db.commit()

    def test_safety_overrides_pending_produce(self):
        self.init_cloud()
        self.m.paused=True;self.m.production=True
        m.write_file(m.path(self.path,'request'),{'action':'produce'})
        m.request_maintenance(self.path,'test')
        self.m.before(self.sup,False)
        self.assertTrue(self.sup.maintenance_blocked)
        self.assertTrue(self.m.paused)
        self.assertFalse(self.m.production)
        self.assertFalse(self.m.ready)
        self.assertFalse(m.pending_stop(self.path))
        self.assertFalse(m.path(self.path,'request').exists())
        self.assertEqual(self.db.execute(m.MODE_READ).fetchone(),(0,))

    def test_remote_outage_stays_local_blocked(self):
        self.m.paused=False
        m.request_maintenance(self.path,'test')
        with patch.object(m,'remote',side_effect=RuntimeError('offline')):
            self.m.before(self.sup,False)
        self.assertTrue(self.sup.maintenance_blocked)
        self.assertFalse(self.m.ready)
        self.assertTrue(m.pending_stop(self.path))
        self.m.last_remote_try=0
        self.m.before(self.sup,False)
        self.assertTrue(self.m.paused)
        self.assertFalse(m.pending_stop(self.path))

    def test_startup_with_old_claim(self):
        self.init_cloud();self.add_claim()
        self.m.before(self.sup,False)
        self.assertTrue(m.pending_stop(self.path))
        self.assertTrue(self.sup.maintenance_blocked)
        self.m.last_remote_try=0
        self.m.before(self.sup,False)
        self.assertTrue(self.m.paused)
        self.assertFalse(self.m.production)
        self.assertEqual(self.db.execute('SELECT state FROM highlight_attempts_v1').fetchone(),('running',))

    def test_orphan_detected_after_archive_thread(self):
        self.m.paused=True;self.m.production=True
        self.m.after(self.db,self.sup,False,{'highlights':{'remote_running':1}},None,False)
        self.assertTrue(m.pending_stop(self.path))
        self.assertTrue(self.sup.maintenance_blocked)
        self.assertTrue(self.m.local_stopped)
        self.assertFalse(self.m.ready)

    def test_active_archive_is_not_orphan(self):
        self.m.paused=True;self.m.production=True
        self.m.after(self.db,self.sup,True,{'highlights':{'remote_running':1}},None,False)
        self.assertFalse(m.pending_stop(self.path))
        self.assertFalse(self.m.local_stopped)

    def test_exact_confirmed_recovery(self):
        self.init_cloud(production=0);self.add_claim(2)
        self.m.paused=True
        row=m.legacy_claim()
        m.write_file(m.path(self.path,'request'),{'action':'recover_highlight','key':m.claim_key(row),'confirmed':'yes'})
        self.m.before(self.sup,False)
        self.assertEqual(self.db.execute('SELECT state,attempts FROM highlight_attempts_v1').fetchone(),('retry',2))
        self.assertEqual(self.db.execute('SELECT status FROM highlight_queue_v1').fetchone(),('pending',))
        self.assertFalse(self.m.ready)

    def test_wrong_owner_and_result_cannot_release(self):
        self.init_cloud(production=0);self.add_claim()
        args=(0,'id','wrong',1)
        self.assertEqual(self.db.execute(m.LEGACY_RELEASE,args).fetchall(),[])
        self.db.execute("INSERT INTO highlight_results_v1 VALUES('id')")
        self.assertEqual(self.db.execute(m.LEGACY_RELEASE,(0,'id','owner',1)).fetchall(),[])
        self.assertEqual(self.db.execute('SELECT state FROM highlight_attempts_v1').fetchone(),('running',))

    def test_no_release_while_capture_or_production(self):
        self.init_cloud();self.add_claim()
        args=(0,'id','owner',1)
        self.assertEqual(self.db.execute(m.LEGACY_RELEASE,args).fetchall(),[])
        self.db.execute('UPDATE production_mode_v1 SET enabled=0')
        self.db.execute("INSERT INTO clip_jobs VALUES('running')")
        self.assertEqual(self.db.execute(m.LEGACY_RELEASE,args).fetchall(),[])

    def test_no_release_while_local_archive_active(self):
        self.init_cloud(production=0);self.add_claim()
        self.m.paused=True;self.sup.archive_busy=True
        m.write_file(m.path(self.path,'request'),{'action':'recover_highlight','key':m.claim_key(m.legacy_claim()),'confirmed':'yes'})
        self.m.before(self.sup,False)
        self.assertEqual(self.db.execute('SELECT state FROM highlight_attempts_v1').fetchone(),('running',))

    def test_safety_intent_invalidates_previous_ready_state(self):
        self.m.paused=True;self.m.ready=True;self.m.publish([])
        m.request_maintenance(self.path,'test')
        state=m.state(self.path,{'phase':'running'})
        self.assertTrue(state['pending'])
        self.assertFalse(state['ready'])
        self.assertTrue(state['blocked'])

    def test_unconfirmed_owner_change_is_not_released(self):
        self.init_cloud(production=0);self.add_claim()
        self.m.paused=True
        key=m.claim_key(m.legacy_claim())
        self.db.execute("UPDATE highlight_attempts_v1 SET owner='new'")
        m.write_file(m.path(self.path,'request'),{'action':'recover_highlight','key':key,'confirmed':'yes'})
        self.m.before(self.sup,False)
        self.assertEqual(self.db.execute("SELECT state,owner FROM highlight_attempts_v1").fetchone(),('running','new'))

    def test_dashboard_safety_button_with_no_monitor(self):
        page=m.form(self.path,{'phase':'stopped','unresolved':True},'csrf').decode()
        self.assertIn('Sicherheitswartung anfordern',page)
        self.assertNotIn('Wartungsbereit – Deployment möglich',page)


if __name__=='__main__':
    unittest.main()
