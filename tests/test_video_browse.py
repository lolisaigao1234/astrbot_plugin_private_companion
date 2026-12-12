"""Autonomous Bilibili Browse calls through the public extension facade."""
import base64
from datetime import timedelta
from io import BytesIO
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

from astrbot_host.integration_registry import UnifiedCompanionExtensionAPI
from astrbot_host.management_identity import dashboard_operator
from companion_v2.role_work.life.management import RoleLifeManagement
from tests.multi_host_support import MultiFixture, multi_config


CANDIDATE = {"id": "BV1xx411c7mD", "title": "雨声采样", "uploader": "小溪", "description": "雨夜的公园",
             "tags": ["田野录音"], "transcript": "最后八秒只剩雨声。", "transcript_kind": "subtitles",
             "duration": 86, "source": "rcmd", "frames": []}


class VideoBrowseTests(MultiFixture, unittest.IsolatedAsyncioTestCase):
    def make_controller(self, config=None):
        config = multi_config()
        config["multi_host"]["targets"] = config["multi_host"]["targets"][:1]
        config["multi_host"]["personas"] = config["multi_host"]["personas"][:2]
        return super().make_controller(config)

    async def asyncSetUp(self):
        self.app = await self.start_host()
        session = self.controller.session
        self.context, _ = await session.synchronize(session.settings.target("first"))
        self.manager = RoleLifeManagement(self.app, self.context)
        self.operator = dashboard_operator(self.controller.runtime, "admin", at=self.clock.now())
        self.configure_life(True)
        self.api = UnifiedCompanionExtensionAPI(self.controller)

    def configure_life(self, enabled):
        status = self.manager.status(self.operator)
        self.manager.configure(self.operator, {"changes": {"enabled": enabled},
            "edit_token": status["edit_token"], "operation_key": f"browse-life-{enabled}"})

    async def test_search_spreads_over_the_strongest_themes_and_explores_a_seed_never_a_creator(self):
        # Before any Theme is known, each theme-less Seed is its own subject.
        self.assertCountEqual(await self.api.search_keywords(), ["日本ACGN", "VTuber", "内容创作者", "编程"])
        topics = [{"name": "编程", "weight": 1.0, "theme": "tech"}, {"name": "算法", "weight": 0.9, "theme": "tech"},
                  {"name": "VTuber", "weight": 0.9, "theme": "vtuber"}, {"name": "日本ACGN", "weight": 0.8, "theme": "acgn"},
                  {"name": "环境声音", "weight": 0.7, "theme": "music"}]
        self.app.role_interests.apply_reaction(self.context, {"topics": topics, "creator_weight": 1.0},
                                               uploader="小溪", at=self.clock.now())
        # 内容创作者 is the only Seed still without a Theme, so it is the explore keyword.
        self.assertEqual(await self.api.search_keywords(), ["编程", "VTuber", "日本ACGN", "内容创作者"])
        # Everything fades after 30 days without evidence, but a Seed is never forgotten and still explores.
        self.clock.advance(timedelta(days=30))
        self.assertIn(await self.api.search_keywords(), [["编程"], ["VTuber"], ["日本ACGN"], ["内容创作者"]])
        # A fading Seed explores only when no active Theme is left over.
        topics = [{"name": f"话题{theme}", "weight": 1 - index / 10, "theme": theme}
                  for index, theme in enumerate(("food", "games", "music", "film"))]
        self.app.role_interests.apply_reaction(self.context, {"topics": topics}, uploader=None, at=self.clock.now())
        self.assertEqual(await self.api.search_keywords(), ["话题food", "话题games", "话题music", "话题film"])

    async def test_the_explore_keyword_rotates_among_seeds_without_a_theme(self):
        topics = [{"name": f"话题{theme}", "weight": 0.9, "theme": theme} for theme in ("tech", "music", "games")]
        self.app.role_interests.apply_reaction(self.context, {"topics": topics}, uploader=None, at=self.clock.now())
        explored = set()
        for _ in range(4):
            keywords = await self.api.search_keywords()
            self.assertEqual(keywords[:3], ["话题tech", "话题music", "话题games"])
            explored.add(keywords[3])
            self.clock.advance(timedelta(hours=1))
        self.assertEqual(explored, {"日本ACGN", "VTuber", "内容创作者", "编程"})

    async def test_without_a_themeless_seed_search_explores_the_theme_she_watched_least_recently(self):
        topics = [{"name": "编程", "weight": 1.0, "theme": "tech"}, {"name": "VTuber", "weight": 0.9, "theme": "vtuber"},
                  {"name": "日本ACGN", "weight": 0.8, "theme": "acgn"},
                  {"name": "内容创作者", "weight": 0.5, "theme": "vlog"},
                  {"name": "环境声音", "weight": 0.7, "theme": "music"}]
        self.app.role_interests.apply_reaction(self.context, {"topics": topics}, uploader=None, at=self.clock.now())
        self.assertEqual((await self.api.search_keywords())[-1], "内容创作者")
        meta = {"bvid": "BV1xx411c7mF", "title": "片段", "uploader": "路人", "uploader_mid": 7, "duration": 60,
                "tags": [], "source": "chat", "url": "https://www.bilibili.com/video/BV1xx411c7mF"}
        with patch.object(self.native.provider, "text_chat", new_callable=AsyncMock) as chat:
            for page, theme in enumerate(("music", "vlog"), 1):
                chat.return_value = NS(completion_text=json.dumps({"reaction": "还行。", "like": False, "favorite": False,
                    "follow": False, "main_theme": theme, "topics": []}))
                await self.api.react("笔记", {**meta, "page": page}, unified_msg_origin="qq-main:FriendMessage:200")
                self.clock.advance(timedelta(minutes=1))
        self.assertEqual(await self.api.search_keywords(), ["编程", "VTuber", "日本ACGN", "环境声音"])

    async def test_a_resting_theme_leaves_search_and_the_skim_interests_but_not_the_candidates(self):
        verdict = {"reaction": "好香。", "like": True, "favorite": False, "follow": False, "creator_weight": 0.8}
        meta = {"bvid": "BV1xx411c7mF", "title": "烤肉", "uploader": "大厨", "uploader_mid": 7, "duration": 60,
                "tags": [], "source": "chat", "url": "https://www.bilibili.com/video/BV1xx411c7mF"}
        self.app.role_interests.apply_reaction(self.context, {"topics": [
            {"name": "环境声音", "weight": 0.8, "theme": "music"}]}, uploader=None, at=self.clock.now())
        with patch.object(self.native.provider, "text_chat", new_callable=AsyncMock) as chat:
            main, topic = "food", "food（美食）"
            for page in range(1, 6):
                chat.return_value = NS(completion_text=json.dumps({**verdict, "main_theme": main,
                    "topics": [{"name": "烤肉", "weight": 0.9, "theme": topic}]}))
                await self.api.react("笔记", {**meta, "page": page}, unified_msg_origin="qq-main:FriendMessage:200")
                main, topic = topic, main
            self.assertEqual(self.app.role_interests.resting_themes(self.context), {"food"})
            keywords = await self.api.search_keywords()
            chat.return_value = NS(completion_text=json.dumps({"pick": CANDIDATE["id"], "reason": "想听雨。"}))
            self.assertEqual((await self.api.decide_skim([{**CANDIDATE, "uploader": "大厨"}]))["pick"], CANDIDATE["id"])
        self.assertFalse({"烤肉", "大厨"} & set(keywords))
        self.assertEqual(keywords[0], "环境声音")
        sent = chat.await_args.kwargs
        self.assertIn("美食", sent["system_prompt"])
        interests = json.loads(sent["prompt"])["interests"]
        self.assertIn("环境声音", interests)
        self.assertIn("编程", interests)
        self.assertNotIn("烤肉", interests)
        self.assertNotIn("大厨", interests)
        self.assertIn("大厨", sent["prompt"])

    async def test_persona_chooses_from_the_supplied_skim(self):
        second = {**CANDIDATE, "id": "BV1xx411c7mE", "title": "屋檐滴水", "source": "search",
                  "transcript_kind": "ai_summary", "transcript": "不同屋檐的声音。"}
        reply = {"pick": second["id"], "reason": "想听听不同屋檐。"}
        with patch.object(self.native.provider, "text_chat", new_callable=AsyncMock) as chat:
            chat.return_value = NS(completion_text=json.dumps(reply))
            self.assertEqual(await self.api.decide_skim([{**CANDIDATE, "private_note": "无关资料"}, second]), reply)
        sent = chat.await_args.kwargs
        self.assertIn(self.native.persona["prompt"], sent["system_prompt"])
        self.assertIn("编程", sent["prompt"])
        for item in (CANDIDATE, second):
            for field in ("id", "title", "uploader", "description", "transcript", "transcript_kind", "source"):
                self.assertIn(item[field], sent["prompt"])
                self.assertNotIn(item[field], sent["system_prompt"])
        self.assertNotIn("无关资料", sent["prompt"])
        self.assertIn("田野录音", sent["prompt"])
        self.assertIn("86", sent["prompt"])

    async def test_preview_frames_stay_in_order_and_attached_to_their_candidate(self):
        frames = []
        for color in ("blue", "green", "red"):
            output = BytesIO()
            Image.new("RGB", (8, 6), color).save(output, format="JPEG")
            frames.append(output.getvalue())
        candidates = [{**CANDIDATE, "frames": frames[:2]},
                      {**CANDIDATE, "id": "BV1xx411c7mE", "frames": frames[2:]}]
        skip = {"pick": None, "reason": "今天想听别的。"}
        with patch.object(self.native.provider, "text_chat", new_callable=AsyncMock) as chat:
            chat.return_value = NS(completion_text=json.dumps(skip))
            for modalities in (["text", "image"], ["text"]):
                self.native.provider.provider_config["modalities"] = modalities
                self.assertEqual(await self.api.decide_skim(candidates), skip)
                sent = chat.await_args.kwargs
                material = json.loads(sent["prompt"])["candidates"]
                if "image" in modalities:
                    self.assertEqual(sent["image_urls"], [
                        "data:image/jpeg;base64," + base64.b64encode(frame).decode("ascii") for frame in frames])
                    self.assertEqual([item["preview_frames"] for item in material], [[1, 2], [3]])
                else:
                    self.assertNotIn("image_urls", sent)
                    self.assertFalse(any(item.get("preview_frames") for item in material))

    async def test_a_full_skim_attaches_a_bounded_spread_of_preview_frames(self):
        frames = []
        for shade in range(8):
            output = BytesIO()
            Image.new("RGB", (8, 6), (shade * 30, 0, 0)).save(output, format="JPEG")
            frames.append(output.getvalue())
        candidates = [{**CANDIDATE, "id": f"BV1xx411c{index:03d}", "frames": frames} for index in range(20)]
        self.native.provider.provider_config["modalities"] = ["text", "image"]
        with patch.object(self.native.provider, "text_chat", new_callable=AsyncMock) as chat:
            chat.return_value = NS(completion_text=json.dumps({"pick": None, "reason": "都不太想看。"}))
            await self.api.decide_skim(candidates)
        sent = chat.await_args.kwargs
        material = json.loads(sent["prompt"])["candidates"]
        self.assertEqual(len(sent["image_urls"]), 60)
        self.assertEqual(material[0]["preview_frames"], [1, 2, 3])
        self.assertEqual(material[-1]["preview_frames"], [58, 59, 60])
        self.assertEqual(sent["image_urls"][:3], [
            "data:image/jpeg;base64," + base64.b64encode(frames[index]).decode("ascii") for index in (0, 2, 5)])

    async def test_only_one_known_pick_with_a_short_reason_can_start_a_watch(self):
        valid = json.dumps({"pick": CANDIDATE["id"], "reason": "想听雨。"})
        invalid = [
            NS(completion_text=json.dumps({"pick": "BV1xx411c7mE", "reason": "另一个"})),
            NS(completion_text=json.dumps({"pick": [CANDIDATE["id"]], "reason": "多个"})),
            NS(completion_text=json.dumps({"pick": CANDIDATE["id"], "reason": " "})),
            NS(completion_text=json.dumps({"pick": CANDIDATE["id"], "reason": "长" * 300})),
            NS(completion_text="{" + '"pick":null,' + valid[1:]),
            NS(completion_text=valid + valid), NS(completion_text="[" + valid + "]"),
            NS(completion_text=valid, role="tool"), NS(completion_text=valid, tools_call_name=["watch"]),
            NS(completion_text="unstructured text"), NS(completion_text=None),
        ]
        with patch.object(self.native.provider, "text_chat", new_callable=AsyncMock) as chat:
            for response in invalid:
                with self.subTest(response=response):
                    chat.return_value = response
                    self.assertEqual(await self.api.decide_skim([CANDIDATE]), {"pick": None, "reason": ""})
            chat.side_effect = TimeoutError()
            self.assertIsNone((await self.api.decide_skim([CANDIDATE]))["pick"])

    async def test_malformed_or_ambiguous_candidate_batches_never_reach_the_model(self):
        bad_batches = [
            [], None, [None], [CANDIDATE, CANDIDATE], [CANDIDATE] * 100,
            [{**CANDIDATE, "id": "https://example.test/not-a-bvid"}],
            [{**CANDIDATE, "source": "chat"}], [{**CANDIDATE, "duration": True}],
            [{**CANDIDATE, "tags": "tag"}], [{**CANDIDATE, "transcript_kind": "article"}],
            [{**CANDIDATE, "frames": ["https://example.test/frame.jpg"]}],
            [{**CANDIDATE, "frames": [b"not a jpeg"]}],
            [{**CANDIDATE, "frames": [b"x" * (1024 * 1024)]}],
        ]
        with patch.object(self.native.provider, "text_chat", new_callable=AsyncMock) as chat:
            for index, batch in enumerate(bad_batches):
                with self.subTest(index=index):
                    self.assertEqual(await self.api.decide_skim(batch), {"pick": None, "reason": ""})
            chat.assert_not_awaited()

    async def test_role_life_revocation_during_generation_discards_the_choice(self):
        async def revoke(**kwargs):
            self.configure_life(False)
            return NS(completion_text=json.dumps({"pick": CANDIDATE["id"], "reason": "想听雨。"}))

        with patch.object(self.native.provider, "text_chat", side_effect=revoke) as chat:
            self.assertIsNone((await self.api.decide_skim([CANDIDATE]))["pick"])
            self.assertEqual(await self.api.search_keywords(), [])
            self.assertIsNone((await self.api.decide_skim([CANDIDATE]))["pick"])
            chat.assert_awaited_once()

    async def test_changing_native_persona_during_generation_discards_the_original_choice(self):
        async def change_persona(**kwargs):
            self.window_personas["qq-main:FriendMessage:200"] = "second"
            self.native.selections["qq-main"] = "second"
            return NS(completion_text=json.dumps({"pick": CANDIDATE["id"], "reason": "想听雨。"}))

        with patch.object(self.native.provider, "text_chat", side_effect=change_persona) as chat:
            self.assertIsNone((await self.api.decide_skim([CANDIDATE]))["pick"])
            self.assertEqual(await self.api.search_keywords(), [])
            chat.assert_awaited_once()


class AmbiguousBrowseTests(MultiFixture, unittest.IsolatedAsyncioTestCase):
    def make_controller(self, config=None):
        config = multi_config()
        first, _ = config["multi_host"]["targets"]
        config["multi_host"]["targets"] = [first, {**first, "target_id": "another", "participant_id": "201"}]
        config["multi_host"]["personas"] = config["multi_host"]["personas"][:2]
        return super().make_controller(config)

    async def test_unaddressed_browse_declines_two_private_windows_of_the_same_role(self):
        app = await self.start_host()
        session = self.controller.session
        api = UnifiedCompanionExtensionAPI(self.controller)
        operator = dashboard_operator(self.controller.runtime, "admin", at=self.clock.now())
        for key in ("first", "another"):
            context, _ = await session.synchronize(session.settings.target(key))
            manager = RoleLifeManagement(app, context)
            manager.configure(operator, {"changes": {"enabled": True}, "edit_token": manager.status(operator)["edit_token"],
                                         "operation_key": key})
        with patch.object(self.native.provider, "text_chat", new_callable=AsyncMock) as chat:
            self.assertEqual(await api.search_keywords(), [])
            self.assertIsNone((await api.decide_skim([CANDIDATE]))["pick"])
            chat.assert_not_awaited()
