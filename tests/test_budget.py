from pathlib import Path
import tempfile
import unittest
from unittest import mock

from zhiheng import model_budget
from zhiheng.runner import validate_config


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._cache = Path(self._tmp.name) / 'models.json'
        self._patch = mock.patch.object(model_budget, 'CACHE', self._cache)
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def test_budget_is_derived_from_model_window(self):
        b = model_budget.context_budget('deepseek-v4.1-flash')
        self.assertEqual(b['context_tokens'], 1_000_000)
        self.assertEqual(b['budget_tokens'], int((1_000_000 - 8192) * 0.25))
        self.assertEqual(b['budget_bytes'], int(b['budget_tokens'] * b['bytes_per_token']))
        self.assertNotEqual(b['budget_bytes'], 24000)

    def test_context_fraction_scales_budget(self):
        a = model_budget.context_budget('deepseek-v4.1-flash', fraction=0.1)
        b = model_budget.context_budget('deepseek-v4.1-flash', fraction=0.2)
        self.assertAlmostEqual(b['budget_bytes'], 2 * a['budget_bytes'], delta=2)

    def test_smaller_context_model_gets_smaller_budget(self):
        big = model_budget.context_budget('kimi-k3')
        small = model_budget.context_budget('jev-1.14')
        self.assertLess(small['budget_bytes'], big['budget_bytes'])

    def test_unknown_model_fails_loudly(self):
        with self.assertRaises(ValueError):
            model_budget.context_budget('no-such-model')

    def test_bad_fraction_and_bool_rejected(self):
        with self.assertRaises(ValueError):
            model_budget.context_budget('deepseek-v4.1-flash', fraction=0)
        with self.assertRaises(ValueError):
            model_budget.context_budget('deepseek-v4.1-flash', fraction=1.5)
        with self.assertRaises(ValueError):
            model_budget.context_budget('deepseek-v4.1-flash', fraction=True)

    def test_corrupted_cache_falls_back_gracefully(self):
        self._cache.write_text('{not valid json', encoding='utf-8')
        b = model_budget.context_budget('deepseek-v4.1-flash')
        self.assertEqual(b['context_tokens'], 1_000_000)

    def test_config_requires_model_and_forbids_fixed_bytes(self):
        base = dict(universe=['A'], metric='m', sources=['s'], window_days=7, interval='1d')
        with self.assertRaises(ValueError):
            validate_config(dict(base))
        with self.assertRaises(ValueError):
            validate_config(dict(base, model='deepseek-v4.1-flash', context_bytes=24000))
        cfg = validate_config(dict(base, model='deepseek-v4.1-flash', context_fraction=0.25))
        self.assertEqual(model_budget.budget_from_config(cfg)['model'], 'deepseek-v4.1-flash')


if __name__ == '__main__':
    unittest.main()
