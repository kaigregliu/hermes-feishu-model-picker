# feishu-model-picker

**[English](#english) · [中文](#中文)**

A Hermes Agent plugin for Feishu/Lark. `/model` (no arguments) pops an interactive card — pick a
provider, pick a model, tap, switched — instead of the wall of plain text Feishu used to fall back
to.

---

<a id="english"></a>

## English

```
you:  /model
      └─ a card lands on that message:
         🎛 切换模型 · 本会话
         当前：deepseek-v4.1-flash  Provider：aiaaa

         [💬 本会话] [🌍 全局]

         选一个 provider：
         [✓ aiaaa (4)] [OpenRouter (71)] [Z.AI / GLM (13)] [Kimi Coding (10)] …
```

### Why not the text list?

Hermes core has had a platform-picker protocol for a while: a bare `/model` checks whether the
adapter **class** has a `send_model_picker` method. Telegram, Discord, Slack and Matrix all
implement it, so their users tap through a picker. The Feishu adapter never did — so in Feishu you
always got the long text list, and inside a thread that list was the only thing that worked at
all.

This plugin adds the missing method through an official extension point. Zero core changes — the
day you disable it, Feishu goes back to the text list exactly as before.

### The card

| You tap | The card becomes |
|---|---|
| A provider | That provider's models — 8 per page, with `‹ 上一页 / 下一页 ›` paging and `← 返回` |
| A model | `⏳ 正在切换到…`, then `✅ 已切到 <model>` with a result note and a `🔄 再选一个` button; a plain-text message with the result is sent alongside (some Feishu clients don't refresh cards — the text makes sure you see the outcome) |
| `💬 本会话` / `🌍 全局` | Switches scope; your provider choice, page and selection are kept |
| `🔄 再选一个` | Back to the provider list; the card's expiry is refreshed |

The card header always shows the session's current model and provider. Models are never trusted
from the card payload itself — a tap is only accepted if the model was in the list captured when
the card was created.

### Two scopes: this session / global

The top row of the card is fixed: **`[💬 本会话] [🌍 全局]`**, with the active scope highlighted.

| Scope | What happens |
|---|---|
| 💬 本会话 | Switches this session only — exactly like typing `/model <name>` by hand. Nothing is written to `config.yaml` |
| 🌍 全局 | Sets the default model in `config.yaml` — the exact same core path as typing `/model <id> --provider <slug> --global`: session override is cleared, the agent cache is evicted, cost/data guards run as usual |

The actual switch is executed **by core**, not by this plugin: the session scope calls the
`on_model_selected` callback core hands in; the global scope synthesises a `/model … --global`
event and feeds it to `runner._handle_model_command`. After a global switch the plugin re-reads
`config.yaml` from disk and, if the default did not actually change, says so on the card (`⚠️ 全局
默认未变更`) instead of reporting success — "the call succeeded" is not treated as "it worked".

### Works in threads (why you only got the text list before)

Feishu's message-create API **rejects `receive_id_type=thread_id`** — even a real thread id comes
back with `99992402 field validation failed`. Core's `_send_raw_message` routes through
message-create whenever there is no reply anchor, so synthetic messages (cards, audio, and the
picker in particular) could not be delivered inside a thread. (Core knows this too — the audio
path carries a 99992402 fallback comment.)

This plugin works around it:

1. The `pre_gateway_dispatch` hook snapshots every bare `/model` event (its `source` and
   `message_id`) as it passes through. The hook never rewrites the message.
2. The card is delivered as a **reply** to that message, with `reply_in_thread=true` — the one
   reliable way "into" a thread, the same route an ordinary reply takes.
3. The global-scope button reuses the same snapshot to synthesise its `/model … --global` event.

If no snapshot exists (plugin freshly enabled, or the session has moved on), the global button
degrades safely: the card says global switching is unavailable and prints the command to run by
hand. It never writes config blindly.

### How it works (zero core changes)

1. `ctx.register_platform_handler("feishu", factory)` — the official extension point. The factory
   is called when the adapter connects, with `(native, adapter)`.
2. Inside the factory, `send_model_picker` is attached to the adapter **class** (that is precisely
   what core checks for), and `_on_card_action_trigger` is wrapped: only this plugin's own button
   values (`hermes_action` starting with `qms_`) go to the plugin; approval buttons and everything
   else pass through to core untouched.
3. The card is refreshed in place between states (provider list → model list → switching →
   result). The refresh is a `PATCH /open-apis/im/v1/messages/<id>` issued through lark-cli,
   because the SDK's interactive-update call hits an encoding quirk on Feishu's side.
4. If the factory doesn't recognise the adapter's structure, it returns `False` and touches
   nothing — no risky patching of an unknown object.

#### ⚠️ The pitfall: setting a class attribute can't fix an already-bound callback

The adapter's `connect()` runs in this order:

```
_prepare_client()              # builds self._event_handler and stores the then-current
                               # bound self._on_card_action_trigger into
                               # P2CardActionTriggerProcessor.f
  → connects → _wire_plugin_handlers(self._client)   # ← the plugin factory runs only here
```

So on a fresh gateway start, `cls._on_card_action_trigger = wrapper` lands half a step too late —
the SDK is already holding the old function. A tap on a `qms_*` button then falls into core's
approval branch (core treats any `hermes_action` as an approval button), returns an empty card
response, and **nothing happens**. Only the "enable the plugin while the gateway is running" path
(rewire) happened to work.

The fix: besides the class attribute, the factory rebinds the **live processor** —
`processor.f` is simply `return self.f(data)`:

```python
processor = adapter._event_handler._callback_processor_map["p2.card.action.trigger"]
current = processor.f                        # the already-bound original method
processor.f = lambda data: ours(data) or current(data)
```

`_rebind_live_card_handler()` does exactly this and is idempotent (it recognises a `_qms_wrapped`
marker).

#### Who may tap

Since v0.3.0 (2026-12-09, adapting to the Feishu adapter's move from core into the official
`feishu` plugin): authorisation is delegated first to the official plugin's
`cards/authz.is_operator_authorized`, which tries the operator's `open_id`, `user_id` and
`union_id` forms in turn. Root cause: after the migration a card operator may carry only the
tenant `user_id`, while the pairing library records `open_id` — trying only `open_id` locked the
owner himself out (verified in production, 2026-12-09 00:36). If the official plugin is absent,
the plugin falls back to two generations of core interfaces (`_is_interactive_operator_authorized`
→ `_is_sender_authorized`); if none exist, it fails closed.

### Install

```bash
hermes plugins install kaigregliu/hermes-feishu-model-picker
hermes plugins enable feishu-model-picker
hermes gateway restart
```

Manual: clone into any directory under `~/.hermes/plugins/` — the directory name is only a
convention, the manifest's `name` is the key — then
`hermes plugins enable feishu-model-picker && hermes gateway restart`.

Verify:

```bash
hermes plugins validate ~/.hermes/plugins/feishu-model-picker   # expect: Validation passed
hermes plugins doctor feishu-model-picker                       # expect: OK … 1 hook(s)
```

**Requirements:** Hermes Agent with the Feishu adapter configured and online (after Hermes's
2026-12 migration that is the official `feishu` plugin; the bundled-adapter path is still
supported through the legacy fallback), running plugins in-process (`plugins.isolation:
in_process`, the default). No Python dependencies — `lark_oapi` ships with Hermes and is imported
lazily, only when a card is actually sent. `lark-cli` must be on `PATH` for in-place card
refreshes; without it the switch still completes, but the card stays on its old face and you get
the result as a follow-up text message. Disabling:

```bash
hermes plugins disable feishu-model-picker
hermes gateway restart
```

### Behaviour when things fail

| Situation | What happens |
|---|---|
| Plugin not installed / disabled | Core's normal text list, exactly as before this plugin existed |
| Sending the card fails | `send_model_picker` reports failure → core automatically falls back to the text list |
| Adapter structure not recognised | The factory returns `False` and patches nothing |
| No `/model` snapshot when global is tapped | The card says global switching is unavailable and prints the manual command; config is never written blindly |
| Thread anchor can't be resolved | Falls back to `_fetch_last_message_in_thread` (the thread's latest message) and replies there |
| Card refresh (PATCH) fails | Logged as a warning; the switch itself is unaffected — it already ran through core's own path |
| Unknown / expired picker | The card says it has expired; send `/model` again. Pickers live for 300 s, at most 200 at a time |
| Model not in the captured list | Rejected; nothing is switched |
| Tap from a different chat | Rejected by the chat-binding check; nothing is switched |
| Unauthorised tap | `🔒 无权操作`; nothing is switched |
| Double-click while a switch is running | Ignored — the card shows the in-progress state |
| Hermes upgrade renames adapter internals | The plugin degrades silently at load time to the text list; the gateway is unaffected |

### Limits

- Feishu only. Not a generic multi-platform plugin; it is a no-op on every other platform.
- 8 models per page, auto-paged — OpenRouter's 71 are reachable, just paginated.
- Global switching depends on core's `runner._handle_model_command` and the
  `pre_gateway_dispatch` snapshot. If upstream renames them, the card reports "global switching
  unavailable" — it never silently writes the wrong config.
- Only `send_model_picker` is added. `send_choice_picker` (the pickers behind `/reasoning` and
  `/fast`) is not implemented; it can be added the same way if wanted.
- State is **in memory only** — picker states and `/model` snapshots are never written to disk.
  A gateway restart invalidates every live card; an old card just says it expired, and you send
  `/model` again. Nothing is lost except the card itself.
- Depends on gateway/adapter internals (the adapter's `_event_handler` / `_client` structure,
  `_feishu_send_with_retry`, `_fetch_last_message_in_thread`, `runner._handle_model_command`, the
  authorisation probes). These exist in current Hermes and are used by Hermes's own code, but a
  future refactor can break this plugin — it degrades to the text list, never to a dropped
  message or a wrongly switched model.

### Disclosure

- **Network:** card delivery and the supplementary result text go through the receiving bot's
  `_feishu_send_with_retry` (`messages.create`, or `messages.reply` with `reply_in_thread=true`);
  the thread-anchor fallback calls `_fetch_last_message_in_thread` (`messages.list`); in-place
  card refresh is a `PATCH /open-apis/im/v1/messages/<id>` issued through `lark-cli`. Nothing else
  is contacted; no telemetry.
- **Credentials:** none handled. Every call goes through the Feishu client of the bot that
  received the message, which Hermes already authenticated.
- **State:** picker states (`picker_id` → providers, current model, scope, `on_model_selected`,
  `chat_id`, `created_at`) and `/model` event snapshots (`source` + `message_id`) live in the
  plugin module's memory — nothing is persisted to disk. Pickers expire after 300 s (at most 200
  live); snapshots after 600 s (at most 60). A restart forgets them all.
- **Hermes surfaces:** `ctx.register_platform_handler("feishu", …)`, the `pre_gateway_dispatch`
  hook (read-only snapshotting — it never rewrites the event), a wrapper around the adapter
  class's `_on_card_action_trigger` plus a rebind of the live `P2CardActionTriggerProcessor.f`
  (the SDK-binding pitfall above), and calls into core's `on_model_selected` and
  `runner._handle_model_command` for the actual switch.
- **Authorisation:** every card tap is checked — first against the official `feishu` plugin's
  `cards/authz.is_operator_authorized` (trying `open_id` / `user_id` / `union_id`), then the
  legacy `_is_interactive_operator_authorized` → `_is_sender_authorized` chain; if none exist,
  fail closed. A tap is additionally bound to the chat the card was sent to.
- **Locale:** card text and the supplementary message are Chinese-only, whatever language you
  write in.

### Test

```bash
pip install lark-oapi==1.6.8 ruamel.yaml pyyaml
python tests/test_plugin.py   # expect: 66/66 passed
```

The suite needs Hermes core checked out at `~/.hermes/hermes-agent` (it imports `SendResult` from
`gateway.platforms.base`; CI clones core to exactly that path). `lark-oapi` is required because
the startup-order regression test builds a real `EventDispatcherHandler`; `ruamel.yaml` and
`pyyaml` come along when importing core.

Covers: card structure, `/model` snapshotting and anchoring, scope buttons (provider page, model
page, paging, back), the synthesised global command (`source` + thread + `--global`), the
in-thread fallback text, the session-switch callback, double-click protection, unauthorised taps,
chat mismatch, expiry, unknown picker, out-of-list models, anchor-failure fallback,
non-`qms_*` buttons passing through to the original method, and a regression of the real startup
order ("SDK binds first, the plugin factory runs after").

### License

MIT — see [LICENSE](LICENSE). Authors: kai & 雪碧.
Built for [Hermes Agent](https://hermes-agent.nousresearch.com/docs).

---

<a id="中文"></a>

## 中文

```
你：  /model
      └─ 一张卡片落到那条消息上：
         🎛 切换模型 · 本会话
         当前：deepseek-v4.1-flash  Provider：aiaaa

         [💬 本会话] [🌍 全局]

         选一个 provider：
         [✓ aiaaa (4)] [OpenRouter (71)] [Z.AI / GLM (13)] [Kimi Coding (10)] …
```

### 为什么要这个插件（而不是文本清单）

Hermes core 早就有平台选择器协议：无参 `/model` 会检查适配器**类**上有没有
`send_model_picker` 方法。Telegram、Discord、Slack、Matrix 都实现了它，用户点两下就切完；
飞书适配器一直没实现 —— 所以你只能拿到一长串文本清单，在话题里更是除了清单什么都发不进去。

本插件通过官方扩展点把这个方法补上。**不改任何 core 源码** —— 哪天 disable 掉，飞书
立刻回到原来的文本清单，和装之前一模一样。

### 卡片

| 你点 | 卡片变成 |
|---|---|
| 某个 provider | 该 provider 的模型列表 —— 每页 8 个，带 `‹ 上一页 / 下一页 ›` 翻页和 `← 返回` |
| 某个模型 | `⏳ 正在切换到…`，然后 `✅ 已切到 <模型>`，附结果说明和 `🔄 再选一个` 按钮；同时补发一条文本消息（有些飞书客户端不刷新卡片，文本保证你看得到结果） |
| `💬 本会话` / `🌍 全局` | 切换范围；已选的 provider、页码和选择都保留 |
| `🔄 再选一个` | 回到 provider 列表，并刷新卡片的有效期 |

卡片头部固定显示当前会话的模型和 provider。模型**永远不信卡片 payload** —— 只有点在
发卡时抓取的清单里的模型才会被接受。

### 两个范围：本会话 / 全局

卡片顶部固定一行 **`[💬 本会话] [🌍 全局]`**，当前范围高亮。

| 范围 | 行为 |
|---|---|
| 💬 本会话 | 只切这个会话 —— 和手打 `/model <名字>` 完全一样，不写 `config.yaml` |
| 🌍 全局 | 把默认模型写进 `config.yaml` —— 和手打 `/model <id> --provider <slug> --global` 同一条 core 路径：会话 override 被清掉、agent 缓存被驱逐、成本/数据守卫照跑 |

真正的切换动作**由 core 执行**，不是本插件：本会话范围调 core 传进来的 `on_model_selected`
回调；全局范围合成一条 `/model … --global` 事件交给 `runner._handle_model_command`。
全局切换完成后，插件会**再读一次磁盘上的 `config.yaml`**：默认模型没变就如实报
`⚠️ 全局默认未变更` —— 「调用成功」不等于「真的改了」。

### 话题里也能用（这就是以前只剩文本清单的原因）

飞书的 message-create API **不接受 `receive_id_type=thread_id`** —— 拿真实 thread id
发一条普通文本也会回 `99992402 field validation failed`。core 的 `_send_raw_message` 在没有
reply 锚点时正是走这条路由，所以合成消息（卡片、音频、尤其是选择器）在话题里发不进去。
（core 自己知道：音频路径专门留了一条 99992402 的兜底注释。）

本插件的做法：

1. `pre_gateway_dispatch` hook 在每条无参 `/model` 经过时把它的 `source` 和 `message_id`
   **快照**下来。这个 hook 从不改写消息。
2. 卡片以**回复**的形式发到那条消息上，带 `reply_in_thread=true` —— 飞书唯一可靠的
   「进话题」方式，和普通回复同一条路。
3. 「全局」按钮也复用这份快照来合成它的 `/model … --global` 事件。

没有快照时（插件刚装好、或会话已经变了），全局按钮安全降级：卡片明确说「全局切换不可用」
并给出可手动执行的命令，绝不乱写 config。

### 原理（零 core 改动）

1. `ctx.register_platform_handler("feishu", factory)` —— 官方扩展点。适配器 `connect()` 时
   回调 `factory(native, adapter)`。
2. 工厂里给适配器**类**挂上 `send_model_picker`（core 检查的正是类属性），并把
   `_on_card_action_trigger` 包一层：只有本插件自己的按钮值（`hermes_action` 以 `qms_` 开头）
   走插件逻辑，审批按钮和其它一切原样交给 core。
3. 卡片在各状态之间原地刷新（provider 列表 → 模型列表 → 切换中 → 结果）。刷新走
   lark-cli 打 `PATCH /open-apis/im/v1/messages/<id>`，因为 SDK 的 interactive update 在
   飞书侧有编码坑。
4. 工厂不认识适配器的结构时直接返回 `False`，什么都不碰 —— 不去冒险 patch 一个陌生的对象。

#### ⚠️ 关键坑：改类属性救不了已绑定的回调

适配器 `connect()` 的顺序是：

```
_prepare_client()              # 建 self._event_handler，把当时的
                               # self._on_card_action_trigger 绑定方法
                               # 塞进 P2CardActionTriggerProcessor.f
  → 连上 → _wire_plugin_handlers(self._client)   # ← 插件工厂到这里才跑
```

所以全新启动的 gateway 里，`cls._on_card_action_trigger = 包装版` **晚了半步** —— SDK 手里
握的是旧函数。点 `qms_*` 按钮会落进 core 的审批分支（core 见到任何 `hermes_action` 都当
审批按钮），返回空卡片响应，**点了没反应**。只有「gateway 运行中才 enable 插件」的
rewire 路径碰巧能用。

修法：除了改类属性，工厂还要**重绑活着的 processor** —— `processor.f` 本质上就是
`return self.f(data)`：

```python
processor = adapter._event_handler._callback_processor_map["p2.card.action.trigger"]
current = processor.f                      # 已绑定的原方法
processor.f = lambda data: 我们的处理(data) or current(data)
```

`_rebind_live_card_handler()` 干的就是这件事，幂等（认 `_qms_wrapped` 标记）。

#### 谁可以点

v0.3.0（2026-12-09，适配飞书适配器从 core 迁入官方 `feishu` 插件）起：卡片点击鉴权**优先
委托**官方插件的 `cards/authz.is_operator_authorized`，逐个尝试 operator 的
`open_id` / `user_id` / `union_id` 三种形态。根因：迁移后卡片 operator 可能只带租户
`user_id`，而配对库记录的是 `open_id` —— 只试 `open_id` 会把主人自己判成「🔒 无权操作」
（2026-12-09 00:36 生产实测）。官方插件不在时，回退旧两代 core 接口
（`_is_interactive_operator_authorized` → `_is_sender_authorized`）；全都不在时 fail closed。

### 安装

```bash
hermes plugins install kaigregliu/hermes-feishu-model-picker
hermes plugins enable feishu-model-picker
hermes gateway restart
```

手动装：克隆到 `~/.hermes/plugins/` 下任意目录 —— 目录名只是约定，真正的键是 manifest 里的
`name` —— 再 `hermes plugins enable feishu-model-picker && hermes gateway restart`。

确认：

```bash
hermes plugins validate ~/.hermes/plugins/feishu-model-picker   # 期望：Validation passed
hermes plugins doctor feishu-model-picker                       # 期望：OK … 1 hook(s)
```

**前提：** Hermes Agent 的飞书适配器已配好并在线（2026-12 迁移之后就是官方 `feishu`
插件；内置适配器路径仍通过旧接口回退支持），且插件在进程内运行（`plugins.isolation:
in_process`，这也是默认值）。不需要任何 Python 依赖 —— `lark_oapi` 随 Hermes 一起装，
只在真正发卡时才懒加载。卡片原地刷新需要 `lark-cli` 在 `PATH` 上；没有它切换照样完成，
只是卡片停在旧样子，结果改由补发的文本消息告诉你。停用：

```bash
hermes plugins disable feishu-model-picker
hermes gateway restart
```

### 失败时怎么办

| 情况 | 结果 |
|---|---|
| 插件没装 / 已停用 | core 正常的文本清单，和装这个插件之前完全一样 |
| 发卡失败 | `send_model_picker` 上报失败 → core 自动退回文本清单 |
| 适配器结构不认识 | 工厂直接返回 `False`，什么都不 patch |
| 点「全局」时没有 `/model` 快照 | 卡片明确说「全局切换不可用」并给出可手动执行的命令；绝不乱写 config |
| 话题里锚点解析不到 | 回退 `_fetch_last_message_in_thread`（取话题里最后一条消息）再回复到那里 |
| 卡片刷新（PATCH）失败 | 日志记 warning；切换本身不受影响 —— 它走的是 core 自己的路径 |
| picker 未知 / 已过期 | 卡片提示已失效，重新发一次 `/model` 即可。picker 有效期 300 秒，最多同时 200 个 |
| 模型不在发卡时的清单里 | 拒绝，什么都不切 |
| 从别的会话点进来 | 会话绑定校验拒绝，什么都不切 |
| 未授权的人点击 | `🔒 无权操作`，什么都不切 |
| 切换中重复点击 | 忽略 —— 卡片显示「正在进行」状态 |
| 升级 Hermes 后适配器内部接口改名 | 插件加载时静默降级为文本清单；gateway 不受影响 |

### 边界

- 只支持飞书，不是通用的多平台插件；在其它平台上它什么都不做。
- 每页 8 个模型、自动分页 —— OpenRouter 的 71 个也翻得到，只是要翻页。
- 全局切换依赖 core 的 `runner._handle_model_command` 与 `pre_gateway_dispatch` 快照；
  上游改名时卡片会明确报「全局切换不可用」，不会静默写错 config。
- 只给飞书适配器加了 `send_model_picker`；`send_choice_picker`（`/reasoning`、`/fast` 的
  点选）未做，需要的话可以照同样的方式加。
- 状态**只在内存里** —— picker 状态和 `/model` 快照都不落盘。gateway 重启后所有卡片
  失效，点旧卡片只会提示已失效，重新发 `/model` 即可。除了卡片本身什么都不会丢。
- 依赖网关/适配器内部接口（适配器的 `_event_handler` / `_client` 结构、
  `_feishu_send_with_retry`、`_fetch_last_message_in_thread`、`runner._handle_model_command`、
  各代鉴权探针）。这些在当前 Hermes 里存在，Hermes 自己的代码也在用，但将来重构可能
  让它失效 —— 失效时降级为文本清单，不会丢消息，也不会切错模型。

### 披露

- **网络：** 发卡和补发结果文本都走「收到消息的那个 bot」的 `_feishu_send_with_retry`
  （`messages.create`，或带 `reply_in_thread=true` 的 `messages.reply`）；话题锚点回退时调
  `_fetch_last_message_in_thread`（`messages.list`）；卡片原地刷新是经 `lark-cli` 打的
  `PATCH /open-apis/im/v1/messages/<id>`。除此之外不联系任何服务，没有埋点。
- **凭据：** 不碰。所有调用都走收到那条消息的 bot 的飞书客户端，那是 Hermes 已经
  登录好的。
- **状态：** picker 状态（`picker_id` → providers、当前模型、范围、`on_model_selected`、
  `chat_id`、`created_at`）和 `/model` 事件快照（`source` + `message_id`）存在插件模块的
  内存里 —— **不落盘**。picker 300 秒过期（最多同时 200 个），快照 600 秒过期（最多 60 条）。
  进程重启全部清空。
- **用到的 Hermes 接口：** `ctx.register_platform_handler("feishu", …)`、
  `pre_gateway_dispatch` hook（只读快照，从不改写事件）、对适配器类
  `_on_card_action_trigger` 的包装与活体 `P2CardActionTriggerProcessor.f` 的重绑定
  （即上面的 SDK 绑定坑），以及真正切换时调 core 的 `on_model_selected` 和
  `runner._handle_model_command`。
- **授权：** 每次卡片点击都过校验 —— 先试官方 `feishu` 插件的
  `cards/authz.is_operator_authorized`（逐个试 `open_id` / `user_id` / `union_id`），
  再回退旧的 `_is_interactive_operator_authorized` → `_is_sender_authorized` 链；
  全都不在就 fail closed。点击还额外绑死在发卡的那个会话上。
- **语言：** 卡片文案和补发的文本目前只有中文，不随用户语言切换。

### 自测

```bash
pip install lark-oapi==1.6.8 ruamel.yaml pyyaml
python tests/test_plugin.py   # 期望：66/66 passed
```

测试需要 Hermes core 位于 `~/.hermes/hermes-agent`（套件从 `gateway.platforms.base` 导入
`SendResult`；CI 会把 core clone 到这个路径）。`lark-oapi` 必需，因为「SDK 先绑定、插件
工厂后跑」的启动顺序回归用例会构造真实的 `EventDispatcherHandler`；`ruamel.yaml` 和
`pyyaml` 是 import core 时拉进来的。

覆盖：发卡结构、`/model` 快照与锚点、范围按钮（provider 页 / 模型页 / 翻页 / 返回）、
全局切换合成命令（`source` + thread + `--global`）、话题里的兜底文本、会话切换回调、
防双击、未授权、会话不匹配、过期、未知 picker、清单外模型、锚点失败回退、非本插件按钮
委托原方法、以及「SDK 先绑定后插件工厂才跑」的真实启动顺序回归。

### 许可

MIT —— 见 [LICENSE](LICENSE)。作者：kai & 雪碧。
为 [Hermes Agent](https://hermes-agent.nousresearch.com/docs) 而写。
