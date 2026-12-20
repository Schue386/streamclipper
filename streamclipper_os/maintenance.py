"""Durable, fail-closed maintenance drain. Only the coordinator writes Turso."""
import hmac
import hashlib
import json
import os
import sqlite3
import tempfile
import time
from html import escape
from pathlib import Path
from urllib.parse import parse_qs

SCHEMA = """CREATE TABLE IF NOT EXISTS maintenance_v1 (
 id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL CHECK(paused IN (0,1)),
 changed_at REAL NOT NULL, ready_at REAL)"""
INIT = 'INSERT OR IGNORE INTO maintenance_v1(id,paused,changed_at) VALUES(1,0,?)'
READ = 'SELECT paused FROM maintenance_v1 WHERE id=1'
SET = 'UPDATE maintenance_v1 SET paused=?,changed_at=?,ready_at=NULL WHERE id=1 RETURNING paused'
MODE_SCHEMA = 'CREATE TABLE IF NOT EXISTS production_mode_v1 (id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL CHECK(enabled IN (0,1)))'
MODE_INIT = 'INSERT OR IGNORE INTO production_mode_v1 VALUES(1,0)'
MODE_READ = 'SELECT enabled FROM production_mode_v1 WHERE id=1'
MODE_ON = "UPDATE production_mode_v1 SET enabled=1 WHERE id=1 AND EXISTS(SELECT 1 FROM maintenance_v1 WHERE id=1 AND paused=1 AND ready_at IS NOT NULL) AND NOT EXISTS(SELECT 1 FROM clip_jobs WHERE status IN ('queued','running')) AND NOT EXISTS(SELECT 1 FROM highlight_attempts_v1 WHERE state='running') RETURNING enabled"
MODE_OFF = 'UPDATE production_mode_v1 SET enabled=0 WHERE id=1 RETURNING enabled'
UNARCHIVED = """SELECT COUNT(*) FROM clips c JOIN clip_review r ON r.clip_id=c.clip_id
 LEFT JOIN clip_media m ON m.clip_id=c.clip_id WHERE r.quality_status='passed'
 AND (m.clip_id IS NULL OR m.sha256 IS NOT r.file_sha256 OR m.file_size IS NOT r.file_size)"""
READY = """UPDATE maintenance_v1 SET ready_at=? WHERE id=1 AND paused=1
 AND NOT EXISTS(SELECT 1 FROM production_mode_v1 WHERE enabled=1)
 AND NOT EXISTS(SELECT 1 FROM clip_jobs WHERE status='running')
 AND NOT EXISTS(SELECT 1 FROM highlight_attempts_v1 WHERE state='running')
 AND (""" + UNARCHIVED + """)=0 RETURNING paused"""


def path(db, name):
    return Path(str(db)+'.maintenance-'+name+'.json')


def read_file(p):
    try:
        with p.open('rb') as f: raw=f.read(4097)
        if len(raw)>4096: return {}
        obj=json.loads(raw)
        return obj if isinstance(obj,dict) else {}
    except (OSError,ValueError,TypeError): return {}


def write_file(p, value, exclusive=False):
    tmp=None
    try:
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=p.parent,prefix=p.name+'.',delete=False) as f:
            tmp=Path(f.name); json.dump(value,f,allow_nan=False); f.flush()
        if exclusive:
            # Android/Termux may not expose os.link. Serialize writers using a
            # stable lock file, then publish the complete JSON by atomic rename.
            import fcntl
            lock = p.with_name(p.name + '.lock')
            flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NOFOLLOW', 0)
            fd = os.open(lock, flags, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                if p.exists() or p.is_symlink():
                    raise FileExistsError(str(p))
                tmp.replace(p)
            finally:
                os.close(fd)
        else: tmp.replace(p)
    finally:
        if tmp is not None: tmp.unlink(missing_ok=True)


def request_maintenance(db, reason):
    """Independent, fail-closed intent; never overwrite another user's request."""
    try:
        write_file(path(db,'safety'),dict(reason=reason,at=time.time()),exclusive=True)
    except FileExistsError:
        pass


def pending_stop(db):
    return path(db,'safety').exists()


# A legacy reservation has no lease/instance identity. A timeout alone cannot
# establish termination. Only an explicit operator confirmation may release it.
LEGACY_READ = """SELECT a.id,a.owner,a.attempts FROM highlight_attempts_v1 a
 JOIN highlight_queue_v1 q ON q.id=a.id
 WHERE a.state='running' AND q.status='pending'
 AND NOT EXISTS(SELECT 1 FROM highlight_results_v1 r WHERE r.id=a.id)"""
LEGACY_RELEASE = """UPDATE highlight_attempts_v1
 SET state=CASE WHEN attempts>=3 THEN 'failed' ELSE 'retry' END,
 retry_at=?,error='Operator confirmed prior worker stopped'
 WHERE id=? AND owner=? AND attempts=? AND state='running'
 AND EXISTS(SELECT 1 FROM maintenance_v1 WHERE id=1 AND paused=1)
 AND EXISTS(SELECT 1 FROM production_mode_v1 WHERE id=1 AND enabled=0)
 AND NOT EXISTS(SELECT 1 FROM clip_jobs WHERE status='running')
 AND EXISTS(SELECT 1 FROM highlight_queue_v1 q
            WHERE q.id=highlight_attempts_v1.id AND q.status='pending')
 AND NOT EXISTS(SELECT 1 FROM highlight_results_v1 r
                WHERE r.id=highlight_attempts_v1.id)
 RETURNING state"""


def legacy_claim():
    from highlight_archive import row_values
    rows=row_values(remote([(LEGACY_READ,())])[0])
    if len(rows)!=1: return None
    hid,owner,attempt=rows[0]
    if not isinstance(hid,str) or not isinstance(owner,str) or attempt not in (1,2,3):
        raise ValueError('Invalid recovery identity')
    return hid,owner,attempt


def claim_key(row):
    return hashlib.sha256(json.dumps(row,separators=(',',':')).encode()).hexdigest()


def remote(statements):
    from turso_store import execute
    return execute(statements)


def scalar(result):
    rows=result['rows']
    if len(rows)!=1 or len(rows[0])!=1 or rows[0][0]['type']!='integer':
        raise ValueError('Invalid maintenance response')
    value=int(rows[0][0]['value'])
    if value not in (0,1): raise ValueError('Invalid maintenance state')
    return bool(value)


def local_blockers(db, active, groups, archive_busy, result, diagnostics, recovery, imports_failed):
    reasons=[]
    if recovery or db.execute("SELECT 1 FROM clip_jobs WHERE status='running' LIMIT 1").fetchone():
        reasons.append('Aufnahmeauftrag noch nicht abgeschlossen oder Wiederherstellung offen')
    if active or groups: reasons.append('Aufnahme-/Produktionsprozesse laufen noch')
    if archive_busy: reasons.append('Archivierung läuft')
    if any(db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0] for table in ('history_pending','jobs_pending','catalog_pending')):
        reasons.append('Datenbankänderungen noch nicht synchronisiert')
    if any(result.get(k,{}).get('status')!='ok' for k in ('jobs','catalog')):
        reasons.append('Turso-Synchronisierung nicht bestätigt')
    if diagnostics is None or diagnostics.pending or diagnostics.error or not diagnostics.remote_at or time.time()-diagnostics.remote_at>180:
        reasons.append('Fortschrittsdaten noch nicht synchronisiert')
    count=db.execute(UNARCHIVED).fetchone()[0]
    if count: reasons.append(f'{count} qualitätsgeprüfte Clips ohne bestätigtes Archiv')
    if imports_failed: reasons.append('Clip-Import meldete Fehler; lokale Dateien prüfen')
    h=result.get('highlights')
    if h is None:
        reasons.append('Highlight-Sicherung nicht prüfbar')
    else:
        if h.get('remote_running') is None or h.get('remote_running'):
            reasons.append('Produktionsreservierung aktiv oder nicht prüfbar')
        if h.get('production_status') in ('error','claim_or_commit_uncertain'):
            reasons.append('Produktions-/Katalogabgleich nicht bestätigt')
        if h.get('local_pending') is None or h.get('incomplete') is None or h.get('spool_errors') is None:
            reasons.append('Highlight-Sicherung nicht prüfbar')
        elif h['local_pending'] or h['incomplete'] or h['spool_errors']:
            reasons.append(f"Highlight-Sicherung offen: {h['local_pending']} lokal, {h['incomplete']} unvollständig, {h['spool_errors']} Spoolfehler")
    return reasons



def _proc_stat(path):
    # comm can contain spaces, closing parentheses, or non-UTF8 bytes.
    raw=path.read_bytes()
    prefix, fields=raw.rsplit(b')',1)
    if b'(' not in prefix:
        raise ValueError('Invalid proc stat')
    fields=fields.split()
    if len(fields)<4 or len(fields[0])!=1:
        raise ValueError('Invalid proc stat')
    return fields[0],int(fields[2]),int(fields[3])  # state, pgrp, session


def _scan_groups(ids, root):
    counts={pid:[0,0] for pid in ids}  # live, dead
    uncertain=False
    try:
        _proc_stat(root/'self'/'stat')  # refuse to trust an inaccessible procfs
        entries=list(root.iterdir())
    except (OSError,ValueError):
        return counts,True
    for entry in entries:
        if not entry.name.isascii() or not entry.name.isdigit():
            continue
        try:
            state,group,session=_proc_stat(entry/'stat')
        except (FileNotFoundError,ProcessLookupError):
            continue  # process disappeared during enumeration
        except (OSError,ValueError,IndexError):
            uncertain=True
            continue
        # All production workers are launched with start_new_session=True.
        # Include children that changed process group within that session.
        for pid in ids.intersection((group,session)):
            counts[pid][1 if state in (b'Z',b'X',b'x') else 0]+=1
    return counts,uncertain


def group_statuses(ids, root=None, probe=None):
    """Two procfs observations; never signal or dismiss live/unknown groups."""
    ids=set(ids)
    if not ids: return {}
    root=Path('/proc') if root is None else Path(root)
    if probe is None: probe=getattr(os,'killpg',None)
    a,bad_a=_scan_groups(ids,root)
    b,bad_b=_scan_groups(ids,root)
    result={}
    for pid in ids:
        if a[pid][0] or b[pid][0]:
            result[pid]='live'
            continue
        if bad_a or bad_b or probe is None:
            result[pid]='unknown'
            continue
        try:
            probe(pid,0)
        except ProcessLookupError:
            # No original group remains; a session member still counts above.
            result[pid]='gone'
        except (OSError,ValueError,AttributeError):
            result[pid]='unknown'
        else:
            # A positive killpg(0) alone cannot distinguish zombies from live tasks.
            result[pid]='zombie_only' if a[pid][1] and b[pid][1] else 'unknown'
    return result


class Maintenance:
    def __init__(self,db_path, enabled=True):
        self.db_path=db_path; self.enabled=enabled; self.paused=None if enabled else False
        self.production=False; self.ready=False; self.blocked=enabled; self.error=None; self.groups=set(); self.imports_failed=False
        self.last_remote_try=0.; self.next_ready_try=0.
        self.orphan_groups=set(); self.group_checks={}; self.zombie_groups_cleared=0
        self.local_stopped=False; self.recovery_key=None; self.next_recovery_try=0.
        self.safety_reason=None
        if enabled:
            # Never reuse a previous process's ready indicator.
            self.publish(['Wartungszustand wird geladen'])

    def publish(self,reasons):
        try: write_file(path(self.db_path,'state'),dict(at=time.time(),paused=self.paused,production=self.production,ready=self.ready,blocked=self.blocked,reasons=reasons,error=self.error,live_groups=sum(v=='live' for v in self.group_checks.values()),unknown_groups=sum(v=='unknown' for v in self.group_checks.values()),zombie_groups_cleared=self.zombie_groups_cleared,local_stopped=self.local_stopped,recovery_key=self.recovery_key,safety_reason=self.safety_reason))
        except OSError: pass

    def remember(self, supervisor):
        active={proc.pid for proc,_ in supervisor.active.values()
                if isinstance(getattr(proc,'pid',None),int) and proc.pid>1}
        self.groups.update(active)
        inactive=self.groups-active
        inspected=group_statuses(inactive)
        cleared={pid for pid,status in inspected.items() if status in ('gone','zombie_only')}
        zombies=sum(status=='zombie_only' for status in inspected.values())
        if zombies:
            self.zombie_groups_cleared+=zombies
            print('MAINTENANCE: NONRUNNING ZOMBIE GROUPS',zombies,flush=True)
        self.groups.difference_update(cleared)
        self.orphan_groups=self.groups-active
        self.group_checks={pid:status for pid,status in inspected.items() if pid not in cleared}
        # Never launch a fresh worker while a previous session is still live or unknown.
        if self.orphan_groups:
            supervisor.maintenance_blocked=True

    def before(self,supervisor,recovery):
        if not self.enabled: return
        self.remember(supervisor)
        req=read_file(path(self.db_path,'request'))
        action=req.get('action')

        # Also accept pause while production or recovery is active. The safety
        # intent wins over a pending resume/produce request and survives retries.
        if action=='pause':
            request_maintenance(self.db_path,'Bediener: Wartung angefordert')
        if pending_stop(self.db_path):
            self.blocked=True; self.ready=False
            supervisor.maintenance_blocked=True
            self.safety_reason=read_file(path(self.db_path,'safety')).get('reason','Wartung angefordert')
            if time.monotonic()-self.last_remote_try>=5:
                self.last_remote_try=time.monotonic()
                try:
                    remote([(SCHEMA,()),(INIT,(time.time(),)),(MODE_SCHEMA,()),(MODE_INIT,())])
                    states=remote([(MODE_OFF,()),(SET,(1,time.time())),(READ,()),(MODE_READ,())])
                    if scalar(states[0]) or not scalar(states[1]) or not scalar(states[2]) or scalar(states[3]):
                        raise ValueError('Pause not confirmed')
                    self.paused=True; self.production=False; self.error=None
                    self.next_ready_try=0.
                    # Discard stale ordinary commands; safety has precedence.
                    path(self.db_path,'request').unlink(missing_ok=True)
                    path(self.db_path,'safety').unlink(missing_ok=True)
                    print('MAINTENANCE: SAFE PAUSE CONFIRMED',flush=True)
                except Exception as exc:
                    self.error=type(exc).__name__
            return
        if action=='recover_highlight':
            self.ready=False; self.blocked=True
            supervisor.maintenance_blocked=True
            try:
                if (self.paused is not True or self.production or recovery
                    or supervisor.active or self.groups or supervisor.archive_busy
                    or req.get('confirmed')!='yes'):
                    raise ValueError('Recovery not eligible')
                row=legacy_claim()
                if row is None or not hmac.compare_digest(claim_key(row),str(req.get('key',''))):
                    raise ValueError('Reservation changed')
                from highlight_archive import row_values
                hid,owner,attempt=row
                rows=row_values(remote([(LEGACY_RELEASE,(int(time.time()),hid,owner,attempt))])[0])
                if rows!=[('failed' if attempt==3 else 'retry',)]:
                    raise ValueError('Recovery not confirmed')
                self.error=None; self.next_ready_try=0.
                print('MAINTENANCE: LEGACY RESERVATION RECOVERED',hid[:12],flush=True)
            except Exception as exc:
                # The remote READY statement still guards the reservation.
                # A lost response must not permanently poison maintenance.
                self.error=None
                print('MAINTENANCE: LEGACY RECOVERY NOT CONFIRMED',type(exc).__name__,flush=True)
            finally:
                self.recovery_key=None
                path(self.db_path,'request').unlink(missing_ok=True)
            return
        if action == 'discard_spool_errors':
            self.ready = False
            self.blocked = True
            try:
                if (
                    self.paused is not True
                    or self.production
                    or recovery
                    or not supervisor.execute
                    or supervisor.active
                    or self.groups
                    or self.orphan_groups
                    or supervisor.archive_busy
                ):
                    raise ValueError("Cleanup not eligible")

                if req.get('confirmed') != 'yes':
                    raise ValueError("Confirmation required")

                rows = remote([
                    ("SELECT CASE WHEN "
                     "EXISTS(SELECT 1 FROM maintenance_v1 "
                     "WHERE id=1 AND paused=1) "
                     "AND EXISTS(SELECT 1 FROM production_mode_v1 "
                     "WHERE id=1 AND enabled=0) "
                     "AND NOT EXISTS(SELECT 1 FROM clip_jobs "
                     "WHERE status IN ('queued','running')) "
                     "AND NOT EXISTS(SELECT 1 FROM "
                     "highlight_attempts_v1 WHERE state='running') "
                     "THEN 1 ELSE 0 END", ())
                ])

                if not scalar(rows[0]):
                    raise ValueError("Remote cleanup blocked")

                from highlight_archive import discard_spool_errors
                deleted = discard_spool_errors(self.db_path)

                print("MAINTENANCE: SPOOL CLEANUP",
                      deleted, flush=True)

                self.error = None
                self.next_ready_try = 0.

            except Exception as exc:
                self.error = type(exc).__name__
                print("MAINTENANCE: SPOOL CLEANUP FAILED",
                      self.error, flush=True)
            finally:
                path(self.db_path, 'request').unlink(
                    missing_ok=True
                )

        if self.paused is None or action in ('pause','resume','produce','stop_production'):
            if time.monotonic()-self.last_remote_try>=5:
                self.last_remote_try=time.monotonic()
                try:
                    if self.paused is None:
                        states=remote([(SCHEMA,()),(INIT,(time.time(),)),(MODE_SCHEMA,()),(MODE_INIT,()),(READ,()),(MODE_READ,())])
                        self.production=scalar(states[-1])
                        self.paused=scalar(states[-2])
                        # Startup: a durable reservation without this instance's
                        # archive thread is uncertain. Block before starting work.
                        from highlight_archive import row_values
                        running=row_values(remote([("SELECT COUNT(*) FROM highlight_attempts_v1 WHERE state='running'",())])[0])
                        if running!=[(0,)] and not supervisor.archive_busy:
                            request_maintenance(self.db_path,'Ungeklärte Produktionsreservierung beim Start')
                            self.blocked=True; self.ready=False; supervisor.maintenance_blocked=True
                            return
                    if action in ('produce','stop_production'):
                        if action=='produce':
                            if recovery or not supervisor.execute or self.paused is not True or supervisor.active or self.orphan_groups or supervisor.archive_busy or not (self.ready or self.production):
                                raise ValueError('Production not eligible')
                            self.production=scalar(remote([(MODE_ON,())])[0])
                            self.safety_reason=None
                        else:
                            self.production=scalar(remote([(MODE_OFF,())])[0])
                        path(self.db_path,'request').unlink(missing_ok=True)
                        self.ready=False; self.next_ready_try=0.
                    if action in ('pause','resume'):
                        if self.production: raise ValueError('Stop production first')
                        if action=='resume' and (recovery or not supervisor.execute or self.paused is not True or self.safety_reason and not self.ready):
                            # Never clear a separate recovery or execution safety gate.
                            if self.paused is False and not recovery and supervisor.execute:
                                pass  # idempotent retry after a confirmed write
                            else:
                                raise ValueError('Resume not eligible')
                        else:
                            desired=action=='pause'
                            if scalar(remote([(SET,(int(desired),time.time()))])[0])!=desired:
                                raise ValueError('State mismatch')
                            self.paused=desired
                        path(self.db_path,'request').unlink(missing_ok=True)
                        self.ready=False; self.next_ready_try=0.
                    self.error=None
                except Exception as exc:
                    self.error=type(exc).__name__
                    self.ready=False
                    if action is None:
                        self.paused=None  # retry the entire startup read
                    # An uncertain write must never cause a new launch.
                    self.blocked=True
        self.blocked=bool(self.paused is not False or self.error or path(self.db_path,'request').exists() or pending_stop(self.db_path) or self.orphan_groups)
        supervisor.maintenance_blocked=self.blocked

    def after(self,db,supervisor,archive_busy,result,diagnostics,recovery):
        if not self.enabled: return
        self.remember(supervisor)
        if self.orphan_groups: self.blocked=True
        imports=result.get('supervisor',{}).get('imports',[])
        if isinstance(imports,list) and any(x.get('errors',0) or x.get('reason')=='file limit exceeded' for x in imports if isinstance(x,dict)):
            self.imports_failed=True
        self.local_stopped=not bool(supervisor.active or self.groups or archive_busy)
        h=result.get('highlights') or {}
        if ((self.production or self.paused is False)
            and not archive_busy and h.get('remote_running')):
            request_maintenance(self.db_path,'Produktionsreservierung ohne lokalen Arbeitsauftrag')
        if pending_stop(self.db_path):
            self.blocked=True; self.ready=False
            supervisor.maintenance_blocked=True
            self.safety_reason=read_file(path(self.db_path,'safety')).get('reason','Wartung angefordert')
        reasons=[]
        if pending_stop(self.db_path):
            reasons.append('Sicherheitswartung aktiv – neue lokale Aufträge gesperrt; Cloud-Bestätigung offen')
        elif self.production:
            self.ready=False
            reasons.append('Clip-Produktion aktiv – Aufnahmen und Deployment gesperrt')
        elif self.blocked:
            if self.paused is not True or self.error or path(self.db_path,'request').exists():
                if self.paused is not False or self.error or path(self.db_path,'request').exists():
                    reasons.append('Wartungszustand noch nicht bestätigt')
            else:
                try: reasons=local_blockers(db,supervisor.active,self.groups,archive_busy,result,diagnostics,recovery,self.imports_failed)
                except (sqlite3.Error,ValueError,TypeError): reasons=['Sicherheitsprüfung nicht verfügbar']
                if not reasons and not self.ready:
                    if time.monotonic()>=self.next_ready_try:
                        self.next_ready_try=time.monotonic()+10
                        try: self.ready=scalar(remote([(READY,(time.time(),))])[0])
                        except Exception: self.ready=False
                    if not self.ready: reasons.append('Cloud-Freigabe noch nicht bestätigt')
            if self.orphan_groups:
                live=sum(v=='live' for v in self.group_checks.values())
                unknown=sum(v=='unknown' for v in self.group_checks.values())
                reasons.append(f'Alte Prozessgruppen: {live} aktiv, {unknown} nicht sicher prüfbar')
            if reasons: self.ready=False
        else: self.ready=False
        # Expose an exact reservation fingerprint only after local quiescence.
        # This is not permission to assume a remote worker is dead.
        if (self.paused is True and not self.production and self.local_stopped
            and not recovery and h.get('remote_running')==1
            and not pending_stop(self.db_path)):
            if time.monotonic()>=self.next_recovery_try:
                self.next_recovery_try=time.monotonic()+30
                try:
                    row=legacy_claim()
                    self.recovery_key=claim_key(row) if row else None
                except Exception:
                    self.recovery_key=None
        else:
            self.recovery_key=None; self.next_recovery_try=0.
        if self.safety_reason and self.blocked:
            reasons.insert(0,self.safety_reason)
        if self.paused is False and not self.blocked:
            self.safety_reason=None
        self.publish(reasons)
        result['maintenance']={'paused':self.paused,'production':self.production,'ready':self.ready,'blocked':self.blocked,'reasons':reasons}


def state(db,monitor):
    s=read_file(path(db,'state'))
    try: fresh=0<=time.time()-float(s['at'])<=45
    except (KeyError,ValueError,TypeError): fresh=False
    pending=path(db,'request').exists() or pending_stop(db)
    if not fresh or monitor.get('phase')!='running':
        return dict(paused=None,ready=False,blocked=True,pending=pending,reasons=['Keine aktuelle Wartungsrückmeldung; keine Deployment-Freigabe'])
    if pending_stop(db):
        s.update(ready=False,blocked=True)

    s['pending']=pending
    if pending or monitor.get('unresolved'):
        s['ready']=False
    return s


def form(db,monitor,csrf):
    s=state(db,monitor)
    if s.get('pending'): title='Wartungsanforderung wird verarbeitet'
    elif s.get('production'): title='Clip-Produktion – Aufnahmen gesperrt'
    elif s.get('ready'): title='Wartungsbereit – Deployment möglich'
    elif s.get('paused') is True and s.get('local_stopped'): title='Wartungsmodus aktiv – Cloud-Freigabe offen'
    elif s.get('paused') is True: title='Wartungsmodus aktiv – laufende Arbeit wird abgeschlossen'
    elif monitor.get('unresolved'): title='Auftragswiederherstellung erforderlich – Wartung gesperrt'
    elif s.get('paused') is False and not s.get('blocked') and monitor.get('recording')=='enabled': title='Normalbetrieb'
    else: title='Wartungszustand wird geprüft'
    out='<section style="margin-bottom:12px"><h2>Systemwartung</h2><p><strong>'+escape(title)+'</strong></p>'
    for reason in s.get('reasons',[]): out+='<p class="note">'+escape(str(reason))+'</p>'
    if s.get('zombie_groups_cleared'):
        out+='<p class="note">Beendete Zombie-Gruppen erkannt: '+escape(str(s['zombie_groups_cleared']))+'</p>'
    if not s.get('ready') and not pending_stop(db) and (s.get('production') or s.get('paused') is None or s.get('pending') or monitor.get('unresolved')):
        out+='<form method="post" action="/maintenance"><input type="hidden" name="action" value="pause"><input type="hidden" name="csrf" value="'+escape(csrf,quote=True)+'"><button type="submit">Sicherheitswartung anfordern</button></form>'
    if monitor.get('unresolved'):
        out+='<p class="note">Wartung kann angefordert werden; Freigabe erst nach sicherer Auftragswiederherstellung.</p>'
    if s.get('recovery_key') and not s.get('pending') and not monitor.get('unresolved'):
        out+='<form method="post" action="/maintenance"><input type="hidden" name="action" value="recover_highlight"><input type="hidden" name="csrf" value="'+escape(csrf,quote=True)+'"><input type="hidden" name="key" value="'+escape(s['recovery_key'],quote=True)+'"><p>Alte Clip-Reservierung ohne bestätigtes Ergebnis.</p><p><label><input type="checkbox" name="confirmed" value="yes" required> Ich habe überprüft, dass alle früheren Instanzen und eventuell verwaisten Produktionsprozesse beendet sind, keine externen Worker laufen und kein Deployment aktiv ist.</label></p><button>Alte Reservierung wiederherstellen</button></form>'

    if s.get('ready'): out+='<p>Neue Aufnahmen gesperrt. Vor dem Deployment diesen Status prüfen. Nach dem Update den Betrieb erst freigeben, wenn die alte Instanz beendet ist.</p>'
    if not s.get('pending') and not monitor.get('unresolved') and monitor.get('phase')=='running' and (s.get('production') or s.get('ready')):
        action='stop_production' if s.get('production') else 'produce'
        label='Clip-Produktion stoppen' if s.get('production') else 'Clip-Produktion starten'
        out+='<form method="post" action="/maintenance"><input type="hidden" name="action" value="'+action+'"><input type="hidden" name="csrf" value="'+escape(csrf,quote=True)+'"><button>'+label+'</button></form>'
    if not s.get('production') and not s.get('pending') and s.get('paused') is not None and not monitor.get('unresolved') and monitor.get('phase')=='running':
        action='resume' if s['paused'] else 'pause'
        if action=='pause' or s.get('ready'):
            label='Betrieb wieder freigeben' if action=='resume' else 'Wartung vorbereiten'
            out+='<form method="post" action="/maintenance"><input type="hidden" name="action" value="'+action+'"><input type="hidden" name="csrf" value="'+escape(csrf,quote=True)+'">'
            if action=='resume': out+='<p><label><input type="checkbox" name="confirmed" value="yes" required> Keine alte Instanz nimmt mehr auf; kein Deployment läuft.</label></p>'
            out+='<button type="submit">'+label+'</button></form>'
        elif s.get('paused') and not s.get('safety_reason'):
            out+='<form method="post" action="/maintenance"><input type="hidden" name="action" value="resume"><input type="hidden" name="csrf" value="'+escape(csrf,quote=True)+'"><p><label><input type="checkbox" name="confirmed" value="yes" required> Wartung abbrechen; kein Deployment läuft.</label></p><button>Wartung abbrechen</button></form>'
    if (
        s.get('paused') is True
        and not s.get('production')
        and not s.get('pending')
        and not monitor.get('unresolved')
        and monitor.get('phase') == 'running'
    ):
        from highlight_archive import snapshot
        h = snapshot(db)
        errors = h.get('spool_errors')

        if (
            isinstance(errors, int)
            and errors > 0
            and h.get('local_pending') == 0
            and h.get('incomplete') == 0
            and h.get('remote_running') == 0
        ):
            out += (
                '<form method="post" action="/maintenance">'
                '<input type="hidden" name="action" '
                'value="discard_spool_errors">'
                '<input type="hidden" name="csrf" value="'
                + escape(csrf, quote=True) + '">'
                '<p><strong>' + str(errors)
                + ' lokale Spoolfehler</strong></p>'
                '<p><label><input type="checkbox" '
                'name="confirmed" value="yes" required> '
                'Ich akzeptiere den Verlust der fehlerhaften '
                'lokalen Dateien. Gesicherte Highlights bleiben '
                'erhalten.</label></p>'
                '<button type="submit">'
                'Spoolfehler ignorieren und löschen'
                '</button></form>'
            )

    return (out+'</section>').encode('utf-8')


def handle(handler,db,monitor_reader,csrf):
    host=os.environ.get('RENDER_EXTERNAL_HOSTNAME')
    if not host or handler.headers.get('Origin')!='https://'+host: return handler.respond(403,b'Invalid origin')
    if handler.headers.get('Transfer-Encoding') or handler.headers.get('Content-Type','').split(';',1)[0].strip().lower()!='application/x-www-form-urlencoded': return handler.respond(400,b'Invalid request')
    try:
        size=int(handler.headers.get('Content-Length','0'))
        if not 1<=size<=2048: raise ValueError()
        handler.connection.settimeout(15); raw=handler.rfile.read(size)
        if len(raw)!=size: raise ValueError()
        fields=parse_qs(raw.decode('utf-8'),strict_parsing=True,max_num_fields=4,keep_blank_values=True)
        if any(len(v)!=1 for v in fields.values()) or set(fields)-{'action','csrf','confirmed','key'}: raise ValueError()
        action=fields['action'][0]
        if action not in ('pause','resume','produce','stop_production','discard_spool_errors','recover_highlight'): raise ValueError()
        if not hmac.compare_digest(fields['csrf'][0].encode(),csrf.encode()): return handler.respond(403,b'Invalid token')
        if action in ('resume','discard_spool_errors','recover_highlight') and fields.get('confirmed')!=['yes']: return handler.respond(403,b'Confirmation required')
    except (KeyError,ValueError,UnicodeError,OSError): return handler.respond(400,b'Invalid request')
    monitor=monitor_reader(); s=state(db,monitor)
    if action=='pause':
        try: request_maintenance(db,'Bediener: Wartung angefordert')
        except OSError: return handler.respond(503,b'Request unavailable')
        handler.send_response(303); handler.send_header('Location','/'); handler.send_header('Content-Length','0'); handler.send_header('Cache-Control','no-store'); handler.end_headers()
        return
    if monitor.get('unresolved') or monitor.get('phase')!='running' or s.get('pending') or not (
        (action=='recover_highlight' and s.get('recovery_key') and s.get('local_stopped')
         and s.get('paused') is True and not s.get('production')
         and hmac.compare_digest(str(s['recovery_key']),fields.get('key',[''])[0])) or
        (action=='discard_spool_errors'
         and s.get('paused') is True
         and not s.get('production')) or
        (action=='produce' and s.get('ready') and not s.get('production')) or
        (action=='stop_production' and s.get('production')) or
        (action=='resume' and not s.get('production') and s.get('paused') is True and (s.get('ready') or not s.get('safety_reason')))):
        return handler.respond(409,b'State changed; reload dashboard')
    try: write_file(path(db,'request'),dict(action=action,at=time.time(),confirmed=fields.get('confirmed',[''])[0],key=fields.get('key',[''])[0]),exclusive=True)
    except FileExistsError: return handler.respond(409,b'Request already pending')
    except OSError: return handler.respond(503,b'Request unavailable')
    handler.send_response(303); handler.send_header('Location','/'); handler.send_header('Content-Length','0'); handler.send_header('Cache-Control','no-store'); handler.end_headers()
