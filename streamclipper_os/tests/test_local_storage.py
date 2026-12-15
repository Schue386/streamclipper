"""Regression tests for the cloud storage guard and safe raw-window cleanup."""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from streamclipper.live import highlight_queue, local_storage
from streamclipper.live.ring import Ring


class LocalStorageTests(unittest.TestCase):
    def test_scoped_accounting_deduplicates_hardlinks_and_ignores_symlinks(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            folder = Path(root)
            a = folder / 'a'
            a.write_bytes(b'a' * 8192)
            if hasattr(os, 'link'):
                os.link(a, folder / 'hardlink')
            ext = Path(outside) / 'unrelated'
            ext.write_bytes(b'b' * 32768)
            (folder / 'outside').symlink_to(ext)
            self.assertEqual(local_storage.used_bytes(folder), max(a.stat().st_size, a.stat().st_blocks * 512))

    def test_missing_and_bounded_scan_fail_closed(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(local_storage.used_bytes(Path(root) / 'missing'))
            (Path(root) / 'one').touch()
            with patch.object(local_storage, 'MAX_ENTRIES', 0):
                self.assertIsNone(local_storage.used_bytes(root))
            with patch.object(local_storage, 'used_bytes', return_value=None):
                self.assertFalse(local_storage.may_start(local_storage.state(root)))

    def test_thresholds_and_recovery_hysteresis(self):
        for size, level, allowed in ((0,'normal',True), (local_storage.WARN_BYTES,'warning',True),
                (local_storage.BLOCK_BYTES,'blocked',False), (local_storage.STOP_BYTES,'critical',False)):
            with self.subTest(level=level), patch.object(local_storage,'used_bytes',return_value=size):
                snapshot = local_storage.state()
                self.assertEqual(snapshot['level'],level)
                self.assertEqual(local_storage.may_start(snapshot),allowed)
                self.assertEqual(local_storage.may_start(snapshot,True),level=='normal')

    def test_spool_backpressure_before_hard_item_cap(self):
        with tempfile.TemporaryDirectory() as root:
            for i in range(local_storage.SPOOL_BLOCK):
                (Path(root) / f'{i:064x}').mkdir()
            snapshot = local_storage.state(root, root)
            self.assertEqual(snapshot['local_pending'],local_storage.SPOOL_BLOCK)
            self.assertFalse(local_storage.may_start(snapshot))

    def test_ring_final_pruning_preserves_unknown_and_unanalyzed(self):
        with tempfile.TemporaryDirectory() as root:
            ring = Ring(Path(root))
            csv = ring.dir / 'live.csv'
            for i in range(3):
                (ring.dir / f'seg_{i:06d}.ts').write_bytes(b'media')
            stranger = ring.dir / 'seg_000099.ts'
            stranger.write_bytes(b'not ours')
            csv.write_text(''.join(f'seg_{i:06d}.ts,{i*10},{(i+1)*10}\n' for i in range(3)))
            ring.watch(csv)
            ring.poll()
            ring.prune(keep_s=0,analyzed=2)
            self.assertFalse((ring.dir / 'seg_000001.ts').exists())
            self.assertTrue((ring.dir / 'seg_000002.ts').exists())
            ring.prune(keep_s=0,analyzed=3)
            self.assertEqual(ring.deleted,3)
            self.assertTrue(stranger.exists())
            self.assertEqual(ring.end,30.0)


    def test_live_storage_drain_stops_ingest_and_finishes_normally(self):
        from streamclipper.live.command import LiveRun
        with tempfile.TemporaryDirectory() as root:
            ring = Ring(Path(root) / 'buffer')
            ingest = Mock()
            ingest.finished = threading.Event()
            ingest.stop.side_effect = ingest.finished.set
            engine = Mock()
            engine.analyze.return_value = []
            worker = Mock()
            worker.doc_info = {'highlight_spool': root}
            with patch.object(local_storage,'cloud_capture',return_value=True):
                run = LiveRun(ring,ingest,engine,worker)
            run.process_new = Mock(return_value=0)
            run.emit = Mock()
            run.write_progress = Mock()
            with patch.object(local_storage,'state',return_value={'level':'critical'}):
                run._loop()
            ingest.stop.assert_called_once()
            self.assertTrue(run.storage_stop)
            self.assertTrue(run.stopping)
            engine.analyze.assert_called_once_with(None,final=True)

    def test_cloud_finish_releases_analyzed_ring_after_worker_shutdown(self):
        from streamclipper.live.command import LiveRun
        with tempfile.TemporaryDirectory() as root:
            ring = Ring(Path(root) / 'buffer')
            segment = ring.dir / 'seg_000000.ts'
            segment.write_bytes(b'analyzed')
            csv = ring.dir / 'live.csv'
            csv.write_text('seg_000000.ts,0,10\n')
            ring.watch(csv)
            ring.poll()
            event = threading.Event()
            event.set()
            ingest = SimpleNamespace(finished=event,join=Mock(),end_reason='stopped',reconnects=0)
            engine = SimpleNamespace(judged=[],moments=[])
            worker = SimpleNamespace(doc_info={'highlight_spool':root},extra=[],clips=[],failed=0,
                            shutdown=Mock(side_effect=lambda: self.assertTrue(segment.exists())))
            with patch.object(local_storage,'cloud_capture',return_value=True):
                run = LiveRun(ring,ingest,engine,worker)
            run.done_segs = 1
            run.write_progress = Mock()
            result = run.finish()
            worker.shutdown.assert_called_once()
            self.assertFalse(segment.exists())
            self.assertEqual(result['segments_deleted'],1)
            self.assertEqual(result['buffered_s'],10.0)

    def test_service_does_not_queue_when_storage_blocked(self):
        from service import queue_production
        supervisor = SimpleNamespace(persistent_jobs=True)
        with patch('clip_jobs.enqueue_production') as enqueue:
            self.assertEqual(queue_production(None,supervisor,{'supervisor':{'storage_blocked':True}}),0)
            enqueue.assert_not_called()


class RawWindowTests(unittest.TestCase):
    def setUp(self):
        from streamclipper.live.worker import Worker
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.spool = self.root / 'spool'
        self.out = self.root / 'out'
        (self.out / 'windows').mkdir(parents=True)
        self.window = self.out / 'windows' / 'live_000001.mp4'
        self.window.write_bytes(b'raw highlight' * 100)
        self.identity = dict(job_id=1,attempt=1,channel='test',stream_id='123')
        self.worker = Worker(self.out,{}, {}, {'highlight_spool':str(self.spool),'highlight_identity':self.identity})
        self.addCleanup(self.worker.shutdown)
        self.moment = SimpleNamespace(clip={'start':0,'end':10,'score':1},cancelled=False)
        self.worker._win_refs[str(self.window.resolve())] = 1

    def execute(self):
        with patch('streamclipper.live.worker.render_low_memory_worker',return_value=True):
            self.worker._job_and_cleanup(self.moment,self.window,0,10,0)

    def test_committed_spool_removes_only_duplicate(self):
        original = self.window.read_bytes()
        self.execute()
        self.assertFalse(self.window.exists())
        entries = highlight_queue.entries(self.spool)
        self.assertEqual(len(entries),1)
        self.assertEqual(highlight_queue.load(entries[0])[2].read_bytes(),original)

    def test_spool_failure_preserves_original(self):
        with patch.object(highlight_queue,'enqueue',side_effect=ValueError('full')):
            self.execute()
        self.assertTrue(self.window.is_file())
        self.assertTrue((self.spool / '.error-1-1').exists())

    def test_failure_wins_for_shared_window(self):
        key = str(self.window.resolve())
        self.worker._win_refs[key] = 2
        self.worker._release_window(self.window,None,False)
        self.worker._release_window(self.window,None,True)
        self.assertTrue(self.window.exists())

    def test_two_concurrent_spool_admissions_obey_cap(self):
        errors = []
        def enqueue(attempt):
            try:
                highlight_queue.enqueue(self.spool, dict(self.identity,attempt=attempt),{},self.window,0,10,{})
            except ValueError:
                errors.append(attempt)
        with patch.object(highlight_queue,'MAX_ITEMS',1):
            workers = [threading.Thread(target=enqueue,args=(i,)) for i in (1,2)]
            for worker in workers: worker.start()
            for worker in workers: worker.join()
        self.assertEqual(len(highlight_queue.entries(self.spool)),1)
        self.assertEqual(len(errors),1)


if __name__ == '__main__':
    unittest.main()
