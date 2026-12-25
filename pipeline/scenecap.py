"""At most MAX_NEW new paintings per video (user 2026-12-24: "21 minutes and 25 minutes just for painting is way too
much"). Every scene the insert library lacks is a FLUX painting, about a minute each on the Mac and two when it is busy,
and the local writer gives nearly every beat a scene of its own (2026-12-24 onions: 8 new scenes for 8 beats, 9
paintings, 22 minutes).

Run once the script is final (the end of the script step, and auto.fix_script), so a later step cannot add more:

* a crossfade to a changed version of a scene the library lacks goes first (the variant is a painting too);
* the new scenes are ranked: the hook's, then the twist, payoff and reveal, then the beats in order; a scene whose
  description is only a narration line or asks for text on the picture comes last (2026-12-24 onions:
  "That invisible gas has a strange name you won't forget., no people, warm natural light" was painted as a scene);
* the first MAX_NEW are painted. Every other beat that wanted a new scene shows the closest scene the library already
  has, when it is close in meaning (nomic-embed, LIBRARY_MIN), else the closest of this video's own new scenes (the
  same subject, with a slow push so the beat does not look like the one before it).
"""
from __future__ import annotations

import os
import re

MAX_NEW = max(1, int(os.getenv('STICK_MAX_NEW_SCENES', '4') or '4'))
# nomic-embed cosine of two scene descriptions: 2026-12-24, the onion scenes against the 300-scene library scored
# 0.66-0.74 with unrelated pictures (a falling block for a cloud of mist); the same place painted twice scores higher
LIBRARY_MIN = 0.82
FIRST = ('hook', 'twist', 'payoff', 'reveal')
NARRATION_SCENE = re.compile(r'[.!?],\s*no people\b', re.I)    # auto's fallback: "<a narration line>., no people, ..."
TEXT_SCENE = re.compile(r'\b(text|caption|letters|words)\s+(overlay|reading|saying)\b|\boverlay\b', re.I)
CAMERA = ('push', 'pan', 'focus', 'shake')


def free(episode) -> bool:
    """True for an episode written by the open-source models (the free version: meta.script.provider "ollama"); the
    paid path keeps every scene it asks for."""
    meta = episode.get('meta') if isinstance(episode, dict) else getattr(episode, 'meta', None)
    return ((meta or {}).get('script') or {}).get('provider') == 'ollama'


def _weak(scene: str) -> bool:
    """A description that is a narration line, or asks for text on the picture (FLUX paints no readable text)."""
    return bool(NARRATION_SCENE.search(scene or '') or TEXT_SCENE.search(scene or ''))


def _usable(lib: dict) -> dict:
    """key -> scene description of every real painting in the library (no placeholders, no crossfade variants)."""
    from . import config
    out = {}
    for k, e in lib.items():
        if not isinstance(e, dict) or e.get('placeholder') or e.get('base') or '--' in k:
            continue
        f = e.get('file')
        if f and not (config.ROOT / f).exists():
            continue
        if (e.get('scene') or '').strip():
            out[k] = e['scene']
    return out


def _closest(text: str, pool: dict, vec) -> tuple:
    """(key, score) of the scene in `pool` closest to `text`: by meaning when the embedding model answers, else by
    shared content words."""
    if not pool:
        return '', 0.0
    if vec is not None:
        from .embed import _cos
        a = vec(text)
        if a is not None:
            got = [(k, _cos(a, b)) for k, b in ((k, vec(s)) for k, s in pool.items()) if b is not None]
            if got:
                return max(got, key=lambda x: x[1])
    from .qa import content_words
    mine = content_words(text)
    got = [(k, len(mine & content_words(s)) / max(1, len(mine | content_words(s)))) for k, s in pool.items()]
    return max(got, key=lambda x: x[1])


def _embedder(texts: list):
    """text -> vector, for these texts fetched in one call; None when the model is down (code falls back to words)."""
    from . import embed
    texts = list(dict.fromkeys(t for t in texts if t))
    got = embed.vectors(texts) if texts else None
    if got is None:
        return None
    table = dict(zip(texts, got))
    return table.get


def cap(episode, lib: dict | None = None, most: int | None = None) -> list:
    """Keep at most `most` (MAX_NEW) new paintings in the episode, in place. Returns notes."""
    from . import inserts
    from .models import MAX_EFFECTS, EffectCue
    lib = inserts.library() if lib is None else lib
    most = MAX_NEW if most is None else most
    slug = getattr(episode, 'slug', '')
    notes = []
    news = []                                              # (beat index, beat, 'insert' | 'split', key, scene)
    for k, b in enumerate(episode.beats):
        sh = b.shot
        if sh.visual in ('insert', 'split') and sh.insert is not None and (sh.insert.key or '').strip() \
                and inserts.lacks(lib, sh.insert.key, slug):
            news.append((k, b, 'insert', sh.insert.key, sh.insert.scene or sh.insert.key.replace('-', ' ')))
        sp = sh.split if sh.visual == 'split' else None
        if sp is not None and (sp.key or '').strip() and inserts.lacks(lib, sp.key, slug):
            news.append((k, b, 'split', sp.key, sp.scene or sp.key.replace('-', ' ')))
    keys = list(dict.fromkeys(x[3] for x in news))
    variants = [(b, e) for b in episode.beats if b.shot.visual in ('insert', 'split') and b.shot.insert is not None
                for e in b.shot.insert.effects if e.kind == 'crossfade' and e.detail
                and inserts.lacks(lib, inserts.variant_key(b.shot.insert.key, e.detail), slug)]
    if len(keys) + len(variants) <= most:
        return notes
    for b, e in variants:                                 # a variant is a painting too: the crossfade goes first
        b.shot.insert.effects.remove(e)
        notes.append(f'{b.id}: crossfade to "{e.detail}" dropped (at most {most} new paintings a video)')
    if len(keys) <= most:
        return notes
    first = {}
    for k, b, slot, key, scene in news:                   # a key's rank is its best beat's; a weak description is last
        rank = (_weak(scene), FIRST.index(b.role) if b.role in FIRST else len(FIRST), k)
        first[key] = min(first.get(key, rank), rank)
    keep = sorted(keys, key=lambda x: first[x])[:most]
    scene_of = {key: scene for _, _, _, key, scene in news}
    library = _usable(lib)
    own = {key: scene_of[key] for key in keep}
    vec = _embedder(list(scene_of.values()) + list(library.values()))
    for k, b, slot, key, scene in news:
        if key in keep:
            continue
        sh = b.shot
        other = sh.split.key if slot == 'insert' and sh.visual == 'split' and sh.split else \
            (sh.insert.key if slot == 'split' and sh.insert else '')
        lib_pool = {x: s for x, s in library.items() if x != other}
        own_pool = {x: s for x, s in own.items() if x != other}
        got, score = _closest(scene, lib_pool, vec)
        source = 'the library'
        if not got or score < LIBRARY_MIN:
            got, score = _closest(scene, own_pool, vec)
            source = "this video's own"
        if not got:
            continue
        new_scene = library.get(got) or own.get(got) or got.replace('-', ' ')
        if slot == 'insert':
            sh.insert.key, sh.insert.scene = got, new_scene
            sh.insert.effects = [e for e in sh.insert.effects if e.kind != 'crossfade']
            if source != 'the library' and not any(e.kind in CAMERA for e in sh.insert.effects) \
                    and len(sh.insert.effects) < MAX_EFFECTS:
                sh.insert.effects.append(EffectCue(kind='push', anchor='', at='', detail=''))
        else:
            sh.split.key, sh.split.scene = got, new_scene
        notes.append(f'{b.id}: shows {source} scene "{got}" instead of painting "{key}" (similarity {score:.2f}; '
                     f'at most {most} new paintings a video)')
    return notes
