"""The speed cuts of 2026-12-24 (user: "21 minutes and 25 minutes just for painting is way too much ... no one is going
to wait for 70 minutes for one reel"): at most MAX_NEW new paintings per free video, a one-item diagram shown on the
scene next to it, a painted scene never counted as an empty frame, a rewritten line that copies a later one refused,
and the voice checked before the render. Nothing is painted, voiced or rendered here."""
import os
import unittest
from unittest import mock

from pipeline import auto, qa, scenecap, whole
from pipeline.models import EffectCue, GraphicCue, InsertCue, SplitCue
from test_auto_and_qa_fixes import host_episode

os.environ['STICK_EMBED'] = '0'                       # shared words stand in for the embedding model


def free_episode():
    ep = host_episode()
    ep.meta = dict(ep.meta or {}, script=dict(provider='ollama'))
    return ep


def paint_every_beat(ep, scenes):
    for b, (key, scene) in zip(ep.beats, scenes):
        b.shot.visual = 'insert'
        b.shot.insert = InsertCue(key=key, scene=scene, effects=[])
        b.shot.graphic = None
        b.shot.split = None


SCENES = [('onion-eye-gas', 'a sliced onion releasing gas toward an eye'),
          ('kitchen-onion-board', 'a sliced onion on a kitchen cutting board'),
          ('lab-overlay', 'a microscope view of an eye with red text overlay GOGGLES'),
          ('onion-cells-bubbles', 'bubbles rising from onion cells'),
          ('gas-cloud-board', 'a grey gas cloud over a cutting board with an onion'),
          ('strange-name-gas', "That gas has a strange name you won't forget., no people, warm natural light"),
          ('onion-gas-eye-closeup', 'onion gas reaching the water of an eye'),
          ('onion-tears-kitchen', 'a kitchen with a sliced onion and a tissue')]


class AtMostFourNewPaintings(unittest.TestCase):
    def setUp(self):
        self.ep = free_episode()
        paint_every_beat(self.ep, SCENES)
        self.n = min(len(self.ep.beats), len(SCENES))

    def new_keys(self, lib=None):
        from pipeline import inserts
        lib = {} if lib is None else lib
        return {b.shot.insert.key for b in self.ep.beats[:self.n] if inserts.lacks(lib, b.shot.insert.key, self.ep.slug)}

    def test_only_four_scenes_are_painted_and_every_beat_still_shows_one(self):
        notes = scenecap.cap(self.ep, lib={}, most=4)
        self.assertLessEqual(len(self.new_keys()), 4)
        self.assertTrue(all(b.shot.visual == 'insert' and b.shot.insert.key for b in self.ep.beats[:self.n]))
        self.assertTrue(notes and all('at most 4 new paintings' in n for n in notes))

    def test_the_hook_keeps_its_scene_and_weak_descriptions_go_first(self):
        scenecap.cap(self.ep, lib={}, most=4)
        keys = self.new_keys()
        self.assertIn('onion-eye-gas', keys)                       # the hook's
        self.assertNotIn('lab-overlay', keys)                      # text on the picture
        self.assertNotIn('strange-name-gas', keys)                 # a narration line as a scene

    def test_a_reused_own_scene_gets_a_camera_move(self):
        scenecap.cap(self.ep, lib={}, most=4)
        moved = [b for b in self.ep.beats[:self.n] if any(e.kind == 'push' for e in b.shot.insert.effects)]
        self.assertTrue(moved)

    def test_a_close_library_scene_is_used_before_this_videos_own(self):
        lib = {'kitchen-onion-board-old': dict(scene='a sliced onion on a kitchen cutting board', file='')}
        with mock.patch.object(scenecap, 'LIBRARY_MIN', 0.5):
            scenecap.cap(self.ep, lib=lib, most=1)
        self.assertIn('kitchen-onion-board-old', [b.shot.insert.key for b in self.ep.beats[:self.n]])

    def test_crossfades_to_unpainted_variants_go_first(self):
        paint_every_beat(self.ep, SCENES[:3])
        for b in self.ep.beats[3:]:
            b.shot.visual, b.shot.insert = 'character', None
        self.ep.beats[0].shot.insert.effects = [EffectCue(kind='crossfade', anchor='', at='', detail='the same, at night'),
                                                EffectCue(kind='crossfade', anchor='', at='', detail='the same, in rain')]
        notes = scenecap.cap(self.ep, lib={}, most=4)
        self.assertEqual([e.kind for e in self.ep.beats[0].shot.insert.effects], [])
        self.assertEqual(len(notes), 2)

    def test_the_two_halves_of_a_split_stay_different(self):
        b = self.ep.beats[2]
        b.shot.visual = 'split'
        b.shot.split = SplitCue(key='onion-eye-gas-bottom', scene='a sliced onion releasing gas toward an eye',
                                labels=['Myth', 'Fact'], anchors=['', ''])
        scenecap.cap(self.ep, lib={}, most=2)
        self.assertNotEqual(b.shot.insert.key, b.shot.split.key)

    def test_under_the_cap_nothing_changes(self):
        before = [b.shot.insert.key for b in self.ep.beats[:self.n]]
        self.assertEqual(scenecap.cap(self.ep, lib={}, most=20), [])
        self.assertEqual([b.shot.insert.key for b in self.ep.beats[:self.n]], before)

    def test_only_the_free_version_is_capped_by_auto(self):
        paid = host_episode()
        paint_every_beat(paid, SCENES)
        self.assertFalse(scenecap.free(paid))
        with mock.patch.object(scenecap, 'cap', side_effect=AssertionError('the paid path is not capped')):
            auto.fix_script(paid)
        self.assertTrue(scenecap.free(self.ep))
        self.assertTrue(scenecap.free(dict(meta=dict(script=dict(provider='ollama')))))


class OneItemDiagram(unittest.TestCase):
    def test_it_is_shown_on_the_scene_of_the_beat_next_to_it(self):
        ep = host_episode()
        paint_every_beat(ep, SCENES[:2])
        b = ep.beats[2]
        b.shot.visual, b.shot.insert = 'graphic', None
        b.shot.graphic = GraphicCue(kind='cards', items=['Propanethial S-oxide'], anchors=[], detail='')
        notes = auto.fix_script(ep)
        self.assertEqual(b.shot.visual, 'insert')
        self.assertEqual(b.shot.insert.key, 'kitchen-onion-board')    # the beat before it
        self.assertEqual([e.kind for e in b.shot.insert.effects], ['label', 'push'])
        self.assertTrue(any('scene of the beat next to it' in n for n in notes))


class PaintedScenesAreNotEmptyFrames(unittest.TestCase):
    def test_spans_cover_painted_beats_and_their_gaps_not_diagrams(self):
        tl = dict(beats=[dict(id='b01', start=0.3, end=2.0), dict(id='b02', start=2.2, end=5.0),
                         dict(id='b03', start=5.2, end=8.0)])
        ep = dict(beats=[dict(id='b01', shot=dict(visual='insert')), dict(id='b02', shot=dict(visual='graphic')),
                         dict(id='b03', shot=dict(visual='split'))])
        self.assertEqual(qa.painted_spans(tl, ep), [(0.3, 2.2), (5.2, 8.0)])

    def test_a_painted_span_counts_as_filled(self):
        import numpy as np
        blank = np.full((4, 480, 270, 3), 200, np.uint8).tobytes()      # 1 s of blank paper at 4 fps
        run = mock.Mock(return_value=mock.Mock(stdout=blank))
        with mock.patch.object(qa.subprocess, 'run', run):
            self.assertFalse(qa.fill_check('v.mp4')['pass_'])
            self.assertTrue(qa.fill_check('v.mp4', painted=[(0.0, 1.0)])['pass_'])


class ARewriteThatCopiesALaterLine(unittest.TestCase):
    def test_is_a_repeat(self):
        ctx = dict(pbs=[dict(role=r, kind='fact') for r in ('hook', 'setup', 'problem', 'payoff', 'loop')])
        lines = ['What makes onions cry?', 'We all know the sting hurts.', 'But why does a simple cut cause such pain?',
                 'An enzyme makes a gas.', 'Slice again.']
        trial = lines[:1] + [lines[2]] + lines[2:]
        self.assertNotIn(1, whole.repeats(trial, ctx))              # the old check flagged only the later line
        self.assertTrue(whole.repeats_line(lines, trial, 1, ctx))
        self.assertFalse(whole.repeats_line(lines, lines[:1] + ['Your eyes start to sting.'] + lines[2:], 1, ctx))


class ARepairJudgesItsCandidatesBestFirst(unittest.TestCase):
    def test_the_judge_stops_at_the_first_ranked_line_that_passes(self):
        from pipeline import bestof
        cands = ['Line one is here.', 'Line two is here.', 'Line three is here.', 'Line four is here.']
        judged = []
        ctx = dict(pbs=[dict(role='hook', kind='fact'), dict(role='setup', kind='fact'), dict(role='loop', kind='fact')],
                   answer_words=[], core='', by={}, hook_fact='', words=[(3, 8)] * 3, research=['', '', ''],
                   interp={}, ids=[[], [], []], episode=mock.Mock(slug='x'))

        def judge(c, k, lines, ctx, ask):
            judged.append(c)
            return ('fails' if c == 'Line three is here.' else '', [])
        with mock.patch.object(bestof, 'candidates', return_value=cands), \
                mock.patch.object(bestof, 'rank', side_effect=lambda kind, left, *a: (left.index('Line three is here.')
                                                                                      if 'Line three is here.' in left else len(left) - 1, '')), \
                mock.patch.object(whole, 'code_problem', return_value=''), \
                mock.patch.object(whole, 'judge_problem', side_effect=judge), \
                mock.patch.object(bestof, 'shapes', return_value=()):
            line, _, tried = whole.fix_line(ctx, ['A hook?', 'Old line.', 'The end.'], 1, 'why', lambda *a: {}, None)
        self.assertEqual(judged, ['Line three is here.', 'Line four is here.'])   # 2 judged, not 4
        self.assertEqual(line, 'Line four is here.')
        self.assertEqual(tried, cands)


class TheJudgeWritesAShortWhy(unittest.TestCase):
    def test_every_why_is_capped_and_nothing_else_changes(self):
        from pipeline import entail, grounding, llm
        got = llm.short_why(entail.CLAIM_SCHEMA)
        self.assertEqual(got['properties']['why']['maxLength'], llm.WHY_CHARS)
        self.assertNotIn('maxLength', entail.CLAIM_SCHEMA['properties']['why'])        # the shared schema is untouched
        self.assertEqual({k: v for k, v in got['properties'].items() if k != 'why'},
                         {k: v for k, v in entail.CLAIM_SCHEMA['properties'].items() if k != 'why'})
        pairs = llm.short_why(grounding.FLOW_SCHEMA)['properties']['pairs']['items']['properties']
        self.assertEqual(pairs['why']['maxLength'], llm.WHY_CHARS)                      # nested too

    def test_the_why_comes_after_the_verdict_in_every_judge(self):
        from pipeline import bestof, entail, grounding
        for sc in (entail.CHECK_SCHEMA, entail.CLAIM_SCHEMA, entail.LINE_SCHEMA, bestof.BELIEF_SCHEMA, bestof.RANK_SCHEMA,
                   bestof.ASSERTS_SCHEMA, grounding.ON_TOPIC_SCHEMA, grounding.POINTS_SCHEMA, grounding.REVEALS_SCHEMA,
                   grounding.STATES_SCHEMA, whole.SCORE_SCHEMA):
            self.assertEqual(list(sc['properties'])[-1], 'why')


class VoiceCheckedBeforeTheRender(unittest.TestCase):
    def tl(self):
        return dict(duration=30.0, target=30, beats=[dict(id='b01', words=[('Onions', 0.4), ('sting', 0.9)]),
                                                     dict(id='b02', words=[('lachrymatory', 1.5)])])

    def test_the_words_and_the_length_are_judged_as_the_full_qa_judges_them(self):
        heard = [dict(w='Onions', s=0.4, e=0.8), dict(w='sting', s=0.9, e=1.2)]
        with mock.patch.object(qa, 'heard_words', return_value=heard), mock.patch.object(qa, '_lexicon', return_value={}):
            r = qa.voice_report('master.wav', self.tl())
        self.assertTrue(r['duration']['pass_'])
        self.assertFalse(r['words']['pass_'])
        self.assertIn('lachrymatory', r['words']['missing'])
        self.assertFalse(r['summary']['all'])

    def test_a_free_video_is_rendered_again_at_most_once(self):
        from pipeline import repair
        self.assertEqual(repair.RENDER_ROUNDS, 1)
        self.assertGreater(repair.MAX_ROUNDS, repair.RENDER_ROUNDS)   # the voice gets the escalation, in seconds


class AudioPeakAfterTheEncode(unittest.TestCase):
    """The AAC encode can push a clean master over the true-peak ceiling: the free mux measures it and tries again."""

    def mux(self, free, peaks):
        import subprocess
        import sys
        from pathlib import Path
        from pipeline import config, sfx
        sys.path.insert(0, str(config.ROOT / 'scripts/motion_test'))
        import episode_runner
        r = episode_runner.Runner.__new__(episode_runner.Runner)
        rates = []
        run = lambda argv, check: rates.append(argv[argv.index('-b:a') + 1])
        with mock.patch.object(episode_runner.Runner, 'free', new_callable=mock.PropertyMock, return_value=free), \
                mock.patch.object(subprocess, 'run', side_effect=run), \
                mock.patch.object(sfx, 'loudness', side_effect=[dict(true_peak_dbtp=p) for p in peaks]):
            used = r.mux(Path('v.mp4'), Path('a.wav'), Path('f.mp4'), 30.0)
        return used, rates

    def test_a_peak_over_the_ceiling_is_encoded_again_at_a_higher_bitrate(self):
        self.assertEqual(self.mux(True, [1.6, -3.2]), ('256k', ['192k', '256k']))

    def test_a_clean_encode_is_kept(self):
        self.assertEqual(self.mux(True, [-3.2]), ('192k', ['192k']))

    def test_the_paid_path_encodes_once_as_before(self):
        self.assertEqual(self.mux(False, []), ('192k', ['192k']))


if __name__ == '__main__':
    unittest.main()
