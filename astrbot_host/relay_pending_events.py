"""Dispatch durable relay tasks from authenticated inbound events."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from companion_v2.decision.turn_intent_bundle import coerce_turn_intent_bundle
from companion_v2.foundation.refs import ScopeKind

from .core_reply_forwards import telegram_private_forward
from .private_notice import prepare_relay_transport, send_group_notice, send_private_notice
from .relay_pending import (claim_expired, claim_group, claim_private_receipts, claim_telegram_receipt, finish,
                            mark_waiting_permission, release_unprocessed_telegram_claim, requeue)
from .turn_intent_router import get_event_turn_intent_bundle


def _text(value, limit=800):
    return " ".join(str(value or "").split())[:limit]


def _telegram_account(event, target):
    if getattr(getattr(event, "platform_meta", None), "name", "") == "telegram":
        return [target.platform_id, target.account_id]
    return None


def _settled(result, telegram_account, delivered):
    """Only Telegram keeps an unknown outcome; other platforms record it as failed."""
    state = result.get("state") if isinstance(result, dict) else None
    if state == "delivered":
        return delivered
    return "unknown" if state == "unknown" and telegram_account is not None else "failed"


def _platform_for(controller, platform_id):
    bridge = getattr(getattr(controller, "session", None), "bridge", None)
    pinned = getattr(bridge, "platforms", None)
    if isinstance(pinned, dict):
        item = pinned.get(platform_id)
        if isinstance(item, tuple) and item:
            return item[0]
    return None


def _route(event, controller, *, kind, platform_id, login, peer):
    if getattr(getattr(event, "platform_meta", None), "name", "") == "telegram":
        from dataclasses import replace
        from .recalls import authenticate_notice_route
        from companion_v2.execution.models import TaskError
        origin = ScopeKind.GROUP if event.message_obj.group_id else ScopeKind.PRIVATE
        original = authenticate_notice_route(controller, event, origin, expected_post="message")
        if original is None or (original.platform_id, original.login) != (platform_id, login):
            raise TaskError("relay_account_unavailable", "无法验证递话来源")
        settings = controller.settings
        if kind is ScopeKind.GROUP:
            destination = settings.group_target(platform_id, login, str(peer), allow_template=False)
        else:
            destination = next((window for window in settings.targets if
                                (window.platform_id, window.account_id, window.participant_id) ==
                                (platform_id, login, str(peer))), None)
        if destination is None or destination.bot_id != original.bot_id:
            raise TaskError("relay_target_unavailable", "递话目标窗口已移除")
        return replace(original, kind=kind, peer=str(peer), session_id=str(peer))
    return SimpleNamespace(
        kind=kind,
        platform_id=platform_id,
        login=login,
        peer=str(peer),
        client=getattr(event, "bot", None),
        platform=_platform_for(controller, platform_id),
        platform_name=str(getattr(getattr(event, "platform_meta", None), "name", "") or ""),
    )


async def _send_private(controller, event, *, platform_id, login, peer, text, require_message_id=False):
    route = _route(event, controller, kind=ScopeKind.PRIVATE, platform_id=platform_id, login=login, peer=peer)
    transport = prepare_relay_transport(controller, route)
    return await send_private_notice(controller, None, text=text,
                                     route=route, transport=transport, require_message_id=require_message_id)


async def _send_group(controller, event, *, platform_id, login, peer, text, mention_id=""):
    route = _route(event, controller, kind=ScopeKind.GROUP, platform_id=platform_id, login=login, peer=peer)
    transport = prepare_relay_transport(controller, route)
    return await send_group_notice(controller, route, text=text,
                                   mention_id=mention_id, transport=transport)


async def process_group_presence(controller, event, target, context):
    """Deliver delayed relays when their target member speaks in the group."""
    target_user_id = str(context.actor.principal.native_account_id)
    account = _telegram_account(event, target)
    tasks = await asyncio.to_thread(claim_group, controller.runtime, str(target.group_id), target_user_id,
                                    telegram_account=account)
    settled: set[str] = set()
    in_flight: str | None = None
    in_flight_state = "failed"
    try:
        for task in tasks:
            task_id = task["id"]
            in_flight = task_id
            in_flight_state = "unknown" if account is not None else "failed"
            try:
                result = await _send_group(controller, event, platform_id=target.platform_id,
                    login=target.account_id, peer=target.group_id,
                    text=_text(task.get("text")), mention_id=str(task.get("mention_id") or ""))
                in_flight_state = _settled(result, account, "sent")
            except Exception:
                in_flight_state = "failed"
            await asyncio.to_thread(finish, controller.runtime, task_id, in_flight_state)
            settled.add(task_id)
            in_flight = None
    finally:
        for task in tasks:
            task_id = task["id"]
            if task_id in settled:
                continue
            try:
                if task_id == in_flight:
                    finish(controller.runtime, task_id, in_flight_state)
                else:
                    requeue(controller.runtime, task_id, state="waiting")
            except Exception:
                pass
    # 带话一直没等到目标成员出现时，告诉发起窗口“已经撤回”，
    # 而不是让那条委托在队列里无声过期。
    expired = await asyncio.to_thread(claim_expired, controller.runtime, str(target.group_id),
                                      telegram_account=account)
    for task in expired:
        source_kind = str(task.get("source_kind") or "private")
        source_id = str(task.get("source_id") or task.get("source_user") or "")
        if not source_id:
            continue
        text = "你让我在群里带的那句话，对方一直没出现，我先撤回了。"
        try:
            if source_kind == "group":
                await _send_group(controller, event, platform_id=target.platform_id,
                    login=target.account_id, peer=source_id, text=text)
            else:
                await _send_private(controller, event, platform_id=target.platform_id,
                    login=target.account_id, peer=source_id, text=text)
        except Exception:
            continue


async def _report_receipt(controller, event, target, task, reply_text):
    source_kind = str(task.get("source_kind") or "private")
    source_id = str(task.get("source_id") or task.get("source_user") or "")
    if not source_id:
        return "failed"
    report = "你让我问的「%s」有回复了：%s" % (
        _text(task.get("question"), 120), _text(reply_text))
    if source_kind == "group":
        result = await _send_group(controller, event, platform_id=target.platform_id,
            login=target.account_id, peer=source_id, text=report)
    else:
        result = await _send_private(controller, event, platform_id=target.platform_id,
            login=target.account_id, peer=source_id, text=report)
    return _settled(result, _telegram_account(event, target), "reported")


async def _ask_permission(controller, event, target, task):
    telegram = _telegram_account(event, target) is not None
    prompt = ("可以把这条回复带回给发起人吗？请回复这条消息，说「可以」或「不要」。"
              if telegram else "可以把这条回复带回给发起人吗？回复「可以」或「不要」。")
    return await _send_private(controller, event, platform_id=target.platform_id,
        login=target.account_id, peer=target.participant_id, text=prompt, require_message_id=telegram)


def resolve_relay_permission_intent(text: str, *, turn_intent_bundle=None) -> tuple[bool, bool]:
    """Return mutually-exclusive ``(confirmed, rejected)`` for a pending relay prompt.

    When a Laya ``TurnIntentBundle`` evaluated ``host_tool_hint``, trust
    ``relay_confirm`` / ``relay_reject`` authoritatively (preventing
    concessive rejections like "可以啊但不要转告他" from matching both).
    Offline fallback also enforces mutual exclusion with rejection precedence.
    """
    bundle = coerce_turn_intent_bundle(turn_intent_bundle)
    if bundle is not None and bundle.is_laya_bundle and bundle.has_head("host_tool_hint"):
        if bundle.host_tool_hint == "relay_confirm":
            return True, False
        if bundle.host_tool_hint == "relay_reject":
            return False, True
        return False, False
    rejected = any(token in text for token in ("不要", "不用", "不行", "不可以", "拒绝", "别转", "算了"))
    if rejected:
        return False, True
    confirmed = any(token in text for token in ("可以", "同意", "好", "行", "转告", "带回去", "转发"))
    return confirmed, False


async def process_private_receipts(controller, event, target, *, turn_intent_bundle=None):
    """Handle a target member's reply and optionally ask before reporting it."""
    if telegram_private_forward(event):
        return
    target_user_id = str(target.participant_id)
    text = _text(getattr(event, "message_str", ""), 800)
    approvals = ("可以", "同意", "好", "行", "转告", "带回去", "转发")
    refusals = ("不要", "不用", "不行", "不可以", "拒绝", "别转", "算了")
    account = _telegram_account(event, target)
    if account is None:
        bundle = turn_intent_bundle if turn_intent_bundle is not None else get_event_turn_intent_bundle(event)
        confirmed, rejected = resolve_relay_permission_intent(text, turn_intent_bundle=bundle)
        permission_tasks = await asyncio.to_thread(
            claim_private_receipts, controller.runtime, target_user_id, permission=True)
    else:
        raw = getattr(getattr(event.message_obj, "raw_message", None), "message", None)
        if getattr(raw, "external_reply", None) is not None or getattr(raw, "reply_to_story", None) is not None:
            return
        text = _text(getattr(raw, "text", None) or getattr(raw, "caption", None))
        if not text:
            return
        answer = str(getattr(raw, "text", "") or "").strip().rstrip("。！!.").strip()
        confirmed, rejected = answer in (*approvals, "好的"), answer in (*refusals, "不同意", "不好")
        original = getattr(raw, "reply_to_message", None)
        reply_to = None
        if original is not None:
            reply_to = (original.message_id if original.chat.id == raw.chat.id else -1)
        message_id = getattr(raw, "message_id", None)
        claim = asyncio.create_task(asyncio.to_thread(claim_telegram_receipt, controller.runtime,
            account, target_user_id, message_id, reply_to=reply_to, permission_answer=confirmed or rejected))
        try:
            permission_tasks, reply_tasks = await asyncio.shield(claim)
        except asyncio.CancelledError:
            # The worker may commit after cancellation. Keep the peer lock until
            # the unprocessed claim can be released for replay of this exact update.
            async def rollback():
                claimed = await claim
                await asyncio.to_thread(release_unprocessed_telegram_claim, controller.runtime,
                                        account, target_user_id, message_id, claimed)

            cleanup = asyncio.create_task(rollback())
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            cleanup.result()
            raise
    interrupted_report_state = "unknown" if account is not None else "failed"
    settled_permission: set[str] = set()
    in_flight_permission: str | None = None
    in_flight_permission_state = "failed"
    try:
        for task in permission_tasks:
            task_id = task["id"]
            if rejected:
                in_flight_permission = task_id
                in_flight_permission_state = "declined"
                await asyncio.to_thread(finish, controller.runtime, task_id, "declined")
            elif confirmed:
                in_flight_permission = task_id
                in_flight_permission_state = interrupted_report_state
                try:
                    in_flight_permission_state = await _report_receipt(
                        controller, event, target, task, _text(task.get("reply_text"), 800))
                except Exception:
                    in_flight_permission_state = "failed"
                await asyncio.to_thread(finish, controller.runtime, task_id, in_flight_permission_state)
            else:
                await asyncio.to_thread(requeue, controller.runtime, task_id, state="waiting_permission")
            settled_permission.add(task_id)
            in_flight_permission = None
    finally:
        for task in permission_tasks:
            task_id = task["id"]
            if task_id in settled_permission:
                continue
            try:
                if task_id == in_flight_permission:
                    finish(controller.runtime, task_id, in_flight_permission_state)
                else:
                    requeue(controller.runtime, task_id, state="waiting_permission")
            except Exception:
                pass

    if account is None:
        reply_tasks = await asyncio.to_thread(claim_private_receipts, controller.runtime, target_user_id)
    settled_reply: set[str] = set()
    in_flight_report: str | None = None
    in_flight_report_state = "failed"
    in_flight_ask: str | None = None
    prompt_id = None
    try:
        for task in reply_tasks:
            task_id = task["id"]
            if task.get("confirm_before_report"):
                in_flight_report = task_id if account is not None else None
                in_flight_report_state = "unknown"
                try:
                    asked = await _ask_permission(controller, event, target, task)
                except Exception:
                    asked = {"state": "failed"}
                if asked.get("state") == "unknown" and account is not None:
                    await asyncio.to_thread(finish, controller.runtime, task_id, "unknown")
                elif asked.get("state") == "delivered":
                    in_flight_report = None
                    in_flight_ask = task_id
                    prompt_id = asked.get("message_id")
                    await asyncio.to_thread(mark_waiting_permission, controller.runtime, task_id, text, prompt_id)
                else:
                    in_flight_report = None
                    await asyncio.to_thread(requeue, controller.runtime, task_id, state="waiting_reply")
            else:
                in_flight_report = task_id
                in_flight_report_state = interrupted_report_state
                try:
                    in_flight_report_state = await _report_receipt(controller, event, target, task, text)
                except Exception:
                    in_flight_report_state = "failed"
                await asyncio.to_thread(finish, controller.runtime, task_id, in_flight_report_state)
            settled_reply.add(task_id)
            in_flight_report = None
            in_flight_ask = None
    finally:
        for task in reply_tasks:
            task_id = task["id"]
            if task_id in settled_reply:
                continue
            try:
                if task_id == in_flight_report:
                    finish(controller.runtime, task_id, in_flight_report_state)
                elif task_id == in_flight_ask:
                    mark_waiting_permission(controller.runtime, task_id, text, prompt_id)
                else:
                    requeue(controller.runtime, task_id, state="waiting_reply")
            except Exception:
                pass


__all__ = ["process_group_presence", "process_private_receipts", "resolve_relay_permission_intent"]
