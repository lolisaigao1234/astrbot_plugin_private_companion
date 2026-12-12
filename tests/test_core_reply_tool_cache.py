"""The foreground runner owns only cache entries from its dispatched tool calls."""

import asyncio
import base64
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from tests import astrbot_data_root as _astrbot_test_root
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.agent.tool_image_cache import CachedImage, tool_image_cache
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from mcp.types import CallToolResult, ImageContent, TextContent

from astrbot_host.core_reply import CORE_REPLY_CONTEXT_EXTRA
from astrbot_host.core_reply_image_delivery import complete_generated_image_delivery, offer_generated_images
from astrbot_host.core_reply_tool_dispatch import observe_core_tool_dispatch_begin, restore_core_tool_dispatch
from tests.test_conversation_images import image_bytes
from tests.test_core_reply_pipeline import PipelineEvent
from tests.test_management_access import SCOPE


GENERATE = "companion_v2_image_generate"
MISSING_CACHE = "好了。\n\n图片已生成，但宿主没有返回可投递的图片。"


def image_result():
    return CallToolResult(content=[ImageContent(type="image", mimeType="image/png",
        data=base64.b64encode(image_bytes("red")).decode())])


class ToolCacheTests(unittest.IsolatedAsyncioTestCase):
    def offer(self, event):
        prepared = {"native_input": NS(text="来张自拍看看")}
        session = NS(context=NS(scope=SCOPE), state={"prepared": prepared}, prepared=prepared)
        event.set_extra(CORE_REPLY_CONTEXT_EXTRA, session.state)
        offer_generated_images(session, GENERATE, "offered", ["image"])

    async def run_foreground(self, on_start=None, *, call_id="foreground", result=None, final=None, batch=None):
        event = PipelineEvent()
        self.offer(event)
        runner = ToolLoopAgentRunner()
        context = ContextWrapper(context=NS(event=event, _output_turn=NS(session=NS(_runner=runner))))
        tool = FunctionTool(name=GENERATE, description="Synthetic image", parameters={})
        request = ProviderRequest(prompt="来张自拍看看", func_tool=ToolSet(tools=[tool]))
        provider = NS(provider_config={"id": "text-only", "modalities": ["text", "tool_use"]},
                      get_model=lambda: "text-only", text_chat=AsyncMock(side_effect=[
                          batch or LLMResponse(role="assistant", tools_call_name=[GENERATE],
                                               tools_call_args=[{}], tools_call_ids=[call_id]),
                          final or LLMResponse(role="assistant", completion_text="好了。")]))

        async def execute(**kwargs):
            yield result or CallToolResult(content=[
                TextContent(type="text", text="Image returned and cached at path='invented.png'.")])

        class Hooks(BaseAgentRunHooks):
            async def on_tool_start(self, run_context, tool, tool_args):
                if on_start:
                    await on_start(runner)

        await runner.reset(provider, request, context, NS(execute=execute), Hooks())
        original = runner.step, getattr(runner, "prepare_tool_result", None)
        self.assertIsNotNone(observe_core_tool_dispatch_begin(event, context))
        self.addCleanup(restore_core_tool_dispatch, event)
        try:
            async for _ in runner.step_until_done(3):
                pass
        finally:
            self.assertEqual((runner.step, getattr(runner, "prepare_tool_result", None)), original)
        response = runner.get_final_llm_resp()
        await complete_generated_image_delivery(event, response, runner=runner)
        return response.completion_text

    async def prepare_image(self, runner):
        return await runner.prepare_tool_result(result=image_result(), tool_name=GENERATE, tool_call_id="offered")

    async def test_cancelling_the_foreground_tool_restores_the_runner_and_propagates(self):
        async def cancel(runner):
            raise asyncio.CancelledError("cancelled during tool execution")

        with self.assertRaises(asyncio.CancelledError):
            await self.run_foreground(cancel, call_id="offered", result=image_result())

    async def test_failed_provider_after_caching_restores_the_runner_and_keeps_the_error(self):
        error = LLMResponse(role="err", completion_text="合成模型失败")
        text = await self.run_foreground(call_id="offered", result=image_result(), final=error)
        self.assertEqual(text, "合成模型失败")

    async def test_cache_for_a_different_call_of_the_same_tool_is_ignored(self):
        image = image_result()
        earlier = tool_image_cache.save_image(image.content[0].data, "offered", GENERATE)
        with patch.object(tool_image_cache, "save_image", return_value=earlier):
            text = await self.run_foreground(result=image)
        self.assertEqual(text, MISSING_CACHE)

    async def test_untyped_or_empty_cache_locations_do_not_count_as_deliverable_images(self):
        for invalid in (NS(tool_name=GENERATE, tool_call_id="offered", file_path="invented.png"),
                        CachedImage(tool_name=GENERATE, tool_call_id="offered", file_path="", mime_type="image/png")):
            with self.subTest(record=invalid), patch.object(tool_image_cache, "save_image", return_value=invalid):
                text = await self.run_foreground(call_id="offered", result=image_result())
                self.assertEqual(text, MISSING_CACHE)

    async def test_unusable_entry_does_not_hide_the_next_image_in_the_result(self):
        image = image_result()
        valid = tool_image_cache.save_image(image.content[0].data, "offered", GENERATE, index=1)
        broken = CachedImage(tool_name=GENERATE, tool_call_id="offered", file_path="\0", mime_type="image/png")
        with patch.object(tool_image_cache, "save_image", side_effect=[broken, valid]):
            text = await self.run_foreground(call_id="offered", result=CallToolResult(content=image.content * 2))
        self.assertEqual(text, "好了。\n\n图片已生成，但这轮没有发送。")

    async def test_result_in_flight_cannot_supply_a_replacement_turn_on_the_same_event(self):
        async def replace_turn(runner):
            self.offer(runner.run_context.context.event)

        text = await self.run_foreground(replace_turn, call_id="offered", result=image_result())
        self.assertEqual(text, MISSING_CACHE)

    async def test_replacing_the_active_runner_releases_the_previous_runners_hooks(self):
        installed = []

        async def replace_runner(runner):
            event = runner.run_context.context.event
            other = ToolLoopAgentRunner()
            other.run_context = ContextWrapper(context=NS(event=event, _output_turn=NS(session=NS(_runner=other))))
            installed.append(observe_core_tool_dispatch_begin(event, other.run_context))

        text = await self.run_foreground(replace_runner, call_id="offered", result=image_result())
        self.assertIsNotNone(installed[0])
        self.assertEqual(text, MISSING_CACHE)

    @unittest.skipUnless(hasattr(ToolLoopAgentRunner, "prepare_tool_result"), "4.30 shared result preparation")
    async def test_preparation_for_another_call_cannot_supply_the_missing_cache(self):
        background = []

        async def prepare(runner):
            background.append(await self.prepare_image(runner))

        # Both SDKs dispatch only complete (name, arguments, id) triples.
        incomplete = LLMResponse(role="assistant", tools_call_name=[GENERATE, GENERATE],
                                 tools_call_args=[{}], tools_call_ids=["foreground", "offered"])
        for batch in (None, incomplete):
            with self.subTest(batch=batch):
                background.clear()
                text = await self.run_foreground(prepare, batch=batch)
                self.assertIsInstance(background[0][1][0], CachedImage)
                self.assertEqual(text, MISSING_CACHE)

    @unittest.skipUnless(hasattr(ToolLoopAgentRunner, "prepare_tool_result"), "4.30 shared result preparation")
    async def test_background_preparation_reusing_the_call_id_cannot_supply_the_missing_cache(self):
        background = []

        async def prepare(runner):
            background.append(await asyncio.create_task(self.prepare_image(runner)))

        text = await self.run_foreground(prepare, call_id="offered")
        self.assertIsInstance(background[0][1][0], CachedImage)
        self.assertEqual(text, MISSING_CACHE)
