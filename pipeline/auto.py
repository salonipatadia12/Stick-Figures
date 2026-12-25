"""Auto mode (user 2026-11-13): topic to finished video with no stops. The decisions every gate would ask for, made
by fixed rules, shared by `stick make --auto` and the web app's Auto toggle. Each one is written to the episode's
approval log with by="auto ..." so it is always clear what was decided automatically.

- storyline: the first storyline the gate accepts (the gate refuses the format of the video picked last)
- script:    approved only when every check passes; the hooks are tried in order and the first that passes is used.
             A script that fails its checks stops at the script gate as usual.
- bases:     the library's bases are used; a beat whose base is not in the library becomes a painted scene of the
             same place with the host standing in it (the paint step makes it), never a stop for a new base
- scenes:    painted scenes are accepted as they come (the scenes gate is skipped); a scene that failed QA on both
             seeds stops at the scenes gate, since the video cannot be rendered without it
"""
from __future__ import annotations

import re

from .models import InsertCue


def first_storyline(episode) -> tuple[int | None, str]:
    """(n, why): the first storyline the storyline gate would accept, or (None, reason)."""
    from .story import last_picked_format
    if not episode.storylines:
        return None, 'there are no storylines'
    last, last_slug = last_picked_format(episode.slug)
    from . import understand
    interp = (episode.meta or {}).get('interpretation') or {}
    if understand.has_myth(interp):               # a myth to correct: myth_vs_fact, mystery or revelation first
        for n, s in enumerate(episode.storylines, 1):
            if s.format in understand.PREFERRED and s.format != last:
                return n, f'storyline {n} [{s.format}]: the topic corrects a myth ({interp.get("misconception") or "a claim"})'
    for n, s in enumerate(episode.storylines, 1):
        if s.format != last:
            return n, (f'storyline {n} [{s.format}]' + (f' (storyline 1 is a {last}, the format of {last_slug})'
                                                        if n > 1 else ''))
    return None, f'every storyline is a {last}, the format of the last video ({last_slug})'


def _kebab(text: str) -> str:
    # 2026-11-14: a cut at 48 characters left "...-props-on-a-", which is not kebab-case: cut at a word
    return '-'.join(re.findall(r'[a-z0-9]+', (text or '').lower()))[:48].rsplit('-', 1)[0].strip('-') \
        if len('-'.join(re.findall(r'[a-z0-9]+', (text or '').lower()))) > 48 else '-'.join(re.findall(r'[a-z0-9]+', (text or '').lower()))


def resolve_bases(episode, lib=None) -> list:
    """Beats that need a painted base the library does not have become painted scenes of the same place, with the
    host standing in them (host format only; nothing changes for an older episode). Returns notes."""
    from . import bases
    if not episode.host_format:
        return []
    miss = bases.missing(bases.plan(episode, lib))
    beats = {b for d in miss.values() for b in d.get('beats', [])}
    notes = []
    for b in episode.beats:
        if b.id not in beats or b.shot.visual != 'character' or not b.shot.staging:
            continue
        st = b.shot.staging
        place = st.setting_detail if st.setting == 'other' and st.setting_detail else st.setting.replace('-', ' ')
        b.shot.visual = 'insert'
        b.shot.insert = InsertCue(key=_kebab(f'{place} empty'), effects=[],
                                  scene=f'{place}, seen as a place with room for a person to stand, no people, '
                                        'warm natural light')
        if b.shot.host:
            b.shot.host.where = 'scene'
        notes.append(f'{b.id}: no painted base for "{place}" in the library; shown as a painted scene of it with the host '
                     'standing in it')
    return notes


GENERIC_KEY_WORDS = set('myth myths fact facts truth vs versus split left right top bottom half halves scene insert picture '
                        'image view comparison compare side sides panel background empty frame diagram the and or of a '
                        'one two before after'.split())
KEY_FILLER = set('shows show showing shown with from into onto that this these those are its has have can yet but '
                 'while where when very some'.split())


# the fixed drawings in pipeline/rig/graphics.py and how many items each one labels (the others take a list)
GRAPHIC_CAPACITY = {'scatter': 2, 'waves': 2, 'thermometer': 2, 'bounce': 3}


def generic_key(key: str) -> bool:
    """A picture key that names no subject ("myth-vs-fact-split"): the library would hand the same painting to every
    beat and every video that uses it (2026-12-23 painkillers: b02 painted "myth vs fact split" as an empty sky and b08
    then got that empty sky from the library)."""
    words = [w for w in (key or '').split('-') if w]
    return bool(words) and all(w in GENERIC_KEY_WORDS for w in words)


def _subject_key(scene: str, beat_id: str, slug: str) -> str:
    words = [w for w in re.findall(r'[a-z0-9]+', scene.lower())
             if w not in GENERIC_KEY_WORDS and w not in KEY_FILLER and len(w) > 2][:4]
    return _kebab(' '.join(words)) if words else _kebab(f'{slug} {beat_id}')


ABSTRACT_PROP = set('transparent overlay effect effects glow glowing highlight highlighted layer layers background '
                    'aura animation graphic diagram label text arrow arrows light lighting shine shadow overlaying '
                    'visual visuals invisible abstract concept idea motion blur flow'.split())


def abstract_prop(name: str) -> bool:
    """A prop with no object to paint ("transparent overlay", 2026-12-23 octopuses: painted as a placeholder and the
    QA failed): every word of its name is an effect or a look, not a thing."""
    words = [w for w in re.findall(r'[a-z]+', (name or '').lower()) if w not in ('a', 'an', 'the', 'of')]
    return bool(words) and all(w in ABSTRACT_PROP for w in words)


def _fix_pictures(b, episode) -> list:
    """Pictures that would come out empty or meaningless (2026-12-23 painkillers): a split half with no scene, a
    generic picture key, a bar chart with no numbers, a diagram with one item. Returns notes."""
    from .models import EffectCue, InsertCue
    notes, sh = [], b.shot
    st = sh.staging
    if st is not None and st.props:
        gone = [x.name for x in st.props if abstract_prop(x.name)]
        if gone:
            st.props = [x for x in st.props if x.name not in gone]
            st.actions = [a for a in st.actions if a.target not in gone]
            if sh.host is not None and sh.host.holds in gone:
                sh.host.holds = ''
            notes.append(f'{b.id}: dropped the prop(s) {", ".join(gone)}: an effect, not a thing to paint')
    if sh.visual == 'split' and sh.split and sh.insert and (sh.insert.key or '').strip() and not (sh.split.scene or '').strip():
        effects = list(sh.insert.effects)
        for k, label in enumerate(sh.split.labels or []):
            if label and len(effects) < 4 and not any(e.kind == 'label' and e.detail == label for e in effects):
                anchor = (sh.split.anchors or ['', ''])[k] if k < len(sh.split.anchors or []) else ''
                effects.append(EffectCue(kind='label', anchor=anchor, at='top' if k == 0 else 'ground', detail=label))
        sh.insert.effects = effects[:4]
        sh.visual, sh.split = 'insert', None
        notes.append(f'{b.id}: the split had no second scene; shown as its first scene "{sh.insert.key}" with its labels')
    for part in [x for x in (sh.insert, sh.split if sh.visual == 'split' else None) if x is not None]:
        if generic_key(part.key) and (part.scene or '').strip():
            new = _subject_key(part.scene, b.id, episode.slug)
            if new and not generic_key(new):
                notes.append(f'{b.id}: the picture key "{part.key}" names no subject; now "{new}" from its scene')
                part.key = new
    g = sh.graphic if sh.visual == 'graphic' else None
    if g is not None:
        items = [x for x in g.items if str(x).strip()]
        cap = GRAPHIC_CAPACITY.get(g.kind)
        if cap and len(items) > cap:
            # a fixed drawing shows only its first items (2026-12-24 inflation: a 3-item "scatter", the sunlight drawing,
            # never showed "food prices" and the QA failed on the missing text): shown as cards, which hold them all
            notes.append(f'{b.id}: a {g.kind} diagram draws {cap} items, not {len(items)}; shown as cards')
            g.kind = 'cards'
        if g.kind == 'bars' and items and not any(re.search(r'\d', x) for x in items) and len(items) >= 2:
            g.kind = 'cards'
            notes.append(f'{b.id}: a bar chart with no numbers ({", ".join(items)}); shown as cards')
        elif len(items) < 2:
            label = [EffectCue(kind='label', anchor='', at='top', detail=items[0])] if items else []
            near = None if (g.detail or '').strip() else _nearest_scene(b, episode)
            sh.visual = 'insert'
            if near is not None:
                # 2026-12-24 onions: "That invisible gas has a strange name you won't forget., no people ..." was
                # painted as a scene (a minute of FLUX for a meaningless picture): the beat next to it already shows
                # the subject, so the diagram's item goes on that scene, with a push so the beat moves
                sh.insert = InsertCue(key=near.key, scene=near.scene,
                                      effects=label + [EffectCue(kind='push', anchor='', at='', detail='')])
                notes.append(f'{b.id}: a diagram with {len(items)} item(s); shown on the scene of the beat next to it '
                             f'"{sh.insert.key}"')
            else:
                what = (g.detail or '').strip() or b.narration
                sh.insert = InsertCue(key=_subject_key(what, b.id, episode.slug),
                                      scene=f'{what}, no people, warm natural light', effects=label)
                notes.append(f'{b.id}: a diagram with {len(items)} item(s); shown as a painted scene "{sh.insert.key}"')
    return notes


def _nearest_scene(b, episode):
    """The insert of the closest other beat that shows a painted scene (the one before first), or None."""
    beats = list(episode.beats)
    k = next((i for i, x in enumerate(beats) if x is b), None)
    if k is None:
        return None
    for d in range(1, len(beats)):
        for j in (k - d, k + d):
            if 0 <= j < len(beats) and beats[j].shot.visual in ('insert', 'split') and beats[j].shot.insert is not None \
                    and (beats[j].shot.insert.key or '').strip() and (beats[j].shot.insert.scene or '').strip():
                return beats[j].shot.insert
    return None


def fix_script(episode) -> list:
    """Known mechanical slips of the local writer, fixed in place before Auto judges the script, so a typo-level
    error never stops an episode (user 2026-11-14: "it never stops to ask me"). Returns notes for the auto log.

    * a picture (insert) with no kebab-case key: named from its scene, else from the place staged, else the narration;
    * a split with no top scene (empty insert key): shown as its bottom scene alone, the split labels as labels on it
      (the composer's own fallback, compose_beats.split_fallback);
    * a recipe or effect that needs an anchor word but has none, or one the narration does not say: anchored on the
      beat's last word of four or more letters."""
    from .models import ANCHORED_RECIPES, EffectCue, InsertCue
    notes = []
    # a generic base (living room, kitchen ...) in a video set mostly in one real place: that place as a painted scene
    # with the host in it (2026-11-15 bench: the yawn loop's "living-room" base stopped Auto at the gate)
    others = [x.shot.staging.setting_detail for x in episode.beats
              if x.shot.staging and x.shot.staging.setting == 'other' and x.shot.staging.setting_detail]
    if episode.host_format and len(others) > len(episode.beats) / 2:
        from collections import Counter
        place = Counter(others).most_common(1)[0][0]
        for b in episode.beats:
            sh = b.shot
            if sh.visual == 'character' and sh.staging and sh.staging.setting != 'other':
                was = sh.staging.setting
                sh.visual = 'insert'
                sh.insert = InsertCue(key=_kebab(f'{place} empty'), effects=[],
                                      scene=f'{place}, seen as a place with room for a person to stand, no people, '
                                            'warm natural light')
                sh.staging.setting, sh.staging.setting_detail = 'other', place
                if sh.host:
                    sh.host.where = 'scene'
                notes.append(f'{b.id}: a generic "{was}" base in a video set in "{place}"; shown as a painted scene of '
                             'that place with the host in it')
    for b in episode.beats:
        sh = b.shot
        if sh.visual == 'insert' and sh.insert is not None and not re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+)*', sh.insert.key or ''):
            # 2026-11-15 bench (14B writer): an insert with no key and no scene stopped Auto at the gate
            place = sh.insert.scene.strip() or (sh.staging.setting_detail if sh.staging else '') or b.narration
            key = _kebab(sh.insert.key) or _kebab(place)
            if key:
                sh.insert.scene = sh.insert.scene.strip() or f'{place}, no people, warm natural light'
                notes.append(f'{b.id}: the picture had no kebab-case key; named "{key}" from its scene')
                sh.insert.key = key
        if sh.visual == 'split' and sh.split and (sh.split.key or '').strip() and \
                (sh.insert is None or not (sh.insert.key or '').strip()):
            effects = list(sh.insert.effects) if sh.insert else []
            for k, label in enumerate(sh.split.labels or []):
                if label and len(effects) < 4 and not any(e.kind == 'label' and e.detail == label for e in effects):
                    anchor = (sh.split.anchors or ['', ''])[k] if k < len(sh.split.anchors or []) else ''
                    effects.append(EffectCue(kind='label', anchor=anchor, at='top' if k == 0 else 'ground', detail=label))
            sh.insert = InsertCue(key=sh.split.key, scene=sh.split.scene, effects=effects)
            sh.visual, sh.split = 'insert', None
            notes.append(f'{b.id}: the split had no top scene; shown as its bottom scene "{sh.insert.key}" with its labels')
        notes += _fix_pictures(b, episode)
        spoken = b.narration.casefold()
        words = [w for w in re.findall(r"[A-Za-z][A-Za-z'-]+", b.narration) if len(w) >= 4]
        fallback = words[-1] if words else ''
        for m in sh.motion:
            if m.recipe in ANCHORED_RECIPES and (not m.anchor or m.anchor.casefold() not in spoken) and fallback:
                notes.append(f'{b.id}: {m.recipe} had no anchor in the narration; anchored on "{fallback}"')
                m.anchor = fallback
            elif m.recipe not in ANCHORED_RECIPES and m.anchor and m.anchor.casefold() not in spoken:
                notes.append(f'{b.id}: {m.recipe} anchor "{m.anchor}" is not said; it now runs the whole beat')
                m.anchor = ''
        # a number drawn on screen that the beat never says (the gate's own check, models._check_visual): the label or
        # diagram item is dropped, the narration keeps the fact (2026-11-15 bench: yawn's "-0.36° C Drop" stopped Auto)
        from .models import NUMBER, says_number
        said = spoken + ' ' + b.on_screen_text.casefold()
        unsaid = lambda t: any(not says_number(n, said) for n in NUMBER.findall(t or ''))
        if sh.insert is not None:
            for e in [e for e in sh.insert.effects if e.kind == 'label' and unsaid(e.detail)]:
                notes.append(f'{b.id}: the label "{e.detail}" shows a number the beat never says; dropped')
                sh.insert.effects.remove(e)
        if sh.split is not None and any(unsaid(x) for x in sh.split.labels or []):
            notes.append(f'{b.id}: a split label with a number the beat never says is left blank')
            sh.split.labels = ['' if unsaid(x) else x for x in sh.split.labels]
        from .models import staging_leak
        for m in sh.motion:                           # a slam detail that is a staging direction (2026-11-19)
            if m.recipe == 'text_slam' and m.detail and staging_leak(m.detail):
                notes.append(f'{b.id}: the slam "{m.detail}" is a staging direction; it now shows the on-screen text')
                m.detail = ''
        for m in sh.motion:                           # 2026-11-19 bench: "1202: Fibonacci's techniques" on a slam
            if m.recipe == 'text_slam' and m.detail and (b.on_screen_text.strip() or unsaid(m.detail)):
                if not b.on_screen_text.strip():
                    notes.append(f'{b.id}: the slam "{m.detail}" shows a number the beat never says; dropped')
                m.detail = ''                         # with on_screen_text the slam shows that, not its detail
            elif m.recipe in ('checklist_tick', 'split_compare') and m.detail and unsaid(m.detail):
                parts = [x.strip() for x in m.detail.split('|') if x.strip() and not unsaid(x)]
                notes.append(f'{b.id}: {m.recipe} rows with a number the beat never says are dropped')
                if parts and (m.recipe == 'checklist_tick' or len(parts) == 2):
                    m.detail = ' | '.join(parts)
                else:
                    m.recipe, m.anchor, m.detail = 'push_in', '', ''
        if sh.graphic is not None and any(unsaid(x) for x in sh.graphic.items):
            notes.append(f'{b.id}: diagram items with a number the beat never says are left blank')
            sh.graphic.items = ['' if unsaid(x) else x for x in sh.graphic.items]
        for e in (sh.insert.effects if sh.insert else []):
            if e.anchor and e.anchor.casefold() not in spoken:
                notes.append(f'{b.id}: the {e.kind} effect anchor "{e.anchor}" is not said; it now spans the beat')
                e.anchor = ''
        # 2026-11-14: the fact check rewrote lines under host actions and split/graphic anchors that named old words
        acts = [a for a in (sh.staging.actions if sh.staging else []) if not a.anchor or a.anchor.casefold() not in spoken]
        for k, a in enumerate(acts):
            if words:                                 # an action needs a word: spread them over the line in order
                new = words[min(len(words) - 1, (k * len(words)) // max(1, len(acts)))]
                notes.append(f'{b.id}: the host\'s {a.verb} was on "{a.anchor}", which is not said; now on "{new}"')
                a.anchor = new
        for box, name in ((sh.split, 'split'), (sh.graphic, 'graphic')):
            if box is not None and any(x and x.casefold() not in spoken for x in box.anchors):
                notes.append(f'{b.id}: {name} anchors that are not said now show at the start of the beat')
                box.anchors = [x if not x or x.casefold() in spoken else '' for x in box.anchors]
        for x in b.sfx:
            if x.anchor and x.anchor.casefold() not in spoken and words:
                notes.append(f'{b.id}: sound {x.name} was on "{x.anchor}", which is not said; now on "{words[0]}"')
                x.anchor = words[0]
        if sh.reaction_anchor and sh.reaction_anchor.casefold() not in spoken:
            notes.append(f'{b.id}: the reaction was on "{sh.reaction_anchor}", which is not said; no reaction cut')
            sh.reaction_anchor = ''
    from . import scenecap
    if scenecap.free(episode):                        # last, so nothing after it adds a painting (user 2026-12-24)
        notes += scenecap.cap(episode)
    return notes


def script_problems(episode, hook: int | None, style) -> list:
    """The errors that would block the script gate with this hook: Episode.check errors and missing bases."""
    from . import bases
    ep = episode.model_copy(deep=True)
    if ep.hook_options and hook:
        try:
            ep.pick_hook(hook)
        except ValueError as exc:
            return [f'hook: {exc}']
    out = [f'{i.where}: {i.message}' for i in ep.check(style.cast_ids, style.words_per_second) if i.severity == 'error']
    for name, d in bases.missing(bases.plan(ep)).items():
        out.append(f'bases: beats {", ".join(d.get("beats", []))} need a base the library does not have ({name})')
    return out


def pick_hook(episode, style) -> tuple[int | None, list]:
    """(hook, problems): the first hook option whose script passes every check, or (None, the first hook's problems).
    An episode without hook options: (0, problems) with 0 meaning "no hook to pick"."""
    if not episode.hook_options:
        problems = script_problems(episode, None, style)
        return (0 if not problems else None), problems
    first = None
    for n in range(1, len(episode.hook_options) + 1):
        problems = script_problems(episode, n, style)
        if not problems:
            return n, []
        first = first if first is not None else problems
    return None, first or []


def note(episode, step: str, message: str, by: str = 'auto'):
    """Record an auto decision in the episode's approval log (shown with the gates' own entries)."""
    import time
    episode.meta.setdefault('auto_log', []).append(dict(step=step, by=by, at=time.strftime('%Y-%m-%dT%H:%M:%S'),
                                                        message=message))
