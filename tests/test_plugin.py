"""feishu-model-picker 自测（FakeAdapter，不需要真飞书连接）。

跑法：cd ~/.hermes/hermes-agent && ./venv/bin/python ~/.hermes/plugins/feishu-model-picker/tests/test_plugin.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

PLUGIN_DIR = Path(__file__).resolve().parents[1]
_HERMES_SRC = Path.home() / ".hermes" / "hermes-agent"
if _HERMES_SRC.is_dir() and str(_HERMES_SRC) not in sys.path:
    sys.path.insert(0, str(_HERMES_SRC))


def load_plugin():
    spec = importlib.util.spec_from_file_location("fmp_plugin", PLUGIN_DIR / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["fmp_plugin"] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class FakeCtx:
    def __init__(self) -> None:
        self.platform_handlers: list = []
        self.hooks: dict = {}

    def register_platform_handler(self, platform, factory):
        self.platform_handlers.append((platform, factory))

    def register_hook(self, name, callback):
        self.hooks.setdefault(name, []).append(callback)


class FakeRunner:
    """只实现插件用到的两个 runner 接口。"""

    def __init__(self) -> None:
        self.switch_events: list = []

    def _session_key_for_source(self, source):
        return getattr(source, "session_key", "")

    async def _handle_model_command(self, event):
        self.switch_events.append(event)
        return "✅ 已切换（全局）"


class FakeAdapter:
    """模拟飞书适配器的相关接口。"""

    def __init__(self, authorized=True, fail_first_anchor_send=False) -> None:
        from gateway.platforms.base import SendResult

        self._SendResult = SendResult
        self._client = object()
        self._authorized = authorized
        self._fail_first_anchor_send = fail_first_anchor_send
        self.sent: list[dict] = []
        self.original_calls: list = []
        self.scheduled: list = []
        self.card_responses: list = []
        self._loop = "loop-stub"
        self.gateway_runner = FakeRunner()

    # --- 被插件使用/包装的内部接口
    async def _feishu_send_with_retry(self, chat_id, msg_type, payload, reply_to=None, metadata=None):
        self.sent.append({"chat_id": chat_id, "msg_type": msg_type, "payload": payload,
                          "reply_to": reply_to, "metadata": metadata})
        if self._fail_first_anchor_send and reply_to:
            self._fail_first_anchor_send = False
            return {"code": 99992402, "msg": "field validation failed"}
        return {"code": 0, "data": {"message_id": "om_fake"}}

    def _finalize_send_result(self, response, failure):
        code = (response or {}).get("code")
        if code:
            return self._SendResult(success=False, error=f"[{code}] {(response or {}).get('msg')}")
        return self._SendResult(success=True, message_id="om_fake")

    def _is_interactive_operator_authorized(self, open_id):
        return self._authorized

    def _submit_on_loop(self, loop, coro):
        self.scheduled.append(coro)
        return True

    def _card_response(self, card=None):
        self.card_responses.append(card)
        return {"response_with_card": card}

    def _on_card_action_trigger(self, data):
        self.original_calls.append(data)
        return "ORIGINAL"

    async def _fetch_last_message_in_thread(self, thread_id):
        self.thread_fetch = thread_id
        return "om_thread_last"


def card_action(value, chat_id="oc_test", open_id="ou_kai"):
    return SimpleNamespace(event=SimpleNamespace(
        action=SimpleNamespace(value=value),
        operator=SimpleNamespace(open_id=open_id),
        operator_open_id=open_id,
        context=SimpleNamespace(open_chat_id=chat_id),
    ))


def make_source(chat_id="oc_test", thread_id=None, session_key="agent:main:feishu:dm:oc_test"):
    return SimpleNamespace(chat_id=chat_id, thread_id=thread_id, platform="feishu",
                           chat_type="dm", session_key=session_key,
                           user_id="ou_kai", user_name="kai")


def providers():
    return [
        {"slug": "aiaaa", "name": "aiaaa", "is_current": True, "total_models": 4,
         "models": ["deepseek-v4.1-flash", "deepseek-v4-pro-0813", "deepseek-v4-flash-0731"]},
        {"slug": "zai", "name": "Z.AI / GLM", "is_current": False, "total_models": 13,
         "models": [f"glm-{i}" for i in range(1, 20)]},
        {"slug": "kimi-coding", "name": "Kimi Coding", "is_current": False, "total_models": 10,
         "models": ["kimi-k3", "kimi-for-coding"]},
    ]


def main() -> int:
    plugin = load_plugin()
    failures: list[str] = []

    def check(label, got, expect):
        ok = (got == expect) if not callable(expect) else expect(got)
        print(("PASS " if ok else "FAIL ") + label + f" -> {got!r}")
        if not ok:
            failures.append(label)

    # 0. 安装
    ctx = FakeCtx()
    plugin.register(ctx)
    check("注册了 feishu 平台 handler", ctx.platform_handlers[0][0], "feishu")
    check("注册了 pre_gateway_dispatch hook", "pre_gateway_dispatch" in ctx.hooks, True)
    fake = FakeAdapter()
    ctx.platform_handlers[0][1](None, fake)
    check("类上挂上 send_model_picker", hasattr(FakeAdapter, "send_model_picker"), True)
    check("_on_card_action_trigger 已被包装", FakeAdapter._on_card_action_trigger.__name__, "_wrapped")

    # 1. /model 事件快照
    hook = ctx.hooks["pre_gateway_dispatch"][0]
    topic_source = make_source(thread_id="omt_t1",
                               session_key="agent:main:feishu:dm:oc_test:omt_t1")
    gateway = SimpleNamespace(_session_key_for_source=lambda s: getattr(s, "session_key", ""))
    model_event = SimpleNamespace(text="/model", message_id="om_user_model", source=topic_source)
    check("hook 不改写消息", hook(event=model_event, gateway=gateway), None)
    origin = plugin._origin_for("oc_test", "omt_t1", "agent:main:feishu:dm:oc_test:omt_t1")
    check("快照记下锚点消息", (origin or {}).get("message_id"), "om_user_model")
    check("session_key 不匹配时不用快照",
          plugin._origin_for("oc_test", "omt_t1", "agent:main:feishu:dm:oc_test"), None)
    hook(event=SimpleNamespace(text="随便聊聊", message_id="om_x", source=topic_source), gateway=gateway)
    check("非 /model 消息不入快照",
          plugin._origin_for("oc_test", "omt_t1", "agent:main:feishu:dm:oc_test:omt_t1") is not None, True)

    # 2. 发卡（话题里：回复到那条 /model 消息上）
    async def send(adapter=None, metadata=None, session_key="agent:main:feishu:dm:oc_test:omt_t1"):
        adapter = adapter or fake
        return await adapter.send_model_picker(
            chat_id="oc_test", providers=providers(), current_model="deepseek-v4.1-flash",
            current_provider="aiaaa", session_key=session_key,
            on_model_selected=lambda chat, model, prov: _noop_cb(chat, model, prov),
            metadata=metadata,
        )

    result = asyncio.run(send(metadata={"thread_id": "omt_t1"}))
    check("send_model_picker 成功", getattr(result, "success", False), True)
    check("发的是 interactive 卡", fake.sent[0]["msg_type"], "interactive")
    check("话题里回复到 /model 消息（落进同一话题）", fake.sent[0]["reply_to"], "om_user_model")
    check("thread metadata 原样传给适配器", fake.sent[0]["metadata"], {"thread_id": "omt_t1"})
    card = json.loads(fake.sent[0]["payload"])
    check("默认范围=本会话", card["header"]["title"]["content"], "🎛 切换模型 · 本会话")
    scope_buttons = card["elements"][1]["actions"]
    check("有 2 个范围按钮", len(scope_buttons), 2)
    check("本会话高亮", scope_buttons[0]["type"], "primary")
    check("全局未选中", scope_buttons[1]["type"], "default")
    buttons = card["elements"][3]["actions"]
    check("provider 按钮数 = 3", len(buttons), 3)
    check("当前 provider 高亮带 ✓", buttons[0]["text"]["content"].startswith("✓"), True)
    check("按钮 value 是 qms_provider", buttons[1]["value"]["hermes_action"], "qms_provider")

    # 找到 picker_id
    picker_id = buttons[0]["value"]["picker_id"]
    state = plugin._peek(picker_id)
    check("picker 状态已记录", state is not None, True)
    check("状态里带 origin / thread", (bool(state.get("origin")), state.get("thread_id")), (True, "omt_t1"))

    # 3. provider 点击 → 模型卡
    resp = fake._on_card_action_trigger(card_action({"hermes_action": "qms_provider", "picker_id": picker_id, "provider_slug": "zai"}))
    mcard = resp["response_with_card"]
    check("模型卡标题含 provider", "Z.AI" in mcard["header"]["title"]["content"], True)
    model_buttons = mcard["elements"][3]["actions"]
    check("第一页 8 个模型", len(model_buttons), 8)
    nav = mcard["elements"][4]["actions"]
    check("有返回按钮", nav[0]["value"]["hermes_action"], "qms_back")
    check("有下一页", nav[1]["text"]["content"], "下一页 ›")
    check("模型卡也有范围按钮", mcard["elements"][1]["actions"][1]["value"]["stage"], "model")

    # 4. 在模型卡上切到「全局」→ 重画同一页，范围高亮变了
    resp_scope = fake._on_card_action_trigger(card_action({
        "hermes_action": "qms_scope", "picker_id": picker_id, "scope": "global",
        "stage": "model", "provider_slug": "zai", "page": 1,
    }))
    gcard = resp_scope["response_with_card"]
    check("切全局后仍是该 provider 的第 2 页", "Z.AI / GLM (2/3)" in gcard["header"]["title"]["content"], True)
    check("全局按钮已高亮", gcard["elements"][1]["actions"][1]["type"], "primary")
    check("范围写进了 picker 状态", plugin._peek(picker_id)["scope"], "global")

    # 5. 翻页 / 返回 都保持全局范围
    resp2 = fake._on_card_action_trigger(card_action({"hermes_action": "qms_page", "picker_id": picker_id, "provider_slug": "zai", "page": 2}))
    check("第二页标题带页码", "(3/3)" in resp2["response_with_card"]["header"]["title"]["content"], True)
    resp3 = fake._on_card_action_trigger(card_action({"hermes_action": "qms_back", "picker_id": picker_id}))
    check("返回后是 provider 卡", len(resp3["response_with_card"]["elements"][3]["actions"]), 3)
    check("返回后仍是全局", resp3["response_with_card"]["header"]["title"]["content"], "🎛 切换模型 · 全局")

    # 6. 点模型（全局）→ 排切换 + 切换中卡
    before = len(fake.scheduled)
    resp4 = fake._on_card_action_trigger(card_action({"hermes_action": "qms_model", "picker_id": picker_id, "model_id": "kimi-k3", "provider_slug": "kimi-coding"}))
    check("提交了后台切换", len(fake.scheduled), before + 1)
    check("返回切换中卡", "正在切换到全局" in resp4["response_with_card"]["header"]["title"]["content"], True)
    fake.scheduled[-1].close()   # 这里只验证“排了任务”，真正的执行在下一段

    # 7. 执行全局切换 —— 走 core 的 /model … --global
    plugin._config_route_matches = lambda model, prov: True
    patched: list = []

    async def fake_patch(adapter, message_id, card):
        patched.append(card)
        return True

    plugin._patch_card = fake_patch
    state = plugin._peek(picker_id)
    state["message_id"] = "om_fake"
    asyncio.run(plugin._execute_switch(fake, picker_id=picker_id, model_id="kimi-k3",
                                       provider_slug="kimi-coding", state=state, scope="global"))
    events = fake.gateway_runner.switch_events
    check("调用了 core 的模型命令处理器", len(events), 1)
    check("合成命令带 --global 且目标正确",
          (events[0].text, events[0].source.thread_id),
          ("/model kimi-k3 --provider kimi-coding --global", "omt_t1"))
    check("结果卡是全局成功态", ("全局默认已切到 kimi-k3" in patched[-1]["header"]["title"]["content"]), True)
    check("结果文本兜底发送", any("已切换（全局）" in s["payload"] for s in fake.sent), True)
    result_msg = [s for s in fake.sent if "已切换（全局）" in s["payload"]][0]
    check("兜底文本保持在话题里", (result_msg.get("metadata"), result_msg.get("reply_to")),
          ({"thread_id": "omt_t1"}, "om_user_model"))

    # 8. 会话切换（回到 session 范围）
    state["scope"] = "session"
    calls: list = []

    async def cb(chat_id, model_id, provider_slug):
        calls.append((chat_id, model_id, provider_slug))
        return "switched ok"

    state["on_model_selected"] = cb
    fake.gateway_runner.switch_events.clear()
    asyncio.run(plugin._execute_switch(fake, picker_id=picker_id, model_id="kimi-k3",
                                       provider_slug="kimi-coding", state=state, scope="session"))
    check("本会话切换走 core 回调", calls, [("oc_test", "kimi-k3", "kimi-coding")])
    check("本会话切换不碰 /model 命令", len(fake.gateway_runner.switch_events), 0)
    check("切换后补发结果文本", any("switched ok" in s["payload"] for s in fake.sent), True)
    check("切换后状态复位", plugin._peek(picker_id)["switching"], False)
    check("结果卡带“再选一个”", "再选一个" in json.dumps(patched[-1], ensure_ascii=False), True)

    # 9. 防双击
    plugin._peek(picker_id)["switching"] = True
    resp5 = fake._on_card_action_trigger(card_action({"hermes_action": "qms_model", "picker_id": picker_id, "model_id": "kimi-k3", "provider_slug": "kimi-coding"}))
    check("切换中拒绝二次点击", "正在切换" in resp5["response_with_card"]["header"]["title"]["content"], True)
    plugin._peek(picker_id)["switching"] = False

    # 10. 没拿到 /model 快照 → 不给全局切换（安全降级）
    plugin._remember("qms_noorigin", {
        "chat_id": "oc_test", "message_id": "om_x", "providers": providers(), "scope": "global",
        "current_model": "", "current_provider": "", "switching": False,
        "created_at": time.time(), "session_key": "agent:main:feishu:dm:oc_test",
    })
    title, body, _tpl = asyncio.run(plugin._run_global_switch(
        fake, model_id="kimi-k3", provider_slug="kimi-coding", state=plugin._peek("qms_noorigin")))
    check("没有快照时拒绝全局切换", "不可用" in title, True)
    check("给出可手动执行的办法", "--global" in body, True)

    # 11. 未授权
    fake2 = FakeAdapter(authorized=False)
    ctx.platform_handlers[0][1](None, fake2)
    resp6 = fake2._on_card_action_trigger(card_action({"hermes_action": "qms_provider", "picker_id": picker_id, "provider_slug": "zai"}))
    check("未授权被拒", "无权" in resp6["response_with_card"]["header"]["title"]["content"], True)

    # 12. chat 不匹配
    resp7 = fake._on_card_action_trigger(card_action({"hermes_action": "qms_provider", "picker_id": picker_id, "provider_slug": "zai"}, chat_id="oc_other"))
    check("会话不匹配被拒", "无权" in resp7["response_with_card"]["header"]["title"]["content"], True)

    # 13. 过期
    plugin._peek(picker_id)["created_at"] = time.time() - 10_000
    resp8 = fake._on_card_action_trigger(card_action({"hermes_action": "qms_provider", "picker_id": picker_id, "provider_slug": "zai"}))
    check("过期被拒", "过期" in resp8["response_with_card"]["header"]["title"]["content"], True)

    # 14. 未知 picker
    resp9 = fake._on_card_action_trigger(card_action({"hermes_action": "qms_provider", "picker_id": "nope", "provider_slug": "zai"}))
    check("未知 picker 提示失效", "失效" in resp9["response_with_card"]["header"]["title"]["content"], True)

    # 15. 非本插件按钮 → 委托原方法
    fake.original_calls.clear()
    out = fake._on_card_action_trigger(card_action({"hermes_action": "approve_once", "approval_id": 1}))
    check("审批按钮走原方法", (out, len(fake.original_calls)), ("ORIGINAL", 1))

    # 16. 非法模型（不在清单里）
    plugin._remember("qms_manual", {"chat_id": "oc_test", "providers": providers(), "created_at": time.time(),
                                    "switching": False, "current_model": "", "current_provider": "", "scope": "session"})
    resp10 = fake._on_card_action_trigger(card_action({"hermes_action": "qms_model", "picker_id": "qms_manual", "model_id": "evil-model", "provider_slug": "zai"}))
    check("清单外的模型被拒", "无效" in resp10["response_with_card"]["header"]["title"]["content"], True)

    # 17. 主会话锚点发送失败 → 退回直接发到会话（话题里不重试，thread_id 路由飞书不认）
    main_source = make_source()
    hook(event=SimpleNamespace(text="/model", message_id="om_main_model", source=main_source), gateway=gateway)
    fake3 = FakeAdapter(fail_first_anchor_send=True)
    ctx.platform_handlers[0][1](None, fake3)
    asyncio.run(send(adapter=fake3, metadata=None, session_key="agent:main:feishu:dm:oc_test"))
    check("主会话锚点失败后重试了一次", len(fake3.sent), 2)
    check("第二次不再带锚点", fake3.sent[1]["reply_to"], None)

    fake5 = FakeAdapter(fail_first_anchor_send=True)
    ctx.platform_handlers[0][1](None, fake5)
    asyncio.run(send(adapter=fake5, metadata={"thread_id": "omt_t1"}))
    check("话题里锚点失败不再重试（避免无效 thread_id 路由）", len(fake5.sent), 1)

    # 17b. 话题里没有 /model 快照 → 用话题最后一条消息当锚点
    fake6 = FakeAdapter()
    ctx.platform_handlers[0][1](None, fake6)
    asyncio.run(send(adapter=fake6, metadata={"thread_id": "omt_t9"},
                     session_key="agent:main:feishu:dm:oc_test:omt_t9"))
    check("没快照时回退到话题最后一条消息", fake6.sent[0]["reply_to"], "om_thread_last")

    # 18. 主会话（无 thread）没有快照时照常发卡
    fake4 = FakeAdapter()
    ctx.platform_handlers[0][1](None, fake4)
    asyncio.run(send(adapter=fake4, metadata=None, session_key="agent:main:feishu:dm:oc_test"))
    check("主会话照常发卡", fake4.sent[0]["msg_type"], "interactive")

    # 19. 真实顺序回归：SDK 先绑定旧方法，插件工厂后跑（= 全新启动 gateway 的路径）
    from lark_oapi.event.dispatcher_handler import EventDispatcherHandler

    class OrderedAdapter(FakeAdapter):
        """模拟全新进程里的适配器类：类还没被本插件改过。"""

        send_model_picker = None
        _qms_picker_installed = False

        def _on_card_action_trigger(self, data):
            self.original_calls.append(data)
            return "ORIGINAL"

    ordered = OrderedAdapter()
    ordered._event_handler = (
        EventDispatcherHandler.builder("", "")
        .register_p2_card_action_trigger(ordered._on_card_action_trigger)
        .build()
    )
    processor = ordered._event_handler._callback_processor_map["p2.card.action.trigger"]
    captured = processor.f
    ctx.platform_handlers[0][1](None, ordered)          # 插件工厂在 connect 之后才跑
    check("活着的 processor 已重新绑定", processor.f is not captured, True)
    check("重新绑定的是我们的包装", getattr(processor.f, "_qms_wrapped", False), True)

    plugin._remember("qms_ordered", {
        "chat_id": "oc_test", "message_id": "om_ordered", "providers": providers(),
        "current_model": "deepseek-v4.1-flash", "current_provider": "aiaaa",
        "switching": False, "created_at": time.time(), "scope": "session",
    })
    out_ordered = processor.do(card_action(
        {"hermes_action": "qms_provider", "picker_id": "qms_ordered", "provider_slug": "zai"}))
    check("已绑定路径下点 provider 有反应", "Z.AI" in (out_ordered["response_with_card"] or {})["header"]["title"]["content"], True)
    ordered.original_calls.clear()
    out_delegated = processor.do(card_action({"hermes_action": "approve_once", "approval_id": 1}))
    check("已绑定路径下审批按钮仍委托原方法", (out_delegated, len(ordered.original_calls)), ("ORIGINAL", 1))
    check("重复安装不重复包装", ctx.platform_handlers[0][1](None, ordered) or getattr(processor.f, "_qms_wrapped", False), True)

    # 20. 官方鉴权分支：优先走 feishu 官方插件的 is_operator_authorized（多 ID 形态回退）
    #     背景：官方插件迁移后，卡片 operator 可能只带租户 user_id，配对库记的是 open_id，
    #     只试 open_id 会把主人拒掉（2026-12-09 00:36 生产实测）。
    _orig_load = plugin._load_official_operator_auth
    official_calls: list = []

    def fake_official(adapter_, open_id_, *, user_id="", union_id="", chat_id=""):
        official_calls.append({"open_id": open_id_, "user_id": user_id,
                               "union_id": union_id, "chat_id": chat_id})
        return user_id == "on_tenant_kai"      # 只有租户 ID 形态命中

    plugin._load_official_operator_auth = lambda adapter_: fake_official
    ev_tenant = card_action({"hermes_action": "qms_provider", "picker_id": "qms_ordered",
                             "provider_slug": "zai"}, open_id="ou_open_kai")
    ev_tenant.event.operator = SimpleNamespace(open_id="ou_open_kai", user_id="on_tenant_kai", union_id="un_x")
    resp_tenant = fake._on_card_action_trigger(ev_tenant)
    check("官方鉴权放行租户 ID 形态",
          "Z.AI" in ((resp_tenant["response_with_card"] or {}).get("header", {}).get("title", {}).get("content", "")), True)
    check("官方鉴权收到三种 ID 形态 + chat_id", official_calls[-1],
          lambda got: (got["user_id"], got["open_id"], got["union_id"], got["chat_id"])
          == ("on_tenant_kai", "ou_open_kai", "un_x", "oc_test"))

    # 21. 官方鉴权抛异常 → 回退旧接口（legacy 放行），不能让主人被关在门外
    def raising_official(adapter_, open_id_, **_kw):
        raise RuntimeError("official auth boom")

    plugin._load_official_operator_auth = lambda adapter_: raising_official
    resp_fallback = fake._on_card_action_trigger(card_action(
        {"hermes_action": "qms_provider", "picker_id": "qms_ordered", "provider_slug": "zai"}))
    check("官方鉴权异常时回退 legacy 仍放行",
          "Z.AI" in ((resp_fallback["response_with_card"] or {}).get("header", {}).get("title", {}).get("content", "")), True)
    plugin._load_official_operator_auth = _orig_load

    print()
    if failures:
        print("FAILURES:", failures)
        return 1
    print("ALL PASS")
    return 0


async def _noop_cb(chat_id, model_id, provider_slug):
    return "ok"


if __name__ == "__main__":
    raise SystemExit(main())
