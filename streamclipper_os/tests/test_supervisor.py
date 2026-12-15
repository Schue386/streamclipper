import tempfile
import unittest
from pathlib import Path
from stream_monitor import connect,add_channel,record_live
from autopilot import enqueue_events
from supervisor import Supervisor,reconcile_after_restart
from control import set_enabled

class FakeProc:
    pid=43210
    returncode=None
    def __init__(self):self.code=None
    def poll(self):return self.code
    def terminate(self):self.code=-15;self.returncode=-15
    def wait(self,timeout=None):return self.code
    def kill(self):self.code=-9;self.returncode=-9

class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.db=connect(str(Path(self.tmp.name)/'db.sqlite'));self.addCleanup(self.db.close)
        add_channel(self.db,'streamer')
        events=record_live(self.db,[{'id':'one','user_login':'streamer','title':'test'}])
        enqueue_events(self.db,events)
        set_enabled(self.db,True)

    def test_preview_does_not_start_process(self):
        sup=Supervisor(self.db,output_root=self.tmp.name,execute=False)
        self.assertEqual(sup.tick()['launched'],[])
        self.assertEqual(self.db.execute('SELECT status FROM clip_jobs').fetchone()[0],'queued')

    def test_launch_then_complete_without_duplicate(self):
        proc=FakeProc();commands=[]
        def fake_spawn(cmd,**kwargs):commands.append(cmd);return proc
        sup=Supervisor(self.db,output_root=self.tmp.name,execute=True,popen_factory=fake_spawn)
        self.assertEqual(len(sup.tick()['launched']),1)
        self.assertEqual(sup.tick()['launched'],[])
        proc.code=0;proc.returncode=0
        result=sup.tick()
        self.assertEqual(result['finished'][0]['status'],'completed')
        self.assertEqual(self.db.execute('SELECT status FROM clip_jobs').fetchone()[0],'completed')
        self.assertEqual(len(commands),1)

    def test_shutdown_marks_failed(self):
        proc=FakeProc()
        sup=Supervisor(self.db,output_root=self.tmp.name,execute=True,popen_factory=lambda *a,**kw:proc)
        sup.tick();sup.shutdown()
        self.assertEqual(self.db.execute('SELECT status FROM clip_jobs').fetchone()[0],'failed')
        self.assertEqual(proc.returncode,-15)

    def test_recovery_never_requeues(self):
        proc=FakeProc()
        sup=Supervisor(self.db,output_root=self.tmp.name,execute=True,popen_factory=lambda *a,**kw:proc)
        sup.tick()
        self.assertEqual(reconcile_after_restart(self.db),1)
        self.assertEqual(self.db.execute('SELECT status FROM clip_jobs').fetchone()[0],'failed')
        # Mock process remains alive to simulate unknown orphan: no duplicate launch.
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM clip_jobs WHERE status='queued'").fetchone()[0],0)
        sup.shutdown()

    def test_invalid_worker_limit(self):
        with self.assertRaises(ValueError):Supervisor(self.db,max_workers=0)


class ParallelAdmissionTests(unittest.TestCase):
    def test_parallel_gate(self):
        import ast
        import inspect
        import textwrap
        import sqlite3
        from types import SimpleNamespace
        from unittest.mock import patch
        import capture_capacity

        tree = ast.parse(
            textwrap.dedent(inspect.getsource(Supervisor.tick))
        )

        loops = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.While)
            and "self.max_workers" in ast.unparse(n.test)
        ]
        self.assertEqual(len(loops), 1)

        gate = loops[0].body[0]
        self.assertIsInstance(gate, ast.If)
        self.assertIn("parallel_ready", ast.unparse(gate))

        source = (
            "def admission(self):\n"
            "    while True:\n"
            + textwrap.indent(ast.unparse(gate), "        ")
            + "\n        return True\n"
            "    return False\n"
        )

        scope = {"cloud_profile": lambda: True}
        exec(source, scope)
        admission = scope["admission"]

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute(
            "CREATE TABLE clip_jobs "
            "(id INTEGER, attempts INTEGER, status TEXT)"
        )
        db.execute(
            "INSERT INTO clip_jobs VALUES (1,1,'running')"
        )

        with tempfile.TemporaryDirectory() as tmp:
            db2 = sqlite3.connect(str(Path(tmp)/"test.db"))
            self.addCleanup(db2.close)
            db.backup(db2) if not db.in_transaction else None
            if db.in_transaction:
                db.commit()
                db.backup(db2)

            guard = SimpleNamespace(
                cooldown_remaining=lambda: 0
            )
            sup = SimpleNamespace(
                db=db2,
                persistent_jobs=True,
                active={1: object()},
                capture_guard=guard,
                parallel_ready=True,
                parallel_key=(1,1),
                archive_busy=False,
                maintenance_blocked=False
            )

            cases = [
                ("positive", {}, True),
                ("not_ready", {"parallel_ready":False}, False),
                ("wrong_job", {"parallel_key":(2,1)}, False),
                ("wrong_attempt", {"parallel_key":(1,2)}, False),
                ("archive_busy", {"archive_busy":True}, False),
                ("maintenance", {"maintenance_blocked":True}, False),
                ("missing_guard", {"capture_guard":None}, False),
                ("cooldown", {"capture_guard":SimpleNamespace(
                    cooldown_remaining=lambda:120)}, False),
                ("two_workers", {"active":{1:object(),2:object()}}, False),
            ]

            with patch.object(
                capture_capacity, "read",
                return_value={"estimate_positive":True}
            ):
                for name, changes, expected in cases:
                    with self.subTest(name=name):
                        state = vars(sup).copy()
                        state.update(changes)
                        self.assertEqual(
                            admission(SimpleNamespace(**state)),
                            expected
                        )

            with patch.object(
                capture_capacity, "read", return_value={}
            ):
                self.assertFalse(admission(sup))

            with patch.object(
                capture_capacity, "read",
                return_value={"estimate_positive":False}
            ):
                self.assertFalse(admission(sup))


class ParallelLaunchTests(unittest.TestCase):
    def test_two_workers_full_launch(self):
        import time
        from unittest.mock import patch, Mock
        import supervisor
        import capture_capacity
        import turso_jobs

        with tempfile.TemporaryDirectory() as tmp:
            db = connect(str(Path(tmp)/"test.db"))
            self.addCleanup(db.close)

            for i in range(1,4):
                channel = f"streamer{i}"
                add_channel(db,channel)
                events = record_live(db,[{
                    "id":str(100+i),
                    "user_login":channel,
                    "title":"Parallel test"
                }])
                enqueue_events(db,events)

            set_enabled(db,True)

            processes = []

            def spawn(*args,**kwargs):
                proc = FakeProc()
                proc.pid = 43000 + len(processes)
                processes.append(proc)
                return proc

            sup = Supervisor(
                db,
                output_root=tmp,
                max_workers=2,
                execute=True,
                popen_factory=spawn
            )

            sup.persistent_jobs = True
            sup.parallel_ready = False
            sup.parallel_key = None

            turso_jobs.prepare_tracking(db)

            def save_pending(db):
                with db:
                    db.execute("DELETE FROM jobs_pending")
                return 1

            guard = Mock()
            guard.cooldown_remaining.return_value = 0

            with (
                patch.object(supervisor,"cloud_profile",return_value=True),
                patch.object(supervisor,"may_launch",return_value=True),
                patch.object(supervisor.local_storage,"state",side_effect=lambda **kw: {
                    "level":"normal","used_bytes":0,"local_pending":0}),
                patch.object(supervisor,"production_allowed",return_value=True),
                patch.object(supervisor,"CaptureGuard",return_value=guard),
                patch.object(Supervisor,"enforce_source_rights",return_value=(True,[])),
                patch.object(turso_jobs,"reserve_production_job",return_value=True) as reserve,
                patch.object(turso_jobs,"save_pending",side_effect=save_pending),
                patch.object(capture_capacity,"read",return_value={"estimate_positive":True})
            ):
                first = sup.tick()
                self.assertEqual(len(first["launched"]),1)
                self.assertEqual(len(sup.active),1)
                print("PASS: Erste Aufnahme gestartet")

                jid = next(iter(sup.active))
                sup.parallel_key = (jid,1)

                save_pending(db)
                sup.parallel_ready = False
                sup.tick()
                self.assertEqual(len(processes),1)
                print("PASS: Ohne Freigabe kein Zusatzstart")

                save_pending(db)
                sup.parallel_ready = True
                # A positive capacity estimate must never override local storage pressure.
                with patch.object(supervisor.local_storage, "state", return_value={
                    "level":"blocked","used_bytes":1_200_000_000,"local_pending":6}):
                    blocked = sup.tick()
                    self.assertTrue(blocked["storage_blocked"])
                    self.assertEqual(len(processes),1)
                print("DEBUG JOBS:", db.execute(
                    "SELECT id,channel,status,attempts FROM clip_jobs"
                ).fetchall())
                print("DEBUG ACTIVE:", list(sup.active))
                print("DEBUG READY:", sup.parallel_ready)
                print("DEBUG KEY:", sup.parallel_key)

                from clip_jobs import plan_next
                print("DEBUG PLAN:", plan_next(db,tmp))

                second = sup.tick()

                print("DEBUG RESULT:", second)
                print("DEBUG EXECUTE:", sup.execute)
                print("DEBUG PENDING:", db.execute(
                    "SELECT COUNT(*) FROM jobs_pending"
                ).fetchone()[0])
                print("DEBUG RESERVATIONS:", reserve.call_count)
                self.assertEqual(len(second["launched"]),1)
                self.assertEqual(len(sup.active),2)
                self.assertEqual(len(processes),2)
                print("PASS: Zweite Aufnahme gestartet")

                save_pending(db)
                sup.tick()
                self.assertEqual(len(processes),2)
                self.assertEqual(len(sup.active),2)
                print("PASS: Dritte Aufnahme blockiert")

                self.assertEqual(reserve.call_count,2)
                self.assertEqual(
                    reserve.call_args_list[0].kwargs["max_active"],1
                )
                self.assertEqual(
                    reserve.call_args_list[1].kwargs["max_active"],2
                )
                self.assertEqual(guard.register.call_count,2)

                print("PASS: Reservierung und RAM-Schutz")
                print("PARALLEL INTEGRATION: PASS")
