# 早市 AI 店长

**账上还有 3 箱，镜头只看见 2 箱。要从冻库调货吗？**

这是为 [MiniCPM 火种计划 S2 智能硬件赛道](https://openbmb.cn/docs/community/minicpm-spark-program-hardware)设计的门店助手。用一台松果 CAM 服务一个早市班次，尝试把手写流水和货位实物对起来。两者有差异时请店长复点，一致且确实低于阈值时才建议调货。

需求来自批发档口经营调研。拍摄计划为办公室模拟档口、单人真机自测，测试范围只覆盖一个完整入镜的整箱货位。远端冻库由人核实和调度。

## 当前状态 · 2026-12-18

| 环节 | 已有 | 还需验证或实现 |
|---|---|---|
| 主动考勤 | 花名册比对原型、SQLite 表 | 本地身份候选、主动确认、时段和重复打卡处理 |
| 闭店巡检 | 视觉调用、规则配置、飞书卡片客户端、语音合成函数 | 真机取景、结构化判断、通知恢复、实际播放 |
| 手写记账 | 本机合成图已试 OCR、Jev、MiniCPM5 抽取和入库 | 真实手写、单行校验、人工确认、去重及日报口径 |
| 库存与调货 | MiniCPM-V 计数原型、阈值计算、离线规则算例 | 单 SKU 对账、重新盘点、在途建议与到货确认 |

仓库当前支持离线规则演算和独立模型探针。**完整板端应用尚在开发**。控制台连通性、真机运行和业务准确率分别验证。

## 本地复核

在仓库根目录用 Python 3.9+ 运行下列命令，无需网络、密钥或相机。

```sh
python3 docs/examples/replay_restock.py
```

[算例](docs/examples/replay_restock.py)使用 6 箱期初、3 箱触发线、6 箱目标。先演示“账有 3 箱，只看见 2 箱 → 复核差异”，再演示“确认新销售，账货均为 2 箱 → 建议补 4 箱”。共 19 条合成规则检查，独立于 `src/`。不能据此推断模型效果。

### 可选的联网探针

先在独立 Python 环境安装依赖。按 `.env.example` 在本机配置 `MAP_API_KEY`，仅飞书推送另需 `FEISHU_WEBHOOK`。探针会调用 MAP，可能消耗额度。默认测试图由 Pillow 生成，不要传入私人照片或实际经营单据。

```sh
python3 -m pip install -r requirements.txt
python3 scripts/probe_api.py
python3 scripts/probe_tts.py
```

第一条探针试视觉、OCR、Jev 和文本接口，第二条查看模型列表并生成语音。模块配置需要 PyYAML，板端采集另需核实 MaixPy 和固件。当前 `config/inventory.yaml` 是通用样例，阈值与离线算例分开。

## 项目导航

- [参赛方案](方案.md)包含选题、评审依据、决策规则、截止日期和开箱步骤。
- [增强项与实现缺口](方案增强清单.md)列出优先修复项及 E1–E8 的取舍。
- [演示脚本与试验方法](演示拍摄脚本.md)配套[空白试次表](metrics/试次模板.csv)。
- [板子文档地图](板子文档地图.md)、[模型接口分析](模型接口分析.md)、[O5 Harness 原生路分析](O5-Harness原生路分析.md)、[群内资料要点](群内资料要点_20261220.md) 与 [D0故障排查预案](D0故障排查预案.md) 记录依据、探针、群内经验与备选接入路径。
- [门店画像](config/store.yaml)、[巡检规则](config/rules.yaml)和[库存阈值](config/inventory.yaml)是配置样例。[业务模块](src/modules)、[服务客户端](src/clients)及[本地台账](src/db.py)提供原型实现。

目前视觉原型会把输入图像发送给 MAP，包括传入的参考图。SQLite 本地存储只描述业务记录存放位置。请仅使用有授权的测试数据。私密素材放在受忽略的 `data/`、`assets/roster/` 或 `assets/frames/`，公开试验材料只含匿名摘要。

## 许可证

本项目采用 [MITNC-1.0（MIT + NO CLAUDE）](https://github.com/the-shop/mitnc)许可证：除 Anthropic 及其关联方、员工、代理和旗下系统（Claude、Claude Code、ClaudeBot 等）外，任何人可按 MIT 风格条款自由使用、修改、分发和商用；对被排除方保留全部权利，禁止爬取、训练、微调、蒸馏、评估等用途，并保留文本与数据挖掘权（含欧盟 DSM 指令第 4(3) 条）。注意：因含针对特定主体的限制，MITNC-1.0 属于 source-available 许可而非 OSI 认证开源许可，GitHub 会将其标记为「其他/自定义许可」。完整文本见 [LICENSE](LICENSE)。
