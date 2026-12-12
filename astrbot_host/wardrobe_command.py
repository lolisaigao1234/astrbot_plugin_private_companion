"""Handle explicit wardrobe changes before private messages can be merged."""

from datetime import datetime, timezone

from companion_v2.conversation.quotes.models import message_number
from companion_v2.execution.models import TaskError, digest, require
from companion_v2.foundation.outcome import Outcome
from companion_v2.foundation.refs import ScopeKind
from companion_v2.references.management import ReferenceMaterialManagement
from companion_v2.references.models import MAX_WARDROBE_NAME
from companion_v2.storage.reference_asset_schema import reference_limit
from companion_v2.storage.repositories import InboxRepository

from .binding import is_private_message, message_text
from .functional_commands import parse_functional_command
from .private_notice import send_private_notice
from .recalls import authenticate_notice_route


_REASONS = {
    "core_access_required": "只有安装核心管理员可以在私聊中修改角色衣柜和今日穿搭。",
    "wardrobe_disabled": "请先在陪伴小屋开启当前角色的衣柜。",
    "wardrobe_item_exists": "衣柜中已有同名衣物，请换一个名称。",
    "wardrobe_limit_reached": f"衣柜已满（{reference_limit()} 件），请先到陪伴小屋整理。",
    "wardrobe_name_invalid": ("请发送「陪伴 衣柜新增 <名称>」或「陪伴 今天换上 <名称>」，"
                              f"名称限 1 至 {MAX_WARDROBE_NAME} 个可打印字符。"),
    "photo_reference_disabled": "请先在陪伴小屋开启当前角色的参考图。",
    "daily_outfit_disabled": "请先在陪伴小屋开启当前角色的每日穿搭。",
    "wardrobe_item_missing": "未找到这件衣物，请核对衣柜中的完整名称。",
    "wardrobe_item_ambiguous": "衣柜里有多件同名衣物，请到陪伴小屋按条目选择。",
    "wardrobe_choice_stale": "已有更新的穿搭选择。如需更换，请重新发送命令。",
    "wardrobe_choice_expired": "换装消息已跨日，请重新发送今天的选择。",
    "inbox_event_conflict": "这条消息已经处理过，请重新发送一条新命令。",
}


def _original_sent_at(event, text):
    """Only trust a single native text whose projected component still matches."""
    from astrbot.core.message.components import Plain

    message = event.message_obj
    parts = message.message
    if (not parts or len(parts) != 1 or not isinstance(parts[0], Plain)
            or parts[0].text != text or message.message_str != text or event.message_str != text):
        return None
    if event.platform_meta.name == "aiocqhttp":
        raw = message.raw_message
        if (raw.get("message_type") == "private" and raw.get("sub_type") == "friend"
                and str(raw.get("sender", {}).get("user_id")) == message.sender.user_id
                and message_number(raw.get("message_id")) == message.message_id
                and raw.get("message") == [{"type": "text", "data": {"text": text}}]
                and type(raw.get("time")) is int and 0 < raw["time"] <= 253402300799):
            return datetime.fromtimestamp(raw["time"], timezone.utc)
        return None
    if event.platform_meta.name != "telegram":
        return None
    from telegram import Message, Update

    if not isinstance(message.raw_message, Update) or not isinstance(message.raw_message.message, Message):
        return None
    raw = message.raw_message.message
    # Telegram block quotes and inline bot results can also become a single Plain.
    if (raw.text == text and raw.message_id > 0 and not raw.from_user.is_bot
            and not (raw.forward_origin or raw.is_automatic_forward or raw.sender_business_bot or raw.edit_date
                     or raw.reply_to_message or raw.external_reply or raw.reply_to_story
                     or raw.quote or raw.via_bot or raw.sender_chat or raw.effective_attachment or raw.media_group_id)
            and all(entity.type == "bot_command" for entity in raw.entities)):
        return raw.date
    return None


def _matches_context(plan, actor):
    source, context = plan.captured, plan.context
    return (source.principal == actor.principal == context.actor.principal
            and source.route.user == actor.subject == context.actor.subject
            and actor.binding_id == context.actor.binding_id
            and actor.binding_revision == context.actor.binding_revision
            and source.route.scope == context.scope and source.recipients == context.audience
            and source.role == context.role_binding.role)


def _change(app, context, command, key, at, requested_at):
    manager = ReferenceMaterialManagement(app)
    if command.intent == "wardrobe_add":
        item = manager.register_wardrobe_item(
            context.actor, context, at=at, operation_key=key, name=command.argument, tags=[], unique_name=True)
        text = f"「{item['name']}」已入柜。"
    else:
        item = manager.select_daily_outfit(context.actor, context, name=command.argument, at=at,
                                           requested_at=requested_at)
        text = f"已将「{item['name']}」设为 {item['local_date']} 的穿搭，未生成图片。"
    if not app.wardrobe_settings.read(context, at)["prompt_enabled"]:
        text += "衣柜提示词未开启，衣物不会加入提示词。"
    return text


def _execute(session, plan, route, command, at, requested_at):
    app, context, captured = session.application, plan.context, plan.captured
    # Both adapters report whole seconds. The request cannot be newer than
    # either the end of that second or the host's more precise arrival time.
    requested_at = min(requested_at.replace(microsecond=999_999), captured.at)
    # The message identity survives role changes and restarts. Keep even a declined
    # request consumed so a retry after a settings change cannot turn into a write.
    window = (route.platform_id, route.login, route.peer)
    key = digest(["wardrobe.command.v1", *window, captured.event_id])
    with app.runtime.transaction(require_outermost=True):
        session.bridge.connections.assert_current(plan.connection_lease)
        require(app.tasks.check_context_access(context, action="conversation.reply", observed_at=at))
        app.messages.recalls.check(context.scope, captured.event_id, route.sender)
        try:
            receipt = require(InboxRepository(app.runtime).accept(
                consumer="wardrobe.command", event_id=key, observed_at=at,
                payload_hash=digest([context.actor.binding_id, captured.role, captured.own_text])))
            if receipt.replayed:
                return "这条消息已处理，本次没有重复修改。"
            if not captured.own_text.isprintable() or not 1 <= len(command.argument) <= MAX_WARDROBE_NAME:
                raise TaskError("wardrobe_name_invalid", "expected one bounded wardrobe name")
            with app.runtime.transaction() as connection:
                text = _change(app, context, command, key, at, requested_at)
                # Only a permitted selection may advance the Telegram sequence.
                # A same-second late arrival rolls back to this savepoint.
                if command.intent == "wardrobe_select" and route.platform_name == "telegram":
                    changed = connection.execute(
                        "INSERT INTO runtime_metadata(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE "
                        "SET value=excluded.value WHERE CAST(value AS INTEGER) < CAST(excluded.value AS INTEGER)",
                        ("wardrobe.telegram.latest:" + digest(window), captured.event_id))
                    if not changed.rowcount:
                        raise TaskError("wardrobe_choice_stale", "a newer Telegram selection has already arrived")
                return text
        except TaskError as error:
            if error.code not in _REASONS:
                raise
            return "未执行，" + _REASONS[error.code]


async def receive_wardrobe_command(controller, event, *, target=None):
    if not is_private_message(event):
        return None
    original = message_text(event)
    command = parse_functional_command(original, channel="private")
    if command is None or command.intent not in ("wardrobe_add", "wardrobe_select"):
        return None
    try:
        session = controller.session
        target = target or controller.target_for_event(event)
        route = authenticate_notice_route(controller, event, ScopeKind.PRIVATE, expected_post="message")
        if target is None or route is None:
            return Outcome.failed("wardrobe_route_invalid", "no authenticated private route")
        requested_at = _original_sent_at(event, original)
        if requested_at is None:
            return Outcome.failed("wardrobe_source_invalid", "expected a direct text message")
        actor = session.authority.actor(target)
        admission = await controller.prepare_core_reply_context(event, target)
        if admission.failure:
            if admission.failure.code == "private_access_dialogue_denied":
                await controller.refuse_core_reply(event, admission.refusal)
            return admission
        plan = admission.unwrap()
        if (session is not controller.session or not controller.claims(event)
                or controller.target_for_event(event) != target
                or authenticate_notice_route(controller, event, ScopeKind.PRIVATE, expected_post="message") != route
                or plan.captured.event_id != event.message_obj.message_id or plan.captured.own_text != original
                or _original_sent_at(event, original) != requested_at or not _matches_context(plan, actor)):
            return Outcome.failed("wardrobe_source_invalid", "private command source changed")
        text = _execute(session, plan, route, command, controller.now(), requested_at)
        receipt = await send_private_notice(controller, event, text=text, route=route)
    except TaskError as error:
        return Outcome.failed(error.code, str(error))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return Outcome.failed("wardrobe_source_invalid", "the native command could not be verified")
    if receipt.get("state") == "unknown" or receipt.get("delivery_unknown") is True:
        return Outcome.failed("wardrobe_reply_delivery_unknown", "delivery of the wardrobe receipt is unconfirmed")
    if receipt.get("state") != "delivered":
        return Outcome.failed("wardrobe_reply_not_sent", "the wardrobe receipt could not be delivered")
    return Outcome.success(text)
