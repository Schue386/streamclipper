"""Cloud production-only early memory guard. Capture stays in its existing group.

The instance-level watchdog remains authoritative. This is a soft, best-effort
barrier for individual FFmpeg/ffprobe children, not a memory isolation boundary.
"""
import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

MIB = 1024**2
_LOCAL = threading.local()


class ProductionMemoryError(RuntimeError):
    pass


def memory_sample(root=Path('/sys/fs/cgroup')):
    try:
        current = int((root / 'memory.current').read_text().strip())
        stats = dict(line.split() for line in (root / 'memory.stat').read_text().splitlines())
        inactive = int(stats['inactive_file'])
        raw = (root / 'memory.max').read_text().strip()
        limit = min(int(raw), 512*MIB) if raw != 'max' else 512*MIB
        if current < 0 or inactive < 0 or limit <= 0:
            return None
        return current, max(0, current-inactive), limit
    except (OSError, ValueError, KeyError):
        return None


class Guard:
    def __init__(self, read=memory_sample):
        self.read = read
        self.stopped = 0
        self.unavailable = 0
        self.peak = 0
        self.tripped = False

    def check(self):
        if self.tripped:
            raise ProductionMemoryError('Production stopped earlier; keep source window')
        sample = self.read()
        if sample is None:
            self.unavailable += 1
            self.tripped = True
            raise ProductionMemoryError('Production memory metrics unavailable')
        current, working, limit = sample
        self.peak = max(self.peak, working)
        # Earlier than the instance-wide critical guard (450 working / 480 total + 400 working).
        # Avoid treating reclaimable file cache alone as unreclaimable memory.
        if working >= limit * (350/512) or (current >= limit * (460/512) and working >= limit * (300/512)):
            self.stopped += 1
            self.tripped = True
            raise ProductionMemoryError(
                f'Production memory safety threshold reached (working={working / MIB:.1f} MiB, '
                f'total={current / MIB:.1f} MiB, limit={limit / MIB:.1f} MiB)'
            )


@contextlib.contextmanager
def production_scope(guard):
    previous = getattr(_LOCAL, 'guard', None)
    _LOCAL.guard = guard
    try:
        yield
    finally:
        _LOCAL.guard = previous


def current_guard():
    return getattr(_LOCAL, 'guard', None)


def tune_encoder(cmd):
    """Reduce x264 lookahead/reference buffers; keep resolution, codec and gate.

    This is called after the existing single-thread FFmpeg option injection.
    Only explicit libx264 encodes with no custom x264 params/tune are modified.
    """
    if Path(cmd[0]).name != 'ffmpeg' or '-i' not in cmd:
        return cmd
    if '-x264-params' in cmd or '-x264opts' in cmd or '-tune' in cmd:
        return cmd
    if not any(a in ('-c:v', '-codec:v', '-vcodec') and b == 'libx264' for a,b in zip(cmd,cmd[1:])):
        return cmd
    params = 'rc-lookahead=0:sync-lookahead=0:bframes=0:ref=1'
    pairs = list(zip(cmd, cmd[1:]))
    if ('-profile:v', 'high') in pairs and ('-preset', 'ultrafast') in pairs:
        params += ':8x8dct=1'
    return cmd[:-1] + ['-x264-params', params, cmd[-1]]


def guarded_run(cmd, kwargs, guard):
    """A direct child only; never signal the capture group or change its topology."""
    guard.check()
    kw = dict(kwargs)
    if kw.pop('capture_output', False):
        kw.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    proc = subprocess.Popen(cmd, **kw)
    try:
        while True:
            try:
                stdout, stderr = proc.communicate(timeout=0.15)
                break
            except subprocess.TimeoutExpired:
                guard.check()
        # Do not expose a failed command as successful, even after a rapid peak.
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    except BaseException:
        if proc.poll() is None:
            proc.kill()  # verified direct Popen child, not os.killpg
        proc.communicate()
        raise


def publish_render(render_fn, plan, target):
    """Keep incomplete/rejected video outside the root MP4 catalog scan.

    Publish the approved MP4 last, after explicit gate evidence and sidecars.
    Failed stages are retained locally for diagnosis, not claimed as durable.
    """
    target = Path(target).resolve()
    root = target.parent / '.production'
    root.mkdir(mode=0o700, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=target.stem+'-', dir=root))
    output = stage / target.name
    if render_fn(plan, output) is not True:
        return False
    gate = output.with_name(output.stem+'.gate.json')
    timeline = output.with_name(output.stem+'.timeline.json')
    evidence = json.loads(gate.read_text(encoding='utf-8'))
    if evidence.get('pass') is not True or not output.is_file() or output.stat().st_size <= 0:
        raise ValueError('Production gate evidence incomplete')
    tl = json.loads(timeline.read_text(encoding='utf-8'))
    tl['mp4'] = target.as_posix()
    timeline.write_text(json.dumps(tl, ensure_ascii=False, indent=2), encoding='utf-8')
    for suffix in ('.gate.json','.timeline.json','.graph.txt','_thumb.jpg'):
        p = stage / (target.stem+suffix)
        if p.is_file():
            os.replace(p, target.parent/p.name)
    os.replace(output,target)
    shutil.rmtree(stage, ignore_errors=True)
    return True
