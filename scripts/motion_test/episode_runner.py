"""Render a whole episode from its beats module: Kokoro narration laid on a timeline, one H.264 clip per shot
(cached by a digest of its timing, code and bases), word-synced captions, SFX and a music bed, the master,
then the QA report and contact sheet.

An episode script configures a Runner with its slug, its beats module (a dict BEATS: shot name -> Beat class,
and optional `shots(tl)` for cuts inside a beat) and runs it:

  runner = Runner(SLUG, beats_module, extra_code=[...])
  runner.main()            # --voice, --still T ..., --workers N, --no-qa

Outputs go to renders/sample/<slug>/ (git-ignored); narration to renders/voice/<slug>/.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
import wave
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).parent))

from pipeline import captions as C  # noqa: E402
from pipeline import overlays as O  # noqa: E402
from pipeline import repair  # noqa: E402
from pipeline import sfx  # noqa: E402

W, H, FPS = 1080, 1920, 30


def text_summary(drawn: list) -> dict:
    """One record per frame for QA: the smallest type drawn, and the text box that reaches furthest right/down."""
    small = min(drawn, key=lambda d: d['em'])
    out = dict(label=small['label'], em=small['em'])
    boxed = [d for d in drawn if 'box' in d]
    if boxed:
        left = min(d['box'][0] for d in boxed)
        far = max(boxed, key=lambda d: (d['box'][2] - 1080) + (d['box'][3] - 1440))      # the one nearest the right/bottom limits
        out['box'] = [left, min(d['box'][1] for d in boxed), far['box'][2], max(d['box'][3] for d in boxed)]
        out['box_label'] = far['label']
        # each text's own box, for the overlap checks, named by the episode's text it was drawn from (a slam stacked
        # on two lines is still its one on_screen_text)
        out['items'] = [d['box'] + [d.get('source') or d['label']] for d in boxed]
    return out
LEAD_IN, GAP, TAIL = 0.35, 0.25, 1.0
RIG_CODE = ['pipeline/rig/puppet.py', 'pipeline/rig/hands.py', 'pipeline/rig/props.py', 'pipeline/rig/actions.py',
            'pipeline/rig/skeleton.py', 'pipeline/overlays.py', 'pipeline/captions.py', 'scripts/motion_test/beat_base.py',
            'scripts/motion_test/episode_runner.py', 'pipeline/rig/inserts.py', 'pipeline/rig/graphics.py']


class Runner:
    def __init__(self, slug: str, beats, extra_code: list | None = None, voice: str = 'am_michael'):
        self.slug = slug
        self.beats_name = beats if isinstance(beats, str) else beats.__name__   # the beats module (imported lazily: workers pickle the Runner)
        self.episode_path = ROOT / 'episodes' / slug / 'episode.json'
        self.voice_dir = ROOT / 'renders/voice' / slug
        self.out = ROOT / 'renders/sample' / slug
        self.code = RIG_CODE + (extra_code or [])
        self.default_voice = voice
        self._bases_hash = None

    def __getstate__(self):
        # workers get a Runner without the composed beats (their classes are made at run time and cannot be
        # pickled); each worker composes them again from the script, which is deterministic
        state = dict(self.__dict__)
        state.pop('_composed', None)
        return state

    @property
    def free(self) -> bool:
        """The free version (written by the open-source models): the voice is checked before the render and the video
        is rendered again at most repair.RENDER_ROUNDS times; a paid episode keeps repair.MAX_ROUNDS renders."""
        from pipeline import scenecap
        try:
            return scenecap.free(json.loads(self.episode_path.read_text()))
        except (OSError, ValueError):
            return False

    @property
    def beats(self):
        """The beats module, or what `for_episode(slug)` composes from the script (compose_beats)."""
        import importlib
        mod = importlib.import_module(self.beats_name)
        if hasattr(mod, 'for_episode'):
            if getattr(self, '_composed', None) is None or self._composed.slug != self.slug:
                self._composed = mod.for_episode(self.slug, overrides=getattr(self, 'overrides', None))
            return self._composed
        return mod

    def library_summary(self) -> dict:
        """Beats built from the libraries alone versus hand-written code (docs/PLAN.md §7 G)."""
        beats = self.beats
        if hasattr(beats, 'library_summary'):
            return beats.library_summary()
        rep = getattr(beats, 'LIBRARY_REPORT', {})
        lib = sum(1 for r in rep.values() if not r.get('hand_written'))
        return dict(beats=len(rep), library_beats=lib, library_pct=round(100 * lib / len(rep)) if rep else 0, per_beat=rep)

    # ---- narration and the timeline --------------------------------------------------------------
    def voice_stale(self, voice: str, beat: str) -> bool:
        """True when the clip on disk was voiced from different words than the script has now. The clip is cached
        by its text: a sidecar .text holds the narration it was made from (older clips: their words.json)."""
        path = self.voice_dir / f'{voice}-{beat}.wav'
        if not path.exists():
            return False
        narration = self.voice_text(beat)
        side = path.with_suffix('.text')
        if side.exists():
            return side.read_text() != narration
        words_file = self.voice_dir / f'{voice}-{beat}.words.json'
        norm = lambda txt: [''.join(c for c in w.lower() if c.isalnum()) for w in txt.split()]
        heard = ' '.join(w.get('word', w.get('w', '')) if isinstance(w, dict) else str(w[0]) for w in json.loads(words_file.read_text())) \
            if words_file.exists() else ''
        same = [w for w in norm(heard) if w] == [w for w in norm(narration) if w]
        if same:
            side.write_text(narration)
        return not same

    def voice_text(self, beat: str) -> str:
        """What a take is voiced from: the narration, plus the speed when the self-repair slowed this beat down."""
        narration = next(b['narration'] for b in json.loads(self.episode_path.read_text())['beats'] if b['id'] == beat)
        speed = repair.hints_for(self.slug, beat).get('voice_speed')
        from pipeline import pronounce                 # a new or changed respelling of one of its words voices it again
        said = pronounce.stamp(narration)
        return narration + (f'\n[speed {speed}]' if speed else '') + (f'\n[say {said}]' if said else '')

    def voice_clip(self, voice: str, beat: str):
        path = self.voice_dir / f'{voice}-{beat}.wav'
        if self.voice_stale(voice, beat):                 # the line changed: archive the old take (never delete), voice again
            arch = self.voice_dir / 'archive' / time.strftime('%Y%m%d-%H%M%S')
            arch.mkdir(parents=True, exist_ok=True)
            for f in self.voice_dir.glob(f'{voice}-{beat}.*'):
                f.rename(arch / f.name)
            for f in (self.out / 'audio').glob(f'{voice}-{beat}-48k.wav'):
                f.rename(arch / f.name)
            print(f'{beat}: narration changed; old take archived in {arch.relative_to(ROOT)}', flush=True)
        if not path.exists():
            subprocess.run([str(ROOT / '.venvs/torch/bin/python'), str(ROOT / 'scripts/motion_test/voice.py'), self.slug,
                            str(self.voice_dir), voice, beat], check=True)
        with wave.open(str(path)) as f:
            sr = f.getframerate()
            a = np.frombuffer(f.readframes(f.getnframes()), np.int16).astype(np.float32) / 32768
        words = json.loads((self.voice_dir / f'{voice}-{beat}.words.json').read_text())
        side = path.with_suffix('.text')
        if not side.exists():
            side.write_text(self.voice_text(beat))
        return a, sr, words

    @staticmethod
    def speech_span(a: np.ndarray, sr: int):
        win = int(0.01 * sr)
        rms = np.sqrt(np.convolve(a * a, np.ones(win) / win, 'same'))
        idx = np.nonzero(rms > 0.01)[0]
        return idx[0] / sr, idx[-1] / sr

    def timeline(self, voice: str) -> dict:
        """Each beat's narration trimmed to its speech, laid end to end with a short breath between beats."""
        episode = json.loads(self.episode_path.read_text())
        beats, at = [], LEAD_IN
        for b in episode['beats']:
            a, sr, words = self.voice_clip(voice, b['id'])
            s, e = self.speech_span(a, sr)
            cut0, cut1 = max(0.0, s - 0.06), min(len(a) / sr, e + 0.10)
            offset = at - cut0
            aligned = C.align(b['narration'], words, offset)
            beats.append(dict(id=b['id'], text=b['narration'], start=at, end=at + (cut1 - cut0), clip=(cut0, cut1), sr=sr,
                              words=[(w.text, w.start) for w in aligned], aligned=aligned, on_screen=b.get('on_screen_text', ''),
                              motion=b.get('motion') or b.get('shot', {}).get('motion', [])))
            at += (cut1 - cut0) + GAP
        duration = beats[-1]['end'] + TAIL
        for i, b in enumerate(beats):                 # shots cut a beat before its first word
            b['shot_start'] = 0.0 if i == 0 else round(b['start'] - 0.10, 3)
        for i, b in enumerate(beats):
            b['shot_end'] = beats[i + 1]['shot_start'] if i + 1 < len(beats) else duration
        return dict(beats=beats, duration=duration, title=episode['title'], target=episode.get('target_length', 45))

    # ---- shots -------------------------------------------------------------------------------------
    def shots(self, tl: dict) -> list:
        """[(shot name, t0, t1)]: one shot per beat unless the beats module splits some (`shots(tl)`)."""
        if hasattr(self.beats, 'shots'):
            return self.beats.shots(tl)
        return [(b['id'], b['shot_start'], b['shot_end']) for b in tl['beats']]

    def make_scene(self, name: str, tl: dict, load_art: bool = True):
        beat_id = name.split('-')[0].rstrip('ab') if name not in {b['id'] for b in tl['beats']} else name
        beat = {x['id']: x for x in tl['beats']}[beat_id]
        t0, t1 = next((a, b) for n, a, b in self.shots(tl) if n == name)
        O.FIT = dict(repair.hints_for(self.slug, beat_id).get('fit') or {})   # the layout pass's fit for this beat
        return self.beats.BEATS[name](self.beats.word_times(beat['words']), t0, t1, load_art)

    def scene_sfx(self, name, tl):
        return self.make_scene(name, tl, load_art=False).events

    def bases_hash(self) -> str:
        """Content hash of the art libraries a shot draws from: bases, insert scenes and props."""
        if self._bases_hash is None:
            h = hashlib.sha256()
            for lib in ('bases', 'inserts', 'props'):
                for f in sorted((ROOT / 'styles/cozy' / lib).rglob('*')):
                    if f.is_file():
                        h.update(str(f.relative_to(ROOT)).encode())
                        h.update(f.read_bytes())
            self._bases_hash = h.hexdigest()
        return self._bases_hash

    def digest(self, name, t0, t1, lines) -> str:
        """A shot's cache key: its time span, the code that draws it, the art libraries, its captions and its beat's
        script entry (staging, visuals, on-screen text), so an edit to any of them re-renders only what it touches."""
        h = hashlib.sha256(f'{name}|{t0:.3f}|{t1:.3f}|{W}x{H}@{FPS}'.encode())
        for p in self.code:
            h.update((ROOT / p).read_bytes())
        h.update(self.bases_hash().encode())
        spec = next((b for b in json.loads(self.episode_path.read_text())['beats'] if b['id'] == name[:3]), None)
        h.update(json.dumps(spec, sort_keys=True).encode())
        hints = repair.hints_for(self.slug, name[:3])
        if hints:                                       # a self-repair re-renders only the beats it changed
            h.update(json.dumps(hints, sort_keys=True).encode())
        h.update(json.dumps([(l.text, round(l.start, 3), round(l.end, 3)) for l in lines]).encode())
        return h.hexdigest()[:16]

    def render_shot(self, args):
        """Render one shot's frames (with captions) to an H.264 clip. Runs in a worker process."""
        name, t0, t1, tl, lines, path = args
        scene = self.make_scene(name, tl)
        f0, f1 = round(t0 * FPS), round(t1 * FPS)
        tmp = path.with_suffix('.partial.mp4')
        cmd = ['ffmpeg', '-y', '-loglevel', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', f'{W}x{H}', '-r', str(FPS), '-i', '-',
               '-c:v', 'libx264', '-preset', 'medium', '-crf', '18', '-pix_fmt', 'yuv420p', str(tmp)]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        boxes, texts = [], []
        O.take_text_log()
        for i in range(f0, f1):
            t = i / FPS
            frame = scene.frame(t)
            drawn = O.take_text_log()
            line = C.at(lines, t)
            if line:                                    # captions keep off the host (scenes that composite one say where)
                boxes.append(dict(t=round(t, 3), **C.draw(frame, line, t, avoid=getattr(scene, 'host_hit', None),
                                                          keep_clear=[d['box'] for d in drawn if 'box' in d])))
            logged = [b for b in O.take_box_log() if b['kind'] == 'character']
            chars = [b['box'] for b in logged]
            host = [{k: b[k] for k in ('box', 'pop_in', 'crop_ok', 'in_frame', 'body_rgb') if k in b} for b in logged if b.get('host')]
            if drawn:
                texts.append(dict(t=round(t, 3), **text_summary(drawn), chars=chars, host=host))
            elif chars:                                 # character boxes on every frame (captions over a body are counted)
                texts.append(dict(t=round(t, 3), label='', em=999.0, chars=chars, host=host))
            proc.stdin.write(frame.convert('RGB').tobytes())
        proc.stdin.close()
        if proc.wait():
            raise RuntimeError(f'ffmpeg failed for {name}')
        tmp.replace(path)
        path.with_suffix('.captions.json').write_text(json.dumps(boxes))
        path.with_suffix('.text.json').write_text(json.dumps(texts))
        return name, f1 - f0

    def sample_shot(self, args):
        """The layout pass's look at one shot (pipeline/layout.py): its frames every layout.SAMPLE_EVERY, the texts
        drawn and the character boxes, as the render and QA see them. Runs in a worker process."""
        from pipeline import layout
        name, t0, t1, tl = args
        scene = self.make_scene(name, tl)
        found = []
        O.take_text_log()
        O.take_box_log()
        for i in range(round(t0 * FPS), round(t1 * FPS), layout.SAMPLE_EVERY):
            t = i / FPS
            scene.frame(t)
            drawn = O.take_text_log()
            chars = [b['box'] for b in O.take_box_log() if b['kind'] == 'character']
            found += layout.problems(name[:3], t, drawn, chars)
        return name, found

    def layout_pass(self, tl, plan, workers: int = 4) -> list:
        """Every label placed with the host's box and the safe area as hard limits before rendering (user
        2026-11-19): the shots are sampled, a text on a character or outside the safe area takes the next step of its
        ladder (shrink, wrap, move, drop), and the beats it touched are sampled again. Returns the log."""
        from pipeline import layout
        log, todo = [], list(plan)
        for rnd in range(layout.LAYOUT_ROUNDS):
            with ProcessPoolExecutor(max_workers=workers) as ex:
                got = list(ex.map(self.sample_shot, [(n, a, b, tl) for n, a, b in todo]))
            found = [p for _, ps in got for p in ps]
            if not found:
                break
            repairs = repair.load(self.slug)
            entries = layout.fixes(found, json.loads(self.episode_path.read_text()), repairs)
            for e in entries:
                e['round'] = rnd + 1
                print(f"  layout {e['beat']}: {e['cause']} -> {e['fix']}", flush=True)
            repairs.setdefault('log', []).extend(entries)
            repair.save(self.slug, repairs)
            log += entries
            self._composed = None                       # compose again with the new hints
            touched = {e['beat'] for e in entries if e['fix'] != 'nothing left to try'}
            todo = [x for x in plan if x[0][:3] in touched]
            if not todo:
                break
        return log

    # ---- audio -------------------------------------------------------------------------------------
    def voice_48k(self, voice, beat_id) -> np.ndarray:
        src = self.voice_dir / f'{voice}-{beat_id}.wav'
        dst = self.out / 'audio' / f'{voice}-{beat_id}-48k.wav'
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-i', str(src), '-ar', str(sfx.SR), '-ac', '1', str(dst)], check=True)
        with wave.open(str(dst)) as f:
            return np.frombuffer(f.readframes(f.getnframes()), np.int16).astype(np.float32) / 32768

    def shot_events(self, plan, tl) -> list:
        """Each shot's sounds, kept only while that shot is on screen: the two shots of a split beat both know the
        beat's cues, and a cue heard twice doubles in level (2026-11-08: a doubled whoosh on "leave" made the word
        "leaf" to the transcript). Identical cues at the same moment play once."""
        events, seen = [], set()
        for name, t0, t1 in plan:
            for at, snd, gain in self.scene_sfx(name, tl):
                key = (snd, round(at, 2))
                if t0 - 0.05 <= at < t1 and key not in seen:
                    seen.add(key)
                    events.append((at, snd, gain))
        import importlib
        cap = getattr(importlib.import_module(self.beats_name), 'MAX_SFX', None)     # compose_beats: at most 6 per video
        return sorted(events)[:cap] if cap else events

    MUX_BITRATES = ('192k', '256k', '320k')

    def mux(self, video: Path, audio: Path, final: Path, duration: float) -> str:
        """The video with its mastered audio as AAC. ffmpeg's AAC encoder can overshoot the peak on some mixes at
        192k (goosebumps, 2026-12-25: master -3.3 dBTP, the 192k AAC +1.6, the 256k -3.2), so on the free path the
        result is measured and encoded again at a higher bitrate while its true peak is over the QA ceiling.
        Returns the bitrate used."""
        rates = self.MUX_BITRATES if self.free else self.MUX_BITRATES[:1]
        for rate in rates:
            subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-i', str(video), '-i', str(audio), '-map', '0:v', '-map', '1:a',
                            '-c:v', 'copy', '-c:a', 'aac', '-b:a', rate, '-ar', '48000', '-ac', '2', '-t', f'{duration:.3f}',
                            '-movflags', '+faststart', str(final)], check=True)
            if rate == rates[-1] or sfx.loudness(final)['true_peak_dbtp'] <= -1.0:
                return rate
            print(f'audio peak over -1 dBTP at {rate}: encoding again', flush=True)
        return rates[-1]

    def build_audio(self, tl, voice, events, music: bool = False) -> Path:
        clips = []
        for b in tl['beats']:
            a = self.voice_48k(voice, b['id'])
            c0, c1 = b['clip']
            seg = a[int(c0 * sfx.SR):int(c1 * sfx.SR)].copy()
            ramp = int(0.01 * sfx.SR)
            seg[:ramp] *= np.linspace(0, 1, ramp)
            seg[-ramp:] *= np.linspace(1, 0, ramp)
            clips.append((b['start'], seg))
        mix = sfx.mix(tl['duration'], clips, events, music=music)
        raw = self.out / 'audio' / 'mix.wav'
        sfx.write_wav(raw, mix)
        mastered = self.out / 'audio' / 'master.wav'
        sfx.master(raw, mastered)
        return mastered

    # ---- main --------------------------------------------------------------------------------------
    def main(self, argv=None):
        ap = argparse.ArgumentParser()
        ap.add_argument('--voice', default=self.default_voice)
        ap.add_argument('--still', type=float, nargs='*')
        ap.add_argument('--workers', type=int, default=4)
        ap.add_argument('--music', action='store_true', help='add the soft music bed (off by default)')
        ap.add_argument('--no-qa', action='store_true')
        ap.add_argument('--no-repair', action='store_true', help='QA only: do not run the self-repair loop')
        ap.add_argument('--no-layout', action='store_true', help='skip the layout pass before the render')
        args = ap.parse_args(argv)
        rnd = getattr(self, '_repair_round', 0)
        if rnd == 0:
            self._repairs_done = []
        self.out.mkdir(parents=True, exist_ok=True)
        t_start = time.perf_counter()
        tl = self.timeline(args.voice)
        if rnd == 0 and args.still is None and not args.no_qa and not args.no_repair and self.free:
            tl = self.voice_check(tl, args.voice)
        lines = C.group([w for b in tl['beats'] for w in b['aligned']])
        plan = self.shots(tl)
        print(f"duration {tl['duration']:.2f}s, {len(plan)} shots, {len(lines)} caption lines", flush=True)
        if args.still is not None:
            for s in args.still:
                name, t0, t1 = next(p for p in plan if p[1] <= s < p[2])
                scene = self.make_scene(name, tl)
                O.take_text_log()
                frame = scene.frame(s)
                drawn = O.take_text_log()
                line = C.at(lines, s)
                if line:                                # placed as in the render: clear of the host and the texts
                    C.draw(frame, line, s, avoid=getattr(scene, 'host_hit', None),
                           keep_clear=[d['box'] for d in drawn if 'box' in d])
                path = self.out / f'still-{s:05.2f}.jpg'
                frame.convert('RGB').save(path, quality=90)
                small = text_summary(drawn) if drawn else None
                print(path, name, f"smallest text: {small['em']}px ({small['label']})" if small else '',
                      f"text box right {small['box'][2]} bottom {small['box'][3]} ({small['box_label']})" if small and 'box' in small else '')
            return
        if rnd == 0 and not getattr(args, 'no_layout', False):
            self._layout_log = self.layout_pass(tl, plan, args.workers)   # labels placed before anything renders
        clip_dir = self.out / 'shots'
        clip_dir.mkdir(exist_ok=True)
        jobs, clips = [], []
        for name, t0, t1 in plan:
            sub = [l for l in lines if l.end > t0 and l.start < t1]
            path = clip_dir / f'{name}-{self.digest(name, t0, t1, sub)}.mp4'
            clips.append(path)
            if not path.exists():
                jobs.append((name, t0, t1, tl, lines, path))
        print('cached:', len(plan) - len(jobs), 'to render:', [j[0] for j in jobs], flush=True)
        if jobs:
            with ProcessPoolExecutor(max_workers=args.workers) as ex:
                for name, n in ex.map(self.render_shot, sorted(jobs, key=lambda j: -(j[2] - j[1]))):
                    print(f'  {name}: {n} frames  {time.perf_counter() - t_start:.0f}s', flush=True)
        listing = self.out / 'shots.txt'
        listing.write_text(''.join(f"file '{p.resolve()}'\n" for p in clips))
        video = self.out / 'video.mp4'
        subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-f', 'concat', '-safe', '0', '-i', str(listing), '-c', 'copy', str(video)], check=True)
        events = self.shot_events(plan, tl)
        audio = self.build_audio(tl, args.voice, events, music=args.music)
        final = self.out / f'{self.slug}.mp4'
        self.mux(video, audio, final, tl['duration'])
        (self.out / f'{self.slug}.srt').write_text(C.srt(lines))
        caption_boxes, text_sizes = [], []
        for p in clips:
            caption_boxes += json.loads(p.with_suffix('.captions.json').read_text())
            text_sizes += json.loads(p.with_suffix('.text.json').read_text())
        from pipeline import qa
        layout = qa.layout_manifest(text_sizes, tl)            # the texts drawn per beat, as rendered (QA reads it)
        (self.out / qa.LAYOUT_FILE).write_text(json.dumps(layout, indent=1))
        (self.out / 'timeline.json').write_text(json.dumps(dict(
            title=tl['title'], voice=args.voice, duration=round(tl['duration'], 2), shots=[dict(name=n, start=a, end=b) for n, a, b in plan],
            beats=[dict(id=b['id'], start=round(b['start'], 3), end=round(b['end'], 3), words=b['words']) for b in tl['beats']],
            sfx=sorted([dict(t=round(t, 3), name=n, gain=g) for t, n, g in events], key=lambda e: e['t'])), indent=1))
        print(final, f"{tl['duration']:.2f}s", f'{time.perf_counter() - t_start:.0f}s', flush=True)
        if not args.no_qa:
            ep_data = json.loads(self.episode_path.read_text())
            shown = repair.repaired_episode_dict(ep_data, repair.load(self.slug))     # tidy and dropped labels as drawn
            report = qa.run(final, tl, lines, caption_boxes, self.out, plan, args.voice, text_sizes=text_sizes, layout=layout,
                            ledger=ROOT / 'episodes' / self.slug / 'ledger.json', library=self.library_summary(),
                            promised=qa.promised_texts(shown), episode=shown)
            print(json.dumps(report['summary'], indent=1))
            for w in report['continuity']['warnings']:
                print('  continuity (warning):', w)
            for x in report['placeholders']['beats']:
                print(f"  PLACEHOLDER {x['beat']}: {', '.join(x['placeholder'])} (repaint it with a note)")
            lib = report['library']
            print(f"library: {lib['library_beats']}/{lib['beats']} beats from the libraries alone = {lib['library_pct']}% (target {lib['target_pct']}%)")
            sub = report['subject']
            print(f"subject on screen: {sub['subject_beats']}/{sub['beats']} beats = {sub['subject_pct']}% "
                  f"({sub['subject_time_pct']}% of the time; target {sub['target_pct']}%)")
            ch, hk = report.get('character', {}), report.get('hook', {})
            if 'host_pct' in ch:
                print(f"character on screen: {ch['host_beats']}/{ch['beats']} beats = {ch['host_pct']}% ({ch['host_time_pct']}% of the time; "
                      f"target {ch['target_pct']}%)")
                print(f"hook: {hk['words']} words, host in frame 1 {hk['host_in_frame_one']}, answered in payoff "
                      f"{hk['answered_in_payoff']} {hk['shared_words']} -> {'pass' if hk['pass_'] else 'FAIL'}")
            lay = report.get('layout') or {}
            if lay.get('note'):
                print(f"QA NOTE (layout): {lay['note']}")
            self.after_qa(report, tl, args, argv)

    def voice_check(self, tl: dict, voice: str) -> dict:
        """The words heard and the length, checked on the voice and its sounds before any picture is rendered, and
        fixed the way the self-repair fixes them (slower, a respelling, a plainer word, a sentence more): each round
        voices a few beats again and runs Whisper on ~30 s of audio, instead of rendering the video again (user
        2026-12-24). Returns the timeline of the voice that passed, or of the last try."""
        from pipeline import pacing, qa
        for vround in range(1, repair.MAX_ROUNDS + 1):
            t0 = time.perf_counter()
            audio = self.build_audio(tl, voice, self.shot_events(self.shots(tl), tl))
            report = qa.voice_report(audio, tl)
            if report['summary']['all']:
                print(f'voice check: words and length pass ({time.perf_counter() - t0:.0f}s)', flush=True)
                break
            applied = repair.run_round(self.slug, report, tl, vround, words_per_second=pacing.measured_rate() or 2.45)
            if not applied:
                print('voice check: nothing more to fix on the voice; the render goes on', flush=True)
                break
            print(f'VOICE CHECK round {vround} ({time.perf_counter() - t0:.0f}s):', flush=True)
            for a in applied:
                print(f"  {a['check']} {a['beat'] or ''}: {a['cause']} -> {a['fix']}", flush=True)
            self._repairs_done += [dict(a, before_render=True) for a in applied]
            self._composed = None                       # a changed narration composes again
            tl = self.timeline(voice)
        return tl

    def after_qa(self, report: dict, tl: dict, args, argv):
        """The self-repair loop (pipeline/repair.py): fix what failed, render again (cached shots stay), at most
        repair.RENDER_ROUNDS rounds (the voice was checked before the render: `voice_check`); then qa.json gets the
        repairs made and what is still wrong, in plain words."""
        rnd = getattr(self, '_repair_round', 0)
        if not report['summary']['all'] and not args.no_repair and rnd < (repair.RENDER_ROUNDS if self.free else repair.MAX_ROUNDS):
            from pipeline import pacing
            applied = repair.run_round(self.slug, report, tl, rnd + 1,
                                       words_per_second=pacing.measured_rate() or 2.45)
            if applied:
                print(f'SELF-REPAIR round {rnd + 1}:', flush=True)
                for a in applied:
                    print(f"  {a['check']} {a['beat'] or ''}: {a['cause']} -> {a['fix']}", flush=True)
                self._repairs_done += applied
                self._repair_round = rnd + 1
                self._composed = None                       # compose again with the new hints
                self._bases_hash = None
                return self.main(argv)
        actions = repair.diagnose(report, tl, json.loads(self.episode_path.read_text()), repair.load(self.slug)) \
            if not report['summary']['all'] else []
        report['repairs'] = list(self._repairs_done)
        report['layout_fixes'] = list(getattr(self, '_layout_log', []) or [])
        report['repair_rounds'] = rnd
        report['still_wrong'] = repair.still_wrong(report, actions)
        (self.out / 'qa.json').write_text(json.dumps(report, indent=1))
        self._repair_round = 0
        if report['repairs']:
            print(f"self-repair: {len(report['repairs'])} fix(es) in {rnd} round(s); QA {'passes' if report['summary']['all'] else 'still fails'}")
        for line in report['still_wrong']:
            print('  STILL WRONG:', line)
