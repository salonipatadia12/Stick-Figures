"""Topic understanding (user 2026-11-14), the first step of every episode, before research. Topics are typed casually
on a phone, with typos and claims inside them ("how is crude oil naturally forming in th earth and not comig from the
dinosaurs"). The pipeline reads what is meant and never stops to ask about the topic.

1. `interpret(topic)`: one local-model call (cached): the real question with the typos fixed, the claims inside the
   topic, the misconception a viewer likely holds, the most interesting true angle, a clean title and slug, and the
   picture subjects that show the myth (`myth_subjects`: "dinosaur"). The typed text is never the title or the slug.
2. `verify(interpretation, facts)`: after research (which also searches each claim), each claim is labelled
   supported, mainstream-disputed, fringe/false or unverified from the cited facts, one local-model call (cached).
3. The story adapts: `brief()` goes into the storyline and script prompts. True claims are told straight; a myth or a
   fringe idea is shown as an idea, framed honestly ("some people claim X; here is what geologists found"), never
   stated as fact; `preferred_formats()` steers the storyline pick toward myth_vs_fact, mystery or revelation.
4. Pictures match the story: QA's `story_match` check (pipeline/qa.py) fails a beat that shows a myth subject without
   marking it as the myth, and the self-repair loop adds the MYTH label (pipeline/repair.py).

If the local model is down the step still returns a usable interpretation (`fallback`): the question is the tidied
topic, no claims. The episode goes on.
"""
from __future__ import annotations

import json
import re

UNDERSTAND_VERSION = 'understand-v2'   # v2: the core answer, and whether the question is about history
VERDICTS = ('supported', 'mainstream-disputed', 'fringe/false', 'unverified')
MYTHY = ('mainstream-disputed', 'fringe/false')
PREFERRED = ('myth_vs_fact', 'mystery', 'revelation')

SYSTEM = """You read a video topic typed quickly on a phone and say what it means. The topic may have typos, missing
words and claims inside it. Fix the typos and write the real question being asked as one clear sentence. List every
claim the topic states or assumes, each as a short plain sentence (for "how does X happen and not Y" the claims are
"X happens" and "Y is not the case"; a topic with no claim has none). Say which common belief a viewer most likely
holds that the video should correct (the misconception), and the most interesting TRUE angle for a 45-second
explainer. Give a clean title of at most 60 characters (never the typed text; no clickbait) and the picture subjects
that would show the misconception on screen (one or two nouns, e.g. "dinosaur"). Do not judge whether the claims are
true here.
CORE ANSWER: the direct answer to the question in ONE plain sentence of at most 20 words, as an expert would say it
to a friend: what it is, or how or why it happens ("Compound interest means your interest starts earning interest
too."). Never a teaser or a question; no history unless the question asks about the past.
ABOUT HISTORY: true only when the question asks about past events or people (why an empire fell, who discovered
something), false when it asks what something is or how or why it happens."""

SCHEMA = dict(type='object', required=['question', 'title', 'claims', 'misconception', 'angle', 'myth_subjects',
                                       'core_answer', 'about_history'],
              properties=dict(question=dict(type='string'), title=dict(type='string'),
                              core_answer=dict(type='string'), about_history=dict(type='boolean'),
                              claims=dict(type='array', items=dict(type='string')),
                              misconception=dict(type='string'), angle=dict(type='string'),
                              myth_subjects=dict(type='array', items=dict(type='string'))))

VERIFY_SYSTEM = """You check claims against research facts. For each claim answer with exactly one verdict:
"supported" (the facts say it is true), "mainstream-disputed" (the facts show scientists or experts disagree, or it
is partly true), "fringe/false" (the facts contradict it, or it is a myth or a fringe idea the facts reject), or
"unverified" (no fact speaks to it). Use only the facts given; cite the fact ids you used; give a one-line reason."""

VERIFY_SCHEMA = dict(type='object', required=['claims'], properties=dict(claims=dict(type='array', items=dict(
    type='object', required=['claim', 'verdict', 'fact_ids', 'why'],
    properties=dict(claim=dict(type='string'), verdict=dict(type='string', enum=list(VERDICTS)),
                    fact_ids=dict(type='array', items=dict(type='string')), why=dict(type='string'))))))

STOP = set('a an the and or but of in on at to for from by with is are was were be been how why what when where who '
           'does do did it its this that these those as into not no th'.split())


def slug_for(text: str, limit: int = 48) -> str:
    """A slug from the clean title: lowercase words, hyphens, at most `limit` characters, cut at a word."""
    words = re.sub(r'[^a-z0-9]+', ' ', str(text or '').lower()).split()
    out = ''
    for w in words:
        nxt = f'{out}-{w}' if out else w
        if len(nxt) > limit:
            break
        out = nxt
    return out or 'episode'


def fallback(topic: str) -> dict:
    """No model: the topic tidied (spaces, a capital, a question mark), no claims. Still never the raw text as slug
    when a title can be made from it."""
    q = ' '.join(str(topic or '').split()).strip(' ?.!')
    q = (q[:1].upper() + q[1:] + '?') if q else 'What is this about?'
    title = q.rstrip('?')[:60]
    return dict(question=q, title=title, slug='', claims=[], misconception='', angle='', myth_subjects=[],
                core_answer='', about_history=False,
                source='fallback', version=UNDERSTAND_VERSION, topic=topic)      # no slug: the episode keeps its own


def clean(data: dict, topic: str) -> dict:
    """The model's answer checked: strings trimmed, at most 4 claims, a title of at most 60 characters."""
    fb = fallback(topic)
    q = ' '.join(str(data.get('question') or '').split()) or fb['question']
    title = ' '.join(str(data.get('title') or '').split()).strip('"\' ')[:60] or fb['title']
    if title == ' '.join(str(topic).split()):
        title = q.rstrip('?')[:60]                     # the typed text, as typed, is never the title
    claims = [' '.join(str(c).split()) for c in (data.get('claims') or []) if str(c).strip()][:4]
    subjects = [s.strip().lower() for s in (data.get('myth_subjects') or []) if str(s).strip()][:3]
    core = core_text(data.get('core_answer'))
    subjects = true_myth_subjects(subjects, core, str(data.get('angle') or ''), str(data.get('misconception') or ''))
    return dict(question=q if q.endswith('?') else q.rstrip('.') + '?', title=title, slug=slug_for(title), claims=claims,
                misconception=' '.join(str(data.get('misconception') or '').split()),
                angle=' '.join(str(data.get('angle') or '').split()), myth_subjects=subjects,
                core_answer=core, about_history=data.get('about_history') is True,
                source='model', version=UNDERSTAND_VERSION, topic=topic)


NEGATION = set("not no never instead rather than without isn't aren't doesn't don't wasn't weren't nor".split())


def _forms(w: str) -> set:
    """A word and its plain forms (nerves -> nerve, nerv; forming -> form; bodies -> body), to match across them."""
    w = w.lower()
    out = {w}
    for suf, add in (('ies', 'y'), ('es', ''), ('s', ''), ('ing', ''), ('ed', ''), ('ing', 'e'), ('ed', 'e')):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            out.add(w[:-len(suf)] + add)
    return out


def _same(a: str, b: str) -> bool:
    return bool(_forms(a) & _forms(b))


def affirmed(word: str, text: str) -> bool:
    """`word` (stemmed) appears in `text` outside a negation ("not from dinosaurs", "rather than dinosaurs" do not
    count): the text says the thing IS part of the answer."""
    toks = re.findall(r"[a-z']+", str(text or '').lower())
    for k, t in enumerate(toks):
        if _same(t, word) and not NEGATION & set(toks[max(0, k - 4):k]):
            return True
    return False


def true_myth_subjects(subjects, core: str, angle: str = '', misconception: str = '') -> list:
    """Picture subjects of the myth, minus those the true answer is about (2026-12-22 painkillers: the 9B listed
    "nerves" and "brain" for a "magic" misconception, and every nerve and brain picture got a MYTH tag). A subject the
    core answer or the true angle names (outside a "not X") is the truth, not the myth. The question is not used: a
    question often states the myth ("Is oil made from dinosaurs?")."""
    out = []
    for s in subjects:
        words = [w for w in re.findall(r"[a-z]+", s.lower()) if w not in STOP]
        if words and any(affirmed(w, core) or affirmed(w, angle) for w in words):
            continue
        if misconception.strip() and not any(affirmed(w, misconception) for w in words):
            continue                    # not in the misconception it should show (2026-12-23 cats: "table")
        out.append(s)
    return out


TOPIC_STOP = STOP | set('your you yours their they them there here really actually exactly just much many very '
                        'some thing things know knows make makes work works happen happens'.split())


def dropped_words(topic: str, question: str) -> list:
    """Key words of the typed topic that the written question lost (2026-12-22: "How do painkillers know where your
    pain is?" became "How does the body signal specific locations of pain to the brain?" and the video never said
    painkillers). A word counts as kept when a question word is close to it (typos: "comig" ~ "coming"); only long
    words (7+ letters, usually the subject: painkillers, photosynthesis) must be kept."""
    import difflib
    q = re.findall(r"[a-z]+", str(question or '').lower())
    lost = []
    for w in re.findall(r"[a-z]+", str(topic or '').lower()):
        if len(w) < 7 or w in TOPIC_STOP or w.endswith(('ly', 'ful', 'ous', 'less')):   # adjectives/adverbs may go
            continue
        if not any(_same(x, w) or x.startswith(w[:6]) or w.startswith(x[:6]) and len(x) >= 6
                   or difflib.SequenceMatcher(None, x, w).ratio() >= 0.8 for x in q):
            lost.append(w)
    return lost


def core_text(text) -> str:
    """The core answer as one sentence: trimmed, a full stop, never a question."""
    t = ' '.join(str(text or '').split()).strip('"\' ')
    if not t or t.endswith('?'):
        return ''
    return t if t[-1] in '.!' else t + '.'


def interpret(topic: str, cache=None, ledger=None, generate=None) -> dict:
    """The interpretation of a typed topic (see the module docstring). `generate(system, user, schema)` -> dict is the
    local model (a stand-in in tests); a failure gives `fallback(topic)`."""
    if generate is None:
        from . import config, llm
        if config.script_provider() != 'ollama':      # a free local step only: no paid call for it
            out = fallback(topic)
            out['note'] = 'topic understanding runs on the local model; this episode uses the topic as typed, tidied'
            return out
        generate = lambda s, u, sc: llm.generate_json(s, u, sc, 700, cache=cache, ledger=ledger, step='understand',
                                                      detail='topic understanding', temperature=0.1)
    try:
        data = generate(SYSTEM, f'Typed topic: {topic}', SCHEMA)
        if not isinstance(data, dict) or not str(data.get('question') or '').strip():
            raise ValueError('no question in the answer')
    except Exception as e:                            # the model is down: the episode goes on with the tidied topic
        out = fallback(topic)
        out['note'] = f'the local model did not answer ({type(e).__name__}); the topic is used as typed, tidied'
        return out
    out = clean(data, topic)
    lost = dropped_words(topic, out['question'])
    if lost:                                          # the question drifted off the topic: ask once more, then keep
        try:                                          # the typed question itself
            again = generate(SYSTEM, f'Typed topic: {topic}\nThe question must stay about what was typed: keep '
                                     + ', '.join(f'"{w}"' for w in lost) + ' in the question and in the core answer.',
                             SCHEMA)
            if isinstance(again, dict) and str(again.get('question') or '').strip():
                out2 = clean(again, topic)
                if not dropped_words(topic, out2['question']):
                    out2['note'] = f'question asked again: the first one dropped {", ".join(lost)}'
                    return out2
        except Exception:
            pass
        out['question'] = fallback(topic)['question']
        out['note'] = f'the written question dropped {", ".join(lost)}; the typed question is used'
        if dropped_words(topic, out['core_answer']):
            out['core_answer'] = ''                   # answered a different question: written from the facts later
    return out


def verify(interp: dict, facts: list, cache=None, ledger=None, generate=None) -> list:
    """[{claim, verdict, fact_ids, why}] for the interpretation's claims, from the research facts (Source objects)."""
    claims = list(interp.get('claims') or [])
    if not claims:
        return []
    known = {f.id for f in facts}
    if not facts:
        return [dict(claim=c, verdict='unverified', fact_ids=[], why='research found no facts') for c in claims]
    if generate is None:
        from . import config, llm
        if config.script_provider() != 'ollama' or interp.get('source') != 'model':
            return [dict(claim=c, verdict='unverified', fact_ids=[], why='not checked (no local model)') for c in claims]
        generate = lambda s, u, sc: llm.generate_json(s, u, sc, 900, cache=cache, ledger=ledger, step='verify',
                                                      detail='claim verdicts', temperature=0.1)
    user = ('Claims:\n' + '\n'.join(f'- {c}' for c in claims) + '\n\nResearch facts:\n'
            + '\n'.join(f'{f.id}: {f.claim}' for f in facts))
    try:
        data = generate(VERIFY_SYSTEM, user, VERIFY_SCHEMA) or {}
    except Exception as e:
        return [dict(claim=c, verdict='unverified', fact_ids=[], why=f'not checked: the local model did not answer '
                     f'({type(e).__name__})') for c in claims]
    answers = [x for x in data.get('claims') or [] if isinstance(x, dict)]
    got = {' '.join(str(x.get('claim', '')).split()).lower(): x for x in answers}
    out = []
    for k, c in enumerate(claims):
        x = got.get(c.lower()) or (answers[k] if k < len(answers) else {})       # by its text, else by its place
        verdict = x.get('verdict') if x.get('verdict') in VERDICTS else 'unverified'
        ids = [i for i in x.get('fact_ids') or [] if i in known]
        if verdict in ('supported', 'mainstream-disputed', 'fringe/false') and not ids:
            verdict, why = 'unverified', 'no cited fact backs the verdict'
        else:
            why = ' '.join(str(x.get('why') or '').split())[:240]
        out.append(dict(claim=c, verdict=verdict, fact_ids=ids, why=why))
    return out


CORE_SYSTEM = """Answer a video's question in ONE plain sentence of at most 20 words, using only the research facts
given: what it is, or how or why it happens. Cite the ids of the facts the sentence stands on. If no fact answers the
question, give an empty sentence."""
CORE_SCHEMA = dict(type='object', required=['answer', 'fact_ids'], properties=dict(
    answer=dict(type='string'), fact_ids=dict(type='array', items=dict(type='string'))))


def core_from_facts(question: str, facts: list, ask) -> dict:
    """{text, fact_ids}: the core answer written from the facts when none backs the one written from the question (a
    sentence that cites no known fact is not used)."""
    if ask is None or not facts:
        return {}
    try:
        a = ask(CORE_SYSTEM, f'Question: {question}\n\nResearch facts:\n' + '\n'.join(f'{f.id}: {f.claim}' for f in facts),
                CORE_SCHEMA) or {}
    except Exception:
        return {}
    known = {f.id for f in facts}
    ids = [i for i in a.get('fact_ids') or [] if i in known]
    text = core_text(a.get('answer'))
    return dict(text=text, fact_ids=ids) if text and ids else {}


def core(episode_or_interp) -> dict:
    """The episode's core answer ({text, fact_ids, how}), {} when it has none (an episode made before it)."""
    interp = episode_or_interp if isinstance(episode_or_interp, dict) else \
        ((episode_or_interp.meta or {}).get('interpretation') or {})
    c = interp.get('core') or {}
    return c if c.get('text') else {}


MYTH_IN_TOPIC = re.compile(r"\b(not|no|isn't|aren't|doesn't|don't|never|myth|myths|true|false|really\s+true|secretly|"
                           r"lie|lies|fake|wrong|instead\s+of|rather\s+than)\b", re.I)
MYTH_IN_FACTS = re.compile(r"\b(myth|myths|misconception|misconceptions|commonly believed|popular belief|widely believed|"
                           r"contrary to|mistakenly|is not true|isn't true|misleading|debunk\w*|false belief)\b", re.I)


def myth_in_facts(facts) -> bool:
    """A research fact names a myth or misconception about the topic (its claim or quote)."""
    return any(MYTH_IN_FACTS.search(f'{getattr(f, "claim", "")} {getattr(f, "quote", "")}') for f in facts or [])


def has_myth(interp: dict) -> bool:
    """True when the story corrects something real: a claim inside the topic judged disputed or false, or a
    misconception the typed topic itself points at ("not from dinosaurs", "secretly a liquid") or the research names
    as a myth. The 9B always writes a misconception when asked, so a misconception alone is not enough (2026-12-23:
    "Many believe London buildings vanished by miracle alone", "Most think magic finds the sore place")."""
    if any(v.get('verdict') in MYTHY for v in interp.get('verdicts') or []):
        return True
    if not interp.get('misconception'):
        return False
    if not interp.get('topic'):                       # an older interpretation, no typed topic to check it against
        return True
    return bool(MYTH_IN_TOPIC.search(str(interp.get('topic') or ''))) or bool(interp.get('myth_in_facts'))


def set_aside_unreal_myth(interp: dict) -> bool:
    """After research: a misconception nothing backs (no false or disputed claim, no hint in the typed topic, no fact
    naming a myth) is set aside, with its picture subjects, so no step writes, shows or labels a myth for it (the 9B
    writes one for every topic when asked). Kept in `misconception_set_aside`. True when it was set aside."""
    if not interp.get('misconception') or has_myth(interp):
        return False
    interp['misconception_set_aside'] = interp['misconception']
    interp['misconception'], interp['myth_subjects'] = '', []
    return True


def preferred_formats(interp: dict, allowed: list) -> list:
    """The allowed formats with myth_vs_fact, mystery and revelation first when the topic corrects a myth."""
    if not has_myth(interp):
        return list(allowed)
    return [f for f in PREFERRED if f in allowed] + [f for f in allowed if f not in PREFERRED]


def question(episode) -> str:
    """What research and the writer work on: the interpreted question, else the topic."""
    interp = (episode.meta or {}).get('interpretation') or {}
    return interp.get('question') if interp.get('source') == 'model' and interp.get('question') else episode.topic


def brief(interp: dict) -> str:
    """The interpretation as instructions for the storyline and script writers."""
    if not interp:
        return ''
    lines = [f'What the viewer asked (typed as "{interp.get("topic", "")}"): {interp.get("question", "")}']
    # 2026-11-14: the local model's angle said "marine bacteria (zooplankton)" and "10-25 million years" with no
    # source: the angle and misconception steer the story; only the research facts may be stated
    if (interp.get('core') or {}).get('text'):
        lines.append(f'The core answer the video must say (in the reveal or the payoff): {interp["core"]["text"]}')
    twist = interp.get('twist') or {}
    if twist.get('claim'):
        # fact-first (user 2026-11-14): the angle the model wrote from memory ("microscopic marine bacteria") no
        # longer reaches the writers once a research fact is the twist; the twist fact is the angle
        lines.append(f'The true answer, from the research (the twist of the story): {twist["id"]}: {twist["claim"]}')
    elif interp.get('angle'):
        lines.append(f'Angle to aim for (a direction only, not a source: state nothing from it that no research fact '
                     f'says): {interp["angle"]}')
    if interp.get('misconception'):
        lines.append(f'Likely misconception to correct (as the viewer holds it): {interp["misconception"]}')
    verdicts = interp.get('verdicts') or []
    if verdicts:
        lines.append('Claims inside the topic, checked against the research:')
        lines += [f'- "{v["claim"]}": {v["verdict"]}' + (f' ({", ".join(v["fact_ids"])}; {v["why"]})' if v.get('fact_ids') else
                  f' ({v.get("why", "")})') for v in verdicts]
    if has_myth(interp):
        subjects = ', '.join(interp.get('myth_subjects') or []) or 'the myth'
        lines.append('RULES: tell the true story. Show the myth or fringe idea only AS an idea, framed honestly ("some '
                     'people think X; here is what scientists actually found"). Never state a disputed, false or '
                     'unverified claim as fact in the narration, the captions or any on-screen text. A beat whose '
                     f'picture shows the myth ({subjects}) must mark it on screen: a label "MYTH" or a split labelled '
                     '"Myth" and "Fact".')
    else:
        lines.append('The claims hold: tell it straight.')
    return '\n'.join(lines)


def view(interp: dict) -> dict:
    """For the episode page: question, claims with verdicts, misconception, angle, title."""
    return dict(question=interp.get('question', ''), title=interp.get('title', ''), angle=interp.get('angle', ''),
                misconception=interp.get('misconception', ''),
                claims=[dict(claim=v['claim'], verdict=v['verdict'], why=v.get('why', ''), fact_ids=v.get('fact_ids', []))
                        for v in interp.get('verdicts') or [dict(claim=c, verdict='not checked yet') for c in interp.get('claims') or []]],
                note=interp.get('note', ''))


def topic_text(episode, with_brief: bool = True) -> str:
    """The "Topic:" line of the writers' prompts: the interpreted question and its brief, or the topic as before (an
    episode made before topic understanding gets exactly the old prompt, so its caches still hold)."""
    interp = (episode.meta or {}).get('interpretation')
    if not interp or interp.get('source') != 'model':       # not understood: exactly the old prompt
        return f'Topic: {episode.topic}'
    return f'Topic: {interp.get("question") or episode.topic}' + (f'\n{brief(interp)}' if with_brief else '')


def dumps(interp: dict) -> str:
    return json.dumps(interp, ensure_ascii=False)
