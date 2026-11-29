"""One memory decision per instance supervisor, not per recording worker.

Registration does not authorize parallel recording. A future second-worker
admission must check cooldown and all existing remote and capacity gates.
Only registered, still-live session leaders are signalled. No DB writes here.
"""
import os
import queue
import signal
import threading
import time

COOLDOWN = 120.0
TERM_GRACE = 3.0
INTERVAL = 0.5
PRIMARY_ERROR = 'RAM-Schutz: Aufnahmegruppe notgestoppt'
SECOND_ERROR = 'RAM-Schutz: Zusatzaufnahme entlastet'


class CaptureGuard:
    def __init__(self, *, read=None, classify=None, kill=None, group=None, clock=time.monotonic,
                 emit=None, automatic=True):
        if read is None or classify is None:
            from resource_guard import sample, level
            read = read or sample
            classify = classify or level
        self.read, self.classify = read, classify
        self.kill = kill or os.killpg
        self.group = group or os.getpgid
        self.clock = clock
        self.emit = emit
        self.automatic = automatic
        self.lock = threading.RLock()
        self.workers = {}  # insertion order = oldest worker preserved first
        self.until = 0.0
        self.last_action = None
        self.thread = None
        self.stop = threading.Event()
        self.events = queue.Queue(maxsize=32)

    def register(self, proc, job_id):
        with self.lock:
            if self.stop.is_set():
                raise RuntimeError('Capture guard closed')
            self._live()
            if job_id in self.workers:
                raise RuntimeError('Duplicate guarded job')
            proc._sc_memory_stop = False
            proc._sc_memory_reason = None
            self.workers[job_id] = dict(proc=proc, sent=None, deadline=0.0, secondary=False)
            if self.automatic and self.thread is None:
                self.thread = threading.Thread(target=self._loop, daemon=True, name='capture-memory-coordinator')
                self.thread.start()
                if self.emit is None:
                    threading.Thread(target=self._persist, daemon=True, name='capture-guard-events').start()

    def _live(self):
        for job, entry in list(self.workers.items()):
            if entry['proc'].poll() is not None:
                self.workers.pop(job)
        return list(self.workers.items())

    def cooldown_remaining(self):
        with self.lock:
            return max(0, int(self.until-self.clock()+0.999))

    def _signal(self, job, entry, sig, secondary, now, metrics):
        proc = entry['proc']
        try:
            if (type(proc.pid) is not int or proc.pid <= 1 or proc.pid == getattr(os, 'getpgrp', lambda: None)()
                    or proc.poll() is not None or self.group(proc.pid) != proc.pid
                    or proc.poll() is not None):
                return None
            prior = (proc._sc_memory_stop, proc._sc_memory_reason)
            proc._sc_memory_stop = True
            proc._sc_memory_reason = SECOND_ERROR if secondary else PRIMARY_ERROR
            try:
                self.kill(proc.pid, sig)
            except OSError:
                proc._sc_memory_stop, proc._sc_memory_reason = prior
                raise
        except (OSError, AttributeError):
            return None
        entry.update(sent=sig, deadline=now+TERM_GRACE, secondary=secondary)
        self.until = max(self.until, now+COOLDOWN)
        action = 'secondary_term' if sig == signal.SIGTERM else ('secondary_kill' if secondary else 'worker_memory_stop')
        self.last_action = action
        return (action, dict(metrics), job)

    def step(self, metrics=None):
        """One fresh pressure sample and at most one successful signal per call."""
        metrics = self.read() if metrics is None else metrics
        pressure = self.classify(metrics)
        now = self.clock()
        with self.lock:
            live = self._live()
            if pressure == 'critical':
                # Old single-worker emergency threshold unchanged. For multiple
                # workers, target newest first, then fallback on next critical
                # sample (never wait out a TERM grace while critical).
                for i in range(len(live)-1, -1, -1):
                    job, entry = live[i]
                    if entry['sent'] == signal.SIGKILL:
                        continue
                    result = self._signal(job, entry, signal.SIGKILL,
                                          i>0 or entry['secondary'], now, metrics)
                    if result is not None:
                        return result
                return None
            # Complete a previously initiated secondary drain even if pressure
            # dropped. A failed drain must never look like a completed cycle.
            for job, entry in reversed(live):
                if entry['sent'] == signal.SIGTERM and now >= entry['deadline']:
                    result = self._signal(job, entry, signal.SIGKILL, True, now, metrics)
                    if result is not None:
                        return result
            if pressure == 'blocked' and len(live)>1:
                job, entry = live[-1]
                if entry['sent'] is None:
                    return self._signal(job, entry, signal.SIGTERM, True, now, metrics)
            return None

    def _persist(self):
        from resource_guard import persist_safely
        while not self.stop.is_set() or not self.events.empty():
            try:
                row = self.events.get(timeout=0.5)
            except queue.Empty:
                continue
            persist_safely(row)

    def _loop(self):
        from resource_guard import event
        while not self.stop.is_set():
            try:
                result = self.step()
                if result:
                    if self.emit is not None:
                        self.emit(*result)
                    else:
                        row = event(*result)
                        try: self.events.put_nowait(row)
                        except queue.Full: print('RESOURCE: CAPTURE GUARD EVENT QUEUE FULL', flush=True)
            except Exception as exc:
                # A read failure is not proof of pressure or worker exit.
                print('RESOURCE: CAPTURE GUARD CHECK FAILED', type(exc).__name__, flush=True)
                with self.lock:
                    self.until = max(self.until, self.clock()+COOLDOWN)
            self.stop.wait(INTERVAL)

    def close(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=2)
