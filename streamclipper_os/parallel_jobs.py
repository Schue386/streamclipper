"""Staged two-capture admission primitives. No production call site in v60.7.5b.
Never treat reservation as proof of a running/stopped process. A caller must
fail closed on any uncertain write, and must not retry or spawn blindly.
"""
from datetime import datetime, timezone
import re

# Existing shared reservations, maintenance and highlight exclusion. One statement
# is atomic even when the HTTP response is lost. No lease expiry or deletion.
SECOND_RESERVATION = '''INSERT INTO job_reservations(platform,stream_id,owner,reserved_at)
SELECT j.platform,j.stream_id,?,?
FROM clip_jobs j
JOIN streams s ON s.platform=j.platform AND s.stream_id=j.stream_id AND s.channel=j.channel
JOIN streamers u ON u.platform=j.platform AND u.channel=j.channel
JOIN source_rights a ON a.channel=j.channel
WHERE j.id=? AND j.platform='twitch' AND j.stream_id=? AND j.channel=?
 AND j.status='queued' AND j.started_at IS NULL AND j.finished_at IS NULL
 AND NOT EXISTS(SELECT 1 FROM worker_runs WHERE job_id=j.id)
 AND u.enabled=1 AND s.status='live'
 AND (julianday('now')-julianday(s.last_seen_at))*86400 BETWEEN -5 AND 180
 AND EXISTS(SELECT 1 FROM maintenance_v1 WHERE id=1 AND paused=0 AND ready_at IS NULL)
 AND NOT EXISTS(SELECT 1 FROM highlight_attempts_v1 WHERE state='running')
 AND (SELECT COUNT(*) FROM clip_jobs WHERE status='running')=1
 AND EXISTS(SELECT 1 FROM clip_jobs f
   JOIN worker_runs w ON w.job_id=f.id
   JOIN job_reservations r ON r.platform=f.platform AND r.stream_id=f.stream_id
   JOIN streams fs ON fs.platform=f.platform AND fs.stream_id=f.stream_id AND fs.channel=f.channel
   JOIN streamers fu ON fu.platform=f.platform AND fu.channel=f.channel
   JOIN source_rights fa ON fa.channel=f.channel
   WHERE f.id=? AND f.attempts=? AND f.platform='twitch' AND f.status='running'
   AND f.channel<>j.channel AND f.stream_id<>j.stream_id AND f.started_at IS NOT NULL
   AND w.pid=? AND w.heartbeat_at=? AND w.ended_at IS NULL AND w.exit_code IS NULL
   AND w.log_path=f.output_dir||'/supervisor.log' AND w.started_at IS NOT NULL
   AND w.deadline_at>CAST(strftime('%s','now') AS INTEGER)
   AND (julianday('now')-julianday(w.heartbeat_at))*86400 BETWEEN -5 AND 45
   AND r.owner=? AND fu.enabled=1 AND fs.status='live'
   AND (julianday('now')-julianday(fs.last_seen_at))*86400 BETWEEN -5 AND 180)
 AND NOT EXISTS(SELECT 1 FROM job_reservations r LEFT JOIN clip_jobs x
   ON x.platform=r.platform AND x.stream_id=r.stream_id
   WHERE (x.id IS NULL OR x.status NOT IN ('completed','failed'))
   AND (x.id IS NULL OR x.id<>?))
 AND NOT EXISTS(SELECT 1 FROM clip_jobs f JOIN worker_runs w ON w.job_id=f.id
   WHERE f.status IN ('completed','failed') AND w.ended_at IS NULL)
 AND NOT EXISTS(SELECT 1 FROM clips c JOIN clip_review v ON v.clip_id=c.clip_id
   LEFT JOIN clip_media m ON m.clip_id=c.clip_id WHERE v.quality_status='passed'
   AND (m.clip_id IS NULL OR m.sha256 IS NOT v.file_sha256 OR m.file_size IS NOT v.file_size))
ON CONFLICT(platform,stream_id) DO NOTHING RETURNING owner'''

class ReservationUncertain(RuntimeError):
    """The write might have committed; do not spawn, release or retry."""


def reserve_second(execute, decode, *, owner, first_id, first_attempt, first_pid,
                   first_heartbeat, job_id, stream_id, channel):
    """Explicit dependency injection: no network or production activation on import.
    Caller must verify local capacity, process identity, permissions and fresh
    streamer_status before calling. False is a denied claim, not a recovery signal.
    """
    if not isinstance(owner,str) or not re.fullmatch(r'[a-f0-9]{32}',owner):raise ValueError('Invalid owner')
    if any(type(n) is not int or n<1 for n in (first_id,first_attempt,first_pid,job_id)) or first_pid<=1 or first_id==job_id:raise ValueError('Invalid identity')
    if not isinstance(stream_id,str) or not re.fullmatch(r'[0-9]{1,40}',stream_id):raise ValueError('Invalid stream')
    if not isinstance(channel,str) or not re.fullmatch(r'[a-z0-9_]{1,25}',channel):raise ValueError('Invalid channel')
    if not isinstance(first_heartbeat,str):raise ValueError('Invalid heartbeat')
    if datetime.fromisoformat(first_heartbeat).utcoffset() is None:raise ValueError('Invalid heartbeat timezone')
    now=datetime.now(timezone.utc).isoformat(timespec='seconds')
    args=(owner,now,job_id,stream_id,channel,first_id,first_attempt,first_pid,first_heartbeat,owner,first_id)
    try:
        response=execute([(SECOND_RESERVATION,args)])
        if len(response)!=1:raise ValueError('Invalid response')
        rows=[tuple(decode(cell) for cell in row) for row in response[0]['rows']]
        if rows==[]:return False
        if rows==[(owner,)]:return True
        raise ValueError('Invalid owner response')
    except Exception as exc:
        raise ReservationUncertain('Second reservation result unknown; no spawn permitted') from exc


def review_interrupted(local,remote,*,clock=None):
    """Read-only per-job review of OLD_ROWS tuples; never grants recovery.
    Any remote/local drift is a global blocker. Staleness alone is not stop proof.
    """
    from runtime_recovery import recovery_key
    clock=clock or datetime.now(timezone.utc)
    local=[tuple(r) for r in local];remote=[tuple(r) for r in remote]
    if len({r[0] for r in local})!=len(local) or sorted(local,key=lambda r:r[0])!=sorted(remote,key=lambda r:r[0]):
        return {'blocked':True,'reason':'remote_state_changed','jobs':[]}
    jobs=[]
    for r in sorted(local,key=lambda r:r[0]):
        jid,attempt,platform,sid,channel,started,hb,ended,logpath,worker_started,pid=r
        reason='incomplete_worker_evidence'
        try:
            h=datetime.fromisoformat(hb);s=datetime.fromisoformat(started);w=datetime.fromisoformat(worker_started)
            if platform=='twitch' and type(attempt) is int and attempt>=1 and type(pid) is int and pid>1 and logpath and s<=h and w<=h and h<=clock:
                if ended is None:reason='stop_confirmation_required'
                else:
                    e=datetime.fromisoformat(ended)
                    if w<=e<=clock:reason='worker_end_recorded_review_required'
        except (ValueError,TypeError,OverflowError):pass
        jobs.append({'job_id':jid,'attempt':attempt,'channel':channel,'key':recovery_key(r),'reason':reason})
    return {'blocked':bool(jobs),'reason':'individual_review_required' if jobs else 'no_unresolved_jobs','jobs':jobs}


def plan_second(db, first_id, approved, *, clock=None):
    """Read-only candidate selection using local fresh status and rights snapshot.
    Does not enqueue, reserve, or start a worker. Remote gates must be rechecked.
    """
    clock=clock or datetime.now(timezone.utc)
    def fresh(value,limit):
        try:return -5 <= (clock-datetime.fromisoformat(value)).total_seconds() <= limit
        except (ValueError,TypeError,OverflowError):return False
    first=db.execute('''SELECT j.channel,j.stream_id,j.attempts,w.pid,w.heartbeat_at,w.ended_at,w.exit_code
      FROM clip_jobs j JOIN worker_runs w ON w.job_id=j.id WHERE j.id=? AND j.platform='twitch' AND j.status='running' ''',(first_id,)).fetchone()
    if not first or first[0] not in approved or not fresh(first[4],45) or first[5] is not None or first[6] is not None:return []
    if db.execute("SELECT COUNT(*) FROM clip_jobs WHERE status='running'").fetchone()[0]!=1:return []
    rows=db.execute('''SELECT s.stream_id,s.channel,s.last_seen_at,p.checked_at,j.id,j.status
      FROM streams s JOIN streamers u ON u.platform=s.platform AND u.channel=s.channel
      JOIN streamer_status p ON p.platform=s.platform AND p.channel=s.channel
      LEFT JOIN clip_jobs j ON j.platform=s.platform AND j.stream_id=s.stream_id
      WHERE s.platform='twitch' AND s.status='live' AND p.status='live' AND u.enabled=1
      AND s.channel<>? AND s.stream_id<>? AND (j.id IS NULL OR j.status='queued')
      AND NOT EXISTS(SELECT 1 FROM clip_jobs x WHERE x.platform=s.platform AND x.channel=s.channel AND x.status='running')
      ORDER BY CASE WHEN j.id IS NULL THEN 1 ELSE 0 END,s.last_seen_at DESC,s.stream_id''',first[:2]).fetchall()
    seen=set(); result=[]
    for sid,ch,last,checked,jid,status in rows:
        if ch in seen or ch not in approved or not re.fullmatch(r'[a-z0-9_]{1,25}',ch) or not re.fullmatch(r'[0-9]{1,40}',sid):continue
        if not fresh(last,180) or not fresh(checked,180):continue
        seen.add(ch);result.append({'job_id':jid,'channel':ch,'stream_id':sid,'state':'queued' if jid is not None else 'new'})
    return result
