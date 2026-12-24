import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from zhiheng.contracts import Decision
from zhiheng.executor import ExecutionRole, ReaderChoice, pydantic_selector
from zhiheng import llm
from zhiheng.providers import PydanticPlanner


class OfflineModelAndExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def test_execution_role_single_multi_and_invalid_boundaries(self):
        called = []

        async def r1(j, report):
            called.append(('r1', j['subject']))

        async def r2(j, report):
            called.append(('r2', j['subject']))

        # 单 reader 时允许不传 choose 直接路由
        await ExecutionRole({'market': {'only': r1}})({'skill': 'market', 'subject': 'X'}, None)
        self.assertEqual(called, [('r1', 'X')])

        # 多 reader 时缺 choose 必须显式报错
        with self.assertRaises(ValueError):
            await ExecutionRole({'market': {'a': r1, 'b': r2}})({'skill': 'market', 'subject': 'X'}, None)

        # 未知 skill 报错
        with self.assertRaises(ValueError):
            await ExecutionRole({'market': {'only': r1}})({'skill': 'unknown', 'subject': 'X'}, None)

        # choose 返回不在白名单内的名字必须报错
        async def bad_choose(ctx):
            return ReaderChoice('ghost')

        with self.assertRaises(ValueError):
            await ExecutionRole({'market': {'a': r1, 'b': r2}}, bad_choose)({'skill': 'market', 'subject': 'X'}, None)

    def test_llm_api_key_reads_dynamic_env_file(self):
        """修改 ZHIHENG_ENV_FILE 环境变量后应动态生效（B15 回归）。"""
        with tempfile.TemporaryDirectory() as tmp:
            env1 = Path(tmp) / 'a.env'
            env2 = Path(tmp) / 'b.env'
            env1.write_text('OPENCODE_API_KEY="secret_one"\n', encoding='utf-8')
            env2.write_text('OPENCODE_API_KEY=secret_two\n', encoding='utf-8')
            drop = {'PROXY_UPSTREAM_API_KEY', 'OPENCODE_GO_API_KEY', 'OPENCODE_API_KEY', 'ZHIHENG_ENV_FILE'}
            clean_env = {k: v for k, v in os.environ.items() if k not in drop}
            with mock.patch.dict(os.environ, {**clean_env, 'ZHIHENG_ENV_FILE': str(env1)}, clear=True):
                self.assertEqual(llm.api_key(), 'secret_one')
            with mock.patch.dict(os.environ, {**clean_env, 'ZHIHENG_ENV_FILE': str(env2)}, clear=True):
                self.assertEqual(llm.api_key(), 'secret_two')


@unittest.skipUnless(importlib.util.find_spec('pydantic_ai'), 'install optional model extra for SDK test')
class SDKTests(unittest.IsolatedAsyncioTestCase):
    async def test_both_structured_roles(self):
        from pydantic_ai.models.test import TestModel
        planner = PydanticPlanner(TestModel(custom_output_args={
            'action': 'work',
            'reason': 'verify release',
            'add': [{'key': 'R', 'skill': 'market', 'subject': 'X', 'question': 'what value?',
                     'acceptance': 'published data', 'requires': []}],
            'cancel': [],
            'review_at': None,
        }))
        decision = await planner({'protocol': 1})
        self.assertIsInstance(decision, Decision)
        self.assertEqual(decision.add[0].key, 'R')
        choose = pydantic_selector(TestModel(custom_output_args={'name': 'prices'}))
        self.assertEqual((await choose({'allowed_readers': ['prices']})).name, 'prices')
