"""The writing rules of the benchmark brief (user 2026-11-15): ranges kept whole, hooks never state the twist, no two
beats make the same claim, labels written from the claim, filler words dropped (never swapped), and the bigger writer
model only for the writing calls."""
import json
import os
import sys
import os as _os
_os.environ.setdefault('STICK_EMBED', '0')     # no real embedding model in the tests
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pipeline import config, entail, grounding, repair, store
from pipeline.models import Source

from test_fact_check import NO_CLAIMS, OIL, S7, BestOfN, host_episode, plan_episode


class Ranges(unittest.TestCase):
    RESEARCH = ('s3: Most organic matter is converted to kerogen over thousands to millions of years.\n'
                'Plain words for it: "millions of years ago" means ancient, long ago, prehistoric.')

    def test_a_range_is_kept_as_wide_as_the_fact(self):
        self.assertIn('narrows the range "thousands to millions" to "thousands"',
                      grounding.narrowed('Most of it turns to kerogen over thousands of years.', self.RESEARCH))
        self.assertIn('to "millions"', grounding.narrowed('It takes millions of years.', self.RESEARCH))  # glossary aside
        self.assertEqual(grounding.narrowed('It takes thousands to millions of years.', self.RESEARCH), '')
        self.assertEqual(grounding.narrowed('A slow, dark change.', self.RESEARCH), '')
        self.assertIn('"Billions" is a number', grounding.narrowed('Billions of years.', self.RESEARCH))
        r = 's1: Oil formed between 10 and 100 million years ago.'
        self.assertIn('narrows', grounding.narrowed('Oil formed 100 million years ago.', r))
        self.assertEqual(grounding.narrowed('Oil formed 10 to 100 million years ago.', r), '')
        self.assertIn('"65"', grounding.narrowed('Dinosaurs died 65 million years ago.', r))
        self.assertEqual(grounding.narrowed('It lived millions of years ago.', 's7: remains that lived millions of years ago'), '')
        # 2026-11-15 crude oil -5: a lone "millions" in another cited fact does not excuse narrowing the range
        both = ('s5: kerogen becomes fossil fuel over thousands to millions of years.\n'
                's1: plants that lived millions of years ago')
        self.assertIn('narrows the range', grounding.narrowed('It turned to fuel over millions of years.', both))
        self.assertEqual(grounding.narrowed('It turned to fuel over thousands to millions of years.', both), '')

    def test_the_claims_check_fails_a_narrowed_range_in_code(self):
        asked = []
        ask = lambda s, u, sc: (asked.append(s) or dict(claims=[dict(text=u.removeprefix('Line: '), kind='fact')],
                                                         nonsense=[])) if s == entail.SPLIT_SYSTEM else \
            dict(states_a_fact=True, supported=True, adds=[], why='')
        ok, why = entail.verdict('Most of it turns to kerogen over thousands of years.', self.RESEARCH, set(), ask)
        self.assertFalse(ok)
        self.assertIn('narrows the range', why)
        self.assertNotIn(entail.CHECK_SYSTEM, asked)                  # decided in code, before the judge
        ok, _ = entail.verdict('It takes thousands to millions of years.', self.RESEARCH, set(), ask)
        self.assertTrue(ok)
        self.assertFalse(entail.verdict('Thousands of years', self.RESEARCH, set(), ask, entail.TEXT_SYSTEM)[0])


class SameClaim(unittest.TestCase):
    def test_two_claims_that_say_the_same_thing(self):
        self.assertTrue(grounding.same_claim('That black gold formed before dinosaurs existed.',
                                             'Oil formed before dinosaurs existed.'))
        self.assertFalse(grounding.same_claim('Heat and pressure turned the remains into oil.',
                                              'Tiny sea plants and animals sank to the sea floor.'))
        self.assertFalse(grounding.same_claim('Oil is old.', 'Oil is old.'))           # too short to compare
        self.assertEqual(grounding.repeated_claim(['Crude oil formed before dinosaurs existed.'],
                                                  [('b07', ['Oil formed before dinosaurs existed.'])]),
                         'b07 already says "Oil formed before dinosaurs existed."')


class HookAndRepeats(unittest.TestCase):
    """Best-of-N with the new filters (the stand-in judge of test_fact_check.BestOfN, not its tests)."""
    ask, episode, plan = BestOfN.ask, BestOfN.episode, BestOfN.plan

    def test_a_hook_that_states_the_twist_is_refused(self):
        from pipeline import bestof
        interp = self.episode().meta['interpretation']
        twist = f'{S7.claim} {S7.quote}'
        claim = 'Oil came from tiny sea plants and animals.'
        self.assertIn('names the answer', grounding.gives_away('Tiny sea plants made your oil.', twist, claim, interp, OIL,
                                                               'crude oil'))
        self.assertEqual(grounding.gives_away('Your gas is older than the dinosaurs.', twist, claim, interp, OIL,
                                              'crude oil'), '')
        ask = self.ask(['Tiny sea plants made your oil.', 'Your gas is older than the dinosaurs.'])
        e = bestof.write_beat(self.episode(), OIL, self.plan(), 0, [], 'twist', (5, 12), ask)
        self.assertEqual(e['line'], 'Your gas is older than the dinosaurs.')
        self.assertIn('gives the twist away', e['rejected']['Tiny sea plants made your oil.'])
        self.assertIn('NEVER say it', self.prompts[0])
        self.assertIn(claim, self.prompts[0])

    def test_no_two_beats_make_the_same_claim_but_the_payoff_may_restate_the_twist(self):
        from pipeline import bestof
        plan = [dict(role='hook', kind='question', fact_ids=[], claim=''),
                dict(role='twist', kind='fact', fact_ids=['s7'], claim='Oil formed before dinosaurs existed.'),
                dict(role='reveal', kind='fact', fact_ids=['s7'], claim='Oil formed before dinosaurs existed.'),
                dict(role='payoff', kind='fact', fact_ids=['s7'], claim='Oil formed before dinosaurs existed.'),
                dict(role='loop', kind='callback', fact_ids=[], claim='')]
        chosen = ['What is in your tank?', 'Deep in the past, crude oil formed before any dinosaurs existed on Earth.']
        same = 'It formed before dinosaurs existed.'
        other = 'Tiny plants and animals lived in the sea long ago.'
        e = bestof.write_beat(self.episode(), OIL, plan, 2, chosen, 'payoff', (4, 12), self.ask([same, other]))
        self.assertEqual(e['line'], other)
        self.assertIn('same claim as an earlier beat (b02 already says', e['rejected'][same])
        e = bestof.write_beat(self.episode(), OIL, plan, 3, chosen + [other], 'loop', (4, 12), self.ask([same]))
        self.assertEqual(e['line'], same)                             # the payoff restates the twist, once

    def test_the_writer_writes_and_the_judge_judges(self):
        from pipeline import bestof
        judge = self.ask(['never used'])
        wrote = []
        write = lambda s, u, sc: (wrote.append(s) or dict(lines=['Your gas is older than the dinosaurs.']))
        e = bestof.write_beat(self.episode(), OIL, self.plan(), 0, [], 'twist', (5, 12), judge, write=write)
        self.assertEqual(e['line'], 'Your gas is older than the dinosaurs.')
        self.assertEqual(wrote, [bestof.WRITE_SYSTEM])
        self.assertEqual(self.prompts, [])                             # the judge was never asked to write


class BenchFindings(unittest.TestCase):
    """2026-11-15 first bench run (crude oil, 9B): three no-fact beats all said "Here is the surprise." (every 4-5 word
    transition was refused as too short) and auto took the outline's unchecked hook option 2."""
    ask, episode = BestOfN.ask, BestOfN.episode

    def plan(self):
        return [dict(role='hook', kind='question', fact_ids=[], claim=''),
                dict(role='problem', kind='transition', fact_ids=[], claim=''),
                dict(role='twist', kind='fact', fact_ids=['s7'], claim='Oil came from tiny sea plants and animals.'),
                dict(role='payoff', kind='fact', fact_ids=['s8'], claim='Heat and pressure turned the remains into oil.'),
                dict(role='loop', kind='callback', fact_ids=[], claim='')]

    def test_a_short_transition_is_a_whole_line_and_a_fallback_is_never_repeated(self):
        from pipeline import bestof
        e = bestof.write_beat(self.episode(), OIL, self.plan(), 1, ['What is in your tank?'], 'twist', (8, 17),
                              self.ask(['But is that true?']))     # 4 words: refused before (2026-11-15)
        self.assertEqual(e['line'], 'But is that true?')
        e = bestof.write_beat(self.episode(), OIL, self.plan(), 1, ['Hook?', 'Here is the surprise.'], 'twist', (8, 17),
                              self.ask([]))
        self.assertNotEqual(e['line'], 'Here is the surprise.')

    def test_the_payoff_answers_the_hook_and_every_hook_option_is_checked(self):
        from pipeline import bestof
        ep = self.episode()
        o = dict(beats=[dict(narration='', source_ids=[]) for _ in range(5)],
                 hook_options=[dict(line='outline hook one', loop_line='x', answer='a long outline answer'),
                               dict(line='outline hook two', loop_line='y', answer='other'),
                               dict(line='outline hook three', loop_line='z', answer='other')])
        lines = {0: ['Your gas is older than the dinosaurs.', 'What is really in your tank?'],
                 1: ['But is that true?'], 2: ['Tiny sea plants and animals made the oil.'],
                 3: ['Heat and pressure cooked the remains for ages.', 'Heat cooked those tiny sea plants and animals into oil.'],
                 4: ['Older than the dinosaurs, made by tiny life.']}
        k = iter(range(99))
        base = self.ask([])
        calls = []

        def ask(system, user, schema):
            if system == bestof.WRITE_SYSTEM:
                calls.append(user)
                n = sum(1 for c in calls if 'EARLIER LINES FAILED' not in c) - 1
                return dict(lines=lines.get(n, []) if 'EARLIER LINES FAILED' not in user else [])
            return base(system, user, schema)
        log = bestof.write_all(ep, OIL, o, dict(beats=self.plan(), twist='s7'), 40, ask)
        pay = next(x for x in log if x['role'] == 'payoff')
        self.assertIn('does not answer the hook', pay['rejected']['Heat and pressure cooked the remains for ages.'])
        self.assertEqual(o['beats'][3]['narration'], 'Heat cooked those tiny sea plants and animals into oil.')
        self.assertEqual(o['beats'][3]['source_ids'], ['s8', 's7'])
        self.assertEqual([h['line'] for h in o['hook_options']],
                         ['Your gas is older than the dinosaurs.', 'What is really in your tank?',
                          'Your gas is older than the dinosaurs.'])
        self.assertEqual({h['answer'] for h in o['hook_options']}, {'Oil came from tiny sea plants and animals.'})


class BenchRunOne(unittest.TestCase):
    """2026-11-15 bench run 1 (9B writer): off-topic facts told and on-topic ones skipped; the yawn hook and loop said
    the myth as a fact; a reveal reported a new belief; a transition gave the twist away; "*really*" read aloud;
    labels "Telling Real", "NO"."""
    ask, episode, plan = BestOfN.ask, BestOfN.episode, BestOfN.plan

    def test_facts_judged_on_topic_are_told_whatever_words_they_share(self):
        plasma = Source(id='s9', claim='Plasmas allow thermodynamically unfavorable reactions to occur easily.',
                        url='https://doi.org/x')
        senators = Source(id='s10', claim='Senators lacked an incentive to use their authority.', url='https://doi.org/y')
        ep = plan_episode()
        judge = lambda s, u, sc: dict(helps='Plasmas' not in u, why='')
        self.assertEqual(grounding.on_topic([plasma, senators], ep, judge), {'s10'})
        heat = Source(id='s2', claim='Heat and pressure turned ancient remains into crude oil over millions of years.',
                      url='https://www.eia.gov/x')
        # the judge refuses it, but it shares the twist fact's words (s7: "remains", "millions") so it stays; one shared
        # word ("crude") is not enough
        gap = Source(id='s4', claim='A gap between rising demand for crude oil and supply is expected.', url='https://x.org')
        ep.meta['interpretation']['twist'] = dict(id='s7')
        self.assertEqual(grounding.on_topic([S7, heat, gap], ep, lambda *a: dict(helps=False)), {'s2'})
        self.assertIsNone(grounding.on_topic([plasma], ep, None))
        roles = ['hook', 'clue', 'clue', 'twist', 'payoff', 'loop']
        out = grounding.assign_facts(roles, [S7, plasma, senators], 's7', ep.meta['interpretation'], None,
                                     relevant={'s7', 's10'})
        self.assertIn('s10', out.values())                           # no word in common with the question, still told
        self.assertNotIn('s9', out.values())

    def test_a_hook_or_loop_that_says_the_myth_as_a_fact_is_refused(self):
        from pipeline import bestof
        interp = self.episode().meta['interpretation']
        says = lambda s, u, sc: dict(says_it_is_true='It was dinosaurs' in u, why='')
        self.assertEqual(bestof.asserts_myth('It was dinosaurs.', interp, says), 'dinosaur')
        self.assertEqual(bestof.asserts_myth('Your gas is older than the dinosaurs.', interp, says), '')   # judge: no
        self.assertEqual(bestof.asserts_myth('Was it dinosaurs?', interp, says), '')                      # a question
        base = self.ask(['It was dinosaurs.', 'Was it really dinosaurs?'])
        ask = lambda s, u, sc: says(s, u, sc) if s == bestof.ASSERTS_SYSTEM else base(s, u, sc)
        e = bestof.write_beat(self.episode(), OIL, self.plan(), 0, [], 'twist', (3, 8), ask)
        self.assertIn('says the myth as a fact', e['rejected']['It was dinosaurs.'])
        self.assertEqual(e['line'], 'Was it really dinosaurs?')

    def test_only_the_myth_beat_reports_a_belief(self):
        from pipeline import bestof
        plan = [dict(role='hook', kind='question', fact_ids=[], claim=''),
                dict(role='reveal', kind='transition', fact_ids=[], claim=''), dict(role='loop', kind='callback', fact_ids=[], claim='')]
        base = self.ask(['Others claim oil is just old soup.', 'But is that the whole story?'])

        def ask(system, user, schema):
            if system == entail.SPLIT_SYSTEM and 'Others claim' in user:
                return dict(claims=[dict(text='oil is just old soup', kind='belief')], nonsense=[])
            return base(system, user, schema)
        e = bestof.write_beat(self.episode(), OIL, plan, 1, ['Hook?'], 'loop', (5, 12), ask)
        self.assertIn('reports a belief', e['rejected']['Others claim oil is just old soup.'])
        self.assertEqual(e['line'], 'But is that the whole story?')

    def test_a_no_fact_line_counts_as_a_claim_for_repeats_and_markdown_is_stripped(self):
        from pipeline import bestof
        chosen = ['Hook?', "But it's not just anyone we copy."]
        plan = [dict(role='hook', kind='question', fact_ids=[], claim=''),
                dict(role='clue', kind='transition', fact_ids=[], claim=''),
                dict(role='reveal', kind='fact', fact_ids=['s7'], claim='We copy only those we bond with.'),
                dict(role='loop', kind='callback', fact_ids=[], claim='')]
        e = bestof.write_beat(self.episode(), OIL, plan, 2, chosen, 'loop', (4, 14),
                              self.ask(["We don't copy just anyone, only those who bond.", 'Tiny sea plants and animals made the oil.']))
        self.assertIn("same claim as an earlier beat", e['rejected']["We don't copy just anyone, only those who bond."])
        self.assertEqual(bestof._clean('Real? Like *really* real'), 'Real? Like really real.')
        e = bestof.write_beat(self.episode(), OIL, self.plan(), 0, [], 'twist', (3, 8),
                              self.ask(['Believing this costs you billions.', 'but also on the interest.', 'What is in your tank?']))
        self.assertIn('number the research does not have', e['rejected']['Believing this costs you billions.'])
        self.assertEqual(e['rejected']['but also on the interest.'], 'starts mid-sentence')

    def test_a_no_fact_beat_shows_only_its_own_phrases(self):
        ep = host_episode()
        b = ep.beats[1]
        b.narration = "Wait... you're telling me this is real?"
        ep.meta['fact_plan'] = dict(beats=[dict(role=x.role, kind='reaction', fact_ids=[], claim='') for x in ep.beats])
        pb = ep.meta['fact_plan']['beats'][1]
        self.assertFalse(grounding.from_claim('Telling Real', b, pb, 3))
        self.assertTrue(grounding.from_claim('this is real', b, pb, 3))
        self.assertFalse(grounding.from_claim('NO', b, dict(kind='fact'), 3))     # no real word


class BenchRunTwo(unittest.TestCase):
    """2026-11-15 bench run 2 (14B writer): "But there's a twist" opened three lines; an insert with no key stopped Auto."""
    ask, episode, plan = BestOfN.ask, BestOfN.episode, BestOfN.plan

    def test_two_lines_never_open_the_same_way(self):
        from pipeline import bestof
        plan = [dict(role='hook', kind='question', fact_ids=[], claim=''),
                dict(role='clue', kind='transition', fact_ids=[], claim=''),
                dict(role='clue', kind='transition', fact_ids=[], claim=''), dict(role='loop', kind='callback', fact_ids=[], claim='')]
        e = bestof.write_beat(self.episode(), OIL, plan, 2, ['Hook?', "But there's a twist?"], 'loop', (2, 12),
                              self.ask(["But there's a twist you won't see coming?", 'Is that the whole story?']))
        self.assertIn('opens like an earlier line', e['rejected']["But there's a twist you won't see coming?"])
        self.assertEqual(e['line'], 'Is that the whole story?')

    def test_an_insert_with_no_key_is_named_from_its_place(self):
        from pipeline import auto
        ep = host_episode()
        b = next(x for x in ep.beats if x.shot.visual == 'insert' and x.shot.insert)
        b.shot.insert.key, b.shot.insert.scene = '', ''
        if b.shot.staging:
            b.shot.staging.setting_detail = 'a white studio wall'
        notes = auto.fix_script(ep)
        self.assertRegex(b.shot.insert.key, r'^[a-z0-9]+(-[a-z0-9]+)*$')
        self.assertTrue(b.shot.insert.scene)
        self.assertTrue(any('no kebab-case key' in n for n in notes))


class CrudeOilFive(unittest.TestCase):
    """2026-11-15 crude oil -5: the script came out at 34 s (short no-fact lines); the duration self-repair padded a
    question beat with its answer and a transition with the twist."""

    def test_fact_beats_take_the_words_no_fact_beats_leave(self):
        from pipeline import bestof
        pbs = [dict(kind=k) for k in ('question', 'myth', 'transition', 'fact', 'reaction', 'fact', 'fact', 'callback')]
        fixed = bestof.per_beat_words(112, len(pbs))
        chosen = ['What really makes oil?', 'Many think oil comes from dinosaurs.', 'Is that right?']
        lo, hi, accept = bestof.budget(112, pbs, 3, chosen, fixed)
        self.assertGreater(lo, fixed[0])                              # the words the short lines left go to the facts
        self.assertLessEqual(hi, bestof.MAX_BEAT_WORDS)
        self.assertEqual(accept, fixed[0])                            # asked for, never required
        self.assertEqual(bestof.budget(112, pbs, 2, chosen[:2], fixed), fixed)   # a no-fact beat keeps its range

    def test_a_fact_line_of_the_usual_length_is_not_refused_for_the_budget(self):
        from pipeline import bestof
        from test_fact_check import BestOfN as B
        t = type('T', (), dict(ask=B.ask))()
        plan = [dict(role='hook', kind='question', fact_ids=[], claim=''),
                dict(role='clue', kind='fact', fact_ids=['s8'], claim='Heat and pressure turned the remains into oil.'),
                dict(role='loop', kind='callback', fact_ids=[], claim='')]
        line = 'Heat and pressure cooked the old remains into oil.'      # 9 words
        e = bestof.write_beat(plan_episode(), OIL, plan, 1, ['Hook?'], 'loop', (17, 26, 6), t.ask([line]))
        self.assertEqual(e['line'], line)
        self.assertIn('17-26 words', t.prompts[0])                    # but the writer was asked for the longer line

    def test_each_beat_s_budget_starts_from_the_base_range(self):
        # 2026-11-15 final bench: the reveal got the twist's budget as its base and required 17 words
        from pipeline import bestof
        seen = []
        real = bestof.write_beat

        def spy(episode, facts, pbs, k, chosen, nxt, words, ask, **kw):
            seen.append(tuple(words))
            return dict(line='A plain line here.', ids=[], kept=['A plain line here.'], tried=[], rejected={}, beat=f'b{k + 1:02d}',
                        role=pbs[k]['role'], kind=pbs[k]['kind'])
        pbs = [dict(role='hook', kind='question', fact_ids=[], claim=''), dict(role='twist', kind='fact', fact_ids=['s7'], claim='c'),
               dict(role='reveal', kind='fact', fact_ids=['s8'], claim='c'), dict(role='loop', kind='callback', fact_ids=[], claim='')]
        o = dict(beats=[dict(narration='', source_ids=[]) for _ in pbs], hook_options=[])
        with mock.patch.object(bestof, 'write_beat', spy):
            bestof.write_all(plan_episode(), OIL, o, dict(beats=pbs, twist='s7'), 112, lambda *a: {})
        base = bestof.per_beat_words(112, len(pbs))
        self.assertEqual(seen[2][2], base[0])                         # accepted from the base minimum, not 17+

    def test_lengthen_never_pads_a_beat_that_cites_nothing(self):
        ep = host_episode()
        for b in ep.beats:
            b.source_ids = []
        never = lambda *a: self.fail('no beat cites a fact: nothing to lengthen from')
        self.assertEqual(repair.lengthen(ep.slug, ep, 2.5, 4.0, write=never), [])


class GenericBase(unittest.TestCase):
    def test_a_generic_base_in_a_video_set_in_one_place_becomes_that_place(self):
        # 2026-11-15 bench (yawn, 9B): the loop's "living-room" base stopped Auto at the script gate
        from pipeline import auto, styles
        ep = host_episode()
        for b in ep.beats:
            b.shot.staging.setting_detail = 'a sunny park'
        target = ep.beats[-1]
        target.shot.visual, target.shot.insert = 'character', None
        target.shot.staging.setting, target.shot.staging.setting_detail = 'living-room', ''
        target.shot.host.where = 'base'
        st = styles.load(ep.style)
        generic = lambda: [i for i in ep.check(st.cast_ids, st.words_per_second) if 'generic' in i.message]
        self.assertTrue(generic())                                    # the gate's own error, before
        notes = auto.fix_script(ep)
        self.assertEqual(generic(), [])
        self.assertEqual(target.shot.visual, 'insert')
        self.assertEqual(target.shot.staging.setting_detail, 'a sunny park')
        self.assertTrue(any('generic "living-room"' in n for n in notes))


class ForeignModels(unittest.TestCase):
    """2026-11-15 bench: another app's ibm/granite3.3-guardian on the same Ollama made a judge call take 863 s."""

    def fake(self, loaded):
        from types import SimpleNamespace as NS
        it = iter(loaded)
        state = {'now': next(it)}

        def get(url, timeout=None):
            names = state['now']
            state['now'] = next(it, names)
            return NS(json=lambda: dict(models=[dict(name=n) for n in names]))
        return lambda: NS(get=get)

    def test_another_apps_model_is_waited_out_and_logged(self):
        from pipeline import llm
        t = [0.0]
        sleep = lambda s: t.__setitem__(0, t[0] + s)
        env = {'OLLAMA_MODEL': 'qwen3.5:9b', 'OLLAMA_WRITER_MODEL': '', 'OLLAMA_YIELD': '1'}
        with mock.patch.dict(os.environ, env), mock.patch.object(
                llm, '_requests', self.fake([['ibm/granite3.3-guardian:8b'], ['ibm/granite3.3-guardian:8b'], ['qwen3.5:9b']])):
            n = len(llm.CONTENTION)
            waited = llm.yield_to_others('qwen3.5:9b', sleep=sleep, clock=lambda: t[0])
        self.assertEqual(waited, 2 * llm.FOREIGN_POLL_S)
        self.assertEqual(llm.CONTENTION[n]['others'], ['ibm/granite3.3-guardian:8b'])

    def test_our_own_models_and_a_switch_off_never_wait(self):
        from pipeline import llm
        never = lambda s: self.fail('nothing to wait for')
        with mock.patch.dict(os.environ, {'OLLAMA_MODEL': 'qwen3.5:9b', 'OLLAMA_WRITER_MODEL': 'qwen3:14b'}), \
                mock.patch.object(llm, '_requests', self.fake([['qwen3.5:9b', 'qwen3:14b']])):
            self.assertEqual(llm.yield_to_others('qwen3.5:9b', sleep=never), 0.0)
        with mock.patch.dict(os.environ, {'OLLAMA_YIELD': '0'}), \
                mock.patch.object(llm, '_requests', self.fake([['other:1b']])):
            self.assertEqual(llm.yield_to_others('qwen3.5:9b', sleep=never), 0.0)

    def test_the_wait_is_capped(self):
        from pipeline import llm
        t = [0.0]
        with mock.patch.dict(os.environ, {'OLLAMA_MODEL': 'qwen3.5:9b', 'OLLAMA_YIELD': '1'}), \
                mock.patch.object(llm, '_requests', self.fake([['other:1b']])):
            waited = llm.yield_to_others('qwen3.5:9b', sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0])
        self.assertGreaterEqual(waited, llm.FOREIGN_WAIT_S)
        self.assertLess(waited, llm.FOREIGN_WAIT_S + llm.FOREIGN_POLL_S + 1)


class LengthFollowsFacts(unittest.TestCase):
    """User 2026-11-15: one fact beat per usable fact, at most 3 no-fact beats besides hook, setup and loop, and a
    shorter video (down to 30 s) when facts are thin."""

    def test_thin_facts_make_a_short_video_and_many_facts_a_full_one(self):
        self.assertEqual(grounding.beats_for(2, 45, 2.46), 7)
        self.assertEqual(grounding.beats_for(6, 45, 2.46), 11)
        self.assertEqual(grounding.beats_for(12, 45, 2.46), 11)          # never more than the brief's length holds
        roles = grounding.skeleton('myth_vs_fact', 7)
        facts = {k: f's{k}' for k, r in enumerate(roles) if r in ('twist', 'payoff')}
        self.assertEqual(grounding.planned_seconds(roles, facts, 45, 2.46), 30)
        roles = grounding.skeleton('myth_vs_fact', 11)
        facts = {k: f's{k}' for k, r in enumerate(roles) if r not in ('hook', 'setup', 'problem', 'loop')}
        self.assertGreater(grounding.planned_seconds(roles, facts, 45, 2.46), 38)

    def test_middle_beats_with_no_fact_are_cut_to_three(self):
        roles = grounding.skeleton('myth_vs_fact', 12)
        facts = {k: 's1' for k, r in enumerate(roles) if r in ('twist', 'payoff', 'reveal')}
        new_roles, new_facts = grounding.trim(roles, facts)
        empty = [k for k, r in enumerate(new_roles) if k not in new_facts and r not in ('hook', 'setup', 'loop')]
        self.assertLessEqual(len(empty), grounding.MAX_NON_FACT)
        self.assertEqual([new_roles[k] for k in new_facts], [r for r in new_roles if r in ('twist', 'reveal', 'payoff')])
        for need in ('hook', 'problem', 'twist', 'payoff', 'loop'):
            self.assertIn(need, new_roles)
        self.assertTrue(any(r in ('stakes', 'clue', 'reason') for r in new_roles))   # the gate's rising beat stays


class HookFromSurprise(unittest.TestCase):
    """User 2026-11-15: "Your yawn came from a stranger" gives it away; "Believing this hides a secret" says nothing."""

    def yawn(self):
        from pipeline.models import Episode
        twist = Source(id='s6', claim='Yawn contagion in humans is predicted only by social bonding.', url='https://doi.org/z',
                       quote='Contagion was greatest in response to kin, then friends, then acquaintances, and lastly strangers.')
        ep = Episode(slug='yawn', topic='Why do we yawn?', meta=dict(interpretation=dict(
            question='Why do we yawn?', misconception='We yawn because we are bored.', myth_subjects=['boredom'])))
        return ep, twist

    def test_a_hook_naming_the_answer_or_saying_nothing_fails(self):
        ep, twist = self.yawn()
        words = grounding.answer_words(twist, ep)
        self.assertIn('stranger', words)
        self.assertNotIn('yawn', words)                               # the topic's own word may be said
        self.assertIn('stranger', grounding.names_answer('Your yawn came from a stranger.', words))
        self.assertEqual(grounding.names_answer('Why does one yawn set off a whole room?', words), '')
        judge = lambda s, u, sc: dict(points='secret' not in u, why='')
        self.assertFalse(grounding.points_to_subject('Believing this hides a secret.', ep, None, words, judge))
        self.assertTrue(grounding.points_to_subject('Why does one yawn set off a room?', ep, None, words, judge))
        oil = ep.model_copy(update=dict(topic='The real origin of crude oil'))
        asked = []
        self.assertTrue(grounding.points_to_subject('From dust to dark gold.', oil, None, (),
                                                    lambda *a: asked.append(a) or dict(points=True)))
        self.assertEqual(len(asked), 1)                               # no topic word: the judge decided

    def test_facts_are_ranked_by_surprise_and_the_hook_is_built_from_the_top_one(self):
        from pipeline import bestof
        ep, twist = self.yawn()
        facts = [Source(id='s1', claim='Dopamine regulates yawning.', url='https://doi.org/a'), twist,
                 Source(id='s3', claim='Even dogs catch human yawns.', url='https://doi.org/b')]
        order = grounding.surprise_order(facts, ep, lambda *a: dict(order=['s3', 'nope', 's1']))
        self.assertEqual(order, ['s3', 's1', 's6'])
        self.assertEqual(grounding.surprise_order(facts, ep, None), ['s1', 's6', 's3'])
        plan = [dict(role='hook', kind='question', fact_ids=[], claim='', hook_fact='s3',
                     answer_words=grounding.answer_words(twist, ep)),
                dict(role='twist', kind='fact', fact_ids=['s6'], claim='Only social bonds make yawns spread.'),
                dict(role='loop', kind='callback', fact_ids=[], claim='')]
        ep.meta['interpretation']['twist'] = dict(id='s6')
        base = BestOfN.ask(type('T', (), {})(), ['Your yawn came from a stranger.', 'Can your dog catch your yawn?'])
        # the giveaway is judged by meaning (user 2026-11-15): the judge is asked against the answer
        judged = []
        gives = ('stranger', 'closeness')
        ask = lambda s, u, sc: dict(points=True, why='') if s == grounding.POINTS_SYSTEM else (
            judged.append(u) or dict(reveals=any(w in u.split('Hook:')[1] for w in gives), why='it says who')
            if s == grounding.REVEALS_SYSTEM else base(s, u, sc))
        prompts = []
        lines = ['Your yawn came from a stranger.', 'Your yawn came from closeness.', 'Can your dog catch your yawn?']
        write = lambda s, u, sc: prompts.append(u) or dict(lines=lines)
        e = bestof.write_beat(ep, facts, plan, 0, [], 'twist', (3, 8), ask, write=write)
        self.assertIn('gives the answer away', e['rejected']['Your yawn came from a stranger.'])
        self.assertIn('gives the answer away', e['rejected']['Your yawn came from closeness.'])   # no answer word in it
        self.assertIn('Answer: Only social bonds make yawns spread.', judged[0])
        self.assertEqual(e['line'], 'Can your dog catch your yawn?')
        self.assertIn('Even dogs catch human yawns.', prompts[0])     # built from the most surprising fact
        self.assertIn('Never use these words', prompts[0])


class DeeperResearch(unittest.TestCase):
    def test_sub_questions_come_from_the_model_or_the_templates(self):
        from pipeline import llm, search
        with mock.patch.object(llm, 'generate_json', side_effect=llm.LLMError('down')):
            subs = search.subquestions('Why the sky is blue')
        self.assertEqual(len(subs), len(search.ASPECTS))
        self.assertEqual(subs[0], 'what is Why the sky is blue')
        six = [f'sky blue question number {k}' for k in range(6)]
        with mock.patch.object(llm, 'generate_json', return_value=dict(subquestions=six[:5] + ['x'])):
            subs = search.subquestions('Why the sky is blue')
        self.assertEqual(subs[:5], six[:5])
        self.assertEqual(subs[5], 'Why the sky is blue history discovery')   # a one-word answer: the template one
        self.assertEqual(search.FACTS_PER_PAGE, 3)


class MythNamesItsSubject(unittest.TestCase):
    def test_a_myth_line_names_what_the_misconception_is_about(self):
        # 2026-11-15 crude oil -6: the myth beat said the truth ("ancient sea creature remains")
        from pipeline import bestof
        interp = plan_episode().meta['interpretation']
        self.assertFalse(bestof.names_myth("People believe it's ancient sea creature remains.", interp))
        self.assertTrue(bestof.names_myth('Many think oil comes from dinosaur bones.', interp))
        self.assertTrue(bestof.names_myth('Anything at all.', {}))


class RewriteKeepsTheAnswer(unittest.TestCase):
    def test_a_self_repair_rewrite_of_the_payoff_still_answers_the_hook(self):
        # 2026-11-15 crude oil -6: "turned" unheard -> the payoff rewritten -> "the hook is not answered in the payoff"
        from pipeline import bestof
        ep = plan_episode()
        ep.sources = list(OIL)
        ep.meta['fact_plan'] = dict(twist='s7', beats=[
            dict(role='hook', kind='question', fact_ids=[], claim=''),
            dict(role='twist', kind='fact', fact_ids=['s7'], claim='Oil came from tiny sea plants and animals.'),
            dict(role='payoff', kind='fact', fact_ids=['s8'], claim='Heat and pressure turned the remains into oil.'),
            dict(role='loop', kind='callback', fact_ids=[], claim='')])
        from pipeline.models import Beat
        ep.beats = [b for b in __import__('test_fact_check').host_episode().beats[:4]]
        for b, n, ids in zip(ep.beats, ['What is in your tank?', 'Tiny sea plants and animals made the oil.',
                                        'Heat and pressure turned the remains into oil.', 'Now you know.'],
                             [[], ['s7'], ['s8'], []]):
            b.narration, b.source_ids = n, ids
        ep.beats[0].role, ep.beats[1].role, ep.beats[2].role, ep.beats[3].role = 'hook', 'twist', 'payoff', 'loop'
        t = type('T', (), {})()
        ask = BestOfN.ask(t, ['Heat and pressure changed old remains into oil.',
                              'Heat and pressure cooked tiny sea plants and animals into oil.'])
        line = bestof.rewrite_beat(ep, ep.beats[2].id, avoid=['turned'], ask=ask)
        self.assertEqual(line, 'Heat and pressure cooked tiny sea plants and animals into oil.')


class MythFallbackAndExamples(unittest.TestCase):
    def test_a_myth_beat_with_no_survivor_says_the_misconception(self):
        # 2026-11-15 deep bench: the yawn setup fell back to "Here is the surprise."
        from pipeline import bestof
        plan = [dict(role='hook', kind='question', fact_ids=[], claim=''),
                dict(role='setup', kind='myth', fact_ids=[], claim=''), dict(role='loop', kind='callback', fact_ids=[], claim='')]
        t = type('T', (), {})()
        e = bestof.write_beat(plan_episode(), OIL, plan, 1, ['Hook?'], 'loop', (5, 12), BestOfN.ask(t, []))
        self.assertEqual(e['line'], 'Many think oil comes from dinosaurs.')

    def test_the_writer_prompt_names_no_benchmark_topic(self):
        # "That black liquid gold of a sigh" in the yawn payoff came from the writer's own example
        from pipeline import bestof
        for word in ('oil', 'gold', 'dinosaur', 'yawn', 'sky', 'rome', 'roman', 'interest'):
            self.assertNotRegex(bestof.WRITE_SYSTEM.lower(), rf'\b{word}')


class SameEvent(unittest.TestCase):
    def test_a_fact_sharing_only_the_topic_name_with_the_twist_is_not_rescued(self):
        # 2026-11-15 deep bench: "the 1798 Roman Republic" shared "Roman", "Republic" with the twist fact
        from pipeline.models import Episode
        twist = Source(id='s1', claim='The ultimate cause of the Roman Republic fall was immense wealth from its empire.',
                       url='https://doi.org/a')
        later = Source(id='s2', claim='The Roman Republic of 1798 was a sister republic of France.', url='https://doi.org/b')
        ep = Episode(slug='rome', topic='Why the Roman Republic fell',
                     meta=dict(interpretation=dict(question='Why did the Roman Republic fall?', twist=dict(id='s1'))))
        self.assertEqual(grounding.on_topic([twist, later], ep, lambda *a: dict(helps=False)), set())


class FactCheckRewrites(unittest.TestCase):
    def test_a_rewrite_that_leaves_a_cut_clause_is_refused(self):
        # 2026-11-15 deep bench (compound interest b05): "Let time work for you:."
        ask = lambda s, u, sc: dict(sentences=['Let time work for you:.', 'Let time grow your savings.'])
        got = entail.rewrites('Let time work for you: higher rates make savings soar.', 's1: savings grow', '', '', ask)
        self.assertEqual(got, ['Let time grow your savings.'])


class WriterModel(unittest.TestCase):
    def test_the_writer_defaults_to_the_judge_model(self):
        with mock.patch.dict(os.environ, {'OLLAMA_MODEL': 'qwen3.5:9b', 'OLLAMA_WRITER_MODEL': ''}):
            self.assertEqual(config.ollama_writer_model(), 'qwen3.5:9b')
        with mock.patch.dict(os.environ, {'OLLAMA_MODEL': 'qwen3.5:9b', 'OLLAMA_WRITER_MODEL': 'qwen3:14b'}):
            self.assertEqual(config.ollama_writer_model(), 'qwen3:14b')
            self.assertEqual(config.ollama_model(), 'qwen3.5:9b')

    def test_the_writer_call_names_its_model(self):
        from pipeline import bestof, llm
        seen = {}
        fake = lambda *a, **kw: seen.update(kw) or dict(lines=[])
        with mock.patch.dict(os.environ, {'OLLAMA_WRITER_MODEL': 'qwen3:14b', 'SCRIPT_PROVIDER': 'ollama'}), \
                mock.patch.object(llm, 'generate_json', fake):
            bestof.write_ask()('s', 'u', {})
        self.assertEqual(seen['model'], 'qwen3:14b')


class LabelsFromTheClaim(unittest.TestCase):
    def episode(self):
        ep = host_episode()
        b = ep.beats[1]
        b.narration = 'Heat and pressure turned the buried remains into crude oil.'
        b.on_screen_text = 'Deep heat source'
        ep.meta['fact_plan'] = dict(beats=[dict(role=x.role, kind='fact', fact_ids=[], claim='') for x in ep.beats])
        ep.meta['fact_plan']['beats'][1]['claim'] = 'Heat and pressure turned the remains into crude oil.'
        return ep, b

    def test_an_invented_label_is_written_again_from_the_claim(self):
        ep, b = self.episode()
        users = []
        ask = lambda s, u, sc: users.append(u) or dict(texts=['Heat and pressure'])
        lab = grounding.ground_labels(ep, ask=ask)
        self.assertEqual(b.on_screen_text, 'Heat and pressure')
        self.assertIn('was "Deep heat source"', users[0])
        self.assertIn(dict(beat=b.id, field='on-screen text', was='Deep heat source', now='Heat and pressure'),
                      lab['changed'])

    def test_a_label_that_is_still_invented_is_dropped_and_good_ones_stay(self):
        ep, b = self.episode()
        lab = grounding.ground_labels(ep, ask=lambda s, u, sc: dict(texts=['Surface soil']))
        self.assertEqual(b.on_screen_text, '')
        self.assertEqual([c['now'] for c in lab['changed'] if c['beat'] == b.id], [''])
        ep, b = self.episode()
        b.on_screen_text = 'Buried remains'
        lab = grounding.ground_labels(ep, ask=lambda *a: {})
        self.assertEqual(b.on_screen_text, 'Buried remains')         # from the narration: kept as it is
        b.on_screen_text = 'MYTH'
        lab2 = grounding.ground_labels(ep, ask=lambda *a: {})
        self.assertEqual(b.on_screen_text, 'MYTH')
        self.assertFalse([c for c in lab['changed'] + lab2['changed'] if c['beat'] == b.id])


class Fillers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(config, 'EPISODES_DIR', Path(self.tmp.name))
        p.start()
        self.addCleanup(p.stop)
        self.ep = host_episode()
        self.b = self.ep.beats[1]
        self.b.narration = 'Hmm. Is that actually right?'
        self.ep.approvals['script'] = self.ep.script_digest()
        store.save(self.ep, Path(self.tmp.name) / self.ep.slug)

    def test_a_filler_is_dropped_never_swapped(self):
        # 2026-11-15 crude oil b03: "Hmm" was not heard and the swap made it "Yes, yes. Is that actually right?"
        self.assertEqual(repair.drop_filler('Hmm. Is that actually right?', 'Hmm'), 'Is that actually right?')
        self.assertEqual(repair.drop_filler('Well, that is wrong.', 'well'), 'That is wrong.')
        self.assertEqual(repair.drop_filler('Wait. Oh, really?', 'oh'), 'Wait. Really?')
        self.assertEqual(repair.drop_filler('Oh!', 'Oh'), '')        # nothing would be left: the line stays
        never = lambda *a: self.fail('a filler is never sent to the swap model')
        self.assertEqual(repair.swap_word(self.ep.slug, self.ep, self.b.id, 'Hmm', write=never), repair.DROPPED)
        self.assertEqual(self.b.narration, 'Is that actually right?')
        self.assertEqual(self.ep.meta['approval_log'][-1]['swapped']['now'], repair.DROPPED)

    def test_an_unheard_filler_is_dropped_at_once_without_a_slower_take(self):
        tl = dict(beats=[dict(id=x.id, start=k, end=k + 1, words=[[w, k] for w in x.narration.split()])
                         for k, x in enumerate(self.ep.beats)])
        report = dict(summary=dict(words=False, all=False), words=dict(missing=['Hmm'], pass_=False))
        ep_data = json.loads((Path(self.tmp.name) / self.ep.slug / 'episode.json').read_text())
        actions = repair.diagnose(report, tl, ep_data, {})
        self.assertEqual(actions[0]['hint'], dict(swap_word='Hmm'))
        applied = repair.run_round(self.ep.slug, report, tl, 1, write=lambda *a: NO_CLAIMS)
        self.assertIn('dropped the filler "Hmm"', applied[0]['fix'])
        saved, _ = store.load(self.ep.slug)
        self.assertEqual(next(x for x in saved.beats if x.id == self.b.id).narration, 'Is that actually right?')
        self.assertTrue(saved.is_approved('script'))

    def test_well_inside_a_sentence_is_a_word_not_a_filler(self):
        self.b.narration = 'It works well.'
        asked = []
        write = lambda s, u, sc: (asked.append(s) or dict(replacement='fine', line='It works fine.')
                                  if s == repair.SWAP_SYSTEM else NO_CLAIMS)
        self.assertEqual(repair.swap_word(self.ep.slug, self.ep, self.b.id, 'well', write=write), 'fine')
        self.assertEqual(asked[0], repair.SWAP_SYSTEM)


class Bench(unittest.TestCase):
    def test_topics_and_the_comparison_table(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'bench'))
        import score
        rows = score.topics()
        self.assertGreaterEqual(len(rows), 5)
        self.assertTrue(any('crude oil' in r['topic'].lower() for r in rows))
        t = dict(topic='X', clean=True, seconds=100.0, overall=0.8,
                 scores=dict(hook=4, flow=3, accuracy=1.0, rewrite=0.1, facts=11, usable_facts=9, filler=2))
        a = dict(label='a', topics=[t]); a['summary'] = score.summary(a)
        b = dict(label='b', topics=[dict(t, clean=False, overall=0.6)]); b['summary'] = score.summary(b)
        table = score.compare(a, b)
        self.assertIn('| clean | 1.0 | 0.0 | -1 |', table)
        self.assertIn('| X | 4/3/1.0/0.1/yes/100/11(9)/2/- | 4/3/1.0/0.1/NO/100/11(9)/2/- |', table)   # no core yet
        self.assertIn('| facts | 11.0 | 11.0 | +0 |', table)
        self.assertIn('| filler | 2.0 | 2.0 | +0 |', table)
        self.assertEqual(score.overall(t['scores'], True), round((0.8 + 0.6 + 1 + 0.9 + 1) / 5, 3))


if __name__ == '__main__':
    unittest.main()


class LengthFollowsTheScript(unittest.TestCase):
    """2026-12-23 app runs (free 9B): painkillers 36.9 s for 44 and cats 33 s for 41, both failing only the duration
    QA: the narration came in at ~80 % of its word budget and nothing filled the rest."""

    def ep(self, words, budget=96, rate=2.35, target=41):
        from pipeline.models import Episode
        from test_auto_and_qa_fixes import host_episode
        e = host_episode()
        e.target_length = target
        e.meta['length_plan'] = dict(word_budget=budget, rate=rate, seconds=target)
        per = max(1, words // len(e.beats))
        for b in e.beats:
            b.narration = ' '.join(['word'] * per)
        return e

    def test_a_short_narration_gets_the_target_its_words_fill(self):
        from pipeline import script
        e = self.ep(words=78)
        n = e.word_count()
        note = script.fit_length(e)
        self.assertEqual(e.target_length, max(30, round(n / 2.35)))
        self.assertIn('the target is now', note)
        self.assertEqual(e.meta['length_plan']['fitted_from'], 41)

    def test_a_full_narration_keeps_its_target_and_the_floor_holds(self):
        from pipeline import script
        e = self.ep(words=90)
        self.assertEqual(script.fit_length(e), '')
        self.assertEqual(e.target_length, 41)
        e = self.ep(words=40)
        script.fit_length(e)
        self.assertEqual(e.target_length, 30)                    # never under 30 s

    def test_a_long_narration_gets_a_longer_target_up_to_the_brief(self):
        """2026-12-24 inflation: 99 words for 83, a 32 s target, a 39.6 s video."""
        from pipeline import script
        e = self.ep(words=99, budget=83, rate=2.58, target=32)
        e.meta['length_plan']['brief_seconds'] = 45
        n = e.word_count()
        script.fit_length(e)
        self.assertEqual(e.target_length, min(45, round(n / 2.58)))
        e = self.ep(words=200, budget=83, rate=2.58, target=32)
        e.meta['length_plan']['brief_seconds'] = 45
        script.fit_length(e)
        self.assertEqual(e.target_length, 45)                    # never past the brief


class ThinResearchLooksAgain(unittest.TestCase):
    def test_fewer_than_four_on_topic_facts_search_again(self):
        """2026-12-23: voice and Great Fire had 2 on-topic facts, and 5 of 7 beats stated nothing."""
        from unittest import mock
        from pipeline import story
        from pipeline.models import Episode, Source
        ep = Episode(slug='voice', topic='why does my voice sound weird on recordings')
        facts = [Source(id=f's{k}', claim=f'Fact {k} about voices.', url='https://www.example.edu/a', quote=f'q{k}')
                 for k in (1, 2)]
        interp = dict(question='Why does my voice sound different on recordings?',
                      angle='Bone conduction adds low tones you never hear on a recording.')
        asked = []

        def search_claim(text):
            asked.append(text)
            claim = ('Bone conduction carries low tones to the inner ear.' if len(asked) == 1 else
                     'People rate their own recorded voice as less pleasant than others do.')
            return [f'{text} site:edu'], [dict(claim=claim,
                                               quote=f'bone {len(asked)}', url='https://www.nih.gov/x', title='t')]
        with mock.patch('pipeline.grounding.on_topic', return_value={'s1', 's2'}):
            got, notes = story.deepen(ep, interp, facts, Path(tempfile.mkdtemp()), None, search_claim=search_claim,
                                      ask=lambda *a: {})
        self.assertEqual(asked, [interp['angle'], interp['question']])
        self.assertEqual(len(got), 4)
        self.assertIn('thin research (2 on-topic facts)', notes[0])
        with mock.patch('pipeline.grounding.on_topic', return_value={'s1', 's2', 's3', 's4'}):
            got, notes = story.deepen(ep, interp, facts, Path(tempfile.mkdtemp()), None, search_claim=search_claim,
                                      ask=lambda *a: {})
        self.assertEqual((len(got), notes), (2, []))                   # enough facts: no search
