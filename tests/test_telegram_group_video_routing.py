"""Telegram group videos through SDK conversion, Core preparation and request hooks."""

from tests import astrbot_data_root  # noqa: F401 - isolate SDK data before import

from dataclasses import replace
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from telegram import Update
from astrbot.core.message.components import File, Video

try:
    from astrbot.core.astr_agent_runtime.main_agent import request as agent
    from astrbot.core.agent_media import append_quoted_content
except ModuleNotFoundError as error:  # AstrBot 4.29
    if error.name != "astrbot.core.astr_agent_runtime":
        raise
    from astrbot.core import astr_main_agent as agent
    from astrbot.core.astr_main_agent import _process_quote_message as append_quoted_content

from astrbot_host.core_reply_perception import video_request_state
from astrbot_host.files.loader import load_native_file
from astrbot_host.management_identity import dashboard_operator
from astrbot_host.video.loader import load_native_video
from companion_v2.conversation.reply_management import ReplyManagement
from companion_v2.conversation.reply_settings import target_for
from tests.test_telegram_media import _FileServer
from tests.test_telegram_platform import ENTRY, OWNER, TelegramHostFixture
from tests.video_support import video_bytes


class VideoServer(_FileServer):
    def get(self, url, **kwargs):
        response = super().get(url, **kwargs)
        if self.requests[-1] == "large.mkv":
            response.content_length = 12 * 1024**2 + 1
        elif self.requests[-1] == "gone.mp4":
            response.status = 404
        return response


class TelegramGroupVideoRoutingTests(TelegramHostFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = self.controller.config
        config["multi_host"]["group_targets"] = [dict(
            target_id="tg-group", group_id="-400", platform_id="tg-main", account_id="tg-main", bot_id="bot-tg")]
        self.window_personas["tg-main:GroupMessage:-400"] = "original"
        types = replace(self.types, video=Video, video_loader=load_native_video,
                        file=File, file_loader=load_native_file)
        # Load the bridge through the entry package so it shares the request hooks' cache.
        self.controller = ENTRY.AstrBotMultiController(self.native, config, self.root,
                                                       native_types=types, now=self.clock.now)
        self.addAsyncCleanup(self.controller.terminate)
        await self.start_host()
        self.plugin = self.started_plugin()
        self.target = self.controller.settings.target("tg-group")
        self.bot = self.platform.client
        self.bot.base_file_url = f"https://api.telegram.org/file/bot{self.bot.token}"
        self.bot.get_file = AsyncMock(
            side_effect=lambda file_id, **_: NS(file_path=self.bot.base_file_url + "/" + file_id))
        self.server = VideoServer({"large.mkv": b"oversized", "older.mp4": b"older", "gone.mp4": b""})
        for endpoint in self.server.serving():
            endpoint.start()
            self.addCleanup(endpoint.stop)
        candidate = NS(finish_reason="STOP", content=NS(parts=[NS(text="synthetic clip")]))
        self.generate = AsyncMock(return_value=NS(candidates=[candidate]))
        vision = NS(provider_config={"type": "googlegenai", "model": "synthetic",
                                     "modalities": ["text", "image", "video"]},
                    client=NS(models=NS(generate_content=self.generate)), _prepare_query_config=AsyncMock())
        providers = {"chat": NS(provider_config={"modalities": ["text"]}), "vision": vision,
                     "native-model": self.native.provider}
        self.native.get_provider_by_id = providers.get
        self.native.get_all_providers = lambda: list(providers.values())
        host = self.native.get_config()
        host["provider_settings"] = {"default_image_caption_provider_id": "vision"}
        self.native.get_config = lambda umo=None: host

    @staticmethod
    def message(number, *, sender=OWNER, **fields):
        return {"message_id": number, "date": 1700000000, "chat": {"id": -400, "type": "group"},
                "from": {"id": sender, "first_name": "Synthetic", "is_bot": False}, **fields}

    async def event(self, number, **fields):
        message = self.message(number, **fields)
        update = Update.de_json({"update_id": number, "message": message}, self.bot)
        native = await self.platform.convert_message(update, NS(bot=self.bot))
        event = self.platform.create_event(native)
        self.addCleanup(event.cleanup_temporary_local_files)
        event.created_at = self.clock.now().timestamp()
        event.set_extra("selected_provider", "chat")
        return event

    async def pending_video(self, number, *, sender=OWNER, name="older.mp4"):
        earlier = await self.event(number, sender=sender, video=dict(
            file_id=name, file_unique_id=name, width=64, height=48, duration=1))
        return (await self.controller.session.prepare_group(earlier, self.target)).unwrap()

    async def request(self, event, *, lose_temp_file=False):
        prepared = (await self.controller.session.prepare_core_reply(event, self.target)).unwrap()
        event.set_extra(ENTRY.CORE_REPLY_CONTEXT_EXTRA, {"prepared": prepared})
        await self.plugin.observe_companion_core_waiting_llm_request(event)
        with patch.object(agent, "_get_session_conv", AsyncMock(return_value=NS(history="[]"))):
            req, ref = await agent.collect_initial_request(event, NS(), agent.MainAgentBuildConfig(tool_call_timeout=30))
            await append_quoted_content(event, req, "", NS(), image_ref=ref)
        if lose_temp_file:
            event.cleanup_temporary_local_files()
        await self.plugin.restate_companion_core_video_state(event, req)
        await self.plugin.protect_companion_telegram_request(event, req)
        return req

    async def test_oversized_video_file_is_not_downloaded_again_as_a_pending_video(self):
        event = await self.event(11, caption="current caption",
            document=dict(file_id="large.mkv", file_unique_id="large", file_name="large.mkv"))
        request = await self.request(event)
        self.assertIn("附件超过读取上限", request.prompt)
        self.assertEqual((event.get_extra("selected_provider"), self.server.requests), ("chat", ["large.mkv"]))
        self.assertEqual(video_request_state(request), "absent")

    async def test_unavailable_and_timed_out_direct_videos_keep_the_intake_notice_without_retry(self):
        video = dict(file_id="gone.mp4", file_unique_id="gone", width=64, height=48, duration=1)
        missing = await self.event(12, caption="look", video=video)
        self.assertIn("[附件不可用]", (await self.request(missing)).prompt)
        self.assertEqual((missing.get_extra("selected_provider"), self.server.requests), ("chat", ["gone.mp4"]))

        self.server.requests.clear()
        expired = await self.event(13, caption="look", video=dict(video, file_id="late.mp4"))
        with patch("companion_v2.adapters.astrbot.native.MEDIA_PREPARE_TIMEOUT", 0):
            self.assertIn("附件读取超时", (await self.request(expired)).prompt)
        self.assertEqual((expired.get_extra("selected_provider"), self.server.requests), ("chat", []))

    async def test_oversized_quote_does_not_route_or_attach_the_previous_video(self):
        # The video extension can be present on the SDK file location alone.
        for number, name in ((20, "large.mkv"), (25, "upload")):
            with self.subTest(name=name):
                self.server.requests.clear()
                await self.pending_video(number)
                original = self.message(number + 1, sender=OWNER + 1, caption="quoted caption",
                    document=dict(file_id="large.mkv", file_unique_id="large", file_name=name))
                event = await self.event(number + 2, text="this one?", reply_to_message=original)
                request = await self.request(event)
                self.assertIn("附件超过读取上限", str(await request.assemble_context()))
                self.assertEqual((event.get_extra("selected_provider"), self.server.requests), ("chat", ["large.mkv"]))
                self.assertEqual(video_request_state(request), "absent")

                follow_up = await self.event(number + 3, text="@synthetic_bot again?",
                    entities=[dict(type="mention", offset=0, length=14)])
                self.assertEqual(video_request_state(await self.request(follow_up)), "absent")
                self.assertEqual((follow_up.get_extra("selected_provider"), self.server.requests), ("chat", ["large.mkv"]))

    async def test_selected_caption_never_authorizes_the_original_or_a_pending_video(self):
        clip = dict(file_id="current", file_unique_id="current")
        for number, fields in ((30, dict(video=dict(clip, width=64, height=48, duration=1))),
                               (40, dict(document=dict(clip, file_name="clip.MKV"))),
                               (45, dict(document=dict(clip, file_name="upload", mime_type="video/mp4")))):
            with self.subTest(number=number, kind=next(iter(fields))):
                self.server.requests.clear()
                await self.pending_video(number)
                original = self.message(number + 1, caption="a selected excerpt", **fields)
                event = await self.event(number + 2, text="this part?", reply_to_message=original,
                                         quote=dict(text="selected", position=2))
                request = await self.request(event)
                self.assertIn("selected", str(await request.assemble_context()))
                self.assertEqual((event.get_extra("selected_provider"), self.server.requests), ("chat", []))
                self.assertEqual(video_request_state(request), "absent")

    async def test_native_video_missing_its_sdk_location_does_not_reuse_an_older_clip(self):
        await self.pending_video(50)
        self.bot.get_file = AsyncMock(return_value=NS(file_path=None))
        event = await self.event(52, reply_to_message=self.message(51, text="send a clip"),
            video=dict(file_id="missing", file_unique_id="missing", width=64, height=48, duration=1))
        request = await self.request(event)
        self.assertIn("send a clip", str(await request.assemble_context()))
        await self.plugin.restate_companion_core_video_state(event, request)
        notes = [part for part in request.extra_user_content_parts if "视频附件不可用" in getattr(part, "text", "")]
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0]._no_save)
        self.assertEqual((event.get_extra("selected_provider"), self.server.requests), ("chat", []))
        self.assertEqual(video_request_state(request), "absent")

    async def test_disabled_quote_leaves_another_speakers_video_for_one_text_mention(self):
        context = await self.pending_video(60)
        app = self.controller.session.application
        manager = ReplyManagement(app, target=target_for(context))
        operator = dashboard_operator(app.runtime, "synthetic", at=self.clock.now())
        status = manager.status(operator).unwrap()
        manager.configure(operator, dict(operation_key="disable-video-quotes", edit_token=status["edit_token"],
                                         changes={"video_understanding_quoted_enabled": False})).unwrap()
        await self.pending_video(61, sender=OWNER + 1, name="other.mp4")
        original = self.message(62, video=dict(file_id="quoted", file_unique_id="quoted",
                                                width=64, height=48, duration=1), caption="quoted caption")
        event = await self.event(63, text="what happened?", reply_to_message=original)
        request = await self.request(event)
        self.assertEqual((event.get_extra("selected_provider"), self.server.requests), ("chat", []))
        self.assertIn("引用视频理解未启用", str(await request.assemble_context()))
        self.assertEqual(video_request_state(request), "absent")

        self.server.bodies["other.mp4"] = video_bytes(count=3)
        for number, provider, state in ((64, "vision", "native_summary"), (65, "chat", "absent")):
            mention = await self.event(number, sender=OWNER + 1, text="@synthetic_bot [附件不可用] clip.mkv?",
                                       entities=[dict(type="mention", offset=0, length=14)])
            request = await self.request(mention)
            self.assertEqual((mention.get_extra("selected_provider"), video_request_state(request)), (provider, state))
        self.assertEqual(self.server.requests, ["other.mp4"])
        self.assertEqual(self.generate.await_args.kwargs["contents"][0].parts[1].inline_data.data,
                         self.server.bodies["other.mp4"])

    async def test_admitted_quote_is_the_only_source_even_if_its_temporary_file_disappears(self):
        self.server.bodies["current.mp4"] = video_bytes(count=3, tint=50)
        for number, lost in ((70, False), (80, True)):
            with self.subTest(lost=lost):
                self.server.requests.clear()
                self.generate.reset_mock()
                await self.pending_video(number)
                original = self.message(number + 1, caption="quoted caption", document=dict(
                    file_id="current.mp4", file_unique_id="current", file_name="clip.mp4"))
                event = await self.event(number + 2, text="this one?", reply_to_message=original)
                request = await self.request(event, lose_temp_file=lost)
                self.assertEqual(self.server.requests, ["current.mp4"])
                if lost:
                    self.assertIn("获取失败", str(await request.assemble_context()))
                    self.assertEqual(video_request_state(request), "absent")
                    self.generate.assert_not_awaited()
                else:
                    self.assertEqual(event.get_extra("selected_provider"), "vision")
                    self.assertEqual(video_request_state(request), "native_summary")
                    self.assertEqual(self.generate.await_args.kwargs["contents"][0].parts[1].inline_data.data,
                                     self.server.bodies["current.mp4"])
