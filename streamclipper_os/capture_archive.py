"""Conservative, interruptible archive transfer during capture."""
import json
import subprocess
import tempfile
import time
import video_storage as base
from resource_guard import sample, read_metrics, MIB


def permitted(s):
    w,c,l,cpu=(s.get(k) for k in ('working_bytes','current_bytes','limit_bytes','cpu_percent_quota'))
    return (not s.get('stale') and all(isinstance(x,(int,float)) for x in (w,c,l,cpu))
            and l>0 and w<min(280*MIB,l*.55) and c<min(380*MIB,l*.75) and 0<=cpu<=45)


class Deferred(base.StorageError):
    pass


class GuardedStorage:
    LOCK=base.LOCK
    def __init__(self,db_path): self.db_path=db_path
    def run(self,*args):
        if not permitted(read_metrics(self.db_path)):
            raise Deferred('Archive capacity unavailable')
        with tempfile.TemporaryFile() as output:
            proc=subprocess.Popen(['rclone',*args,'--retries','1','--low-level-retries','1',
                '--bwlimit','512k','--tpslimit','2','--multi-thread-streams','0'],
                stdout=output,stderr=subprocess.DEVNULL)
            try:
                deadline=time.monotonic()+240
                while proc.poll() is None:
                    s=sample(); w=s.get('working_bytes'); c=s.get('current_bytes'); l=s.get('limit_bytes')
                    metrics=read_metrics(self.db_path)
                    cpu=metrics.get('cpu_percent_quota')
                    if (metrics.get('stale')
                        or not isinstance(cpu,(int,float))
                        or not 0<=cpu<=80):
                        raise Deferred('Archive CPU capacity unavailable')
                    if (not all(isinstance(x,(int,float)) for x in (w,c,l)) or l<=0
                        or w>=min(320*MIB,l*.625) or c>=min(420*MIB,l*.82)
                        or time.monotonic()>=deadline):
                        raise Deferred('Archive transfer paused')
                    time.sleep(.25)
                if proc.returncode: raise base.StorageError('Transfer failed')
                output.seek(0)
                data=output.read(65537)
                if len(data)>65536: raise base.StorageError('Unexpected transfer output')
                return data.decode('utf-8')
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
    def usage(self):
        data=json.loads(self.run('about','mega:','--json'))
        total,free=int(data['total']),int(data['free'])
        if not 0<=free<=total: raise base.StorageError('Invalid quota')
        return {'budget':max(0,min(free,base.LIMIT-(total-free)))}


def run_capture_archive(db_path):
    from highlight_archive import archive_one,refresh
    status='unknown'
    try:
        status=archive_one(db_path,storage=GuardedStorage(db_path))
    except Deferred:
        status='capacity_wait'
    except Exception as exc:
        status='error'
        print('HIGHLIGHT: CAPTURE ARCHIVE FAILED',type(exc).__name__,flush=True)
    try: refresh(db_path,status)
    except Exception as exc: print('HIGHLIGHT: STATUS UNAVAILABLE',type(exc).__name__,flush=True)
    print('HIGHLIGHT: CAPTURE ARCHIVE',status,flush=True)
