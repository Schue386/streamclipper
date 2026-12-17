"""Prepare verified pending highlights and run the separate renderer.
Not scheduled yet: durable exclusive claim, catalog commit and retry policy are
required before automatic production. No queue status is changed by this module.
"""
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from streamclipper.live import highlight_queue as queue
from highlight_archive import REMOTE, RIGHTS, row_values

PENDING='''SELECT job_id,attempt,channel,stream_id,sha256,file_size,remote_path,manifest
 FROM highlight_queue_v1 WHERE id=? AND status='pending' '''
FLAGS=('--buffer-size','4M','--transfers','1','--checkers','1','--max-transfer','100M','--cutoff-mode','HARD')


def pending_record(id,execute,decode):
    if not isinstance(id,str) or not re.fullmatch(r'[a-f0-9]{64}',id): raise ValueError('Invalid highlight ID')
    rows=decode(execute([(PENDING,(id,))])[0])
    if len(rows)!=1: raise ValueError('Pending highlight not found')
    row=tuple(rows[0]); job,attempt,channel,sid,sha,size,remote,raw=row
    if not isinstance(raw,str): raise ValueError('Invalid manifest')
    data=raw.encode('utf-8')
    if len(data)>queue.MAX_META or hashlib.sha256(data).hexdigest()!=id: raise ValueError('Manifest checksum mismatch')
    m=json.loads(data); identity=m['identity']; queue.validate_identity(identity)
    if (job,attempt,channel,sid)!=(identity['job_id'],identity['attempt'],identity['channel'],identity['stream_id']): raise ValueError('Identity mismatch')
    if not isinstance(sha,str) or not re.fullmatch(r'[a-f0-9]{64}',sha) or type(size) is not int or not 0<size<=queue.MAX_BYTES: raise ValueError('Invalid file reference')
    if (sha,size)!=(m['sha256'],m['size']) or remote!=REMOTE+'/'+sha+'.mp4' or m['version']!=1: raise ValueError('Invalid remote reference')
    rights=(job,channel,sid,attempt)
    if not decode(execute([(RIGHTS,rights)])[0]): raise PermissionError('Source authorization unavailable')
    return row


def restore_window(id,root,*,execute=None,decode=None,storage=None):
    """Re-download only exact authorized pending records; verify size and checksum before rendering."""
    if execute is None:
        from turso_store import execute
    if decode is None: decode=row_values
    if storage is None:
        import video_storage as storage
    row=pending_record(id,execute,decode); size,remote,raw=row[5:]
    root=Path(root); root.mkdir(mode=0o700,parents=True,exist_ok=True)
    if shutil.disk_usage(root).free < size+256*1024**2: raise OSError('Insufficient local storage')
    entry=root/id
    if entry.exists(): raise FileExistsError('Use a new private staging directory')
    stage=Path(tempfile.mkdtemp(prefix='.restore-',dir=root)); staged=stage/id; staged.mkdir(mode=0o700)
    try:
        video=staged/'window.mp4'
        with storage.LOCK: storage.run('copyto',remote,str(video),*FLAGS)
        (staged/'manifest.json').write_text(raw,encoding='utf-8')
        queue.load(staged)
        if pending_record(id,execute,decode)!=row: raise ValueError('Pending record changed during transfer')
        staged.rename(entry)
        return entry
    finally: shutil.rmtree(stage,ignore_errors=True)


class ProductionFailure(RuntimeError):
    def __init__(self, code):
        self.production_code=code
        super().__init__(code)


class UncertainProcess(RuntimeError):
    pass



def report_production_stage(log_path, started):
    try:
        with Path(log_path).open('rb') as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell()-16384))
            raw = f.read(16384)
        stages = re.findall(
            rb'^PRODUCTION (?:STAGE|DETAIL): ([A-Z0-9_]+)',
            raw, re.MULTILINE)
        stage = stages[-1].decode('ascii') if stages else 'STARTING'

        for line in raw.splitlines():
            if line.startswith((
                b"RENDER_DIAGNOSTICS:",
                b"RENDER_LANE:"
            )):
                print(
                    "HIGHLIGHT: " +
                    line.decode("ascii", errors="replace"),
                    flush=True
                )
        elapsed = time.monotonic() - started
        print(f'HIGHLIGHT: PROGRESS stage={stage} elapsed={elapsed:.1f}s',
              flush=True)
    except OSError:
        pass


def run_process(command,log_path,timeout=1800):
    """Return only after the dedicated session is proven inactive."""
    from maintenance import group_statuses
    with Path(log_path).open('xb') as log:
        p=subprocess.Popen(command,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
        try:
            started=time.monotonic()
            deadline=started+timeout
            while True:
                remaining=deadline-time.monotonic()
                if remaining<=0:
                    raise subprocess.TimeoutExpired(command,timeout)
                try:
                    code=p.wait(timeout=min(15,remaining))
                    break
                except subprocess.TimeoutExpired:
                    report_production_stage(log_path,started)
        except BaseException:
            try:
                try: os.killpg(p.pid,signal.SIGKILL)
                except ProcessLookupError: pass
                p.wait(timeout=10)
                if group_statuses({p.pid}).get(p.pid) not in ('gone','zombie_only'):
                    raise UncertainProcess('Production session not proven stopped')
            except Exception as exc:
                raise UncertainProcess('Production session not proven stopped') from exc
            raise
        try:
            if group_statuses({p.pid}).get(p.pid) not in ('gone','zombie_only'):
                raise UncertainProcess('Production session not proven stopped')
        except Exception as exc:
            raise UncertainProcess('Production session not proven stopped') from exc
        return code


def check_output(entry,out,inspect=None):
    if inspect is None:
        from clip_catalog import inspect
    entry=Path(entry); out=Path(out)
    with (out/'receipt.json').open('rb') as f: raw=f.read(4097)
    if len(raw)>4096: raise ValueError('Invalid production receipt')
    r=json.loads(raw); name='HIGHLIGHT_'+entry.name[:24]+'.mp4'
    if r['id']!=entry.name or r['filename']!=name: raise ValueError('Wrong production identity')
    target=out/name; gate=target.with_suffix('.gate.json')
    if any(p.is_symlink() or not p.is_file() for p in (target,gate,target.with_suffix('.timeline.json'))): raise ValueError('Missing output')
    if json.loads(gate.read_text(encoding='utf-8')).get('pass') is not True: raise ValueError('Export gate failed')
    if type(r['size']) is not int or not 0<r['size']<=queue.MAX_BYTES or target.stat().st_size!=r['size'] or queue.digest(target)!=r['sha256']: raise ValueError('Output integrity failed')
    review=inspect(target)
    if review.get('status')!='passed' or review.get('sha256')!=r['sha256'] or review.get('size')!=r['size']: raise ValueError('Catalog quality check failed')
    if 'editorial_review' in r:
        verdict = r['editorial_review']
        if verdict not in ('PASS','INTRO','REVIEW_AUDIO','REVIEW_CONTEXT'):
            raise ValueError('Invalid editorial review')
        review['reason'] = 'INTERNAL_REVIEW: '+verdict+'; ASR deferred; '+review['reason']
    return target,r,review


def render_verified(entry,work,*,timeout=1800):
    """For a future exclusive coordinator only. Returns a staged clip, not a catalog registration."""
    queue.load(entry)
    work=Path(work).resolve(); work.mkdir(mode=0o700,parents=True,exist_ok=False)
    out=work/'result'
    code=run_process([sys.executable,'-m','streamclipper.live.queued_render',str(Path(entry).resolve()),str(out),'--internal-review'],work/'worker.log',timeout)
    if code!=0:
        raise ProductionFailure(f'render_exit_{code}')
    target,receipt,review = check_output(entry,out)
    if not review['reason'].startswith('INTERNAL_REVIEW: '):
        raise ValueError('Internal review marker missing')
    return target,receipt,review


def prepare_and_render(id,work,*,execute=None,decode=None,storage=None,renderer=render_verified):
    """Staging only; caller must own exclusive durable reservation before invoking.
    Recheck permission and exact pending identity before and after production.
    No automatic caller is installed by this version.
    """
    if execute is None:
        from turso_store import execute
    if decode is None: decode=row_values
    before=pending_record(id,execute,decode)
    work=Path(work).resolve(); work.mkdir(mode=0o700,parents=True,exist_ok=False)
    entry=restore_window(id,work/'source',execute=execute,decode=decode,storage=storage)
    if pending_record(id,execute,decode)!=before: raise ValueError('Pending record changed before rendering')
    result=renderer(entry,work/'production')
    if pending_record(id,execute,decode)!=before: raise ValueError('Pending record changed after rendering')
    return result
