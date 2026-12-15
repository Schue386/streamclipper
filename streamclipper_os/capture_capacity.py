"""Passive capture capacity probe. Never reserves, starts, stops or authorizes a worker.
Measurements are instance totals, not per-process allocations. A positive estimate is
only a prerequisite for a future two-worker pilot, not an authorization.
"""
from collections import deque
from html import escape
import json
import math
from pathlib import Path
import time

MIB=1024**2
WINDOW=300.0
MAX_GAP=25.0
MIN_SAMPLES=13
RESERVE=180*MIB  # provisional extra capture allowance, not a measured second worker
RAW_MARGIN=32*MIB
WORKING_CEILING=400/512
CPU_MEAN_MAX=45.0
CPU_PEAK_MAX=80.0

LABELS={
    'paused':'Wartung, Wiederherstellung oder Aufnahme gesperrt',
    'not_one_worker':'Genau eine bestätigte Aufnahme erforderlich',
    'background_busy':'Archivierung oder Produktion aktiv',
    'storage_pressure':'Lokaler Speicher oder Highlight-Rückstau: Zusatzstart gesperrt',
    'guard_cooldown':'RAM-Schutz: Zusatzstart vorübergehend gesperrt',
    'metrics_missing':'RAM-/CPU-Messung fehlt oder ist veraltet',
    'progress_missing':'Aufnahmefortschritt fehlt oder ist veraltet',
    'render_active':'Clip-Produktion aktiv oder wartet',
    'capture_lag':'Erfassung oder Analyse bleibt zurück',
    'memory_pressure':'RAM-Reserve für zweite Aufnahme nicht ausreichend',
    'cpu_pressure':'CPU-Reserve für zweite Aufnahme nicht ausreichend',
    'oom_seen':'OOM-Ereignis seit Instanzstart',
    'collecting':'Stabile Messreihe wird aufgebaut (5 Minuten)',
    'estimate_positive':'Ressourcen-Vorprüfung positiv; Supervisor entscheidet',
    'unavailable':'Kapazitätsprüfung nicht verfügbar',
}


def number(v):
    return type(v) in (int,float) and math.isfinite(v) and v>=0


def fresh(v,now,age):
    return number(v) and -1 <= now-v <= age


def cache_path(db_path):
    return Path(str(db_path)+'.capacity-v1.json')


def read(db_path,now=None):
    now=time.time() if now is None else now
    try:
        with cache_path(db_path).open('rb') as f: raw=f.read(16385)
        if len(raw)>16384: return {}
        d=json.loads(raw)
        if isinstance(d,dict) and fresh(d.get('at'),now,35):return d
    except (OSError,ValueError,TypeError):pass
    return {}


class Probe:
    def __init__(self):
        self.key=None
        self.samples=deque(maxlen=400)

    def reset(self):
        self.key=None;self.samples.clear()

    def observe(self,*,now,key,active,blocked,busy,metrics,progress):
        m=metrics or {}; p=progress or {}
        out={'at':now,'pilot_worker_limit':2,'active':active,'second_worker_enabled':False,
             'sample_count':0,'observed_s':0,'reserve_bytes':RESERVE,'estimate_positive':False}
        def stop(reason):
            self.reset();out['reason']=reason;return out
        if blocked:return stop('paused')
        if busy:return stop('background_busy')
        if active!=1 or key is None:return stop('not_one_worker')
        fields=('current_bytes','working_bytes','limit_bytes','cpu_percent_quota','oom','oom_kill','cpu_quota')
        if m.get('stale') or not fresh(m.get('at'),now,15) or not all(number(m.get(k)) for k in fields):return stop('metrics_missing')
        raw,work,limit,cpu,oom,killed,quota=(m[k] for k in fields)
        if not 0<limit<=512*MIB or not 0<quota or work>raw:return stop('metrics_missing')
        if oom or killed:return stop('oom_seen')
        if not fresh(p.get('updated_at'),now,25) or p.get('phase')!='recording':return stop('progress_missing')
        if not fresh(p.get('last_segment_at'),now,30) or not fresh(p.get('last_analysis_at'),now,30):return stop('progress_missing')
        keys=('buffered_s','analyzed_s','segments','analyzed_segments','production_waiting','production_active','reconnects')
        if not all(number(p.get(k)) for k in keys):return stop('progress_missing')
        if p['production_active'] or p['production_waiting']:return stop('render_active')
        out.update(raw_bytes=raw,working_bytes=work,limit_bytes=limit,cpu_percent=cpu,
                   headroom_bytes=max(0,min(limit-RAW_MARGIN-raw,limit*WORKING_CEILING-work)))
        if raw+RESERVE>limit-RAW_MARGIN or work+RESERVE>limit*WORKING_CEILING:return stop('memory_pressure')
        captured,analyzed=p['buffered_s'],p['analyzed_s']
        segs,done=p['segments'],p['analyzed_segments']
        if analyzed>captured+2 or done>segs or segs-done>2 or captured-analyzed>25:return stop('capture_lag')
        sample=(m['at'],raw,work,cpu,captured,analyzed,segs,done,p['reconnects'])
        if self.key!=key:self.reset();self.key=key
        if self.samples:
            old=self.samples[-1]
            if sample[0]==old[0]:
                # Repeated read is not independent evidence; never extend its time span.
                sample=old
            elif not 0<sample[0]-old[0]<=MAX_GAP or any(sample[i]<old[i] for i in range(4,8)) or sample[8]!=old[8]:
                self.reset();self.key=key
        if not self.samples or sample[0]>self.samples[-1][0]:self.samples.append(sample)
        while len(self.samples)>1 and self.samples[1][0]<=sample[0]-WINDOW:self.samples.popleft()
        first=self.samples[0]; elapsed=sample[0]-first[0]
        out.update(sample_count=len(self.samples),observed_s=round(elapsed,1),
                   raw_peak_bytes=max(s[1] for s in self.samples),working_peak_bytes=max(s[2] for s in self.samples))
        if elapsed<WINDOW or len(self.samples)<MIN_SAMPLES:
            out['reason']='collecting';return out
        # Time-weighted CPU estimate. No optimistic interpolation over missing samples.
        cpu_mean=sum((b[0]-a[0])*max(a[3],b[3]) for a,b in zip(self.samples,list(self.samples)[1:]))/elapsed
        out['cpu_mean_percent']=round(cpu_mean,1)
        if cpu_mean>CPU_MEAN_MAX or cpu>CPU_PEAK_MAX:
            out['reason']='cpu_pressure'
            return out
        media=sample[4]-first[4]; analysis=sample[5]-first[5]
        out['capture_ratio']=round(media/elapsed,3);out['analysis_ratio']=round(analysis/media,3) if media>0 else 0
        if media<elapsed*.95 or media>elapsed*1.10 or analysis<media*.98 or sample[6]<=first[6] or sample[7]<=first[7]:return stop('capture_lag')
        out.update(reason='estimate_positive',estimate_positive=True)
        return out

    def tick(self,db,db_path,supervisor,diagnostics,maintenance,recovery_pending,busy):
        from resource_guard import read_metrics
        from control import enabled
        now=time.time();active=len(supervisor.active);key=None;progress={}
        blocked=bool(recovery_pending or maintenance.blocked or not supervisor.execute or not enabled(db))
        busy=bool(busy or maintenance.orphan_groups)
        guard=getattr(supervisor,'capture_guard',None)
        cooldown=guard.cooldown_remaining() if guard is not None else 0
        if active==1:
            jid=next(iter(supervisor.active))
            row=db.execute("SELECT attempts,status FROM clip_jobs WHERE id=?",(jid,)).fetchone()
            if row and row[1]=='running':
                key=(jid,row[0]);progress=diagnostics.current.get(f'{jid}:{row[0]}',{}) if diagnostics is not None else {}
        out=self.observe(now=now,key=key,active=active,blocked=blocked,busy=busy,
                         metrics=read_metrics(db_path),progress=progress)
        if cooldown:
            self.reset()
            out.update(reason='guard_cooldown' if not blocked else 'paused',
                       estimate_positive=False,observed_s=0,sample_count=0)
        if getattr(supervisor, 'local_storage_blocked', False) is True:
            self.reset()
            out.update(reason='paused' if blocked else 'storage_pressure',
                       estimate_positive=False,observed_s=0,sample_count=0)
        out['guard_cooldown_s']=cooldown
        path=cache_path(db_path);tmp=path.with_suffix('.tmp')
        tmp.write_text(json.dumps(out,allow_nan=False),encoding='utf-8');tmp.replace(path)
        return {'reason':out['reason'],'observed_s':out['observed_s'],'estimate_positive':out['estimate_positive'],'second_worker_enabled':False}


def form(db_path,state):
    d=read(db_path) if state.get('phase')=='running' else {}
    reason=d.get('reason','unavailable')
    if state.get('recording')!='enabled':reason='paused'
    def mb(k):return f'{d[k]/MIB:.1f} MiB' if number(d.get(k)) else '–'
    def percent(k):return f'{d[k]:.1f} %' if number(d.get(k)) else '–'
    observed=d.get('observed_s'); span=f'{int(observed)} / 300 Sek.' if number(observed) else '–'
    return ('<section><h2>Parallelaufnahme – Kapazitätsprüfung</h2>'
            '<p><b>'+escape(LABELS.get(reason,LABELS['unavailable']))+'</b></p>'
            '<p>Pilotbetrieb: maximal 2 Aufnahmen mit automatischer Ressourcenfreigabe.</p>'
            '<p>Aktive Aufnahmen: '+str(d.get('active',0) if d else '–')+' / 2</p>'
            '<p>Messfenster: '+span+' | Zusatzreserve (Schätzung): 180 MiB</p>'
            '<p>RAM-Schutz: '+(str(int(d['guard_cooldown_s']))+' Sek. Zusatzstart-Sperre' if number(d.get('guard_cooldown_s')) and d['guard_cooldown_s'] else 'Keine aktive RAM-Wiederanlaufsperre')+'</p>'
            '<p>RAM-Spitze im Messfenster: '+mb('raw_peak_bytes')+' | Arbeitssatz-Spitze: '+mb('working_peak_bytes')+'</p>'
            '<p>CPU-Stichprobenmittel (Anteil am Limit): '+percent('cpu_mean_percent')+' | Momentan: '+percent('cpu_percent')+'</p>'
            '<p>Vorprüfung, kein Nachweis für zwei gleichzeitig laufende Streams.</p></section>').encode('utf-8')
