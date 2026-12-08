"""feishu-model-picker — 飞书交互式模型选择卡片（点一下即切）。

背景：Hermes core 的 ``/model``（无参）会在支持 picker 的平台上发一张交互式选择器
（Telegram / Discord / Slack / Matrix 都实现了 ``adapter.send_model_picker``），**飞书没有**，
所以飞书里只会退回一长串文本清单。本插件给飞书适配器补上这个能力。

做法（零 core 改动）：
1. ``ctx.register_platform_handler("feishu", factory)`` —— 官方扩展点，适配器 ``connect()`` 时
   回调 ``factory(native, adapter)``。
2. 在工厂里给适配器**类**挂上 ``send_model_picker``（core 检查的正是类属性），并把
   ``_on_card_action_trigger`` 包一层：只有我们自己的按钮值（``qms_*``）走本插件，
   其余（审批按钮等）原样交给 core 的方法。
3. ``pre_gateway_dispatch`` hook 记下每次 ``/model`` 的原始事件（source + message_id）：
   - 卡片**回复到那条 /model 消息**上（``reply_in_thread=true``），话题里由此落进同一个话题。
     实测：飞书的 message-create API **不接受** ``receive_id_type=thread_id``（真实 thread id
     也回 99992402 field validation failed），所以 core 用 thread_id 直发的合成消息在话题里
     会失败 —— 这就是以前话题里只剩文本清单的原因；
   - 「全局」按钮用它构造一条 ``/model … --global`` 合成命令，交给 core 自己的命令处理器
     执行（持久化、成本守卫、清会话 override、驱逐 agent 缓存全部复用）。

切换本身完全交给 core：会话切换用 core 传进来的 ``on_model_selected``；全局切换走
``runner._handle_model_command``（与手打 ``/model … --global`` 同一条路径）。

任何一步失败都安全降级：``send_model_picker`` 返回失败 → core 自动退回文本清单。
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import shutil
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Optional

logger = logging.getLogger(__name__)

ACTIONS = {
    "qms_provider": "provider",
    "qms_model": "model",
    "qms_page": "page",
    "qms_back": "back",
    "qms_reopen": "reopen",
    "qms_scope": "scope",
}

PAGE_SIZE = 8                 # 每页模型按钮数
TTL_SECONDS = 300.0           # 卡片有效期（秒）
STATE_CAP = 200               # 同时挂着的 picker 状态上限
ORIGIN_TTL_SECONDS = 600.0    # /model 事件快照有效期（秒）
ORIGIN_CAP = 60               # 快照上限

_pickers: dict[str, dict] = {}
_pickers_lock = threading.Lock()

# 每个 (chat_id, thread_id) 最近一次 /model 的原始事件，供 send_model_picker 取用。
_origins: dict[str, dict] = {}
_origins_lock = threading.Lock()

_LAYOUT_NOTICE = "当前：`{model}`\nProvider：{provider}"

SCOPE_LABELS = {"session": "本会话", "global": "全局"}

# --------------------------------------------------------------------------- 注册


def register(ctx: Any) -> None:
    """挂上飞书平台 handler 工厂 + /model 事件快照 hook。"""
    ctx.register_platform_handler("feishu", _install_on_adapter)
    ctx.register_hook("pre_gateway_dispatch", _make_origin_hook())
    logger.info("feishu-model-picker armed (platform handler factory + origin hook)")


def _install_on_adapter(native: Any, adapter: Any) -> None:
    """给飞书适配器类补 send_model_picker，并确保**活着的**卡片回调也走本插件。"""
    cls = type(adapter)
    if not getattr(cls, "_qms_picker_installed", False):
        if getattr(cls, "send_model_picker", None) is not None:
            # core 将来自带飞书 picker：让位，不抢
            cls._qms_picker_installed = True
            logger.info("feishu-model-picker: adapter already has send_model_picker, standing down")
            return
        cls.send_model_picker = _send_model_picker
        original = getattr(cls, "_on_card_action_trigger", None)
        if callable(original):
            cls._on_card_action_trigger = _wrap_card_action(original)
        cls._qms_picker_installed = True
        logger.info("feishu-model-picker: installed send_model_picker on %s", cls.__name__)
    # 只改类属性不够：SDK 在 connect 时就把当时的绑定方法存进了 processor（见 _rebind_live_card_handler）
    _rebind_live_card_handler(adapter)


def _rebind_live_card_handler(adapter: Any) -> bool:
    """把长连接里**已经绑定**的卡片回调换成我们的包装版。

    飞书适配器的 ``connect()`` 顺序是：``_prepare_client()``（建 ``self._event_handler``，
    把当时的 ``self._on_card_action_trigger`` 绑定方法存进 ``P2CardActionTriggerProcessor.f``）
    → 连上 → 才调 ``_wire_plugin_handlers()`` 跑插件工厂。所以全新启动的 gateway 里，
    “改类属性”永远晚半步，SDK 手里握的是旧函数 —— 点击会被 core 当成审批按钮吞掉
    （core 只认 ``hermes_action`` 前缀，直接把 ``qms_*`` 送进审批分支）。

    这里直接改活着的 processor：``do(data)`` 就是 ``return self.f(data)``，换掉 ``f`` 即可。
    """
    processor = _live_card_processor(adapter)
    if processor is None:
        return False
    current = getattr(processor, "f", None)
    if not callable(current) or getattr(current, "_qms_wrapped", False):
        return False  # 已经包装过 / 结构不认识：不冒险
    processor.f = _wrap_bound_card_action(adapter, current)
    logger.info("feishu-model-picker: re-bound the live card-action handler "
                "(the SDK had captured the pre-patch method)")
    return True


def _live_card_processor(adapter: Any) -> Optional[Any]:
    """拿到 lark EventDispatcherHandler 里 card.action.trigger 的 processor（拿不到返回 None）。"""
    handler = getattr(adapter, "_event_handler", None)
    mapping = getattr(handler, "_callback_processor_map", None)
    if isinstance(mapping, dict):
        processor = mapping.get("p2.card.action.trigger")
        if processor is not None:
            return processor
    return None


# --------------------------------------------------------------------------- /model 事件快照


def _make_origin_hook():
    """``pre_gateway_dispatch``：只在无参 ``/model`` 上动作，把事件快照下来，永不改写消息。"""

    def _on_inbound(event: Any = None, gateway: Any = None, **_kwargs: Any) -> Optional[dict]:
        try:
            text = (getattr(event, "text", "") or "").strip()
            if text.lower() != "/model":
                return None
            source = getattr(event, "source", None)
            if source is None:
                return None
            session_key = ""
            try:
                if gateway is not None:
                    session_key = str(gateway._session_key_for_source(source) or "")
            except Exception:
                session_key = ""
            _remember_origin(_origin_key(source), {
                "source": source,
                "message_id": str(getattr(event, "message_id", "") or ""),
                "session_key": session_key,
                "ts": time.time(),
            })
        except Exception:  # 绝不让插件打断入站消息流
            logger.debug("feishu-model-picker: origin snapshot failed", exc_info=True)
        return None

    return _on_inbound


def _origin_key(source: Any) -> str:
    chat_id = str(getattr(source, "chat_id", "") or "")
    thread_id = str(getattr(source, "thread_id", "") or "")
    return f"{chat_id}|{thread_id}"


def _remember_origin(key: str, entry: dict) -> None:
    if not key or key == "|":
        return
    with _origins_lock:
        now = time.time()
        for stale in [k for k, v in _origins.items()
                      if now - float((v or {}).get("ts") or 0) > ORIGIN_TTL_SECONDS]:
            _origins.pop(stale, None)
        _origins[key] = entry
        while len(_origins) > ORIGIN_CAP:
            oldest = min(_origins, key=lambda k: float((_origins[k] or {}).get("ts") or 0))
            _origins.pop(oldest, None)


def _origin_for(chat_id: str, thread_id: Any, session_key: str) -> Optional[dict]:
    """取该会话（chat + thread）最近一次 /model 的事件快照；session_key 对不上就不用。"""
    key = f"{chat_id or ''}|{thread_id or ''}"
    with _origins_lock:
        entry = _origins.get(key)
    if not isinstance(entry, dict):
        return None
    if time.time() - float(entry.get("ts") or 0) > ORIGIN_TTL_SECONDS:
        return None
    stored_key = str(entry.get("session_key") or "")
    if session_key and stored_key and stored_key != session_key:
        logger.info("feishu-model-picker: origin session mismatch (%s != %s)", stored_key, session_key)
        return None
    return entry


# --------------------------------------------------------------------------- core 调用的入口


async def _send_model_picker(
    self: Any,
    chat_id: str,
    providers: list,
    current_model: str,
    current_provider: str,
    session_key: str,
    on_model_selected: Any,
    metadata: Optional[dict] = None,
) -> Any:
    """发一张 provider 选择卡片；返回 SendResult（失败时 core 会退回文本清单）。"""
    from gateway.platforms.base import SendResult

    if not getattr(self, "_client", None):
        return SendResult(success=False, error="Not connected")
    if not providers:
        return SendResult(success=False, error="No providers")

    origin = _origin_for(chat_id, (metadata or {}).get("thread_id"), session_key)
    anchor = str((origin or {}).get("message_id") or "")
    thread_id = str((metadata or {}).get("thread_id") or "")
    if not anchor and thread_id:
        # 话题里没拿到 /model 快照（比如插件刚启用）：退一步用话题最后一条消息当锚点，
        # 只要走 reply 接口就能进话题 —— 不能裸发，裸发会撞 99992402。
        fetch = getattr(self, "_fetch_last_message_in_thread", None)
        if callable(fetch):
            try:
                anchor = str(await fetch(thread_id) or "")
            except Exception:
                logger.debug("feishu-model-picker: thread anchor lookup failed", exc_info=True)
    picker_id = f"qms_{uuid.uuid4().hex[:10]}"
    card = _provider_card(providers, picker_id, current_model, current_provider)
    payload = json.dumps(card, ensure_ascii=False)

    result = None
    try:
        response = await self._feishu_send_with_retry(
            chat_id=chat_id, msg_type="interactive", payload=payload,
            reply_to=anchor or None, metadata=metadata,
        )
        result = self._finalize_send_result(response, "send_model_picker failed")
        if not result.success and anchor and not thread_id:
            # 主会话：锚点消息被撤回时退回“直接发到会话”。
            # 话题里不重试 —— 无锚点只能走 receive_id_type=thread_id，而飞书不认（99992402）。
            logger.warning("feishu-model-picker: anchored card failed (%s); retrying as a new message",
                           getattr(result, "error", ""))
            response = await self._feishu_send_with_retry(
                chat_id=chat_id, msg_type="interactive", payload=payload,
                reply_to=None, metadata=metadata,
            )
            result = self._finalize_send_result(response, "send_model_picker failed")
    except Exception as exc:  # 任何异常都不能让 /model 挂掉
        logger.warning("feishu-model-picker: send failed: %s", exc, exc_info=True)
        return SendResult(success=False, error=str(exc))

    if result.success:
        _remember(picker_id, {
            "chat_id": chat_id,
            "thread_id": str((metadata or {}).get("thread_id") or ""),
            "message_id": str(getattr(result, "message_id", "") or ""),
            "session_key": session_key,
            "on_model_selected": on_model_selected,
            "providers": providers,
            "current_model": current_model,
            "current_provider": current_provider,
            "origin": origin,
            "scope": "session",
            "switching": False,
            "created_at": time.time(),
        })
        logger.info("feishu-model-picker: card sent to %s (providers=%d, thread=%s, anchored=%s)",
                    chat_id, len(providers), (metadata or {}).get("thread_id") or "-", bool(anchor))
    else:
        logger.warning("feishu-model-picker: card send failed: %s", getattr(result, "error", ""))
    return result


# --------------------------------------------------------------------------- 卡片点击


def _handle_ours(self: Any, data: Any) -> Optional[Any]:
    """本插件按钮 → 处理并返回卡片响应；不是本插件的按钮 → None（交给 core）。"""
    try:
        event = getattr(data, "event", None)
        action = getattr(event, "action", None)
        action_value = getattr(action, "value", {}) or {}
        if isinstance(action_value, dict):
            name = str(action_value.get("hermes_action") or "")
            if name in ACTIONS:
                return _handle_picker_action(self, event=event, action_value=action_value, action=name)
    except Exception:
        logger.warning("feishu-model-picker: card action handling failed", exc_info=True)
    return None


def _wrap_card_action(original: Any):
    """类属性版包装：SDK 调 ``method(self, data)``。"""

    def _wrapped(self: Any, data: Any) -> Any:
        handled = _handle_ours(self, data)
        return handled if handled is not None else original(self, data)

    _wrapped._qms_wrapped = True
    return _wrapped


def _wrap_bound_card_action(adapter: Any, original: Any):
    """已绑定版包装：SDK 调 ``processor.f(data)``（原函数早就是 bound method）。"""

    def _bound_wrapped(data: Any) -> Any:
        handled = _handle_ours(adapter, data)
        return handled if handled is not None else original(data)

    _bound_wrapped._qms_wrapped = True
    return _bound_wrapped


def _load_official_operator_auth(adapter: Any) -> Optional[Any]:
    """借官方 feishu 插件的 ``is_operator_authorized``（拿不到返回 None）。

    2026-12-09 起 feishu 适配器从 core 搬进官方插件（~/.hermes/plugins/feishu），卡片点击
    鉴权的正解是官方 ``cards/authz.is_operator_authorized``：卡片 operator 可能只带租户
    user_id，而配对库记录的是 open_id —— 它逐个尝试 open_id / user_id / union_id 三种形态，
    并从 chat-info 缓存解析 DM/group。只试 open_id 一种会把主人自己拒掉（gateway.log
    2026-12-09 00:36 实测：凯哥点卡片被判「unauthorized click」）。官方插件不在或改名时
    返回 None，走旧接口回退链。
    """
    base = type(adapter).__module__.rpartition(".")[0]
    for name in (f"{base}.cards.authz", "hermes_plugins.feishu.cards.authz"):
        try:
            mod = importlib.import_module(name)
        except Exception:
            continue
        fn = getattr(mod, "is_operator_authorized", None)
        if callable(fn):
            return fn
    return None


def _operator_authorized(adapter: Any, open_id: str, chat_id: Any = None, event: Any = None) -> bool:
    """卡片点击鉴权：官方多形态 → 旧两代接口，逐级回退。

    旧基类有 ``_is_interactive_operator_authorized(user_id) -> bool``；现行基类换成了
    ``_is_sender_authorized(user_id, chat_type, chat_id) -> True/False/None``（None = 网关没注册检查，
    语义是「未知/沿用旧信任」）。方法不存在时直接调用会抛 AttributeError，被调用点吞成 False，
    症状就是主人在自己 DM 里点卡片也判「🔒 无权操作」。所以按方法存在与否逐级回退；
    全都不在时 fail closed（与官方 ``is_operator_authorized`` 的兜底一致）。
    """
    if not open_id:
        return False
    official = _load_official_operator_auth(adapter)
    if official is not None:
        operator = getattr(event, "operator", None) if event is not None else None
        try:
            return bool(official(
                adapter, open_id,
                user_id=str(getattr(operator, "user_id", "") or ""),
                union_id=str(getattr(operator, "union_id", "") or ""),
                chat_id=str(chat_id) if chat_id else "",
            ))
        except Exception:
            logger.warning("feishu-model-picker: official operator auth raised; falling back", exc_info=True)
    legacy = getattr(adapter, "_is_interactive_operator_authorized", None)
    if callable(legacy):
        try:
            return bool(legacy(open_id))
        except Exception:
            logger.warning("feishu-model-picker: operator auth (legacy) raised", exc_info=True)
    current = getattr(adapter, "_is_sender_authorized", None)
    if callable(current):
        try:
            verdict = current(open_id, "p2p", str(chat_id) if chat_id else None)
        except Exception:
            logger.warning("feishu-model-picker: operator auth raised", exc_info=True)
            return False
        if verdict is None:
            logger.info("feishu-model-picker: no authorization check registered; trusting operator %s", open_id)
            return True
        return bool(verdict)
    return False


def _handle_picker_action(self: Any, *, event: Any, action_value: dict, action: str) -> Any:
    """同步回调：就地换卡（return 一张新卡即原地刷新），切换走后台任务。"""
    picker_id = str(action_value.get("picker_id") or "")
    state = _peek(picker_id) if picker_id else None
    if state is None:
        return self._card_response(_info_card(
            "⌛ 选择已失效", "这张卡片已过期或服务重启过，重新发一次 /model 即可。",
        ))

    # --- 鉴权：操作者必须是当前网关允许的人
    operator = getattr(event, "operator", None)
    open_id = str(getattr(operator, "open_id", "") or "")
    authorized = _operator_authorized(self, open_id, state.get("chat_id"), event=event)
    if not authorized:
        logger.warning("feishu-model-picker: unauthorized click by %s", open_id or "<unknown>")
        return self._card_response(_info_card("🔒 无权操作", "你没有权限切换模型。", template="red"))

    # --- 会话绑定：回调必须来自发卡的那个会话
    callback_chat_id = str(getattr(getattr(event, "context", None), "open_chat_id", "") or "")
    expected_chat_id = str(state.get("chat_id") or "")
    if callback_chat_id and expected_chat_id and callback_chat_id != expected_chat_id:
        logger.warning("feishu-model-picker: chat mismatch (expected=%s got=%s)", expected_chat_id, callback_chat_id)
        return self._card_response(_info_card("🔒 无权操作", "这张卡片不属于当前会话。", template="red"))

    # --- 过期
    if time.time() - float(state.get("created_at") or 0) > TTL_SECONDS:
        _forget(picker_id)
        return self._card_response(_info_card("⏰ 选择已过期", "超时了，重新发一次 /model。"))

    providers = state.get("providers") or []
    current_model = str(state.get("current_model") or "")
    current_provider = str(state.get("current_provider") or "")
    scope = str(state.get("scope") or "session")

    if action == "qms_scope":
        # 切换范围（本会话 / 全局）：原地重画当前这一层，选择本身不变
        new_scope = "global" if str(action_value.get("scope") or "") == "global" else "session"
        state["scope"] = new_scope
        _remember(picker_id, state)
        stage = str(action_value.get("stage") or "provider")
        if stage == "model":
            provider = _find_provider(providers, str(action_value.get("provider_slug") or ""))
            if provider is not None:
                return self._card_response(_model_card(
                    provider, picker_id, current_model, current_provider,
                    page=int(action_value.get("page") or 0), scope=new_scope,
                ))
        return self._card_response(_provider_card(
            providers, picker_id, current_model, current_provider, scope=new_scope,
        ))

    if action in ("qms_provider", "qms_page", "qms_back", "qms_reopen"):
        slug = str(action_value.get("provider_slug") or "")
        if action == "qms_reopen" or action == "qms_back":
            return self._card_response(_provider_card(
                providers, picker_id, current_model, current_provider, scope=scope,
            ))
        provider = _find_provider(providers, slug)
        if provider is None:
            return self._card_response(_provider_card(
                providers, picker_id, current_model, current_provider, scope=scope,
            ))
        page = int(action_value.get("page") or 0)
        return self._card_response(_model_card(
            provider, picker_id, current_model, current_provider, page=page, scope=scope,
        ))

    if action == "qms_model":
        if state.get("switching"):
            return self._card_response(_info_card("⏳ 正在切换", "上一次切换还没完成，稍等一下。"))
        slug = str(action_value.get("provider_slug") or "")
        model_id = str(action_value.get("model_id") or "")
        provider = _find_provider(providers, slug)
        # 白名单校验：只认卡片里真实列过的模型
        if provider is None or model_id not in list(provider.get("models") or []):
            logger.warning("feishu-model-picker: invalid model_id=%r provider=%r", model_id, slug)
            return self._card_response(_info_card("⚠️ 无效选择", "这个模型已不在清单里，返回重新选。", template="red"))
        state["switching"] = True
        loop = getattr(self, "_loop", None)
        try:
            scheduled = bool(self._submit_on_loop(loop, _execute_switch(
                self, picker_id=picker_id, model_id=model_id, provider_slug=slug, state=state,
                scope=scope,
            )))
        except Exception:
            scheduled = False
        if not scheduled:
            state["switching"] = False
            logger.warning("feishu-model-picker: could not schedule switch for %s", picker_id)
            return self._card_response(_info_card("⚠️ 调度失败", "无法启动切换，稍后重试。", template="red"))
        return self._card_response(_switching_card(model_id, slug, scope))

    return self._card_response()


# --------------------------------------------------------------------------- 切换执行


async def _execute_switch(self: Any, *, picker_id: str, model_id: str, provider_slug: str,
                          state: dict, scope: str = "session") -> None:
    """后台执行真正的切换，并把结果画回卡片 + 补一条文本（客户端不刷卡片时的兜底）。"""
    chat_id = str(state.get("chat_id") or "")
    message_id = str(state.get("message_id") or "")
    await _patch_card(self, message_id, _switching_card(model_id, provider_slug, scope))

    if scope == "global":
        title, body, template = await _run_global_switch(
            self, model_id=model_id, provider_slug=provider_slug, state=state,
        )
    else:
        callback = state.get("on_model_selected")
        display = model_id.rsplit("/", 1)[-1]
        if callback is None:
            title, body, template = "⚠️ 切换未执行", "选择器回调丢失，请重发 /model。", "red"
        else:
            try:
                body = str(await callback(chat_id, model_id, provider_slug) or "")
                title, template = f"✅ 已切到 {display}", "green"
            except Exception as exc:
                logger.warning("feishu-model-picker: switch failed: %s", exc, exc_info=True)
                body, title, template = f"切换失败：{exc}", "❌ 切换失败", "red"

    final = _result_card(title, body, picker_id, template)
    # 让“再选一个”仍然可用：刷新有效期后把卡片状态放回
    state["switching"] = False
    state["created_at"] = time.time()
    _remember(picker_id, state)
    await _patch_card(self, message_id, final)

    try:
        await self._feishu_send_with_retry(
            chat_id=chat_id, msg_type="text",
            payload=json.dumps({"text": f"{title}\n{body}"}, ensure_ascii=False),
            reply_to=_anchor(state), metadata=_thread_metadata(state),
        )
    except Exception as exc:
        logger.debug("feishu-model-picker: result text message failed: %s", exc)


async def _run_global_switch(self: Any, *, model_id: str, provider_slug: str,
                             state: dict) -> tuple[str, str, str]:
    """走 core 自己的 ``/model … --global`` 命令路径，返回 (标题, 正文, 卡片配色)。

    不自己写 config：持久化、成本/数据守卫、清会话 override、驱逐 agent 缓存都在 core 里，
    这里只是把“用户手打的那条命令”合成出来喂给它，最后读一次 config 验证真的写进去了。
    """
    display = model_id.rsplit("/", 1)[-1]
    origin = state.get("origin") or {}
    source = origin.get("source")
    anchor = str(origin.get("message_id") or "")
    runner = getattr(self, "gateway_runner", None)
    handler = getattr(runner, "_handle_model_command", None)
    if source is None or not callable(handler):
        logger.warning("feishu-model-picker: global switch unavailable (runner=%s source=%s handler=%s)",
                       bool(runner), bool(source), callable(handler))
        return (
            "⚠️ 全局切换不可用",
            "这次没拿到 /model 那条消息的会话上下文（或 gateway 版本不匹配），全局默认没有改动。\n"
            f"请直接发 `/model {model_id} --provider {provider_slug} --global`。",
            "red",
        )

    try:
        # 会话上下文必须仍然是发卡那一条，否则宁可不动
        expected_key = str(state.get("session_key") or "")
        actual_key = ""
        with_key = getattr(runner, "_session_key_for_source", None)
        if callable(with_key):
            actual_key = str(with_key(source) or "")
        if expected_key and actual_key and expected_key != actual_key:
            return ("⚠️ 会话已变化", "这张卡片对应的会话已经变了，请重新发 /model。", "red")

        event = _synthetic_model_event(source, anchor, model_id, provider_slug)
        reply = await handler(event)
        body = str(reply or "").strip()
    except Exception as exc:
        logger.warning("feishu-model-picker: global switch failed: %s", exc, exc_info=True)
        return (f"❌ 全局切换失败", f"`{display}` 没有写入全局默认：{exc}", "red")

    if _config_route_matches(model_id, provider_slug):
        return (f"✅ 全局默认已切到 {display}", body or "已写入 config.yaml。", "green")
    return (
        "⚠️ 全局默认未变更",
        (body + "\n\n（config.yaml 里还没看到新的默认模型：可能是被守卫拦下、需要二次确认，或写盘失败。）").strip(),
        "orange",
    )


def _synthetic_model_event(source: Any, anchor: str, model_id: str, provider_slug: str) -> Any:
    """构造一条 ``/model … --global`` 命令事件（不经过入站管线，直接交给 core 的命令处理器）。"""
    from gateway.platforms.event import MessageEvent, MessageType

    return MessageEvent(
        text=f"/model {model_id} --provider {provider_slug} --global",
        message_type=MessageType.COMMAND,
        source=source,
        message_id=anchor or None,
        reply_to_message_id=anchor or None,
        raw_message=None,
        timestamp=datetime.now(),
    )


def _config_route_matches(model_id: str, provider_slug: str) -> bool:
    """读一次磁盘上的 config.yaml，确认全局默认真的是目标模型（不信“调用成功”）。"""
    try:
        from hermes_cli.config import get_config_path, read_user_config_raw

        cfg = read_user_config_raw(get_config_path()) or {}
        model_cfg = cfg.get("model") or {}
        current_model = str(model_cfg.get("default") or model_cfg.get("model") or "").strip()
        if not _same_model(current_model, model_id):
            return False
        if not provider_slug:
            return True
        current_provider = _norm_provider(model_cfg.get("provider"))
        wanted = _norm_provider(provider_slug)
        return (not current_provider) or current_provider == wanted \
            or current_provider.endswith(":" + wanted) or wanted.endswith(current_provider)
    except Exception:
        logger.debug("feishu-model-picker: config verification failed", exc_info=True)
        return False


def _same_model(left: str, right: str) -> bool:
    """模型名比较：容忍 ``provider/model`` 前缀写法（custom provider 会这么落盘）。"""
    a, b = str(left or "").strip().lower(), str(right or "").strip().lower()
    if not a or not b:
        return False
    return a == b or a.rsplit("/", 1)[-1] == b.rsplit("/", 1)[-1]


def _thread_metadata(state: dict) -> Optional[dict]:
    thread_id = str(state.get("thread_id") or "")
    return {"thread_id": thread_id} if thread_id else None


def _anchor(state: dict) -> Optional[str]:
    """发卡时那条 /model 消息的 id：话题里靠它把消息回复进同一个话题。"""
    origin = state.get("origin") or {}
    return str(origin.get("message_id") or "") or None


# --------------------------------------------------------------------------- 卡片渲染


def _provider_card(providers: list, picker_id: str, current_model: str, current_provider: str,
                   scope: str = "session") -> dict:
    from_label = _provider_label(current_provider)
    buttons = []
    for provider in providers:
        if not isinstance(provider, dict):
            continue
        slug = str(provider.get("slug") or "")
        name = str(provider.get("name") or slug)
        count = provider.get("total_models", len(provider.get("models") or []))
        label = f"{name} ({count})"
        if provider.get("is_current"):
            label = f"✓ {label}"
        buttons.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": label[:48]},
            "type": "primary" if provider.get("is_current") else "default",
            "value": {"hermes_action": "qms_provider", "picker_id": picker_id, "provider_slug": slug},
        })
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"🎛 切换模型 · {SCOPE_LABELS.get(scope, '本会话')}"},
            "template": "blue",
        },
        "elements": [
            {"tag": "markdown", "content": _LAYOUT_NOTICE.format(model=current_model or "unknown", provider=from_label)},
            {"tag": "action", "actions": _scope_buttons(picker_id, scope, stage="provider")},
            {"tag": "markdown", "content": "**选一个 provider：**"},
            {"tag": "action", "actions": buttons},
            {"tag": "markdown", "content": _scope_hint(scope)},
        ],
    }


def _model_card(provider: dict, picker_id: str, current_model: str, current_provider: str,
                page: int = 0, scope: str = "session") -> dict:
    slug = str(provider.get("slug") or "")
    name = str(provider.get("name") or slug)
    models = [str(m) for m in (provider.get("models") or [])]
    total_pages = max(1, (len(models) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(int(page), total_pages - 1))
    window = models[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]

    buttons = []
    for model_id in window:
        is_current = model_id == current_model and slug == current_provider
        label = f"✓ {model_id}" if is_current else model_id
        buttons.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": label[:48]},
            "type": "primary" if is_current else "default",
            "value": {"hermes_action": "qms_model", "picker_id": picker_id, "model_id": model_id, "provider_slug": slug},
        })

    nav = [{
        "tag": "button",
        "text": {"tag": "plain_text", "content": "← 返回"},
        "type": "default",
        "value": {"hermes_action": "qms_back", "picker_id": picker_id},
    }]
    if total_pages > 1:
        if page > 0:
            nav.append({
                "tag": "button",
                "text": {"tag": "plain_text", "content": "‹ 上一页"},
                "type": "default",
                "value": {"hermes_action": "qms_page", "picker_id": picker_id, "provider_slug": slug, "page": page - 1},
            })
        if page < total_pages - 1:
            nav.append({
                "tag": "button",
                "text": {"tag": "plain_text", "content": "下一页 ›"},
                "type": "default",
                "value": {"hermes_action": "qms_page", "picker_id": picker_id, "provider_slug": slug, "page": page + 1},
            })

    page_info = f" ({page + 1}/{total_pages})" if total_pages > 1 else ""
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": f"🎛 {name}{page_info}"}, "template": "blue"},
        "elements": [
            {"tag": "markdown", "content": _LAYOUT_NOTICE.format(model=current_model or "unknown", provider=_provider_label(current_provider))},
            {"tag": "action", "actions": _scope_buttons(
                picker_id, scope, stage="model", provider_slug=slug, page=page)},
            {"tag": "markdown", "content": f"**点一个模型就切**（共 {len(models)} 个）："},
            {"tag": "action", "actions": buttons},
            {"tag": "action", "actions": nav},
            {"tag": "markdown", "content": _scope_hint(scope)},
        ],
    }


def _scope_buttons(picker_id: str, scope: str, *, stage: str,
                   provider_slug: str = "", page: int = 0) -> list:
    """范围切换：[本会话] [全局]。当前范围高亮，点另一个就原地重画同一层。"""

    def button(label: str, value: str) -> dict:
        return {
            "tag": "button",
            "text": {"tag": "plain_text", "content": label},
            "type": "primary" if value == scope else "default",
            "value": {
                "hermes_action": "qms_scope", "picker_id": picker_id, "scope": value,
                "stage": stage, "provider_slug": provider_slug, "page": page,
            },
        }

    return [button("💬 本会话", "session"), button("🌍 全局", "global")]


def _scope_hint(scope: str) -> str:
    if scope == "global":
        return "_全局：写入 config.yaml，重启后仍是这个默认；当前会话立即生效。_"
    return "_本会话：只切这个会话，不改 config；想改全局默认点上面的「🌍 全局」。_"


def _switching_card(model_id: str, provider_slug: str, scope: str = "session") -> dict:
    label = SCOPE_LABELS.get(scope, "本会话")
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": f"⏳ 正在切换到{label}"}, "template": "blue"},
        "elements": [{"tag": "markdown", "content": f"切到 `{model_id}` · {provider_slug} …"}],
    }


def _result_card(title: str, body: str, picker_id: str, template: str) -> dict:
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
        "elements": [
            {"tag": "markdown", "content": body or "（无返回信息）"},
            {"tag": "action", "actions": [{
                "tag": "button",
                "text": {"tag": "plain_text", "content": "🔄 再选一个"},
                "type": "default",
                "value": {"hermes_action": "qms_reopen", "picker_id": picker_id},
            }]},
        ],
    }


def _info_card(title: str, content: str, template: str = "grey") -> dict:
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
        "elements": [{"tag": "markdown", "content": content}],
    }


def _provider_label(slug: str) -> str:
    try:
        from hermes_cli.providers import get_label

        return str(get_label(slug) or slug)
    except Exception:
        return slug or "unknown"


def _norm_provider(value: Any) -> str:
    """provider 标识归一化（小写、去空白、去掉 ``custom:`` 前缀）。"""
    name = str(value or "").strip().lower()
    if name.startswith("custom:"):
        name = name[len("custom:"):]
    return name


# --------------------------------------------------------------------------- 卡片原地更新（PATCH）


def _lark_cli() -> Optional[str]:
    found = shutil.which("lark-cli")
    if found:
        return found
    for candidate in (
        "/Users/kai/.hermes/node/bin/lark-cli",
        "/usr/local/bin/lark-cli",
        "/opt/homebrew/bin/lark-cli",
    ):
        if shutil.which(candidate):
            return candidate
    return None


async def _patch_card(adapter: Any, message_id: str, card: dict) -> bool:
    """原地刷新卡片。用 lark-cli 打 PATCH（SDK 的 interactive update 在飞书侧有编码坑）。"""
    if not message_id:
        return False
    cli = _lark_cli()
    if not cli:
        logger.debug("feishu-model-picker: lark-cli not found, skipping card patch")
        return False
    cmd = [
        cli, "api", "PATCH", f"/open-apis/im/v1/messages/{message_id}",
        "--as", "bot",
        "--data", json.dumps({"msg_type": "interactive", "content": json.dumps(card, ensure_ascii=False)}, ensure_ascii=False),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _out, err = await proc.communicate()
        if proc.returncode == 0:
            return True
        logger.warning("feishu-model-picker: card patch failed: %s", (err or b"")[:200])
    except Exception as exc:
        logger.debug("feishu-model-picker: card patch error: %s", exc)
    return False


# --------------------------------------------------------------------------- 状态存储


def _remember(picker_id: str, state: dict) -> None:
    with _pickers_lock:
        now = time.time()
        for key in [k for k, v in _pickers.items() if now - float(v.get("created_at") or 0) > TTL_SECONDS]:
            _pickers.pop(key, None)
        _pickers[picker_id] = state
        while len(_pickers) > STATE_CAP:
            oldest = min(_pickers, key=lambda k: float(_pickers[k].get("created_at") or 0))
            _pickers.pop(oldest, None)


def _peek(picker_id: str) -> Optional[dict]:
    with _pickers_lock:
        return _pickers.get(picker_id)


def _forget(picker_id: str) -> None:
    with _pickers_lock:
        _pickers.pop(picker_id, None)


def _find_provider(providers: list, slug: str) -> Optional[dict]:
    for provider in providers:
        if isinstance(provider, dict) and str(provider.get("slug") or "") == slug:
            return provider
    return None


__all__ = ["register"]
