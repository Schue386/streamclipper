"""Idle-only highlight production coordinator. Durable, non-expiring claims.
A lost process/connection must never be treated as proof that a worker stopped.
No publication rights are granted here.
"""
import hashlib
import math
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from highlight_archive import SCHEMA as QUEUE_SCHEMA, row_values
from highlight_production import pending_record, prepare_and_render, FLAGS, UncertainProcess

CLAIMS = '''CREATE TABLE IF NOT EXISTS highlight_attempts_v1 (
 id TEXT PRIMARY KEY REFERENCES highlight_queue_v1(id), owner TEXT NOT NULL,
 attempts INTEGER NOT NULL CHECK(attempts BETWEEN 1 AND 3),
 state TEXT NOT NULL CHECK(state IN ('running','retry','failed','done')),
 retry_at INTEGER NOT NULL, error TEXT NOT NULL)'''
UNIQUE = "CREATE UNIQUE INDEX IF NOT EXISTS highlight_single_running_v1 ON highlight_attempts_v1(state) WHERE state='running'"
RESULTS = '''CREATE TABLE IF NOT EXISTS highlight_results_v1 (
 id TEXT PRIMARY KEY REFERENCES highlight_queue_v1(id), owner TEXT NOT NULL,
 clip_id TEXT NOT NULL, sha TEXT NOT NULL, size INTEGER NOT NULL,
 width INTEGER NOT NULL, height INTEGER NOT NULL, duration REAL NOT NULL,
 remote TEXT NOT NULL, reason TEXT NOT NULL, created TEXT NOT NULL)'''
# Reciprocal exclusion: recordings can neither reserve nor start a new reservation
# while a production claim is held. The original recording reservation stays intact.
RECORD_GUARD = '''CREATE TRIGGER IF NOT EXISTS highlight_record_guard_v1
 BEFORE INSERT ON job_reservations WHEN EXISTS(SELECT 1 FROM highlight_attempts_v1 WHERE state='running')
 BEGIN SELECT RAISE(ABORT,'highlight production reserved'); END'''
RIGHTS_Q = '''EXISTS(SELECT 1 FROM clip_jobs j JOIN streamers s ON s.platform=j.platform AND s.channel=j.channel
 JOIN source_rights r ON r.channel=j.channel WHERE j.id=q.job_id AND j.platform='twitch'
 AND j.channel=q.channel AND j.stream_id=q.stream_id AND j.attempts>=q.attempt AND s.enabled=1)'''
IDLE = '''NOT EXISTS(SELECT 1 FROM clip_jobs WHERE status IN ('queued','running'))
 AND NOT EXISTS(SELECT 1 FROM job_reservations r LEFT JOIN clip_jobs j ON j.platform=r.platform AND j.stream_id=r.stream_id
 WHERE j.id IS NULL OR j.status NOT IN ('completed','failed'))'''
PILOT = "CREATE TABLE IF NOT EXISTS highlight_review_pilot_v1 (id TEXT PRIMARY KEY)"
PILOT_SEED = """INSERT OR IGNORE INTO highlight_review_pilot_v1(id)
 SELECT q.id FROM highlight_queue_v1 q
 WHERE q.status='pending' AND NOT EXISTS(SELECT 1 FROM highlight_review_pilot_v1)
 AND NOT EXISTS(SELECT 1 FROM highlight_attempts_v1 a WHERE a.id=q.id)
 AND NOT EXISTS(SELECT 1 FROM editorial_hold_v1 e WHERE e.id=q.id)
 AND """+RIGHTS_Q+""" ORDER BY q.verified_at DESC,q.id LIMIT 5"""
CLAIM = '''INSERT INTO highlight_attempts_v1(id,owner,attempts,state,retry_at,error)
 SELECT q.id,?,1,'running',0,'' FROM highlight_queue_v1 q LEFT JOIN highlight_attempts_v1 a ON a.id=q.id
 WHERE q.status='pending' AND NOT EXISTS(SELECT 1 FROM editorial_hold_v1 e WHERE e.id=q.id) AND a.id IS NULL AND EXISTS(SELECT 1 FROM highlight_review_pilot_v1 p WHERE p.id=q.id)
 AND NOT EXISTS(SELECT 1 FROM highlight_attempts_v1 WHERE state='running') AND EXISTS(SELECT 1 FROM maintenance_v1 WHERE id=1 AND (paused=0 OR (paused=1 AND EXISTS(SELECT 1 FROM production_mode_v1 WHERE id=1 AND enabled=1)))) AND '''+IDLE+' AND '+RIGHTS_Q+'''
 ORDER BY q.verified_at,q.id LIMIT 1
 ON CONFLICT(id) DO UPDATE SET owner=excluded.owner,attempts=highlight_attempts_v1.attempts+1,
 state='running',retry_at=0,error='' WHERE highlight_attempts_v1.state='retry'
 RETURNING id,attempts'''
# One SQL statement + trigger: all catalog/media/queue changes succeed together or roll back.
COMMIT = '''CREATE TRIGGER IF NOT EXISTS highlight_commit_v1 AFTER INSERT ON highlight_results_v1
 BEGIN
 SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM highlight_queue_v1 q JOIN highlight_attempts_v1 a ON a.id=q.id
 WHERE q.id=NEW.id AND q.status='pending' AND a.owner=NEW.owner AND a.state='running' AND '''+RIGHTS_Q+''')
 THEN RAISE(ABORT,'highlight claim or rights invalid') END;
 INSERT OR IGNORE INTO clips(clip_id,platform,stream_id,file_path,duration_seconds,status,created_at)
 SELECT NEW.clip_id,'twitch',q.stream_id,NULL,NEW.duration,'passed',NEW.created FROM highlight_queue_v1 q WHERE q.id=NEW.id;
 SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM clips c JOIN highlight_queue_v1 q ON q.id=NEW.id
 WHERE c.clip_id=NEW.clip_id AND c.platform='twitch' AND c.stream_id=q.stream_id AND c.duration_seconds=NEW.duration AND c.status='passed')
 THEN RAISE(ABORT,'clip catalog conflict') END;
 INSERT OR IGNORE INTO clip_review(clip_id,file_sha256,file_size,width,height,duration_seconds,quality_status,quality_reason,reviewed_at)
 VALUES(NEW.clip_id,NEW.sha,NEW.size,NEW.width,NEW.height,NEW.duration,'passed',NEW.reason,NEW.created);
 SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM clip_review WHERE clip_id=NEW.clip_id AND file_sha256=NEW.sha AND file_size=NEW.size
 AND width=NEW.width AND height=NEW.height AND duration_seconds=NEW.duration AND quality_status='passed') THEN RAISE(ABORT,'clip review conflict') END;
 INSERT OR IGNORE INTO clip_media(clip_id,provider,remote_path,sha256,file_size,verified_at)
 VALUES(NEW.clip_id,'mega',NEW.remote,NEW.sha,NEW.size,NEW.created);
 SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM clip_media WHERE clip_id=NEW.clip_id AND provider='mega' AND remote_path=NEW.remote AND sha256=NEW.sha AND file_size=NEW.size)
 THEN RAISE(ABORT,'clip archive conflict') END;
 UPDATE highlight_queue_v1 SET status='completed' WHERE id=NEW.id;
 UPDATE highlight_attempts_v1 SET state='done',error='' WHERE id=NEW.id AND owner=NEW.owner;
 END'''
FAIL = '''UPDATE highlight_attempts_v1 SET state=CASE WHEN attempts>=3 THEN 'failed' ELSE 'retry' END,
 retry_at=?,error=? WHERE id=? AND owner=? AND state='running' RETURNING state'''


FAIL_TRIGGER = """CREATE TRIGGER IF NOT EXISTS highlight_failed_v1 AFTER UPDATE OF state ON highlight_attempts_v1
 WHEN NEW.state='failed' BEGIN UPDATE highlight_queue_v1 SET status='failed' WHERE id=NEW.id; END"""


HOLD = """CREATE TABLE IF NOT EXISTS editorial_hold_v1(
 id TEXT PRIMARY KEY, reason TEXT NOT NULL, owner TEXT NOT NULL)"""

RELEASE = """CREATE TRIGGER IF NOT EXISTS editorial_release_v1
 AFTER INSERT ON editorial_hold_v1 BEGIN
 DELETE FROM highlight_attempts_v1
 WHERE id=NEW.id AND owner=NEW.owner AND state='running';
 END"""

def prepare(execute):
    from maintenance import MODE_SCHEMA, MODE_INIT
    execute([(MODE_SCHEMA,()),(MODE_INIT,())])
    execute([(sql,()) for sql in (QUEUE_SCHEMA,CLAIMS,HOLD,PILOT,RELEASE,UNIQUE,RESULTS,RECORD_GUARD,COMMIT,FAIL_TRIGGER)])


def claim(execute,decode=row_values,clock=time.time):
    owner=uuid.uuid4().hex
    rows=decode(execute([(CLAIM,(owner,))])[0])
    if not rows:return None
    if len(rows)!=1 or not re.fullmatch(r'[a-f0-9]{64}',rows[0][0]) or rows[0][1] not in (1,2,3):raise ValueError('Invalid claim response')
    return rows[0][0],owner,rows[0][1]


def failed(execute,token,error,decode=row_values,clock=time.time):
    hid,owner,attempt=token
    rows=decode(execute([(FAIL,(int(clock())+300*3**(attempt-1),error,hid,owner))])[0])
    if rows!=[('failed' if attempt==3 else 'retry',)]: raise ValueError('Failure transition not confirmed')
    return rows[0][0]


def persist(execute,token,row,review,receipt,decode=row_values,clock=None):
    if clock is None:
        from stream_monitor import now as clock
    hid,owner,_=token
    sha,size=review['sha256'],review['size']; w,h,d=review['width'],review['height'],review['duration']
    from video_storage import REMOTE
    if (review['status']!='passed' or not re.fullmatch(r'[a-f0-9]{64}',sha) or type(size) is not int or not 0<size<=100*1024**2
        or type(w) is not int or type(h) is not int or not 0<w<h or not math.isfinite(d) or not 61<=d<=90
        or receipt!={'status':'verified','provider':'mega','remote_path':REMOTE+'/'+sha+'.mp4','sha256':sha,'size':size}):
        raise ValueError('Invalid production evidence')
    cid=hashlib.sha256(f'twitch:{row[3]}:{sha}'.encode()).hexdigest()[:32]
    values=(hid,owner,cid,sha,size,w,h,d,receipt['remote_path'],review['reason'],clock())
    rows=decode(execute([('INSERT INTO highlight_results_v1 VALUES(?,?,?,?,?,?,?,?,?,?,?) RETURNING clip_id',values)])[0])
    if rows!=[(cid,)]: raise ValueError('Commit not confirmed')
    return cid


def archive_output(path,review):
    import video_storage as storage
    sha,size=review['sha256'],review['size']; remote=storage.REMOTE+'/'+sha+'.mp4'
    with storage.LOCK:
        if storage.usage()['budget']<size:raise ValueError('Archive capacity unavailable')
        if storage.digest(path)!=sha or path.stat().st_size!=size:raise ValueError('Output changed')
        storage.run('copyto',str(path),remote,'--immutable',*FLAGS)
        with tempfile.TemporaryDirectory() as tmp:
            check=Path(tmp)/'verified.mp4';storage.run('copyto',remote,str(check),*FLAGS)
            if check.stat().st_size!=size or storage.digest(check)!=sha:raise ValueError('Archive verification failed')
    return dict(status='verified',provider='mega',remote_path=remote,sha256=sha,size=size)



def production_error_tail(tmp):
    log = tmp / 'work' / 'production' / 'worker.log'
    try:
        with log.open('rb') as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell()-65536))
            raw = f.read(65536)
        detail = raw.decode('utf-8', errors='replace')
        stages = re.findall(
            r'^PRODUCTION (?:STAGE|DETAIL): ([A-Z0-9_]{1,64})',
            detail, re.MULTILINE)
        result = ['Last stage: ' + stages[-1]] if stages else []
        counts = [x for x in stages if x.startswith(('ASR_WORDS_', 'EDITORIAL_WORDS_'))]
        result.extend(counts[-2:])
        causes = re.findall(r'^WORKER_FAILURE: ([^\r\n]{1,480})\r?$', detail, re.MULTILINE)
        if causes:
            result.append("Cause: " + causes[-1])
        elif detail.strip().endswith("Production slot unavailable"):
            result.append("Production slot unavailable")
        failures = re.findall(
            r"^GATE_FAILURE: ([^\r\n]{1,300})",
            detail, re.MULTILINE)
        result.extend("Gate: " + x for x in failures[:12])
        return ' | '.join(result) or 'Worker log: no failure detail'
    except OSError:
        return ''


def run_one(db_path,execute=None,decode=row_values,renderer=prepare_and_render,archive=archive_output,budget=None,on_claim=None):
    if execute is None:
        from turso_store import execute
    if budget is None:
        from streamclipper.live.render_guard import memory_sample
        def budget():
            s=memory_sample();return bool(s and s[1]<s[2]*180/512 and s[0]<s[2]*400/512)
    prepare(execute)
    if not budget():return 'memory_wait'
    execute([(PILOT_SEED,())])
    token=claim(execute,decode)
    if token is None:
        remaining=decode(execute([("""SELECT COUNT(*) FROM highlight_review_pilot_v1 p
            JOIN highlight_queue_v1 q ON q.id=p.id WHERE q.status='pending'
            AND NOT EXISTS(SELECT 1 FROM highlight_attempts_v1 a WHERE a.id=p.id)
            AND """+RIGHTS_Q,())])[0])
        running=decode(execute([("SELECT COUNT(*) FROM highlight_attempts_v1 WHERE state='running'",())])[0])
        if remaining==[(0,)] and running==[(0,)]:
            from maintenance import path, write_file
            try:
                write_file(path(db_path,'request'),dict(action='stop_production',at=time.time()),exclusive=True)
            except FileExistsError:
                pass
            print('HIGHLIGHT: INTERNAL REVIEW PILOT FINISHED',flush=True)
        return 'idle_or_reserved'
    hid,owner,_=token
    # Only errors before the atomic commit are eligible for a bounded retry;
    # unknown process termination or an uncertain commit leaves the claim held.
    tmp=Path(tempfile.mkdtemp(prefix='sc-queued-',dir=Path(db_path).resolve().parent))
    cleanup=False
    phase='prepare'
    started=time.monotonic()
    try:
        try:
            if on_claim is not None:on_claim()
            phase='source_validation'
            before=pending_record(hid,execute,decode)
            phase='restore_render_review'
            target,receipt,review=renderer(hid,tmp/'work',execute=execute,decode=decode)
            if pending_record(hid,execute,decode)!=before:raise ValueError('Source changed')
            phase='archive'
            verified=archive(target,review)
            if pending_record(hid,execute,decode)!=before:raise ValueError('Source changed after archive')
        except UncertainProcess:
            raise
        except Exception as exc:
            cleanup=True  # verified worker exit or failure before launch; raw window remains in MEGA
            elapsed=round(time.monotonic()-started,1)
            detail=getattr(exc,'production_code','')
            if type(exc).__name__=='StorageError':
                detail=getattr(exc,'storage_code','STORAGE_ERROR')
            error=f'{phase}:{type(exc).__name__}:{detail}:elapsed={elapsed}s'
            if detail == "render_exit_45" and phase == "restore_render_review":
                from maintenance import path, write_file
                error += ": " + production_error_tail(tmp)
                print(f"HIGHLIGHT: ASR BLOCKED {hid[:12]} {error}", flush=True)
                req = path(db_path, 'request')
                try:
                    write_file(req, dict(action='stop_production', at=time.time()), exclusive=True)
                except FileExistsError:
                    pass
                sql = """UPDATE highlight_attempts_v1
                    SET state='retry', attempts=MIN(attempts,2), retry_at=?,error=?
                    WHERE id=? AND owner=? AND state='running' RETURNING state"""
                if decode(execute([(sql,(int(time.time())+120,error,hid,owner))])[0]) != [('retry',)]:
                    raise ValueError("ASR retry status uncertain")
                return "retry"
            reason = {
                "render_exit_42":"INTRO",
                "render_exit_43":"REVIEW_AUDIO",
                "render_exit_44":"REVIEW_CONTEXT"
            }.get(detail)

            if reason and phase=="restore_render_review":
                sql = """INSERT INTO editorial_hold_v1(id,reason,owner)
                    SELECT id,?,owner FROM highlight_attempts_v1
                    WHERE id=? AND owner=? AND state='running'
                    RETURNING id"""
                if decode(execute([
                    (sql,(reason,hid,owner))
                ])[0]) != [(hid,)]:
                    raise ValueError("Editorial status uncertain")

                print(
                    f"HIGHLIGHT: FILTERED {hid[:12]} {reason} | "
                    + production_error_tail(tmp),
                    flush=True
                )
                return "filtered"
            diagnostic = production_error_tail(tmp)
            if 'ProductionMemoryError' in diagnostic:
                from maintenance import request_maintenance
                request_maintenance(db_path,'RAM-Schutz hat Clip-Produktion abgebrochen')
            if diagnostic:
                error += '\\nWORKER LOG:\\n' + diagnostic
            print(f'HIGHLIGHT: FAILED {hid[:12]} {error}',flush=True)
            return failed(execute,token,error,decode)
        phase='commit'
        persist(execute,token,before,review,verified,decode)
        print(f'HIGHLIGHT: COMPLETED {hid[:12]} {review["reason"]} elapsed={round(time.monotonic()-started,1)}s',flush=True)
        cleanup=True
        return 'completed'
    except Exception as exc:
        print(f'HIGHLIGHT: UNCERTAIN {hid[:12]} phase={phase} error={type(exc).__name__}',flush=True)
        from maintenance import request_maintenance
        request_maintenance(db_path,'Produktionsreservierung oder Ergebnis nicht bestätigt')
        return 'claim_or_commit_uncertain'
    finally:
        if cleanup:shutil.rmtree(tmp,ignore_errors=True)


def mirror(db,execute,decode=row_values):
    """Copy only verified committed results, never overwrite a local review or rights."""
    sql='''SELECT c.clip_id,c.platform,c.stream_id,c.file_path,c.duration_seconds,c.quality_score,c.status,c.created_at,
 r.file_sha256,r.file_size,r.width,r.height,r.duration_seconds,r.quality_status,r.quality_reason,r.reviewed_at,
 m.provider,m.remote_path,m.sha256,m.file_size,m.verified_at
 FROM clips c JOIN clip_review r ON r.clip_id=c.clip_id JOIN clip_media m ON m.clip_id=c.clip_id
 WHERE EXISTS(SELECT 1 FROM highlight_results_v1 x WHERE x.clip_id=c.clip_id)'''
    rows=decode(execute([(sql,())])[0]); inserted=0
    with db:
        for row in rows:
            cid=row[0]
            if row[8]!=row[18] or row[9]!=row[19] or row[13]!='passed':raise ValueError('Remote result inconsistent')
            old=db.execute('SELECT platform,stream_id,duration_seconds,status FROM clips WHERE clip_id=?',(cid,)).fetchone()
            if old is not None and old!=(row[1],row[2],row[4],row[6]):raise ValueError('Local clip conflict')
            if old is None:
                db.execute('INSERT INTO clips(clip_id,platform,stream_id,file_path,duration_seconds,quality_score,status,created_at) VALUES(?,?,?,?,?,?,?,?)',(*row[:3],None,*row[4:8]))
                db.execute("DELETE FROM catalog_pending WHERE table_name='clips' AND row_id=?",(cid,));inserted+=1
            old=db.execute('SELECT file_sha256,file_size,width,height,duration_seconds,quality_status FROM clip_review WHERE clip_id=?',(cid,)).fetchone()
            if old is not None and old!=tuple(row[8:14]):raise ValueError('Local review conflict')
            if old is None:
                db.execute('INSERT INTO clip_review(clip_id,file_sha256,file_size,width,height,duration_seconds,quality_status,quality_reason,reviewed_at) VALUES(?,?,?,?,?,?,?,?,?)',(cid,*row[8:16]))
                db.execute("DELETE FROM catalog_pending WHERE table_name='clip_review' AND row_id=?",(cid,))
            old=db.execute('SELECT provider,remote_path,sha256,file_size FROM clip_media WHERE clip_id=?',(cid,)).fetchone()
            if old is not None and old!=tuple(row[16:20]):raise ValueError('Local archive conflict')
            if old is None:db.execute('INSERT INTO clip_media(clip_id,provider,remote_path,sha256,file_size,verified_at) VALUES(?,?,?,?,?,?)',(cid,*row[16:21]))
    return inserted
