# feishu-model-picker

在飞书里**点选**切换模型。发 `/model`（不带参数）就弹出一张交互式卡片：

```
🎛 切换模型 · 本会话
当前：deepseek-v4.1-flash  Provider：aiaaa

[💬 本会话] [🌍 全局]

选一个 provider：
[✓ aiaaa (4)] [OpenRouter (71)] [Z.AI / GLM (13)] [Kimi Coding (10)] [Xiaomi MiMo (8)] …
```

点 provider → 换卡列出该 provider 的模型（每页 8 个，带 `‹ 上一页 / 下一页 ›` 和 `← 返回`）；
点模型 → 卡片变 `⏳ 正在切换` → 完成后变 `✅ 已切到 glm-5.3`（附结果说明 + `🔄 再选一个`），
同时补一条文本消息（有些飞书客户端不刷新卡片，文本保证你看得到结果）。

## 兼容性（2026-12-09 · v0.3.0）

Hermes 把飞书适配器从 core 搬进了官方插件（`~/.hermes/plugins/feishu/`）。v0.3.0 起适配该迁移：

- 发卡、活体回调重绑定、全局切换路径经生产日志验证不受影响；
- **卡片点击鉴权改为优先委托官方 `is_operator_authorized`**：迁移后卡片 operator 可能只带
  租户 user_id，而配对库记录的是 open_id，只试 open_id 会把主人自己判成「🔒 无权操作」
  （2026-12-09 00:36 生产实测）。官方实现逐个尝试 open_id / user_id / union_id 三种形态；
  官方插件不在时回退旧两代 core 接口（`_is_interactive_operator_authorized` →
  `_is_sender_authorized`），全都不在时 fail closed。

## 两个范围：本会话 / 全局（按钮选）

卡片顶部固定一行 **[💬 本会话] [🌍 全局]**，当前范围高亮：

| 范围 | 行为 |
|---|---|
| 💬 本会话 | 只切这个会话（和手打 `/model <名字>` 一样，不写 config） |
| 🌍 全局 | 写进 `config.yaml` 的默认模型（和手打 `/model … --global` 同一条 core 路径：会话 override 会被清掉、agent 缓存被驱逐、成本/数据守卫照跑） |

翻页、返回、换范围都会保持当前选择，不用重新点一遍。
全局切换完成后插件会**再读一次磁盘上的 config.yaml** 核对默认模型真的变了，没变就如实报
「全局默认未变更」，不拿“调用成功”当结果。

## 话题里也能用（这就是之前只剩文本清单的原因）

飞书的 message-create API **不接受** `receive_id_type=thread_id` —— 拿真实 thread id 发一条
普通文本也会回 `99992402 field validation failed`。core 的 `_send_raw_message` 在没有 reply 锚点时
正是走这条路由，所以在**话题**里发卡片（以及音频等合成消息）会失败，`/model` 于是退回文本清单。
（core 自己也知道：音频路径专门写了一个 99992402 的兜底注释。）

本插件的做法：

1. `pre_gateway_dispatch` hook 在 `/model` 到达时记下**那条消息的 id + source**；
2. 卡片以**回复**的形式发到那条消息上（`reply_in_thread=true`）——飞书唯一可靠的“进话题”方式，
   和普通回复走同一条路；
3. 「全局」按钮也用这份快照：合成一条 `/model <模型> --provider <slug> --global` 事件，
   交给 `runner._handle_model_command`（就是用户手打命令的那个入口）执行。

没有快照（比如插件刚装好、或会话已变）时，全局按钮会安全降级：卡片明确说“全局切换不可用”
并给出可手动执行的命令，不会乱写 config。

## 原理（零 core 改动）

Hermes core 早就定义了平台选择器协议：`/model` 无参时会看适配器类有没有
`send_model_picker` 方法 —— 有就发交互卡片（Telegram / Discord / Slack / Matrix 都实现了），
没有就退回文本清单（飞书一直是这样）。

本插件用官方扩展点把这个方法补上：

1. `ctx.register_platform_handler("feishu", factory)` —— 适配器 `connect()` 时回调 `factory(native, adapter)`。
2. 在工厂里给适配器**类**挂 `send_model_picker`，并把 `_on_card_action_trigger` 包一层：
   只有本插件自己的按钮（`hermes_action` 以 `qms_` 开头）走插件逻辑，审批按钮等原样交给 core。
3. 卡片点击的**切换动作完全由 core 执行**：会话切换调 core 传进来的
   `on_model_selected(chat_id, model, provider)`；全局切换走 `runner._handle_model_command`。
4. 卡片原地刷新走 `lark-cli api PATCH /open-apis/im/v1/messages/<id>`（SDK 的 interactive update 在飞书侧有编码坑）。

### ⚠️ 关键坑：改类属性救不了已绑定的回调

飞书适配器的 `connect()` 顺序是：

```
_prepare_client()            # 建 self._event_handler，把当时的 self._on_card_action_trigger
                             # **绑定方法**塞进 P2CardActionTriggerProcessor.f
  → 连上 → _wire_plugin_handlers(self._client)   # ← 插件工厂在这里才跑
```

所以全新启动的 gateway 里，`cls._on_card_action_trigger = 包装版` **晚了半步** —— SDK 手里握的是旧函数。
后果：点 `qms_*` 按钮会落进 core 的审批分支（core 见到任何 `hermes_action` 都当审批按钮），
返回空卡片响应 → **点了没反应**。只有“gateway 运行中才 enable 插件”的路径（rewire）才碰巧能用。

修法：工厂里除了改类属性，还要**改活着的 processor**（`do()` 就是 `return self.f(data)`）：

```python
processor = adapter._event_handler._callback_processor_map["p2.card.action.trigger"]
current = processor.f                      # 已绑定的原方法
processor.f = lambda data: 我们的处理(data) or current(data)
```

`_rebind_live_card_handler()` 干的就是这件事，幂等（认 `_qms_wrapped` 标记）。

安全与健壮性：

- 点的人必须通过网关鉴权（`_is_interactive_operator_authorized`）；
- 回调必须来自发卡的那个会话（chat 绑定校验）；全局切换还会再核对一次 session key；
- 卡片 5 分钟过期；
- 模型必须在发卡时的清单里（不信任卡片 payload）；
- 切换中重复点击被忽略；
- 任何一步失败都安全降级：发卡失败 → core 自动退回文本清单。

## 启用 / 停用（改 Hermes 自身配置，需手动执行）

```bash
hermes plugins enable feishu-model-picker
hermes gateway restart          # 插件在 gateway 启动时加载；改了插件代码也要重启才生效
```

停用：

```bash
hermes plugins disable feishu-model-picker
hermes gateway restart
```

## 自测

```bash
cd ~/.hermes/hermes-agent
./venv/bin/python ~/.hermes/plugins/feishu-model-picker/tests/test_plugin.py   # 66 项，全 PASS
./venv/bin/hermes plugins doctor feishu-model-picker                          # 运行时契约 OK
```

自测需要两样东西（插件本身运行时不需要，SDK 是惰性导入）：
`lark-oapi`（活体回调重绑定用例会构造真实的 `EventDispatcherHandler`），以及 Hermes core
（`FakeAdapter` 从 `gateway.platforms.base` 导入 `SendResult`）。CI 会把 core clone 到
`~/.hermes/hermes-agent` —— 测试就是按这个路径找它的。
最小依赖：`lark-oapi==1.6.8` + `ruamel.yaml` + `pyyaml`（后两个是 import core 时拉进来的）。

测试覆盖：发卡结构、`/model` 快照与锚点、范围按钮（provider 页 / 模型页 / 翻页 / 返回）、
全局切换合成命令（source + thread + `--global`）、话题里的兜底文本、会话切换回调、
防双击、未授权、会话不匹配、过期、未知 picker、清单外模型、锚点失败回退、非本插件按钮委托原方法、
以及“SDK 先绑定后插件工厂才跑”的真实启动顺序回归。

## 已知边界

- 卡片能表达的模型数：每页 8 个，自动分页（OpenRouter 71 个也能翻到）。
- 全局切换依赖 core 的 `runner._handle_model_command` 与 `pre_gateway_dispatch` 快照；
  上游改名时会在卡片里明确报「全局切换不可用」，不会静默写错 config。
- 只给飞书适配器加了 `send_model_picker`；`send_choice_picker`（`/reasoning`、`/fast` 的点选）未做，需要可再加。
- 升级 Hermes 后若适配器内部接口改名，插件会在加载时静默降级为文本清单（不影响 gateway）。
