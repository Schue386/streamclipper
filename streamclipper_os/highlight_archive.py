"""Archive selected source windows separately from finished clips. No render/upload."""
import hashlib
import json
import shutil
import tempfile
from pathlib import Path
from streamclipper.live import highlight_queue as queue

REMOTE='mega:Streamclipper/highlights'
SCHEMA='''CREATE TABLE IF NOT EXISTS highlight_queue_v1 (
 id TEXT PRIMARY KEY, job_id INTEGER NOT NULL, attempt INTEGER NOT NULL,
 channel TEXT NOT NULL, stream_id TEXT NOT NULL, sha256 TEXT NOT NULL,
 file_size INTEGER NOT NULL, remote_path TEXT NOT NULL, manifest TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','completed','failed')),
 verified_at TEXT NOT NULL)'''
RIGHTS='''SELECT 1 FROM clip_jobs j JOIN streamers s ON s.platform=j.platform AND s.channel=j.channel
 JOIN source_rights r ON r.channel=j.channel
 WHERE j.id=? AND j.platform='twitch' AND j.channel=? AND j.stream_id=? AND s.enabled=1 AND j.attempts>=?'''
INSERT='''INSERT INTO highlight_queue_v1(id,job_id,attempt,channel,stream_id,sha256,file_size,remote_path,manifest,verified_at)
 SELECT ?,?,?,?,?,?,?,?,?,? WHERE EXISTS ('''+RIGHTS+''')
 ON CONFLICT(id) DO NOTHING'''
SELECT='SELECT job_id,attempt,channel,stream_id,sha256,file_size,remote_path,manifest FROM highlight_queue_v1 WHERE id=?'


def spool_root(db_path): return Path(str(Path(db_path).resolve())+'.highlights')
def state_path(db_path): return Path(str(Path(db_path).resolve())+'.highlights.json')


def row_values(result):
    from turso_jobs import decode_value
    return [tuple(decode_value(c) for c in r) for r in result['rows']]


def archive_one(db_path, execute=None, storage=None, decode=None, clock=None):
    if execute is None:
        from turso_store import execute
    if storage is None:
        import video_storage as storage
    if decode is None: decode=row_values
    if clock is None:
        from stream_monitor import now as clock
    execute([(SCHEMA,())])
    pending=queue.entries(spool_root(db_path))
    if not pending: return 'idle'
    # Iterate bounded entries so a revoked source does not starve other windows.
    for entry in pending:
        m,raw,video=queue.load(entry); ident=m['identity']
        rights=(ident['job_id'],ident['channel'],ident['stream_id'],ident['attempt'])
        if not decode(execute([(RIGHTS,rights)])[0]): continue
        remote=REMOTE+'/'+m['sha256']+'.mp4'
        expected=(ident['job_id'],ident['attempt'],ident['channel'],ident['stream_id'],m['sha256'],m['size'],remote,raw)
        old=decode(execute([(SELECT,(entry.name,))])[0])
        if old:
            if old!=[expected]: raise ValueError('Highlight reference conflict')
            # Reverify remote bytes before deleting the remaining local copy.
        with storage.LOCK:
            flags=('--buffer-size','4M','--transfers','1','--checkers','1','--max-transfer','100M','--cutoff-mode','HARD')
            if shutil.disk_usage(tempfile.gettempdir()).free<m['size']+64*1024**2: raise ValueError('Insufficient local storage')
            if not old:
                if storage.usage()['budget']<m['size']: raise ValueError('Cloud storage full')
                storage.run('copyto',str(video),remote,'--immutable',*flags)
            with tempfile.TemporaryDirectory() as tmp:
                target=Path(tmp)/'verified.mp4'
                storage.run('copyto',remote,str(target),*flags)
                if not target.is_file() or target.stat().st_size!=m['size'] or queue.digest(target)!=m['sha256']:
                    raise ValueError('Remote highlight integrity failed')
        # Rights checked again inside the cloud insert; failed/ambiguous writes keep local bytes.
        execute([(INSERT,(entry.name,*expected,clock(),*rights))])
        saved=decode(execute([(SELECT,(entry.name,))])[0])
        if saved!=[expected] or not decode(execute([(RIGHTS,rights)])[0]):
            raise ValueError('Highlight not confirmed or permission changed')
        queue.discard(entry)
        return 'archived'
    return 'permission_blocked'


def refresh(db_path, archive_status='unknown', execute=None, decode=None, production_status='idle'):
    import time
    if execute is None:
        from turso_store import execute
    if decode is None: decode=row_values
    from highlight_scheduler import HOLD
    execute([(SCHEMA,()),(HOLD,())])
    rows=decode(execute([("SELECT COUNT(*) FROM highlight_queue_v1 WHERE status='pending' AND id NOT IN (SELECT id FROM editorial_hold_v1)",())])[0])
    if len(rows)!=1 or type(rows[0][0]) is not int: raise ValueError('Invalid remote count')
    counts=decode(execute([("SELECT state,COUNT(*) FROM highlight_attempts_v1 GROUP BY state UNION ALL SELECT 'filtered',COUNT(*) FROM editorial_hold_v1",())])[0])
    states=dict(counts)
    data={'at':time.time(),'remote_pending':rows[0][0],'archive_status':archive_status,
          'production_status':production_status,'remote_running':states.get('running',0),
          'remote_filtered':states.get('filtered',0),'remote_retry':states.get('retry',0),'remote_failed':states.get('failed',0),'remote_done':states.get('done',0)}
    target=state_path(db_path); tmp=target.with_suffix('.tmp')
    tmp.write_text(json.dumps(data),encoding='utf-8'); tmp.replace(target)
    return data


def snapshot(db_path):
    import time
    data={'local_pending':None,'remote_pending':None,'archive_status':'unknown'}
    try:
        root=spool_root(db_path)
        data['local_pending']=len(queue.entries(root))
        # A kill during staging leaves evidence; never silently declare ready.
        data['incomplete']=sum(p.name.startswith('.incoming-') for p in root.iterdir()) if root.exists() else 0
        data['spool_errors']=sum(p.name.startswith('.error-') for p in root.iterdir()) if root.exists() else 0
    except (OSError,ValueError): pass
    try:
        s=json.loads(state_path(db_path).read_text(encoding='utf-8'))
        if 0<=time.time()-s['at']<=300:
            data.update(remote_pending=s['remote_pending'],archive_status=s['archive_status'])
            for k in ('production_status','remote_running','remote_retry','remote_filtered','remote_failed','remote_done'):
                data[k]=s.get(k)
    except (OSError,ValueError,TypeError,KeyError): pass
    return data


def form(db_path):
    from html import escape
    s=snapshot(db_path)
    count=lambda k: 'nicht verfügbar' if s.get(k) is None else str(s[k])
    labels={'capacity_wait':'Sicherung wartet auf Ressourcen','archived':'Sicherung bestätigt','idle':'Keine lokale Sicherung offen','permission_blocked':'Berechtigung fehlt','error':'Sicherung fehlgeschlagen','unknown':'Noch keine aktuelle Rückmeldung'}
    production = '<p>Produktionsreserviert: '+escape(count('remote_running'))+' | Wiederholung: '+escape(count('remote_retry'))+' | Zurückgestellt: '+escape(count('remote_filtered'))+' | Endgültig fehlgeschlagen: '+escape(count('remote_failed'))+' | Archiviert und fertig: '+escape(count('remote_done'))+'</p>'
    production_labels={'filtered':'Redaktionell zurückgestellt','idle':'Keine Nachproduktion gestartet','running':'Produktionsauftrag reserviert','completed':'Clip dauerhaft gespeichert','retry':'Wiederholung geplant','failed':'Versuchslimit erreicht','memory_wait':'RAM-Freigabe fehlt','idle_or_reserved':'Kein freier Produktionsauftrag','claim_or_commit_uncertain':'Reservierung/Ergebnis unklar – Sicherheitsblockade','error':'Produktions-/Katalogprüfung fehlgeschlagen'}
    production += '<p>Produktionsstatus: '+escape(production_labels.get(s.get('production_status'),'nicht verfügbar'))+'</p>'
    return ('<section><h2>Highlight-Warteschlange</h2>'+production+'<p>Lokal offen: '+escape(count('local_pending'))+' | In MEGA/Turso gesichert, Produktion offen: '+escape(count('remote_pending'))+'</p><p>Unvollständige Sicherungen: '+escape(count('incomplete'))+' | Spoolfehler: '+escape(count('spool_errors'))+'</p><p>'+escape(labels.get(s['archive_status'],'Keine aktuelle Rückmeldung'))+'</p><p class="note">Gesicherte Rohfenster sind keine fertigen Clips. Nachproduktion nur ohne aktive oder wartende Aufnahme. Reservierungen nach unklarem Abbruch bleiben gesperrt.</p></section>').encode('utf-8')


def discard_spool_errors(db_path):
    """Explicitly discard failed local spool entries only."""
    root = spool_root(db_path)

    if root.is_symlink():
        raise ValueError("Unsafe spool root")

    if not root.exists():
        return 0

    if not root.is_dir():
        raise ValueError("Invalid spool root")

    if queue.entries(root):
        raise ValueError("Local highlights still pending")

    if any(p.name.startswith(".incoming-")
           for p in root.iterdir()):
        raise ValueError("Incomplete staging exists")

    deleted = 0

    for entry in sorted(root.iterdir()):
        if not entry.name.startswith(".error-"):
            continue

        if entry.is_symlink():
            entry.unlink()
        elif entry.is_dir():
            shutil.rmtree(entry)
        elif entry.is_file():
            entry.unlink()
        else:
            raise ValueError("Unsupported spool entry")

        deleted += 1
        print("MAINTENANCE: SPOOL ERROR DISCARDED",
              entry.name, flush=True)

    return deleted
