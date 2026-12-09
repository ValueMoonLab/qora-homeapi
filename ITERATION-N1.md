# qora-homeapi 下轮迭代工单 · N+1「配额与优先级」

日期：2026-12-09 ｜ 进度：T3.1 ✅（docs/notes/ai-hotspot-review.md）；T1 ✅ 配额+进度条+过期+手/自动停用（1a63d94）；T3.2 ✅ join 冷却+全家日限；bug-hunter 标准流程 ✅ 9 findings 全修（7528853/9c98e37，selftest 52/52）；T2 ✅ FIFO 优先级已上线（qwen4-35b=10 > long=5，llama-swap 已重启验证）；T4 ⏸ 证书待 GitHub Pages 签发（实测仍为 *.github.io 通配证书），签发后浏览器开 Enforce HTTPS。
参考竞品：New API（令牌字段模型）、LM Warden（优先级/抢占、按 key 着色的用量时序图）、AI Hotspot（stdlib 路线对照）、Ferrule（加密入库——本轮不做，面板出 LAN 前立项）。

约束不变：纯标准库、单文件深色面板、四层分组渲染（LAYER_META）结构冻结、局域网安全默认、中文文案、称谓=男主人/女主人/孩子/系统。

---

## T1 密钥配额字段（抄 New API 的产品层）

**目标**：key_meta.json 从"归属记录"升级为"额度合同"。

Schema 增字段（全部可选，缺省=不限，保证老数据零迁移）：
```json
{ "quota_tokens": 2000000,      // 周期内 token 总额度
  "quota_period": "monthly",    // daily | monthly | total
  "expires_at": "2026-12-31",   // 到期日，空=永久
  "priority": 1 }               // 见 T2，1=最高
```

实现要点：
- 记账源用现有 /api/usage 聚合（adapter 已做 llmtrack 形状），面板侧计算 used/quota 比值，**不在推理路径上加任何延迟**。
- 超额动作：面板"超额自动停用"开关默认关。开启后 server.py 后台线程（复用现有 refresh 循环）检测 used≥quota → 调 agentgateway admin API 禁用该 key → key_meta 标记 `auto_disabled: true` → 面板红色徽标 + 一键恢复。
- 到期动作同上，到期前 3 天黄色预警。
- 面板：钥匙行加配额进度条（<70% 绿 / 70-95% 黄 / ≥95% 红），成员卡片头部显示"本月合计 X / Y"。
- selftest 新增：quota 计算（含跨月边界、时区）、auto-disable 幂等（重复触发只发一次 admin 调用）。

**验收**：给孩子钥匙设 200 万 token/月，模拟打满 → 自动停用 → 恢复按钮重新启用 → 用量清零周期正确滚动。

## T2 优先级与排队（抄 LM Warden，适配单卡现实）

**背景**：llama-swap `-np 1`，两人同时打就是一人干等，且先到先得。12G 显存下这是结构性瓶颈，配额治不了并发，只能排队治理。

**方案 A（本轮做，纯面板侧，零新进程）**：
- key_meta 的 `priority` 字段生效于**展示与告警**：高优先级成员活跃时，低优先级成员面板显示"男主人的会话优先，当前排队 n 位"。
- 真排队走方案 B。

**方案 B（本轮做，最小可用）**：
- ~~Python 转发端点排队~~ 否决：推理路径加一跳 Python 吃掉 3060 余量。
- **前置验证已完成（2026-12-09）**：llama-swap 原生支持按模型优先级出队——`routing.scheduler.use: fifo` + `settings.fifo.priority: {模型ID: N}`（数字大者优先；来源：llama-swap.ai/docs/reference/config、groups-and-matrix 指南、PR #611）。priority 是**按模型**而非按请求，所以必须走"分级别名 + adapter 重写 model"路线：
  1. llama-swap config 增加别名 `qwen4-35b-p1`（与 qwen4-35b 同 GGUF 同 -c 16384，独立进程），同 swap group；
  2. `routing.scheduler.fifo.priority: {qwen4-35b-p1: 10}`，其余默认 0；高优请求在队列中插队，且触发把低优别名换出（低优在途请求不被硬杀，后续请求排队在后）——正是我们要的软抢占语义；
  3. agw_adapter 按 key_meta.priority 把请求体 model 从 `qwen4-35b` 重写为 `qwen4-35b-p1`（仅 16K 档参与，long 档不动）；
  4. 注意 unloadDelay 缺失时可能频繁 swap（同名 GGUF 两实例互踢，每次 ~8-14s）。若实测互踢严重，退阶为只给男主人 key 用 p1 别名 + `persistent` 思路（或接受现状：家庭并发本来就低）。
- 成本：改 F:\llama-swap\config.yaml（不热加载，杀 llama-swap.exe 重启）+ agw_adapter 一处重写 + selftest 用例。先确认本机 llama-swap 版本支持 routing.scheduler（旧版无此节则升级 llama-swap 本身）。

**验收**：男主人+孩子同时打流，观察 decode 归属与排队行为，记录 t/s 影响 ≤5% 才可上线，否则回滚只留展示层。

## T3 /join 防滥用加固 + AI Hotspot 源码对照

1. **先读对手**：clone https://github.com/october-dev/ai-hotspot ，通读其 stdlib 实现，产出一页对照笔记（它做对了什么/我们多余什么/我们缺失什么），存 `docs/notes/ai-hotspot-review.md`（不进 Pages 导航）。重点核：budget 强制方式（面板侧还是推理侧）、client key 的签发/撤销、有无我们没想到的零依赖技巧。
2. **join 页加固**（现有：按 IP 3 把/幂等）增补：
   - 设备名归一化：strip + 小写比较，防 "手机"/"手机 "/"手 机" 刷位；
   - 同一 IP 领第 2 把起进入 24h 冷却（防换名绕过）；
   - 日限额：全楼每日新领总数上限（configurable，默认 20），超限页面显示"今天钥匙发完啦，明天再来"；
   - 撤销重领：已撤销 key 的设备名再次申请 → 需管理员确认（写 pending 队列，面板黄条提示），不再自动发新。
3. selftest 覆盖以上每条。

## T4（顺带，来自审计遗留）

- Pages HTTPS：homeapi.com.cn 证书签发复查，就绪后开 Enforce HTTPS。
- 审计 FINDINGS 表里 medium 以下未修项归入本迭代一起做。

---

## 执行顺序与工作量

T3.1（读 AI Hotspot，0.5h）→ T1（1d）→ T3.2（0.5d）→ T2 方案 B（0.5d 实验制，不达标退阶）→ T4。
每件独立 commit + selftest 绿；T2 需要动 llama-swap 生产配置，单独找窗口（家里没人用的时段）。

## 明确不做（本轮）

- 密钥加密入库（等面板出 LAN 威胁模型变化，抄 Ferrule）
- 多网关/多上游、对外 API 分发站化（New API 的主场，不是我们的）
- 桌面壳（Luter 路线，依赖重，与零部署卖点冲突）
