"""Independent, single-window renderer. Outputs stay in a private staging directory.
No network, publication or queue-state changes. Cloud invocation uses the existing RAM profile.
"""
import argparse
import json
import math
import time
from pathlib import Path
from streamclipper.live import highlight_queue as queue


_production_started = time.monotonic()


def production_stage(stage):
    elapsed = time.monotonic() - _production_started
    print(f'PRODUCTION STAGE: {stage} elapsed={elapsed:.1f}s', flush=True)


def validate_window(m):
    def number(x):
        return type(x) in (float,int) and math.isfinite(x)
    t0,t1=m['t0'],m['t1']; c=m['clip']
    if not number(t0) or not number(t1) or not 0<=t0<t1 or t1-t0>120:
        raise ValueError('Unsupported window duration')
    if not isinstance(c,dict) or not all(number(c.get(k)) for k in ('start','end','peak','score')):
        raise ValueError('Invalid moment')
    tolerance = 0.05
    if t0-tolerance <= c['start'] < t0:
        c['start'] = t0
    if t1 < c['end'] <= t1+tolerance:
        c['end'] = t1
    if not t0<=c['start']<=c['peak']<=c['end']<=t1:
        raise ValueError(
            f"Moment outside window: t0={t0:.6f} start={c['start']:.6f} "
            f"peak={c['peak']:.6f} end={c['end']:.6f} t1={t1:.6f}"
        )
    segs=c.get('segments')
    if not isinstance(segs,list) or not 1<=len(segs)<=128:
        raise ValueError('Invalid segments')
    for s in segs:
        if isinstance(s, dict):
            if number(s.get('src_s')) and t0-tolerance <= s['src_s'] < t0:
                s['src_s'] = t0
            if number(s.get('src_e')) and t1 < s['src_e'] <= t1+tolerance:
                s['src_e'] = t1
        if not isinstance(s,dict) or not all(number(s.get(k)) for k in ('src_s','src_e')) or not t0<=s['src_s']<s['src_e']<=t1:
            raise ValueError('Segment outside window')
    if not isinstance(c.get('hook_headline'),str) or len(c['hook_headline'])>2048:
        raise ValueError('Invalid headline')
    if not isinstance(m.get('options'),dict): raise ValueError('Invalid options')
    return c,t0,t1


def pilot_options(saved):
    # Reconstruct the existing supervisor's default profile rather than following
    # arbitrary persisted file paths, presets or external model/LLM options.
    from types import SimpleNamespace
    from streamclipper.options import resolve_options
    opts=resolve_options(SimpleNamespace(ratio='9:16'),{})
    if opts['hook_mode']=='uncut-16x9-stack' and opts['layout']=='split': opts['layout']='uncut-stack'
    opts.update(timeline_min=61.0,timeline_limit=90.0)
    if queue.canonical(saved)!=queue.canonical(opts):
        raise ValueError('Archived production profile differs from supported pilot')
    return opts



def words_in_clip(c):
    return [
        (w["s"], w["w"].strip().lower())
        for w in c.get("words") or []
        if isinstance(w, dict)
        and type(w.get("s")) in (int, float)
        and math.isfinite(w["s"])
        and isinstance(w.get("w"), str) and w["w"].strip()
        and c["start"] <= w["s"] < c["end"]
    ]


def editorial_check(c):
    import re

    words = words_in_clip(c)

    if len(words) < 8:
        return "REVIEW_AUDIO"

    def near(t, lo, hi):
        return " ".join(re.findall(
            r"\w+",
            " ".join(
                w for ts, w in words
                if lo <= ts-t <= hi
            )
        ))

    setup = (
        r"\b(wenn|letzte[rsn]?|nur noch|passt auf|"
        r"wartet|gleich|versuch\w*|schaff\w*|"
        r"auf einmal|plötzlich|dachte)\b"
    )

    payoff = (
        r"\b(gewonnen|geschafft|getroffen|"
        r"verloren|gestorben|daneben|rekt|"
        r"besiegt|clutch|tor|rausgeflogen|"
        r"umgefallen|explodiert|rekord|"
        r"gekillt|erwischt)\b"
    )

    reaction = (
        r"\b(niemals|unfassbar|unglaublich|"
        r"oh mein gott|wie bitte|was war das|"
        r"nicht dein ernst|ich kann nicht mehr|"
        r"wie geil|nein nein|keine chance)\b"
    )

    for t, _ in words:
        if abs(t-c["peak"]) > 15:
            continue

        hypothese = r"\b(?:hätt|wär|würd)(?:e|en|est|st|et|t)?\b"
        if re.search(hypothese, near(t, -3, 0)):
            continue
        if re.match(hypothese, near(t, 0.01, 1.5)):
            continue
        if not re.search(payoff, near(t, 0, 0)):
            continue

        if re.search(
            r"\b(nicht|kein|nie|hätte|würde)\b",
            near(t, -1.5, 0)
        ):
            continue

        if (
            re.search(setup, near(t, -18, -0.01))
            and re.search(reaction, near(t, 0.01, 8))
        ):
            return "PASS"

    intro = near(c["start"], 0, 22)

    if re.search(
        r"wie geht ?s euch|wie geht es euch|"
        r"was geht ab|willkommen zurück",
        intro
    ):
        return "INTRO"

    return "REVIEW_CONTEXT"


def produce(entry, out, *, make=None, render=None, options=None, assets=None, shift=None, scope=None, internal_review=False):
    """Use the same plan/render/gate as the original live worker; never register a clip here."""
    from contextlib import nullcontext
    production_stage('VALIDATE_SOURCE')
    m,_,video=queue.load(entry); c,t0,t1=validate_window(m)
    if options is None: options=pilot_options
    production_stage('LOAD_PROFILE')
    opts=options(m['options'])

    import os, sys, subprocess
    model = os.getenv("ASR_MODEL_DIR")
    if make is None and not internal_review and len(words_in_clip(c)) < 8:
        if not model or not (Path(model) / "model.bin").is_file():
            production_stage("ASR_MODEL_MISSING")
            raise SystemExit(45)
        production_stage("ASR_DE")
        script = """
import sys, json
from faster_whisper import WhisperModel

m = WhisperModel(
    sys.argv[1],
    device="cpu",
    compute_type="int8",
    cpu_threads=1,
    local_files_only=True
)

segments, _ = m.transcribe(
    sys.argv[2],
    language="de",
    beam_size=1,
    word_timestamps=True,
    condition_on_previous_text=False,
    vad_filter=False
)

print(json.dumps([
    dict(w=w.word.strip(), s=w.start, e=w.end)
    for seg in segments
    for w in seg.words or []
    if w.word.strip() and w.end > w.start
]))
"""
        try:
            from streamclipper.live.render_guard import (
                Guard, guarded_run, ProductionMemoryError
            )

            deadline = time.monotonic() + 300

            class ASRGuard(Guard):
                def check(self):
                    super().check()
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired("ASR", 300)

            guard = ASRGuard()

            try:
                result = guarded_run(
                    [sys.executable, "-c", script,
                     model, str(video)],
                    dict(capture_output=True),
                    guard
                )
                result.check_returncode()
                raw = result.stdout
            except ProductionMemoryError as exc:
                production_stage("ASR_MEMORY_LIMIT")
                raise SystemExit(45) from exc
            words = [
                dict(w, s=w["s"]+t0, e=w["e"]+t0)
                for w in json.loads(raw)
                if 0 <= w["s"] < t1-t0
            ]
            c = dict(c, words=words)
            production_stage(f"ASR_WORDS_{len(words)}")
        except (
            OSError, ValueError, TypeError, KeyError,
            subprocess.SubprocessError
        ) as exc:
            production_stage(
                "ASR_ERROR_" + type(exc).__name__.upper()
            )
            raise SystemExit(45) from exc

    verdict = "NOT_EVALUATED"
    if internal_review:
        production_stage("ASR_DEFERRED_INTERNAL_REVIEW")
    if make is None:
        production_stage(f"EDITORIAL_WORDS_{len(words_in_clip(c))}")
        verdict = editorial_check(c)
        production_stage("EDITORIAL_" + verdict)
        if verdict != "PASS" and not internal_review:
            raise SystemExit({
                "INTRO":42,
                "REVIEW_AUDIO":43,
                "REVIEW_CONTEXT":44
            }[verdict])
    if make is None:
        from streamclipper.commands import make_stream_clip as make
    if render is None:
        from streamclipper.gate import render_and_gate
        from streamclipper.live.render_guard import publish_render
        def render(plan,target): return publish_render(render_and_gate,plan,target)
    production_stage('LOAD_ASSETS')
    if assets is None:
        from streamclipper.env import ensure_bundled_assets, find_capcut_local
        assets=ensure_bundled_assets(find_capcut_local(),install=False)
    if shift is None:
        from streamclipper.live.engine import shift_clip as shift
    out=Path(out).resolve(); out.mkdir(mode=0o700,parents=True,exist_ok=False)
    name='HIGHLIGHT_'+Path(entry).name[:24]
    with scope if scope is not None else nullcontext():
        production_stage('BUILD_CLIP_PLAN')
        from streamclipper.story import CATEGORY_HOOKS, DEFAULT_HOOKS
        templates = {
            h.upper()
            for group in (DEFAULT_HOOKS, *CATEGORY_HOOKS.values())
            for h in group
        }
        if c.get('hook_headline', '').strip().upper() in templates:
            c = dict(c, hook_headline='')
            print('PRODUCTION: Generic hook removed', flush=True)
        plan=make(shift(c,-t0),0,name,video,'',t1-t0,out,opts,assets,{},no_draft=True,portable=False,llm='none')
        production_stage('CLIP_PLAN_READY')
        if plan.get('name')!=name: raise ValueError('Unexpected output identity')
        target=out/(name+'.mp4')
        production_stage('RENDER_AND_GATE')
        if render(plan,target) is not True: raise ValueError('Export gate rejected clip')
    production_stage('VERIFY_OUTPUT')
    gate=target.with_suffix('.gate.json'); timeline=target.with_suffix('.timeline.json')
    if any(p.is_symlink() or not p.is_file() for p in (target,gate,timeline)):
        raise ValueError('Missing staged output')
    if json.loads(gate.read_text(encoding='utf-8')).get('pass') is not True:
        raise ValueError('Gate evidence missing')
    receipt=dict(id=Path(entry).name,filename=target.name,sha256=queue.digest(target),size=target.stat().st_size)
    if internal_review:
        receipt['editorial_review'] = verdict
    if not 0<receipt['size']<=queue.MAX_BYTES: raise ValueError('Output outside archive limit')
    # The receipt is written last. No files are placed in the existing clip catalog scan.
    tmp=out/'receipt.tmp'; tmp.write_bytes(queue.canonical(receipt)); tmp.replace(out/'receipt.json')
    production_stage('OUTPUT_READY')
    return receipt


def main():
    p=argparse.ArgumentParser(description='Render one verified window into private staging')
    p.add_argument('entry'); p.add_argument('out'); p.add_argument('--internal-review',action='store_true'); args=p.parse_args()
    from streamclipper.util import render_low_memory_worker, isolate_children
    from streamclipper.live.render_guard import Guard, production_scope
    from streamclipper.live.production import ProductionSlot
    if not render_low_memory_worker(): raise SystemExit('Existing cloud production profile and dedicated session required')
    isolate_children(True)  # cloud profile keeps subprocesses in this worker's group
    guard=Guard(); guard.check()
    with ProductionSlot().acquire(0) as granted:
        if not granted: raise SystemExit('Production slot unavailable')
        produce(args.entry,args.out,scope=production_scope(guard),internal_review=args.internal_review)

def failure_detail(exc):
    import re
    import subprocess
    import traceback
    from streamclipper.live.render_guard import ProductionMemoryError
    from streamclipper.util import ToolError

    cause = exc.__cause__ or exc
    fields = [type(exc).__name__]

    if cause is not exc:
        fields.append("caused by " + type(cause).__name__)

    if isinstance(cause, ProductionMemoryError):
        fields.append(str(cause))
    elif isinstance(cause, subprocess.TimeoutExpired):
        fields.append(f"timeout={cause.timeout:g}s")
    elif isinstance(cause, OSError) and cause.errno is not None:
        fields.append(f"errno={cause.errno}")
    elif isinstance(cause, ValueError) and (
        str(cause) in ("Export gate rejected clip", "Unsupported window duration",
                       "Invalid moment", "Invalid segments", "Segment outside window",
                       "Invalid headline", "Invalid options")
        or str(cause).startswith("Moment outside window: t0=")
    ):
        fields.append(str(cause)[:240])
    elif isinstance(cause, ToolError):
        headline, _, stderr = str(cause).partition("\n")
        command = re.search(
            r"failed \((ffmpeg|ffprobe) exit code (-?\d+)\):?$",
            headline
        )
        if command:
            fields.append(f"{command[1]} exit={command[2]}")
            for reason in (
                "Cannot allocate memory",
                "Out of memory",
                "Resource temporarily unavailable",
                "No space left on device",
                "Permission denied",
                "Error while opening encoder",
                "Error reinitializing filters",
                "Conversion failed"
            ):
                if reason.lower() in stderr.lower():
                    fields.append(reason)
                    break

    frames = traceback.extract_tb(exc.__traceback__, limit=-2)
    if frames:
        frame = frames[-1]
        if len(frames) == 2 and frame.name == "run_cmd":
            frame = frames[0]
        fields.append(f"{Path(frame.filename).name}:{frame.lineno} in {frame.name}")

    return " | ".join(fields)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import traceback
        traceback.print_exc()
        print("WORKER_FAILURE: " + failure_detail(exc), flush=True)
        raise SystemExit(1) from None
