"""Native generation/edit -> governed adoption -> local sender and restart."""

import asyncio
import base64
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

from PIL import Image

from companion_v2.capabilities.models import CapabilityAuthorizationState
from companion_v2.capabilities.repositories import CapabilityRepository
from companion_v2.conversation.delivery import DeliveryReceipt
from companion_v2.conversation.flow import ConversationPolicy
from companion_v2.conversation.media.models import MAX_IMAGE_BYTES
from companion_v2.conversation.media.reply import ImageReplyDraft
from companion_v2.execution.models import TaskContext, TaskError, digest, encode
from companion_v2.foundation.refs import AudienceRef
from companion_v2.model_gateway.models import Amount, BudgetPolicy, ProviderResponse, ToolCall
from tests.native_image_support import NativeImageFixture
from tests.test_conversation_images import image_bytes
from tests.test_host_application import HostFixture
from tests.test_management_access import NOW, SCOPE
from tests.test_role_tool_loop import answered, requested


class NativeImageFlowTests(NativeImageFixture, HostFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.image_directory = self.root.parent / "image-native-v2"
        self.native_registry = self.create_image_port(self.image_directory, self.clock.now)
        self.providers = tuple(replace(p, capabilities=("text", "tools", "image")) for p in self.providers)
        self.sender = replace(self.sender, supports_images=True)
        self.package = self.native_registry.declarations()[0].descriptor.package
        self.capabilities = CapabilityRepository(self.runtime)
        self.capabilities.register_descriptor(self.package, registered_at=NOW).unwrap()
        self.capabilities.acquire(extension_id=self.package.extension_id, package_id=self.package.package_id,
            package_version=self.package.package_version, expected_revision=0, observed_at=NOW).unwrap()
        self.capabilities.set_role_enabled(extension_id=self.package.extension_id, role=self.window.role,
            bot_id=SCOPE.bot_id, enabled=True, expected_revision=0, observed_at=NOW).unwrap()
        for capability in self.package.capabilities:
            self.consent(capability, CapabilityAuthorizationState.ACTIVE, 0)
        self.model_behavior = self.image_model

    def consent(self, capability, state, revision):
        return self.capabilities.set_authorization(extension_id=self.package.extension_id, capability_id=capability,
            subject=self.important.subject, scope=SCOPE, state=state, expected_revision=revision,
            observed_at=self.clock.now()).unwrap()

    async def image_model(self, envelope):
        if not envelope.tool_history:
            return requested(ToolCall("generate", "image.generate", encode({"prompt": "合成红色图片"})))
        if not envelope.original.images:
            return answered("尚未得到可采用的图片。")
        return self.image_answer(envelope)

    def image_answer(self, envelope, text="这是本次生成的图片。"):
        return ProviderResponse("generated", ImageReplyDraft(
            text, (), images=(envelope.original.images[-1].source,)),
                                Amount(30, 30), "model-image-answer")

    async def image_host(self, **options):
        options.setdefault("policy", ConversationPolicy(0, 0, 180, 0))
        return await self.start(self.host(tool_port=self.native_registry, **options))

    async def restart_images(self, host):
        await host.application.close()
        await self.image_owner.close()
        old_generation = self.image_owner.generation
        self.native_registry = self.create_image_port(self.image_directory, self.clock.now)
        self.assertEqual(self.image_owner.generation, old_generation)
        new = self.host(runtime=self.open_runtime(), tool_port=self.native_registry,
                        policy=ConversationPolicy(0, 0, 180, 0))
        return await self.start(new, 1, 1)

    async def complete_image(self):
        host = await self.image_host()
        batch = host.receive(self.event()).unwrap()
        state = await self.done(host.application, batch)
        self.assertEqual(state["state"], "complete", dict(state))
        return host, batch, self.context(host.application, batch)

    async def test_native_generation_is_adopted_and_sent_once_with_original_receipt(self):
        host, batch, context = await self.complete_image()
        app = host.application
        self.assertEqual(len(self.image_backend.calls), 1)
        self.assertEqual(len(self.called), 2)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(base64.b64decode(self.sent[0].images[0].data_base64), image_bytes("red"))
        self.assertEqual(self.runtime.read_one("SELECT COUNT(*) FROM conversation_inputs", ())[0], 1)
        row = self.runtime.read_one("SELECT * FROM extension_tool_invocations", ())
        self.assertEqual((row["state"], row["effect"]), ("succeeded", "committed"))
        self.assertIsNotNone(row["receipt_ref"])
        history = app.messages.history(context).unwrap()["items"]
        self.assertTrue(history[0]["body_available"])
        self.assertEqual(history[0]["images"][0]["content_hash"], self.sent[0].images[0].descriptor.content_hash)
        sources = app.runtime.read_all("SELECT payload_json FROM sources WHERE owner IN ('image.native','conversation.generated_images')", ())
        self.assertTrue(sources)
        self.assertNotIn("data:image/", str([tuple(r) for r in sources]))
        self.assertEqual(host.receive(self.event()).unwrap(), batch)
        self.assertEqual(len(self.sent), 1)

    async def test_qzone_life_images_share_album_cursor_and_can_be_read_and_exported(self):
        from companion_v2.references.management import ReferenceMaterialManagement

        host, _, context = await self.complete_image()
        app = host.application
        self.clock.advance(timedelta(seconds=1))
        for key in ("album-life-one", "album-life-two"):
            image = await app.qzone_life_images.generate(context, "河边的风景", operation_key=key)
            self.assertIsNotNone(image)

        album = app.messages.generated_images
        cursor, items = None, []
        for _ in range(3):
            page = album.album_page(context, self.clock.now(), limit=1, cursor=cursor)
            items.extend(page["items"])
            cursor = page["next_cursor"]
        image_ids = [item.image_id for item in items]
        self.assertEqual([item.action for item in items], ["qzone.life_image", "qzone.life_image", "image.generate"])
        self.assertEqual(len(set(image_ids)), 3)
        self.assertIsNone(cursor)
        self.assertEqual(album.album_count(context, self.clock.now()), 3)
        self.assertEqual(album.album_image(context, self.clock.now(), image_ids[0]).content, image.content)

        manager = ReferenceMaterialManagement(app)
        exported = manager.export_album(self.core, context, at=self.clock.now(), image_ids=image_ids[:1])
        self.assertEqual(exported["count"], 1)
        visible_ids = [item.image_id for item in manager._iter_album_items(context, self.clock.now())]
        self.assertEqual(set(visible_ids), set(image_ids))
        manager.hide_album_images(self.core, context, at=self.clock.now(), image_ids=image_ids[:1])
        visible_ids = [item.image_id for item in manager._iter_album_items(context, self.clock.now())]
        self.assertNotIn(image_ids[0], visible_ids)

        from companion_v2.conversation.media.qzone_generated_album import image as qzone_image
        other_role = replace(context, role_binding=replace(
            context.role_binding, role=replace(context.role_binding.role, subject_id="unrelated-role")))
        with self.assertRaises(TaskError):
            qzone_image(album, other_role, image_ids[0].split(":")[1], 0)

    async def outfit_role(self, *, host=None):
        from companion_v2.references import configuration, wardrobe
        from companion_v2.references.management import ReferenceMaterialManagement

        self.grant(self.important, SCOPE, "extension.tool.invoke")
        app = (host or await self.image_host()).application
        context = TaskContext(self.important, self.identity.resolve_role(SCOPE, observed_at=NOW).unwrap(),
                              AudienceRef(SCOPE, (self.important.subject,)))
        target = app.reference_settings.target(context)
        self.grant(self.important, target.authorization_scope, "configuration.read")
        for owner, fields, changes in (
            (app.reference_settings.owner, configuration.configuration_fields(),
             {"photo.reference.enabled": True, "photo.reference.daily_outfit_enabled": True}),
            (wardrobe.WardrobeConfigurationOwner(self.runtime), wardrobe.configuration_fields(),
             {"wardrobe.enabled": True, "wardrobe.prompt_enabled": True, "wardrobe.prompt_max_items": 1}),
        ):
            owner.write(target, fields, changes=changes, reset=(),
                        expected_revision=owner.read(target, fields).revision, observed_at=NOW)
        manager = ReferenceMaterialManagement(app)
        items = []
        for index, name in enumerate(("红色皮夹克", "蓝色风衣")):
            item = manager.register_wardrobe_item(self.core, context, at=self.clock.now(),
                operation_key=f"outfit-choice-item-{index}", name=name, tags=[])
            items.append(item["item_id"])
            self.clock.advance(timedelta(seconds=1))
        return app, context, manager, items

    async def test_selected_outfit_has_a_slot_even_beyond_the_wardrobe_prompt_limit(self):
        app, context, manager, (jacket, coat) = await self.outfit_role()
        with self.assertRaises(TaskError) as denied:
            manager.select_daily_outfit(self.important, context, coat, at=self.clock.now())
        self.assertEqual(denied.exception.code, "core_access_required")
        choice = manager.select_daily_outfit(self.core, context, coat, at=self.clock.now())
        with self.runtime.read_only_snapshot():
            material = app.references.prompt_material(context, local_date=choice["local_date"])
        self.assertEqual(material["daily_outfit"]["name"], "蓝色风衣")
        self.assertEqual([item["name"] for item in material["wardrobe"]["items"]], ["蓝色风衣"])
        self.assertEqual([item.item_id for item in app.references.list_items(context)], [jacket, coat])
        manager.withdraw_wardrobe_item(self.core, context, coat, at=self.clock.now())
        replay = manager.register_wardrobe_item(self.core, context, at=self.clock.now(),
            operation_key="outfit-choice-item-1", name="蓝色风衣", tags=[])
        self.assertEqual(replay["state"], "withdrawn")
        self.assertIsNone(app.references.prompt_material(context, local_date=choice["local_date"])["daily_outfit"])

    async def test_conversation_image_material_only_overrides_the_selection_for_the_requested_change(self):
        host = await self.image_host()
        app, context, manager, (_, coat) = await self.outfit_role(host=host)
        app.daily_outfit.next_check = NOW + timedelta(days=1)
        manager.select_daily_outfit(self.core, context, coat, at=self.clock.now())

        async def describe(_envelope):
            return answered("好呀。")

        self.model_behavior = describe
        for event_id, text, expected in (("change", "换上粉色连衣裙，拍一张自拍", False),
                                         ("normal", "看看今天的穿搭", True)):
            batch = host.receive(self.event(event_id, text=text)).unwrap()
            self.assertEqual((await self.done(app, batch, seconds=90))["state"], "complete")
            self.assertEqual("蓝色风衣" in self.called[-1].original.instruction, expected)
        self.assertFalse(self.image_backend.calls)

    async def test_selection_keeps_the_exact_item_but_not_its_withdrawn_picture(self):
        app, context, manager, _ = await self.outfit_role()
        at = self.clock.now()
        photo = manager.register_uploaded_reference(self.core, context, at=at, payload=image_bytes("purple"),
            mime_type="image/png", label="衣物", roles=["outfit"], operation_key="outfit-linked-photo")
        garment = manager.register_wardrobe_item(self.core, context, at=at, operation_key="same-name-outfit",
            name="红色皮夹克", tags=[], asset_id=photo["asset_id"])
        choice = manager.select_daily_outfit(self.core, context, garment["item_id"], at=at)
        material = app.references.prompt_material(context, local_date=choice["local_date"])
        self.assertEqual(material["daily_outfit"]["asset_id"], photo["asset_id"])
        manager.withdraw_reference(self.core, context, photo["asset_id"], at=at)
        current = app.references.prompt_material(context, local_date=choice["local_date"])
        self.assertEqual(current["daily_outfit"]["item_id"], garment["item_id"])
        self.assertIsNone(current["daily_outfit"]["asset_id"])
        item, = current["wardrobe"]["items"]
        self.assertEqual(item["id"], garment["item_id"])
        self.assertIsNone(item["asset_id"])

    async def test_selection_and_photo_follow_the_role_planning_day_across_midnight(self):
        from astrbot_host.core_reply_context import build_core_reply_prompt
        from companion_v2.role_work.state.management import StateManagement

        app, context, manager, (_, coat) = await self.outfit_role()
        state = StateManagement(app, context)
        config = state.status(self.core).unwrap()
        state.command(self.core, {"action": "configure", "operation_key": "outfit-choice-zone",
            "edit_token": config["edit_token"], "role_edit_token": config["role_edit_token"],
            "changes": {"planning_timezone": "America/Los_Angeles"}}).unwrap()
        at = self.clock.now()
        choice = manager.select_daily_outfit(self.core, context, coat, at=at)
        self.assertEqual(choice["local_date"], "2026-09-20")
        reply = build_core_reply_prompt(app, context, NS(text="今天穿什么？", event_id="today"), at=at)
        self.assertEqual(json.loads(reply.perception_context)["today_outfit"]["prompt"], "蓝色风衣")
        app.daily_outfit.request(context)
        await self.until(lambda: not app.daily_outfit.workers)
        photo = app.daily_outfit.share_photo(context, at)
        self.assertEqual(photo["local_date"], choice["local_date"])
        self.assertIn("蓝色风衣", self.image_backend.calls[0][0].prompt)
        tomorrow = app.references.prompt_material(context, local_date="2026-09-21")
        self.assertIsNone(tomorrow["daily_outfit"])
        self.assertNotIn("daily_outfit_photo", tomorrow)
        self.clock.advance(timedelta(hours=7))
        self.assertIsNone(app.daily_outfit.share_photo(context, self.clock.now()))
        with self.assertRaises(TaskError):
            app.references.read_asset(context, photo["image_id"])

    async def planned_outfit_role(self):
        from companion_v2.agenda.planning import planning_profile
        from companion_v2.configuration.registry import FieldRegistry
        from companion_v2.model_gateway.routing import configuration_fields
        from companion_v2.role_work.state.management import StateManagement
        from tests.test_calendar_planning import output

        self.profiles += (planning_profile("primary", max_output_tokens=100),)
        self.registry = FieldRegistry(version="outfit-choice", fields=configuration_fields(self.profiles))
        app, context, manager, items = await self.outfit_role()
        state = StateManagement(app, context)
        config = state.status(self.core).unwrap()
        state.command(self.core, {"action": "configure", "operation_key": "outfit-choice-plan",
            "edit_token": config["edit_token"], "role_edit_token": config["role_edit_token"],
            "changes": {"planning_outfit_prompt_enabled": True}}).unwrap()

        async def plan(_envelope):
            return answered(json.dumps({"items": [output()], "outfit_prompt": "红色皮夹克"}, ensure_ascii=False))

        self.model_behavior = plan
        app.daily_outfit.next_check = NOW + timedelta(days=1)
        app.state_maintenance.bind(context, "合成角色")
        result = await app.calendar_planning.run(context, "合成角色", mode="daily", slot="manual-day", manual=True)
        self.assertEqual(result["state"], "succeeded", result)
        return app, context, manager, items

    async def test_private_reply_prefers_selected_outfit_to_plan_without_offering_image_tools(self):
        from astrbot_host.core_reply_context import build_core_reply_prompt

        app, context, manager, (_, coat) = await self.planned_outfit_role()

        def today(text="你今天打算穿什么？"):
            prompt = build_core_reply_prompt(app, context, NS(text=text, event_id="outfit"),
                                             at=self.clock.now())
            return json.loads(prompt.perception_context).get("today_outfit")

        self.assertEqual(today()["prompt"], "红色皮夹克")
        manager.select_daily_outfit(self.core, context, coat, at=self.clock.now())
        self.assertIsNone(today("先换上粉色睡衣，拍一张自拍"))
        self.assertEqual(today(), {"local_date": "2026-09-21", "prompt": "蓝色风衣"})
        self.clock.advance(timedelta(hours=16))
        self.assertIsNone(today())

    async def test_regenerated_outfit_uses_selected_garment_instead_of_conflicting_agenda(self):
        app, context, manager, (_, coat) = await self.planned_outfit_role()
        manager.select_daily_outfit(self.core, context, coat, at=self.clock.now())
        manager.generate_daily_outfit_photo(self.core, context, at=self.clock.now(),
                                            operation_key="regenerate-with-coat")
        await self.until(lambda: not app.daily_outfit.workers)
        status = manager.daily_outfit_photo(self.core, context, at=self.clock.now())
        self.assertEqual(status["state"], "succeeded", status)
        (invocation, _), = self.image_backend.calls
        self.assertIn('"outfit_prompt":"蓝色风衣"', invocation.prompt)
        self.assertNotIn("红色皮夹克", invocation.prompt)
        self.assertIn("读下一小节", invocation.prompt)

    async def test_reselection_rejects_old_photo_references_and_pending_shares_but_preserves_album(self):
        from companion_v2.proactive.configuration import target_for
        from tests.proactive_support import ContactFixture

        self.grant(self.important, SCOPE, "proactive.contact")
        app, context, manager, (jacket, coat) = await self.outfit_role()
        ContactFixture.settings(self, app, {"enabled": True, "life.enabled": True},
                                target=target_for(context)).unwrap()
        at = self.clock.now()
        events = app.contact_schedule.outfit_events
        preferences = app.proactive.preferences.read(context, observed_at=at).unwrap()
        app.daily_outfit.request(context)
        await self.until(lambda: not app.daily_outfit.workers)
        (_, _, pending), _ = events.select(context, preferences, at)
        old_id = pending["image_id"]
        self.assertEqual(events.validate(context, pending, at)["image_id"], old_id)

        choice = manager.select_daily_outfit(self.core, context, coat, at=at)
        with self.runtime.read_only_snapshot():
            material = app.references.prompt_material(context, local_date=choice["local_date"])
        self.assertNotIn("daily_outfit_photo", material)
        self.assertNotIn(old_id, [item["id"] for item in material["references"]])
        with self.assertRaises(TaskError) as stale:
            app.references.read_asset(context, old_id)
        self.assertEqual(stale.exception.code, "reference_asset_missing")
        with self.assertRaises(TaskError) as expired:
            events.validate(context, pending, at)
        self.assertEqual(expired.exception.code, "contact_outfit_unavailable")
        self.assertEqual(events.select(context, preferences, at), (None, False))
        self.assertEqual(manager.album_image(self.core, context, at=at, image_id=old_id)["image_id"], old_id)
        self.assertIsNone(app.daily_outfit.prepare_request(context, at=at))

        manager.register_uploaded_reference(self.core, context, at=at, payload=image_bytes("purple"),
            mime_type="image/png", label="角色身份", roles=["identity"], operation_key="outfit-identity-photo")
        manager.generate_daily_outfit_photo(self.core, context, at=at, operation_key="generate-blue-coat")
        await self.until(lambda: not app.daily_outfit.workers)
        fresh = app.references.prompt_material(context, local_date=choice["local_date"])
        fresh_id = fresh["daily_outfit_photo"]["id"]
        self.assertNotEqual(fresh_id, old_id)
        self.assertEqual(app.references.read_asset(context, fresh_id)[1], image_bytes("blue"))
        original = manager.album_image(self.core, context, at=at, image_id=old_id)
        self.assertEqual(base64.b64decode(original["data_url"].split(",")[1]), image_bytes("red"))
        (_, _, current), _ = events.select(context, preferences, at)
        self.assertEqual(events.validate(context, current, at)["image_id"], fresh_id)
        manager.select_daily_outfit(self.core, context, jacket, at=at)
        self.assertIsNone(app.daily_outfit.share_photo(context, at))
        self.assertEqual(len(self.image_backend.calls), 2)
        # Same synthetic clock and identical backend bytes do not renew the coat's pending share.
        manager.generate_daily_outfit_photo(self.core, context, at=at, operation_key="generate-new-jacket")
        await self.until(lambda: not app.daily_outfit.workers)
        self.assertEqual(app.daily_outfit.share_photo(context, at)["image_id"], fresh_id)
        with self.assertRaises(TaskError) as changed:
            events.validate(context, current, at)
        self.assertEqual(changed.exception.code, "contact_outfit_changed")
        (_, _, replacement), _ = events.select(context, preferences, at)
        self.assertEqual(events.validate(context, replacement, at)["image_id"], fresh_id)

    async def test_selected_photo_is_rechecked_when_wardrobe_access_changes(self):
        from companion_v2.references import configuration, wardrobe

        app, context, manager, (_, coat) = await self.outfit_role()
        at = self.clock.now()
        choice = manager.select_daily_outfit(self.core, context, coat, at=at)
        app.daily_outfit.request(context)
        await self.until(lambda: not app.daily_outfit.workers)
        photo_id = app.daily_outfit.share_photo(context, at)["image_id"]
        owner = wardrobe.WardrobeConfigurationOwner(self.runtime)
        target, fields = app.wardrobe_settings.target(context), wardrobe.configuration_fields()
        for enabled in (False, True):
            owner.write(target, fields, changes={"wardrobe.prompt_enabled": enabled}, reset=(),
                        expected_revision=owner.read(target, fields).revision, observed_at=at)
            material = app.references.prompt_material(context, local_date=choice["local_date"])
            self.assertEqual("daily_outfit_photo" in material, enabled)
            self.assertEqual(material["daily_outfit"] is not None, enabled)
        self.assertEqual(app.daily_outfit.share_photo(context, at)["image_id"], photo_id)
        ref, fields = app.reference_settings.owner, configuration.configuration_fields()
        ref.write(target, fields, changes={"photo.reference.enabled": False}, reset=(),
                  expected_revision=ref.read(target, fields).revision, observed_at=at)
        text_only = app.references.prompt_material(context, local_date=choice["local_date"])
        self.assertEqual(text_only["daily_outfit"]["name"], "蓝色风衣")
        self.assertNotIn("daily_outfit_photo", text_only)
        self.assertEqual(text_only["references"], ())
        with self.assertRaises(TaskError) as disabled:
            app.references.read_asset(context, photo_id)
        self.assertEqual(disabled.exception.code, "photo_reference_disabled")
        ref.write(target, fields, changes={"photo.reference.enabled": True}, reset=(),
                  expected_revision=ref.read(target, fields).revision, observed_at=at)
        grant = next(g for g in self.identity.snapshot().grants if g.capability == "configuration.read"
                     and g.scope == target.authorization_scope)
        self.identity.revoke_grant(grant.grant_id, expected_revision=self.identity.revision, revoked_at=at)
        self.assertIsNone(app.daily_outfit.share_photo(context, at))
        with self.assertRaises(TaskError):
            app.references.read_asset(context, photo_id)

    async def test_photos_follow_actual_wardrobe_input_when_prompts_are_toggled(self):
        from companion_v2.references import wardrobe

        app, context, manager, (_, coat) = await self.outfit_role()
        at = self.clock.now()
        owner = wardrobe.WardrobeConfigurationOwner(self.runtime)
        target, fields = app.wardrobe_settings.target(context), wardrobe.configuration_fields()

        def configure(changes):
            owner.write(target, fields, changes=changes, reset=(),
                        expected_revision=owner.read(target, fields).revision, observed_at=at)

        app.daily_outfit.request(context)
        await self.until(lambda: not app.daily_outfit.workers)
        generic = app.daily_outfit.share_photo(context, at)
        configure({"wardrobe.prompt_enabled": False})
        self.assertEqual(app.daily_outfit.share_photo(context, at), generic)
        self.assertIn("daily_outfit_photo", app.references.prompt_material(context, local_date=generic["local_date"]))

        configure({"wardrobe.prompt_enabled": True, "wardrobe.tendency": "米白针织开衫"})
        manager.generate_daily_outfit_photo(self.core, context, at=at, operation_key="with-preferences")
        await self.until(lambda: not app.daily_outfit.workers)
        old = app.daily_outfit.share_photo(context, at)
        self.assertIn("米白针织开衫", old["generation_prompt"]["positive"])
        choice = manager.select_daily_outfit(self.core, context, coat, at=at)
        configure({"wardrobe.prompt_enabled": False})
        self.assertIsNone(app.daily_outfit.share_photo(context, at))
        self.assertNotIn("daily_outfit_photo", app.references.prompt_material(context, local_date=choice["local_date"]))
        manager.generate_daily_outfit_photo(self.core, context, at=at, operation_key="without-wardrobe")
        await self.until(lambda: not app.daily_outfit.workers)
        status = manager.daily_outfit_photo(self.core, context, at=at)
        self.assertIn("photo", status)
        self.assertNotIn("米白针织开衫", status["photo"]["generation_prompt"]["positive"])
        self.assertEqual(app.daily_outfit.share_photo(context, at)["image_id"], status["photo"]["image_id"])
        configure({"wardrobe.prompt_enabled": True})
        self.assertIsNone(app.daily_outfit.share_photo(context, at))

    async def test_switch_after_identity_fetch_stops_the_outfit_before_paid_dispatch(self):
        app, context, manager, (jacket, coat) = await self.outfit_role()
        at = self.clock.now()
        manager.register_uploaded_reference(self.core, context, at=at, payload=image_bytes("purple"),
            mime_type="image/png", label="角色身份", roles=["identity"], operation_key="outfit-identity-photo")
        manager.select_daily_outfit(self.core, context, jacket, at=at)
        execute, prepared = self.image_backend.execute, []

        async def switch_before_dispatch(invocation, references, before_dispatch):
            task = app.tasks.read(context, invocation.envelope["parent_task_id"]).unwrap()
            prepared.append((task.effect, [ref.role for ref in references]))
            manager.select_daily_outfit(self.core, context, coat, at=at)
            return await execute(invocation, references, before_dispatch)

        self.image_backend.execute = switch_before_dispatch
        app.daily_outfit.request(context)
        await self.until(lambda: not app.daily_outfit.workers)
        self.assertEqual(prepared, [("none", ["identity"])])
        self.assertFalse(self.image_backend.calls)
        self.assertEqual(app.daily_outfit.status(context, at=at)["state"], "failed")

    async def test_late_outfit_image_goes_to_album_without_replacing_the_current_choice(self):
        app, context, manager, (jacket, coat) = await self.outfit_role()
        at = self.clock.now()
        manager.select_daily_outfit(self.core, context, jacket, at=at)
        app.daily_outfit.request(context)
        await self.until(lambda: not app.daily_outfit.workers)
        jacket_id = app.daily_outfit.share_photo(context, at)["image_id"]

        async def finish_after_switch(invocation, references, before_dispatch):
            await before_dispatch()
            self.image_backend.calls.append((invocation, references))
            manager.select_daily_outfit(self.core, context, jacket, at=at)
            return self.image_backend.result_type(images=(image_bytes("blue"),), receipt={"backend": "synthetic"})

        self.image_backend.execute = finish_after_switch
        manager.select_daily_outfit(self.core, context, coat, at=at)
        manager.generate_daily_outfit_photo(self.core, context, at=at, operation_key="in-flight-blue-coat")
        await self.until(lambda: not app.daily_outfit.workers)
        self.assertIn("蓝色风衣", self.image_backend.calls[-1][0].prompt)
        self.assertEqual(app.daily_outfit.share_photo(context, at)["image_id"], jacket_id)
        album = manager.album(self.core, context, at=at, origin_kind="daily_outfit")
        self.assertEqual(album["total"], 2)
        late_id, = (item["image_id"] for item in album["items"] if item["image_id"] != jacket_id)
        original = manager.album_image(self.core, context, at=at, image_id=late_id)
        self.assertEqual(base64.b64decode(original["data_url"].split(",")[1]), image_bytes("blue"))
        self.assertEqual(len(self.image_backend.calls), 2)

    async def test_only_a_selected_halloween_garment_permits_the_authors_off_season_costume(self):
        from companion_v2.configuration.registry import FieldRegistry
        from companion_v2.model_gateway.image_prompt_profile import image_prompt_authoring_profile
        from companion_v2.model_gateway.routing import configuration_fields
        from companion_v2.references import wardrobe

        self.profiles += (image_prompt_authoring_profile("primary", max_output_tokens=512),)
        self.registry = FieldRegistry(version="outfit-season", fields=configuration_fields(self.profiles))
        app, context, manager, (_, coat) = await self.outfit_role()
        app.daily_outfit.next_check = NOW + timedelta(days=1)
        at = self.clock.now()
        owner = wardrobe.WardrobeConfigurationOwner(self.runtime)
        target, fields = app.wardrobe_settings.target(context), wardrobe.configuration_fields()
        owner.write(target, fields, changes={"wardrobe.tendency": "白色针织衫"}, reset=(),
                    expected_revision=owner.read(target, fields).revision, observed_at=at)
        cape = manager.register_wardrobe_item(self.core, context, at=at, operation_key="costume-cape-item",
                                              name="橙色披风", tags=["萬聖節"])
        prompts = []
        costume = "A full-length portrait of the character in a Halloween costume with an orange cape."

        async def author(envelope):
            prompts.append(json.loads(envelope.original.context.materials[0].payload)["material"])
            return answered(json.dumps({"prompt": costume}))

        self.model_behavior = author
        for item in (cape["item_id"], coat):
            manager.select_daily_outfit(self.core, context, item, at=at)
            manager.generate_daily_outfit_photo(self.core, context, at=at, operation_key="regenerate-" + item)
            await self.until(lambda: not app.daily_outfit.workers)
        (first, _), (second, _) = self.image_backend.calls
        self.assertEqual(first.prompt, costume)
        self.assertNotIn("Halloween", second.prompt)
        self.assertIn("蓝色风衣", second.prompt)
        self.assertEqual(len(prompts), 2)
        for material in prompts:
            self.assertNotIn("outfit_prompt", material)
            self.assertNotIn("白色针织衫", str(material))
        self.assertIn("萬聖節", str(prompts[0]["wardrobe"]["suggested_garment"]))
        self.assertIsNone(app.daily_outfit.prepare_request(context, at=at))

    async def test_switch_during_prompt_authoring_stops_the_obsolete_image_before_dispatch(self):
        from companion_v2.configuration.registry import FieldRegistry
        from companion_v2.model_gateway.image_prompt_profile import image_prompt_authoring_profile
        from companion_v2.model_gateway.routing import configuration_fields

        self.profiles += (image_prompt_authoring_profile("primary", max_output_tokens=512),)
        self.registry = FieldRegistry(version="outfit-authoring", fields=configuration_fields(self.profiles))
        app, context, manager, (jacket, coat) = await self.outfit_role()
        at = self.clock.now()
        manager.select_daily_outfit(self.core, context, coat, at=at)

        async def author(_envelope):
            manager.select_daily_outfit(self.core, context, jacket, at=at)
            return answered('{"prompt":"A portrait in a long blue trench coat, standing in a quiet garden."}')

        self.model_behavior = author
        app.daily_outfit.request(context)
        await self.until(lambda: not app.daily_outfit.workers)
        self.assertEqual(manager.inventory(self.core, context, at=at)["daily_outfit"]["item_id"], jacket)
        self.assertEqual(len(self.called), 1)
        self.assertFalse(self.image_backend.calls)
        self.assertIsNone(app.daily_outfit.prepare_request(context, at=at))

    async def test_oversized_outfit_keeps_native_receipt_and_shows_local_failure(self):
        from companion_v2.references.configuration import configuration_fields as reference_fields

        self.grant(self.important, SCOPE, "extension.tool.invoke")
        host = await self.image_host()
        app = host.application
        context = TaskContext(self.important, self.identity.resolve_role(SCOPE, observed_at=NOW).unwrap(),
                              AudienceRef(SCOPE, (self.important.subject,)))
        settings = app.reference_settings
        target, fields = settings.target(context), reference_fields()
        settings.owner.write(target, fields,
            changes={"photo.reference.daily_outfit_enabled": True}, reset=(),
            expected_revision=settings.owner.read(target, fields).revision, observed_at=NOW)
        service = app.daily_outfit
        service.request(context, operation_key="first-outfit")
        await self.until(lambda: not service.workers)
        previous = service.status(context, at=NOW)["photo"]

        with BytesIO() as buffer:
            Image.new("RGB", (1400, 1300)).save(buffer, format="PNG", compress_level=0)
            raw = buffer.getvalue()
        self.assertGreater(len(raw), MAX_IMAGE_BYTES)

        async def large_image(invocation, references, before_dispatch):
            await before_dispatch()
            self.image_backend.calls.append((invocation, references))
            return self.image_backend.result_type(images=(raw,), receipt={"backend": "synthetic"})

        self.image_backend.execute = large_image
        service.request(context, operation_key="large-outfit")
        await self.until(lambda: not service.workers)
        status = service.status(context, at=NOW)
        self.assertEqual((status["state"], status["code"]), ("failed", "host_image_limit"))
        self.assertEqual(status["photo"], previous)
        key = service._key(context, service._day(context, NOW)[0])
        task = service._task(service._read(key)["task_id"])
        self.assertEqual((task.state, task.effect), ("succeeded", "committed"))
        self.assertTrue(task.operation_id)
        self.assertEqual(service.request(context, operation_key="large-outfit"), status)
        self.assertEqual(len(self.image_backend.calls), 2)

    async def test_daily_outfit_generates_from_persona_agenda_and_weather_with_an_empty_wardrobe(self):
        from companion_v2.agenda.planning import planning_profile
        from companion_v2.configuration.registry import FieldRegistry
        from companion_v2.host.tick_offload import advance_daily_outfit_async
        from companion_v2.model_gateway.routing import configuration_fields
        from companion_v2.proactive.configuration import target_for as contact_target
        from companion_v2.proactive.external_materials import WeatherSnapshot
        from companion_v2.proactive.service import contact_profile
        from companion_v2.references.configuration import configuration_fields as reference_fields
        from companion_v2.references.management import ReferenceMaterialManagement
        from companion_v2.role_profile.configuration import target_for as profile_target
        from companion_v2.role_work.state.management import StateManagement
        from tests.test_calendar_planning import output as planned_event
        from tests.test_role_state import calendar_data
        from tests.proactive_support import ContactFixture

        class Weather:
            async def fetch(self, location):
                return WeatherSnapshot("open-meteo", location.name, NOW, 14, "小雨", None, 12, ())

        self.grant(self.important, SCOPE, "extension.tool.invoke")
        self.grant(self.important, SCOPE, "proactive.contact")
        self.profiles += (planning_profile("primary", max_output_tokens=100), contact_profile("primary"))
        self.registry = FieldRegistry(version="outfit-flow", fields=configuration_fields(self.profiles))
        host = await self.image_host(weather_port=Weather())
        app = host.application
        context = TaskContext(self.important, self.identity.resolve_role(SCOPE, observed_at=NOW).unwrap(),
                              AudienceRef(SCOPE, (self.important.subject,)))
        state = StateManagement(app, context)
        config = state.status(self.core).unwrap()
        state.command(self.core, {"action": "configure", "operation_key": "outfit-weather",
            "edit_token": config["edit_token"], "role_edit_token": config["role_edit_token"], "changes": {
                "planning_enabled": True,
                "planning_weather_enabled": True,
                "planning_weather_location": json.dumps({"name": "杭州"}, ensure_ascii=False),
            }}).unwrap()
        profile = app.messages.role_profile_context
        target = profile_target(context)
        profile.owner.write(target, profile.fields, changes={"role.profile.name": "澄汐"},
                            reset=(), expected_revision=profile.owner.read(target, profile.fields).revision,
                            observed_at=NOW)
        persona = "你是澄汐，留着齐肩黑发，平时喜欢宽松便装。"
        app.state_maintenance.bind(context, persona)
        app.calendar_planning.next_checks[context.key] = NOW + timedelta(days=1)
        app.calendar.command(context, identifier="outfit-user", action="create",
            expected_revision=0, operation_key="outfit-user-agenda",
            data=calendar_data(kind="user_report", title="用户自己的安排"))
        settings = app.reference_settings
        target, fields = settings.target(context), reference_fields()
        settings.owner.write(target, fields,
            changes={"photo.reference.daily_outfit_enabled": True}, reset=(),
            expected_revision=settings.owner.read(target, fields).revision, observed_at=NOW)

        manager = ReferenceMaterialManagement(app)
        planner_started, plan_can_finish = asyncio.Event(), asyncio.Event()

        async def plan_day(envelope):
            planner_started.set()
            await plan_can_finish.wait()
            activity = planned_event(title="乘车去展馆", detail="要步行穿过室外广场")
            return answered(json.dumps({"items": [activity]}, ensure_ascii=False))

        self.model_behavior = plan_day
        planner = app.calendar_planning
        role_settings = app.role_state.settings(context)[0]
        mode, slot, _ = planner.opportunity(context, role_settings, NOW)
        planning_task = asyncio.create_task(planner.run(context, persona, mode=mode, slot=slot, automatic=True))
        try:
            await asyncio.wait_for(planner_started.wait(), timeout=self.wait_seconds)
            app.daily_outfit.next_check = None
            await advance_daily_outfit_async(app.daily_outfit)
            self.assertEqual(manager.daily_outfit_photo(self.core, context, at=NOW)["state"], "empty")
        finally:
            plan_can_finish.set()
            plan_result = await planning_task
        self.assertEqual(plan_result["state"], "succeeded", plan_result)
        app.daily_outfit.next_check = None
        await advance_daily_outfit_async(app.daily_outfit)
        await self.until(lambda: not app.daily_outfit.workers)
        result = manager.daily_outfit_photo(self.core, context, at=NOW)
        self.assertEqual(result["state"], "succeeded", result)
        self.assertTrue(result["photo"]["thumbnail"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(result["photo"]["activities"], ["乘车去展馆"])
        self.assertEqual(len(self.image_backend.calls), 1)
        invocation, references = self.image_backend.calls[0]
        self.assertFalse(references)
        prompt = invocation.prompt
        self.assertIn('"name":"澄汐"', prompt)
        self.assertIn("齐肩黑发", prompt)
        self.assertIn("步行穿过室外广场", prompt)
        self.assertIn('"temperature_c":14', prompt)
        self.assertIn('"condition":"小雨"', prompt)
        self.assertNotIn("用户自己的安排", prompt)
        self.assertEqual(app.messages.image_quota._used(context, "proactive", NOW), 1)
        self.assertEqual(app.daily_outfit.request(context)["state"], "succeeded")
        self.assertEqual(app.daily_outfit.status(context, at=NOW + timedelta(days=1))["state"], "empty")
        self.assertEqual(len(self.image_backend.calls), 1)
        request = manager.generate_daily_outfit_photo
        operation = "outfit-photo-synthetic"
        self.assertEqual(request(self.core, context, at=NOW, operation_key=operation)["state"], "created")
        self.assertEqual(request(self.core, context, at=NOW, operation_key=operation)["state"], "created")
        await self.until(lambda: not app.daily_outfit.workers)
        self.assertEqual(request(self.core, context, at=NOW, operation_key=operation)["state"], "succeeded")
        self.assertEqual(len(self.image_backend.calls), 2)

        async def share(envelope):
            self.assertIn("角色当天已经生成的穿搭图", envelope.original.user_instruction)
            return answered('{"decision":"send","text":"今天的搭配想试试轻便一点的外套。"}')

        self.model_behavior = share
        ContactFixture.settings(self, app, {"enabled": True, "automatic_enabled": True,
            "life.enabled": True, "proactive_share_probability": 100,
            "proactive_hour_activity_curve": ",".join(["1.00"] * 24)},
            target=contact_target(context), actor=self.important).unwrap()
        app.notify()
        await self.until(lambda: len(self.sent) == 2)
        self.assertEqual(base64.b64decode(self.sent[1].images[0].data_base64), image_bytes("red"))
        self.assertEqual(len(self.image_backend.calls), 2)

    def use_nai(self):
        from astrbot_host.native_extensions.image_native.output_routing import OutputRoutingBackend
        path = self.root.parent / "nai-generated.png"

        async def generate(owner, request):
            self.assertNotIn("api_key", request)
            path.write_bytes(image_bytes("red"))
            return {"handled": True, "image_path": str(path)}

        self.nai_api = NS(status=lambda: {"call_mode": "direct"},
            capability_status=lambda owner: {"available": True, "reason": ""},
            generate_for_companion=AsyncMock(side_effect=generate))
        self.image_context.get_registered_star = lambda name: NS(
            activated=True, star_cls=NS(extension_api=self.nai_api))
        self.image_owner.backend = OutputRoutingBackend(
            {"enabled": True, "backend": "nai", "operation_routes": {"generate": ["nai"], "edit": []}},
            self.root.parent / "nai-transport", context=self.image_context)

    def nai_budget(self):
        return BudgetPolicy(*(Amount(100000, 100000) for _ in range(5)), enabled=False)

    async def test_nai_generation_is_accounted_adopted_and_counted_once_in_the_daily_quota(self):
        self.use_nai()
        host = await self.image_host(budget=self.nai_budget())
        batch = host.receive(self.event()).unwrap()
        self.assertEqual((await self.done(host.application, batch))["state"], "complete")
        context = self.context(host.application, batch)
        self.nai_api.generate_for_companion.assert_awaited_once()
        self.assertEqual(len(self.sent[0].images), 1)
        rows = self.runtime.read_all(
            "SELECT * FROM model_calls WHERE json_extract(provider_json, '$.provider') = 'image.nai'", ())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "generated")
        self.assertIsNone(rows[0]["actual_cost"])
        gate = host.application.messages.image_quota
        self.assertEqual(gate._used(context, gate._classify_context(context), self.clock.now()), 1)
        self.assertEqual(host.receive(self.event()).unwrap(), batch)
        self.nai_api.generate_for_companion.assert_awaited_once()

    async def test_core_reply_nai_call_uses_the_attached_supervisor_and_the_same_quota(self):
        from astrbot_host.core_reply_tool_execution import executor_for
        self.use_nai()
        host = await self.image_host(budget=self.nai_budget())
        # Capture a real bound context without creating a Companion reply task.
        context = TaskContext(self.important, self.identity.resolve_role(SCOPE, observed_at=self.clock.now()).unwrap(),
                              AudienceRef(SCOPE, (self.important.subject,)))
        from companion_v2.configuration.models import ConfigLayer, ConfigTarget
        from companion_v2.conversation.media.quota import GROUP, QUOTA_FIELDS, ImageQuotaConfigurationOwner
        quota = ImageQuotaConfigurationOwner(self.runtime)
        target = ConfigTarget(SCOPE.installation_id, ConfigLayer.ROLE, context.role_binding.role, bot_id=SCOPE.bot_id)
        gate = host.application.messages.image_quota
        quota.write(target, QUOTA_FIELDS,
            changes={GROUP + "." + gate._classify_context(context) + "_max_daily": 1}, reset=(),
            expected_revision=quota.read(target, QUOTA_FIELDS).revision, observed_at=self.clock.now())
        owner = executor_for(host.application)
        self.addAsyncCleanup(owner.close)
        session = NS(context=context, turn_id="synthetic-core-turn", assert_current=lambda: None)
        result = await owner.execute(session, "synthetic-core-image", "image.generate", {"prompt": "1girl, red dress"})
        self.assertEqual(result["state"], "succeeded", result)
        self.assertEqual(len(result["_images"]), 1)
        self.nai_api.generate_for_companion.assert_awaited_once()
        row = self.runtime.read_one(
            "SELECT * FROM model_calls WHERE json_extract(provider_json, '$.provider') = 'image.nai'", ())
        self.assertEqual(row["state"], "generated")
        gate = host.application.messages.image_quota
        self.assertEqual(gate._used(context, gate._classify_context(context), self.clock.now()), 1)
        with self.assertRaises(TaskError) as caught:
            await owner.execute(session, "another-core-image", "image.generate", {"prompt": "1girl"})
        self.assertEqual(caught.exception.code, "image_quota_exhausted")
        self.nai_api.generate_for_companion.assert_awaited_once()

    async def test_hard_budget_nai_refusal_creates_no_remote_call_and_consumes_no_image_quota(self):
        self.use_nai()
        host = await self.image_host()
        batch = host.receive(self.event()).unwrap()
        self.assertEqual((await self.done(host.application, batch))["state"], "complete")
        self.nai_api.generate_for_companion.assert_not_awaited()
        row = self.runtime.read_one(
            "SELECT * FROM model_calls WHERE json_extract(provider_json, '$.provider') = 'image.nai'", ())
        self.assertEqual(row["state"], "not_started")
        self.assertEqual(row["actual_cost"], 0)
        gate = host.application.messages.image_quota
        context = self.context(host.application, batch)
        self.assertEqual(gate._used(context, gate._classify_context(context), self.clock.now()), 0)
        observed = host.application.messages.generated_images.observability_page(context, self.clock.now())
        self.assertEqual(observed["items"][0]["error_code"], "image_usage_unavailable")

    async def test_edit_uses_same_origin_saved_artifact_and_only_selected_output_is_sent(self):
        async def model(envelope):
            if len(envelope.tool_history) != 1:
                return await self.image_model(envelope)
            native = next(json.loads(m.payload)["native"] for m in envelope.original.context.materials if m.owner == "image.native")
            artifact_id = native["artifacts"][0]["artifact_id"]
            return requested(ToolCall("edit", "image.edit", encode({"prompt": "改为蓝色", "artifact_id": artifact_id})))
        self.model_behavior = model
        await self.complete_image()
        self.assertEqual(len(self.image_backend.calls), 2)
        self.assertEqual(len(self.image_backend.calls[1][1]), 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(base64.b64decode(self.sent[0].images[0].data_base64), image_bytes("blue"))
        self.assertEqual(len(self.called[-1].original.images), 2)

    async def test_unselected_generation_stays_saved_without_automatic_image_send(self):
        async def model(envelope):
            return await self.image_model(envelope) if not envelope.tool_history else answered("已保存，暂时不附图。")
        self.model_behavior = model
        host, batch, context = await self.complete_image()
        self.assertEqual(len(host.application.messages.generated_images.read_batch(batch, context, self.clock.now())), 1)
        self.assertFalse(getattr(self.sent[0], "images", ()))

    async def test_unknown_backend_produces_no_image_and_never_replays(self):
        self.image_backend.unknown = True
        host, batch, context = await self.complete_image()
        self.assertEqual(len(self.image_backend.calls), 1)
        self.assertEqual(host.application.messages.generated_images.read_batch(batch, context, self.clock.now()), ())
        self.assertFalse(getattr(self.sent[0], "images", ()))
        row = self.runtime.read_one("SELECT state,effect FROM extension_tool_invocations", ())
        self.assertEqual(tuple(row), ("unknown", "unknown"))
        self.assertEqual(host.receive(self.event()).unwrap(), batch)
        self.assertEqual(len(self.image_backend.calls), 1)

    async def test_revocation_before_final_adoption_prevents_entire_send(self):
        async def model(envelope):
            response = await self.image_model(envelope)
            if envelope.tool_history:
                self.consent("image.generate", CapabilityAuthorizationState.REVOKED, 1)
            return response
        self.model_behavior = model
        host = await self.image_host()
        batch = host.receive(self.event()).unwrap()
        await self.done(host.application, batch)
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.image_backend.calls), 1)

    async def test_corrupt_original_blocks_adoption_and_history(self):
        host, batch, context = await self.complete_image()
        with self.runtime.transaction() as connection:
            connection.execute("UPDATE conversation_image_payloads SET content = ?", (b"corrupt",))
        with self.assertRaises(TaskError):
            host.application.messages.generated_images.read_batch(batch, context, self.clock.now())
        self.assertFalse(host.application.messages.history(context).unwrap()["items"][0]["body_available"])

    async def test_default_restart_reads_pending_image_and_original_receipt_without_regenerating(self):
        async def model(envelope):
            if not envelope.tool_history:
                return await self.image_model(envelope)
            return self.image_answer(envelope, "第一段\n这是生成图。")
        self.model_behavior = model
        host = await self.image_host(policy=ConversationPolicy(0, 0, 180, 5))
        batch = host.receive(self.event()).unwrap()
        await self.until(lambda: host.application.flow.row(batch)["reason"] == "part_spacing", seconds=8)
        original_receipt = tuple(self.runtime.read_one("SELECT operation_id,receipt_ref FROM extension_tool_invocations", ()))
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(getattr(self.sent[0], "images", ()))
        self.assertEqual(len(self.image_backend.calls), 1)
        new = await self.restart_images(host)
        self.advance(new.application, 5)
        self.assertEqual((await self.done(new.application, batch))["state"], "complete")
        self.assertEqual(len(self.called), 2)
        self.assertEqual(self.image_backend.calls, [])
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(base64.b64decode(self.sent[-1].images[0].data_base64), image_bytes("red"))
        restored = tuple(new.application.runtime.read_one("SELECT operation_id,receipt_ref FROM extension_tool_invocations", ()))
        self.assertEqual(restored, original_receipt)

    async def test_unknown_send_remains_unknown_after_restart_without_resending(self):
        async def send(envelope):
            return self.receipt(envelope, "unknown")
        self.send_behavior = send
        host = await self.image_host()
        batch = host.receive(self.event()).unwrap()
        await self.done(host.application, batch)
        self.assertEqual(len(self.sent), 1)
        new = await self.restart_images(host)
        self.advance(new.application)
        await self.done(new.application, batch)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.image_backend.calls, [])
        self.assertEqual(len(self.called), 2)
        app = new.application
        part = app.runtime.read_one("SELECT * FROM conversation_parts WHERE batch_id = ?", (batch,))
        self.assertEqual(part["state"], "unknown")
        context = self.context(app, batch)
        receipt = DeliveryReceipt(part["part_id"], part["operation_id"], context.key, part["payload_hash"],
            self.sender.binding, "delivered", "late-native-image-ack", "synthetic-native-image", self.clock.now())
        self.assertEqual(app.record_receipt(replace(receipt, payload_hash=digest(part["text"]))).failure.code,
                         "message_receipt_mismatch")
        app.record_receipt(receipt).unwrap()
        app.reconcile_delivery(context, part["part_id"]).unwrap()
        self.assertEqual((await self.done(app, batch))["state"], "complete")
        self.assertEqual(len(app.messages.history(context).unwrap()["items"][0]["images"]), 1)
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    unittest.main()
