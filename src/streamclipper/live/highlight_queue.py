"""Bounded local highlight spool. No network, publication or video decoding."""
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
from pathlib import Path

MAX_BYTES = 100 * 1024**2
MAX_ITEMS = 8
MAX_META = 256 * 1024


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def digest(path):
    with Path(path).open('rb') as f:
        h = hashlib.sha256()
        for chunk in iter(lambda: f.read(1024**2), b''):
            h.update(chunk)
        return h.hexdigest()


def validate_identity(identity):
    if not isinstance(identity, dict) or set(identity) != {'job_id','attempt','channel','stream_id'}:
        raise ValueError('Invalid highlight identity')
    if any(type(identity[k]) is not int or identity[k] < 1 for k in ('job_id','attempt')):
        raise ValueError('Invalid recording identity')
    if not isinstance(identity['channel'], str) or not re.fullmatch(r'[a-z0-9_]{1,25}', identity['channel']):
        raise ValueError('Invalid channel')
    if not isinstance(identity['stream_id'], str) or not re.fullmatch(r'[0-9]{1,40}', identity['stream_id']):
        raise ValueError('Invalid Twitch stream')


def entries(root):
    root = Path(root)
    if not root.exists(): return []
    if not root.is_dir() or root.is_symlink(): raise ValueError('Invalid spool root')
    return sorted(p for p in root.iterdir() if re.fullmatch(r'[0-9a-f]{64}', p.name))


def load(entry, verify=True):
    entry = Path(entry)
    if entry.is_symlink() or not entry.is_dir(): raise ValueError('Invalid highlight entry')
    manifest, video = entry/'manifest.json', entry/'window.mp4'
    if any(p.is_symlink() or not p.is_file() for p in (manifest, video)):
        raise ValueError('Missing highlight files')
    with manifest.open('rb') as f: raw = f.read(MAX_META+1)
    if len(raw)>MAX_META or hashlib.sha256(raw).hexdigest()!=entry.name:
        raise ValueError('Invalid highlight manifest checksum')
    m=json.loads(raw)
    validate_identity(m['identity'])
    if m['version']!=1 or not re.fullmatch(r'[0-9a-f]{64}',m['sha256']) or type(m['size']) is not int or not 0<m['size']<=MAX_BYTES:
        raise ValueError('Invalid highlight media reference')
    if video.stat().st_size != m['size'] or (verify and digest(video)!=m['sha256']):
        raise ValueError('Invalid highlight media checksum')
    return m, raw.decode('utf-8'), video


def enqueue(root, identity, clip, window, t0, t1, opts):
    validate_identity(identity)
    root=Path(root); window=Path(window)
    if window.is_symlink() or not window.is_file(): raise ValueError('Missing source window')
    size=window.stat().st_size
    if not 0<size<=MAX_BYTES or not math.isfinite(t0) or not math.isfinite(t1) or not 0<=t0<t1:
        raise ValueError('Highlight exceeds spool limits')
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    if os.name == 'posix':
        import fcntl
        with (root / '.enqueue.lock').open('ab') as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            return _enqueue_locked(root, identity, clip, window, t0, t1, opts, size)
    return _enqueue_locked(root, identity, clip, window, t0, t1, opts, size)


def _enqueue_locked(root, identity, clip, window, t0, t1, opts, size):
    if len(entries(root))>=MAX_ITEMS or shutil.disk_usage(root).free<size+64*1024**2:
        raise ValueError('Highlight spool full')
    stage=Path(tempfile.mkdtemp(prefix='.incoming-',dir=root))
    try:
        # Stream bytes to disk, not RAM. Manifest is committed only after media is complete.
        video=stage/'window.mp4'
        with window.open('rb') as src, video.open('xb') as dst:
            shutil.copyfileobj(src,dst,1024**2); dst.flush(); os.fsync(dst.fileno())
        if video.stat().st_size!=size: raise ValueError('Source window changed')
        m={'version':1,'identity':identity,'sha256':digest(video),'size':size,
           'clip':clip,'t0':t0,'t1':t1,'options':opts}
        raw=canonical(m)
        if len(raw)>MAX_META: raise ValueError('Highlight metadata too large')
        with (stage/'manifest.json').open('xb') as f:
            f.write(raw); f.flush(); os.fsync(f.fileno())
        target=root/hashlib.sha256(raw).hexdigest()
        if target.exists(): load(target); return target
        stage.rename(target)
        fd=os.open(root,os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)
        return target
    finally:
        if stage.exists(): shutil.rmtree(stage)


def discard(entry):
    if entry is not None:
        load(entry,verify=False)
        shutil.rmtree(entry)
