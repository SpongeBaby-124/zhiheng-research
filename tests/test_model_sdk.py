import importlib.util
import unittest
from zhiheng.providers import PydanticPlanner
from zhiheng.contracts import Decision
from zhiheng.executor import pydantic_selector


@unittest.skipUnless(importlib.util.find_spec('pydantic_ai'),'install optional model extra for SDK test')
class SDKTests(unittest.IsolatedAsyncioTestCase):
    async def test_both_structured_roles(self):
        from pydantic_ai.models.test import TestModel
        planner=PydanticPlanner(TestModel(custom_output_args={'action':'work','reason':'verify release','add':[{'key':'R','skill':'market','subject':'X','question':'what value?','acceptance':'published data','requires':[]}],'cancel':[],'review_at':None}))
        decision=await planner({'protocol':1}); self.assertIsInstance(decision,Decision);self.assertEqual(decision.add[0].key,'R')
        choose=pydantic_selector(TestModel(custom_output_args={'name':'prices'}));self.assertEqual((await choose({'allowed_readers':['prices']})).name,'prices')
