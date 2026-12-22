# O5 Harness 原生路线分析

> **2026-12-22 复核**　[方案 v3](方案.md)将 O5 Audio 作为营业期交互首选，板端业务独立保存状态。已装应用只支持三项只读查询。下文保留早期研究，尤其第 3 节的相机可用假设仍待实测。原厂启动器持有的忙碌标记会阻止现有拍摄代码进入相机。详见[实测与设计](docs/档口语音与按需拍摄.md)。
>
> 2026-12-17 基于现有资料（pineacam-docs 03/04 篇全文、官方手册 v1.1.6、MAP API 文档、本机探针实证）的架构分析。
> 结论先行：**「纯原生」不成立——原生路 = 对话层全原生 + 业务工具层 + 自建调度层，三层混合架构。**

## 1. 原生路架构（O5 Harness 给什么）

```
自然语言任务（员工/店长说话）
        │
┌───────▼──── O5 Harness（板上，OTA 维护，闭源成品）───────┐
│ 前台 MiniCPM-o 5：实时看/听/说（WSS /v1/realtime）        │
│   · 回声消除、打断处理、7 种内置音色（含 zh-female-calm） │
│   · 前台记忆：SQLite 跨会话检索 + 上下文满预热交接        │
│   · mode=audio 纯语音 / omni 带画面（video）              │
│        │ 多步任务 Function Call 委派                      │
│ 后台模型（默认关，需开启）：MiniCPM5-15B-A2.5B（支持 FC） │
│   · 只收到委派的那条任务，看不到对话历史                  │
│   · 委派超时 = timeoutSeconds + 65s，失败会被前台念出     │
│        │                                                  │
│ 工具层：内置（get_current_time/web_search/read_web/      │
│   calculate/map_search/retrieve_memory）                  │
│   + tools.custom.http（★我们的四模块挂这里）              │
│   + MCP（Streamable HTTP）                                │
└───────────────────────────────────────────────────────────┘
```

**原生路线待实测能力**
- 语音交互全套：ASR+TTS+打断+回声消除
- 实时视觉理解：o5 video 模式「看着场景对话」
- 记忆、音色、OTA 维护、`--selftest` 硬件自检、`--headless` 无头运行

## 2. 四模块在原生路的落地映射

自定义工具声明进 `/root/o5_config.json` → `tools.custom.http`（Harness 把模型生成的参数 JSON POST 到我们的 URL，响应正文回填模型）：

| 模块 | 自定义工具 | 前台/后台 | 流程 |
|------|-----------|----------|------|
| ①考勤 | `attendance_clock_in` | **foreground: true**（即时响应） | 员工说「打卡」→ o5 委派 → 工具抓帧+VLM 比对花名册+写 SQLite → 返回 JSON → o5 口播「打卡成功，张三，5点02分」 |
| ②单据 | `ledger_digitize` | background: true（长任务，timeout 调大） | 店长说「把这单记上」→ 工具抓帧 → OCR→Jev→MiniCPM5→入库 → 口播「记了2笔共235元，1笔待确认」 |
| ③查询 | `ledger_daily_report` / `inventory_query` | foreground: true | 「今天卖了多少」「还剩几箱」→ 即时答 |
| ④补货 | `restock_suggestions` | background: true | 「该补货了吗」→ 比对阈值 → 返回建议清单 → 口播 + 飞书卡 |
| ④夜巡 | `patrol_check_frame` | background: true | **定时触发（见 §3 缺口）**，非对话触发 |

工具硬约束（文档核实）：**最多 64 个**；name 1–64 位字母数字`_``-`，与内置重名时内置优先；**HTTP 超时默认 15s**（ledger_digitize 单页实测 ~4s 够用，多页批处理需调大 timeoutSeconds）；**响应正文上限 4000 字符**（maxResultChars）；改配置必须重启 Harness；启动日志会列出被跳过的工具（排错入口）。

## 3. 三个原生路缺口（必须自建补齐）

### 缺口① 没有定时任务机制 —— 最大缺口
文档通篇只有 `autoStartSession`（进应用自动开始），**无 cron/定时/事件触发**。周期盘点（D10 每 30 分钟）和夜间巡检（每 5 分钟）Harness 管不了。
**补法**：板上自建常驻调度服务（Python/systemd 或 MaixPy 脚本），负责定时抓帧→调业务逻辑→飞书推送→播报排队。这个服务同时就是自定义工具的 HTTP 服务端——**一份代码两用**（调度器 + 工具服务），不是两套系统。

### 缺口② 设备独占 vs o5 video 模式 —— 摄像头归属冲突
文档明写：麦克风/扬声器/摄像头同一时间只能被一个程序使用。o5 **video 模式会占住摄像头**（每秒推流一帧）→ 我们的工具就没法抓帧。
**解法（关键架构决策）**：
- **备选生产态 = `foreground.mode: audio`**：o5 只占麦+喇叭，**摄像头归我们的调度服务**（按需抓帧，考勤/盘点/拍单都抓得到）；播报走 o5 会话（麦喇叭在同一程序手里，不冲突）
- **演示态 = video 模式**：「把单据举到镜头前直接问」的实时视觉是评审亮点，但只在演示环节切（mode 连接后不可切，需重开会话）
- 夜间需确认 Harness 已退出并释放摄像头和音频设备，才允许独立采集和播报。不能以会话空闲推断资源已释放

### 缺口③ 后台无对话历史
后台模型只收到委派的那条任务 → `taskPrompt` 里必须要求前台把任务说完整（文档明写）。人设配置时写死这条规则。

## 4. 硬风险：o5 权限（原生路的生死线）

- Harness **前台只支持 MiniCPM-o 5**；我们的 key `/v1/models` 实测（12-17）**没有 minicpm-o5-realtime**，只有 o-4.5-Realtime
- 社区文档称「内测中，参赛者已开通」——但**以绑板后实测为准**：D0 自制程序跑通后再验 Harness 能否启动（401 也可能是凭证无效，先核实绑定和凭证来源）
- **🎉 实测已开通（12-20，生死线提前突破）**：`scripts/probe_o5.py` 个人 key 直连 o5 WSS **两次 PASS**（模型回「你好，我听到你」/「你好，已收到」）——**无需等绑板、无需填内测表**（12-07 的收集表 `shrcnwOLizp9YHwI5tQcrWZ64wb` 仅程序性确认；且其第 2 题只有 Her Story/BayHack/TechFlow 三个黑客松选项、无火种计划项）。两个关键协议发现：①**`/v1/models` 不显示 ≠ WSS 无权限**（模型列表与实时权限是两套体系，12-17 的「清单无 o5」实测不构成阻塞证据）；②**Unit 必须实时节奏发送（1s/Unit）**——连发只收 kind=listen 永不响应；实时节奏+末 Unit `force_listen:true`+尾部补静音才出 text（文档「用户没说话也要按真实时间发送静音」是硬约束）。剩余验证：Harness 前台（板端凭证）与 video 模式，D0 进行。权限类问题走开白登记表 `shrcnq3BTtUZr90u9wUon7gVWPd`。**404 判定顺序**（官方口径）：先查 `/v1/models`——无 o5 不等于 WSS 不通（见上），WSS 失败再查实时协议/endpoint/残留配置/网关。**勿用 chat/completions 调实时模型**；无 Key 返 401 只证明网关可达不证明模型权限；12-19 凌晨 API 平台压测曾致连不上（当天恢复），演示日避开压测窗口
- **历史备选，当前不引入 PicoClaw**（Sipeed Go 版轻量智能体，单静态二进制）：
  - 有**定时任务**（缺口①官方解法！）+ 原生 Function Call + MCP + Markdown 记忆
  - `maixcam` 通道自带「检测到人」事件——夜巡触发源的现成方案
  - 实测数据（模拟环境，330MB 内存/单颗 A53）：84 题能力 83 分、常驻 ~31MB、启动 1.2s
  - **代价**：纯文本智能体，**没有实时语音对话**；官方 README 警告 v1.0 前有未解决安全问题
  - PicoClaw 接入成本和设备兼容性尚未实测。当前使用独立业务程序，不因缺少 o5 增加第二个运行时

## 5. 积分消耗账

- o5 前台实时会话是烧积分大户（o-4.5-Realtime 定价 3入/9出，o5 定价待绑板后查）；开发期用绑定领取的体验额度，**演示日会话控制在几分钟内**
- 各模型计费以真实调用与当日账户用量为准，不能据历史限免推断开发期零支出
- 播报节流沿用 D6：同类告警 10 分钟内不重复

## 6. 启用备选路线时的配置参考

1. 改配置：先把 `config.example.json` **整体复制**成 `/root/o5_config.json` 再改，不要只写几个字段
2. 改之前**先在首页退出 Harness**（退出时会写回旧设置，改了白改）
3. `foreground.protocolVersion` 保持 `"5"`、`foreground.omniMode` 保持 `"video"`（文档红线；注意与我们 mode=audio 生产态的关系——omniMode 与 mode 是两个字段，D0 实测确认 audio 模式下 omniMode 的取值）
4. 板子时间不对→签名校验失败：开箱先联网对时（官方手册 v1.1.6 同此）
5. 占用摄像头/麦期间写 busy 标记 `/maixapp/modelbest/run/busy`——防 OTA 演示中途升级（先核实固件约定）
6. 摄像头拍完先 `close()` 再请求模型，否则 AX_POOL 错误严重时重启（04 篇板端约定）
7. 日志排错：`/maixapp/modelbest/current/apps/map_omni_cam2/o5_harness_rs.log`；`log.level` 可调 debug

## 7. 当前结论与到货验证

[MAP 实时接口](https://platform.modelbest.cn/console/docs/api/realtime-o5)列出 o5 能力。[社区文档](https://github.com/TheNight-Watch/pineacam-docs/blob/main/docs/03-CPM-Harness.md)区分设备扫码前台与另配凭证的后台服务。个人 Key 模型列表中缺少 o5 不能单独判定板上前台无法使用。

1. 记录固件版本，确认绑定和时钟，测前台会话创建及一次短答。失败时区别未绑定、凭证无效、授权不足和网络错误。
2. 验证 audio 模式下自制程序能否取帧。遇到争用时退出 Harness，确认相机和扬声器都能重新使用，再恢复业务任务。
3. 只注册查询待核笔数的本机只读工具。让前台问一次，并核对工具日志、口播与本地数据库。不要把写账、签退、调货或执行系统命令暴露给语音会话。
4. 只有上述通过并核过费用才录加分片段。未通过则保留屏幕查看与固定提示音。已有业务模块仍需按[代码缺口清单](方案增强清单.md)修正。

## 8. o5 官方协议补充（2026-12-18 文档站抓取，页面更新于 11-28）

> 信源：https://platform.modelbest.cn/console/docs/api/realtime-o5 ——官方协议页，比社区文档新。本节补 12-17 分析未覆盖的 wire 级细节，**三层混合架构结论不变**。要点同步收录于[官方模型能力与短板](官方模型能力与短板.md) §8。

- **连接**：`wss://api.modelbest.cn/v1/realtime?model=minicpm-o5-realtime&mode=audio|video`；**mode 连接后不可切换**（omni 为 video 历史别名仅 o5 接受；chat 为单工）
- **两种会话**：普通双工（system_prompt 文本）与 **FC 双工 v5**（`fc_duplex: true` + `protocol_version: "5"`）——FC v5 支持 system.segments 文本/音频段交错、OpenAI function 格式 tools、`input.tool_result` / `input.standalone_event` 注入。**E4 语音记账的协议基础就是 FC 双工 v5**
- **Unit 制上行**：每条消息 1 Unit ≈ 1 秒、16kHz float32 PCM（无文件头）；**用户不说话也要按真实时间发静音**；video 模式每 Unit **恰好 1 帧**（无画面重发上一帧），帧数不符直接 `input_mode_error` 断会话；全程分辨率固定（建议 640×480 / 640×360）
- **下行事件流**：`response.think.begin/delta/end`（思考可跨 Unit）、`tool_call.begin/delta/done`（解析失败 done 带 error）、`spoken.delta/end`（24kHz 音频+文字，end reason: slot_eos/turn_eos/listen）、`non_spoken.end`、`unit.committed`
- **音色**：`generate_audio: true` 时 `tts_prompt_audio` 必填（16kHz 单声道 WAV base64，单段 ≤32MB，**服务端不重采样**）——声音克隆音色可从这接入
- **配置坑**：config 走**白名单校验**（字段拼错=初始化失败）；长 system 时 `session.created` 可能延迟十几秒（预填，不是卡死）；`max_spoken_tokens` 默认 24；`decoding_policy` 推荐 constrained_decoding
- **排障**：握手响应头 `X-Request-Id`（req_xxx）是平台请求号，找官方支持必须带
- **对我们的意义**：自建 WebSocket 客户端成本高（Unit 节奏+静音补发+帧约束三重实时约束），**优先走板端 Harness 封装**；自建客户端只用于 D0 权限验证（发一段短音频看会话能否建立）。o5 ID 为小写 `minicpm-o5-realtime`，我们 key 的 /v1/models 无此模型——§4 生死线结论不变，以绑板后实测为准
- **🔴 MiniCPM5 空 tool-call 缺陷（12-20 群资料，影响 E4/Harness 工具链）**：有开发者记录 MiniCPM5-15B-A2.5B 返回 **id/name 为空的 tool-call**，下游写入空 toolCallId 后会话卡死在固定 seq。防御：**解析 FC 结果必须校验 id/name 非空**，空则显式失败转人工（我们的纪律），并保留原始 SSE 帧+X-Request-Id 以区分模型/网关责任
- **设备独占与 AX_POOL**：摄像头/麦克风/扬声器同时只能一个应用占用；抢占→AX_POOL 错误，严重时触发重启——调试最小预览前完全退出通话/视觉应用（与 pineacam-docs 04 约定一致）
