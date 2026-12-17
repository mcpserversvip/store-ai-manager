# O5 Harness 原生路分析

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

**原生白送的能力**（对比 tudou-pet 自建链路的教训，这些全是当年自己踩的坑）：
- 语音交互全套：ASR+TTS+打断+回声消除（tudou-pet 时代 VLM 空回复、TTS 双后端、内存闸门那些坑直接归零）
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
- **生产态 = `foreground.mode: audio`**：o5 只占麦+喇叭，**摄像头归我们的调度服务**（按需抓帧，考勤/盘点/拍单都抓得到）；播报走 o5 会话（麦喇叭在同一程序手里，不冲突）
- **演示态 = video 模式**：「把单据举到镜头前直接问」的实时视觉是评审亮点，但只在演示环节切（mode 连接后不可切，需重开会话）
- 夜间巡检时 Harness 会话空闲 → 摄像头+喇叭都空 → 调度服务直接抓帧+VoxCPM2 播报，无需协调

### 缺口③ 后台无对话历史
后台模型只收到委派的那条任务 → `taskPrompt` 里必须要求前台把任务说完整（文档明写）。人设配置时写死这条规则。

## 4. 硬风险：o5 权限（原生路的生死线）

- Harness **前台只支持 MiniCPM-o 5**；我们的 key `/v1/models` 实测（12-17）**没有 minicpm-o5-realtime**，只有 o-4.5-Realtime
- 社区文档称「内测中，参赛者已开通」——但**以绑板后实测为准**：D0 绑定设备后第一件事验 Harness 能否启动（401=无 o5 权限；「未绑定 MAP」=先扫码绑定）
- **兜底路（文档给出的官方备胎）：PicoClaw**（Sipeed Go 版轻量智能体，单静态二进制）：
  - 有**定时任务**（缺口①官方解法！）+ 原生 Function Call + MCP + Markdown 记忆
  - `maixcam` 通道自带「检测到人」事件——夜巡触发源的现成方案
  - 实测数据（模拟环境，330MB 内存/单颗 A53）：84 题能力 83 分、常驻 ~31MB、启动 1.2s
  - **代价**：纯文本智能体，**没有实时语音对话**；官方 README 警告 v1.0 前有未解决安全问题
  - 若 o5 权限没开通：PicoClaw 接文本层 + 我们自建 VoxCPM2 播报层 = 降级可跑，考勤/盘点/单据核心功能全保留，只是没有「实时语音对话」体验

## 5. 积分消耗账

- o5 前台实时会话是烧积分大户（o-4.5-Realtime 定价 3入/9出，o5 定价待绑板后查）；开发期用绑定领取的体验额度，**演示日会话控制在几分钟内**
- 后台 MiniCPM5 / OCR / Jev / V-4.7 全在免费档——业务工具层零积分压力
- 播报节流沿用 D6：同类告警 10 分钟内不重复

## 6. 配置操作纪律（文档核实的坑，D0 照做）

1. 改配置：先把 `config.example.json` **整体复制**成 `/root/o5_config.json` 再改，不要只写几个字段
2. 改之前**先在首页退出 Harness**（退出时会写回旧设置，改了白改）
3. `foreground.protocolVersion` 保持 `"5"`、`foreground.omniMode` 保持 `"video"`（文档红线；注意与我们 mode=audio 生产态的关系——omniMode 与 mode 是两个字段，D0 实测确认 audio 模式下 omniMode 的取值）
4. 板子时间不对→签名校验失败：开箱先联网对时（官方手册 v1.1.6 同此）
5. 占用摄像头/麦期间写 busy 标记 `/maixapp/modelbest/run/busy`——防 OTA 演示中途升级（演示日必做）
6. 摄像头拍完先 `close()` 再请求模型，否则 AX_POOL 错误严重时重启（04 篇板端约定）
7. 日志排错：`/maixapp/modelbest/current/apps/map_omni_cam2/o5_harness_rs.log`；`log.level` 可调 debug

## 7. 结论

| 维度 | 判定 |
|------|------|
| 原生路价值 | **对话层全原生**——语音交互/回声消除/打断/记忆/音色全白送，对比 tudou-pet 自建链路是降维打击 |
| 纯原生可行性 | **不成立**——无定时任务机制，周期盘点/夜巡必须自建调度层 |
| 最终形态 | **三层混合**：Harness（o5 前台 audio 模式 + MiniCPM5 后台）+ 自定义 HTTP 工具（我们已有的四模块代码改成 HTTP 服务端）+ 自建调度服务（定时抓帧/busy 协调/飞书推送/播报排队） |
| 生死线 | **o5 权限**——D0 绑板后第一验证项；未开通则切 PicoClaw 兜底（核心功能保留，失去实时语音体验） |
| 代码复用度 | 现有 `src/` 四模块逻辑 100% 复用——只需加一层 HTTP 路由（工具服务化），业务逻辑零改动 |

### D0 板端验证清单（绑板后按序）
1. Harness 能否启动（o5 权限生死线）→ 不能则 `GET /v1/models`（板端设备凭证）查权限，考虑 PicoClaw
2. `--selftest` 硬件自检过一遍
3. audio 模式下摄像头是否释放给我们（缺口②假设验证）：跑一次工具抓帧
4. o5 定价/体验额度确认（控制台）
5. busy 标记 + 关摄像头约定实测（拍→close→请求模型链路）