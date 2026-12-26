"""The free path's MLX backend (STICK_FREE_LLM=mlx): the schema check that stands in for Ollama's grammar, the switch,
the batched questions (each its own prompt) and the unload before FLUX."""
import json
import os
import unittest
from unittest import mock

from pipeline import batch, config, llm

SCHEMA = dict(type='object', required=['supported', 'why'], properties=dict(
    supported=dict(type='boolean'), why=dict(type='string', maxLength=10),
    kind=dict(type='string', enum=['fact', 'belief']), items=dict(type='array', maxItems=2, items=dict(type='integer'))))


class Shape(unittest.TestCase):
    def test_a_reply_in_a_code_fence_or_after_a_word_is_read(self):
        self.assertEqual(llm.parse_json('Sure:\n```json\n{"a": 1}\n```'), {'a': 1})
        self.assertIsNone(llm.parse_json('no json here'))
        self.assertIsNone(llm.parse_json('[1, 2]'))

    def test_what_fits_passes_and_long_strings_and_lists_are_cut_as_the_grammar_would(self):
        v = dict(supported=True, why='a very long reason', items=[1, 2, 3])
        self.assertEqual(llm.conforms(v, SCHEMA), [])
        self.assertEqual(v['why'], 'a very lon')
        self.assertEqual(v['items'], [1, 2])

    def test_wrong_types_missing_keys_and_values_outside_the_enum_are_refused(self):
        self.assertTrue(llm.conforms(dict(why='x'), SCHEMA))                        # missing "supported"
        self.assertTrue(llm.conforms(dict(supported='yes', why='x'), SCHEMA))       # a string for a boolean
        self.assertTrue(llm.conforms(dict(supported=True, why='x', kind='rumour'), SCHEMA))
        self.assertTrue(llm.conforms(dict(supported=True, why='x', items=[True]), SCHEMA))   # a bool is not an integer


def fake_server(texts):
    """requests.post for the MLX server: /generate answers from texts in turn."""
    calls = []

    def post(url, json=None, timeout=None):
        calls.append((url, json))
        r = mock.Mock(status_code=200)
        if url.endswith('/generate'):
            t = texts.pop(0)
            r.json = lambda: dict(results=[dict(text=t, input=50, output=9, seconds=0.4, done_reason='stop')])
        return r
    return post, calls


class Backend(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {'STICK_FREE_LLM': 'mlx', 'SCRIPT_PROVIDER': 'ollama'})
        self.env.start()
        self.addCleanup(self.env.stop)
        p = mock.patch.object(llm, '_mlx_ensure', lambda: None)
        p.start()
        self.addCleanup(p.stop)

    def test_the_switch_is_off_unless_asked(self):
        with mock.patch.dict(os.environ, {'STICK_FREE_LLM': ''}):
            self.assertEqual(config.free_llm(), 'ollama')
            self.assertEqual(config.ollama_parallel(), 1)
        self.assertEqual(config.free_llm(), 'mlx')
        self.assertGreater(config.ollama_parallel(), 1)
        self.assertEqual(config.mlx_repo('qwen3.5:9b'), 'mlx-community/Qwen3.5-9B-4bit')

    def test_a_reply_that_does_not_fit_is_asked_again_once(self):
        post, calls = fake_server(['I think yes', '{"supported": true, "why": "quoted"}'])
        with mock.patch.object(llm, '_requests', lambda: mock.Mock(post=post)):
            got = llm.generate_json('sys', 'user', SCHEMA, 100, step='t')
        self.assertEqual(got, dict(supported=True, why='quoted'))
        self.assertEqual(len(calls), 2)
        self.assertIn('did not fit the schema', calls[1][1]['items'][0]['user'])
        self.assertIn('JSON schema', calls[0][1]['items'][0]['system'])          # the shape is in the prompt

    def test_twice_wrong_is_an_error_the_caller_can_handle(self):
        post, _ = fake_server(['nope', 'still nope'])
        with mock.patch.object(llm, '_requests', lambda: mock.Mock(post=post)):
            with self.assertRaises(llm.LLMError):
                llm.generate_json('sys', 'user', SCHEMA, 100, step='t')

    def test_questions_go_out_together_each_with_its_own_prompt(self):
        seen = []

        def gen(prompts, workers=None, as_json=False):
            seen.extend(prompts)
            return [dict(supported=True, why='ok') for _ in prompts]
        ask = batch.asker()
        self.assertTrue(batch.on(ask))
        with mock.patch.object(llm, 'generate_batch', side_effect=gen):
            got = batch.many([('rules A', 'line 1', SCHEMA), ('rules B', 'line 2', SCHEMA)])
        self.assertEqual(got, [dict(supported=True, why='ok')] * 2)
        self.assertEqual([(p['system'], p['user']) for p in seen], [('rules A', 'line 1'), ('rules B', 'line 2')])

    def test_unload_frees_the_mlx_model_before_flux(self):
        post, calls = fake_server([])
        with mock.patch.object(llm, '_requests', lambda: mock.Mock(post=post)):
            self.assertTrue(llm.unload())
        self.assertTrue(calls[0][0].endswith('/unload'))


if __name__ == '__main__':
    unittest.main()
