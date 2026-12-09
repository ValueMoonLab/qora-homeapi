# AI Hotspot 竞品源码通读笔记

> 对象：https://github.com/october-dev/ai-hotspot （commit f0294be，2026-11-11，仅 3 个 commit）
> 本地克隆：E:\.hermes\cache\scratch\ai-hotspot
> 日期：2026-12-09 ｜ 全部结论基于逐文件通读，file:line 为证据；未读到的一律标「未确认」

## 1. 项目速览

- **定位**：局域网 OpenAI 兼容模型路由器。"Share AI with your WiFi, not your keys" —— 持有云厂商 key 的人把 base URL + client key 发给同 WiFi 的人，客户端只见 `hs_...` 假 key，真 provider key 在服务端注入。（README.md:24-35）
- **后端是云端 provider**（orcarouter/openrouter/featherless/concurred），不是本地模型 —— 与 HomeAPI（agentgateway→llama-swap 本地推理）根本路线不同。（config.example.json:6-31）
- **形态**：Go 单二进制，go:embed 内嵌单页 dashboard，JSON 文件持久化。总代码 ~1010 行 Go + 410 行 HTML。
- **端口**：默认 8760，绑 `0.0.0.0`。（internal/config/config.go:29；cmd/ai-hotspot/main.go:44）

## 2. 逐项回答

### a. 是否真的纯 stdlib？什么语言？import 了什么？

**是，零第三方依赖**，但语言是 **Go 1.21** 而非 Python。证据：
- `go.mod` 全文 3 行，**没有任何 require 块**（go.mod:1-3）→ 依赖树为空。
- 逐文件 imports 全部为 Go 标准库：
  - main.go:7-23：context, flag, fmt, log, net, net/http, os, os/signal, strconv, syscall, time + 内部包
  - config.go:4-8：encoding/json, fmt, os
  - store.go:4-14：crypto/rand, encoding/hex, encoding/json, fmt, os, path/filepath, sort, sync, time
  - proxy.go:5-16：bufio, bytes, context, encoding/json, fmt, io, net/http, strings + 内部包
  - server.go:5-18：**crypto/subtle**, encoding/json, io, log, net/http, strings, time + 内部包
  - web/web.go:4：`import _ "embed"`（go:embed 触发）

注意其"零依赖"哲学与 HomeAPI 同源但机制不同：HomeAPI 靠"Python 标准库自带 http.server/json/sqlite3，装了 python 就能跑"；AI Hotspot 靠"编译期静态链接，产物是单个免运行时二进制"。后者的分发体验（scp 一个文件就能部署）是前者做不到的。

### b. per-client budget 如何强制？面板统计还是推理路径拦截？超限动作？

**推理路径硬拦截，不是面板侧统计**。链路：

1. `handleChat` 先 `authClient` 查 key（server.go:63）
2. 转发**前**检查 `client.OverBudget()`，超限直接 `402 PaymentRequired`，**不向上游发请求**（server.go:67-70）
3. 判定式：`BudgetTokens > 0 && TotalTokens >= BudgetTokens`（store.go:32-34），`budgetTokens: 0` = 无限（store.go:23）
4. 正常路径：`proxy.Relay` 透传响应并回收 usage → `s.record(...)` 事后累加（server.go:88-89, 187-207）

设计上的两个薄弱点（代码确认，非臆测）：
- **事前检查用的是历史累计值，对本次请求零预扣/预估** —— 单个超长请求可大幅冲破预算（先放行后记账）。README 自己承认"budgets as a soft guardrail, not an exact billing meter"（README.md:207-214）。
- **usage 完全信任上游返回的 `usage` 对象**（proxy.go:214-220 非流式解析 JSON.usage；proxy.go:224-239 从 SSE 最后一个含 usage 的 chunk 提取）。上游不报 usage 则记 0 —— 对不报 usage 的模型/上游，预算形同虚设。HomeAPI 接本地 llama-swap，可以自己 tokenize 计数，这一点先天比它强。

超限动作 = 402 + OpenAI 兼容错误体 `{"error":{"message","type":"ai_hotspot_error","code":402}}`（server.go:253-261），OpenAI SDK 客户端能原生弹出错误信息，体验好。

### c. client key 签发/撤销流程？有无自助领取页？

- **签发**：仅管理员。`POST /admin/clients`，body `{name, budgetTokens}`，需 `Authorization: Bearer <adminToken>`（server.go:108-141）。key 由 `crypto/rand` 20 字节 hex，前缀 `hs_`（store.go:243-249）。面板上有 Create client 表单（web/dashboard.html:142-156）。
- **撤销**：`DELETE /admin/clients/{key}`（server.go:143-166），面板 delete 按钮 + confirm（dashboard.html:387-395）。删除即时生效（每次请求都现查 `store.GetClient`，server.go:223）。
- **自助领取页：没有。** 完全没有 /join 类端点，客户端只能拿 operator 手发的 base URL + key（README.md:122-125）。这是 HomeAPI autojoin.py（浏览器自助领 key、按 IP 限 3 把）的明确差异化点——对方连"限额发 key"的概念都不存在，更无按 IP 防滥用。

### d. 局域网安全默认（监听、CIDR、管理面隔离）？

- **监听**：`0.0.0.0:8760` 写死（main.go:44），**无 CIDR/IP 白名单**，任何能路由到该端口的设备都能尝试（仍需 client key）。
- **安全策略靠文档**："Keep it on your LAN. Do not port-forward it or put it on a public server"（README.md:234-241）——纯口头约定，无技术强制。
- **管理面不隔离**：`/admin/*` 与 `/v1/*` 与 dashboard 同端口同 mux，仅靠 Bearer token 区分角色（server.go:36-46）。dashboard HTML 本身任何人可 GET（server.go:175-183），防线是 admin token 不出现在页面里（存浏览器 localStorage，dashboard.html:267-276）。
- **做得对的地方**：
  - admin token 用 `subtle.ConstantTimeCompare` 防时序攻击（server.go:240-245）；
  - client key 是 map 精确查找（Go map 哈希查找本身非常数时间，但 key 是 160bit 随机值，时序侧信道无实际意义）；
  - `ReadHeaderTimeout: 15s` 防 slowloris（main.go:48）；
  - 请求体 `io.LimitReader` 16MiB（server.go:21, 72）；
  - `config.json`（含真 key）和 `data/` 均在 .gitignore。
- **无 HTTPS/TLS**，纯 http（README 示例全文 http://）。
- `clientIP()` 从 RemoteAddr 提取（server.go:276-282）但**只用于日志，不用于任何访问控制** —— 代码里有现成钩子却没做 CIDR，说明作者知道这个维度但没做。**HomeAPI 的局域网 CIDR 安全默认在此项上完胜。**

### e. 用量统计的数据结构、存储与持久化

- **纯内存 + 单 JSON 文件**，无 SQLite。结构（store.go:19-69）：
  - `Client{Key, Name, BudgetTokens, Requests, PromptTokens, CompletionTokens, TotalTokens, CreatedAt}` —— 累计值内嵌在 client 对象上，**没有独立的事件表**；
  - `RequestLog{Time, ClientKey, ClientName, Model, Upstream, 各tokens, Status, Streaming}` —— 仅供 recent feed；
  - 持久化格式 `persisted{Clients map[string]*Client, Recent []RequestLog}`。
- **持久化策略**：`sync.Mutex` + **每次 RecordUsage 全量重写整个文件**，temp file + `os.Rename` 原子替换（store.go:111-136, 206-220）。重启即恢复（load，store.go:91-108）。
- **上限**：recent 滑动窗口截断 200 条（store.go:17, 215-218）——历史留痕极浅，无法回溯"上个月谁用得多"。
- 无按天/月聚合、无预算重置窗口（budget 是从生到死累计）。家庭低并发下全量重写无感，但这是 O(状态大小)/请求 的写法。
- **对照**：HomeAPI 的 key_meta.json（person/layer 元数据）思路相同（JSON 元数据文件），但 AI Hotspot 把"用量"和"身份"混在同一个 client 记录里，没有 HomeAPI 的四层分组维度；数据深度（200 条 recent、零聚合）比 HomeAPI 的记账更浅。

### f. 文件组织、行数、入口

```
cmd/ai-hotspot/main.go    134  入口：flag 解析→config→store→server→banner→优雅停机(SIGINT/SIGTERM+5s Shutdown)
internal/config/config.go  96  JSON 配置加载/默认值/校验(adminToken 必填、upstream 去重)
internal/store/store.go   249  原子 JSON store + mutex + key 生成
internal/proxy/proxy.go   240  前缀路由 + 请求体改写 + 流式/非流式转发 + usage 提取
internal/server/server.go 282  HTTP 路由/双鉴权/admin API/错误体/日志中间件
web/web.go                  9  go:embed dashboard.html → 字符串常量
web/dashboard.html        410  单文件 dashboard(内联 CSS+JS，无 CDN)
README.md                 245  ｜ config.example.json 32 ｜ SECURITY.md 14
```
Go 代码合计 ~1010 行。多文件小项目布局（cmd/ + internal/），但每文件职责单一、可整读。**入口**：`go run ./cmd/ai-hotspot`，或 `go build -o ai-hotspot ./cmd/ai-hotspot && ./ai-hotspot`（README.md:66-74）。

### g. HomeAPI 没想到的零依赖技巧（候选清单见 §4）

1. **`go:embed` 把 dashboard.html 编进二进制**（web/web.go:4-9）→ 单文件分发，不存在"面板 HTML 丢了/路径不对"。Python 等价物：`import dashboard_html`（把 HTML 存成 .py 三引号常量）或随包数据 + `__file__` 定位。HomeAPI 若还在从磁盘相对路径读 index.html，工作目录一变就挂。
2. **流式 usage 捕获组合拳**（proxy.go:106-110 + 169-200）：stream=true 且客户端没传 `stream_options` 时**自动注入 `{"include_usage":true}`**，再逐行透传 SSE、从最后一个带 usage 的 chunk 提取 token 数——这是"流式也要记账"的标准解法，任何 OpenAI 兼容翻译层都要过这关。
3. **timing-safe token 比对** `subtle.ConstantTimeCompare`（server.go:240-245）。
4. **temp+rename 原子写**状态文件（store.go:121-135），断电不产生半截 JSON。
5. **启动 banner 枚举所有非回环 IPv4 打印 LAN URL**（main.go:83-89, 111-134）——局域网产品的"最后一公里"体验：操作员不用自己查 ipconfig。
6. **日志中间件跳过 `/admin/usage` 轮询噪音**（server.go:263-269），面板 2s 一 poll 也不刷爆日志。
7. **402 + OpenAI 错误体形状**（server.go:253-261）：拦截响应伪装成 OpenAI 风格错误，SDK 客户端能把 `error.message` 直接显示给用户。
8. **model 前缀路由即多上游聚合**（proxy.go:65-77）：`openrouter/anthropic/claude-3.5-sonnet` → 剥前缀选上游。对 HomeAPI 即"llama-swap 模型名前挂 provider 前缀"模式。
9. **http.Client 不设总超时、用请求 context 传播取消**（proxy.go:51-58）——长流不被网关掐断，客户端断开即级联取消上游请求。
10. **SECURITY.md + GitHub 私有漏洞报告**、README 的"成本口径免责声明"（README.md:207-214）：开源项目的信任基建，成本≈0。
11. dashboard 纯前端 XSS 消毒 `esc()` + key 掩码显示（dashboard.html:219-229）。

## 3. 对照表（它有什么 · HomeAPI 有什么 · 差异）

| 维度 | AI Hotspot | HomeAPI | 差异判断 |
|---|---|---|---|
| 零依赖机制 | Go stdlib 编译单二进制 | Python stdlib 解释运行 | 它赢部署/分发，我们赢修改即生效、无需编译链 |
| 后端 | 云 provider×4，key 注入 | agentgateway→llama-swap 本地模型 | 路线不同；我们 token 可自算，计量自主性更强 |
| 预算强制 | 推理路径拦截→402 | 按人记账（是否推理路径拦截：**未确认**，本次未读我方代码） | 402+OpenAI 错误体值得抄 |
| 流式计量 | 自动注入 include_usage + SSE 尾 chunk 提取 | **未确认**是否已处理 | 若没处理，这是必须补的洞 |
| key 签发 | 仅管理员（面板/API） | 管理员 + /join 自助领取（IP 限 3 把/幂等） | **我们独有**，家庭场景杀手锏 |
| 身份模型 | 单层 client（name+budget） | person/layer 四层分组记账 | **我们独有**，它无任何分组概念 |
| 网络默认 | 0.0.0.0 写死、无 CIDR、口头警告 | 局域网 CIDR 安全默认 | **我们赢**，安全默认哲学更强 |
| 管理面隔离 | 同端口仅 token 区分 | **未确认**（8081 面板 / 4003 翻译层分端口，事实上面已分离） | 我们端口级分离天然更强 |
| 存储 | 单 JSON 全量重写 + 原子 rename，recent 截 200 | key_meta.json +（sqlite？未确认） | 它持久化深度浅：无聚合、无时间窗、无重置 |
| 预算维度 | 仅累计 token，无重置 | **未确认** | 它连"按月重置"都没有；我们可做真周期预算 |
| 前缀路由多上游 | ✅ `name/model` 剥前缀 | 本地模型切换由 llama-swap 承担 | 若 HomeAPI 混接云 API，可抄前缀路由 |
| 面板 | 单页轮询 2s、无框架、go:embed | 四层分组面板 index.html | 同类；它的 embed 分发与防轮询日志值得抄 |
| per-client 模型白名单 | ❌ 无（任何 key 用所有上游） | 未确认 | 双方可能都缺（孩子层尤其需要） |
| 速率限制 | ❌ 无（仅 body 16MiB + header timeout） | 未确认 | 双方都可能缺 |
| HTTPS | ❌ 无 | 未确认 | 局域网可接受，但它也没做 |

## 4. HomeAPI 可借鉴清单（按价值降序，成本标注）

| # | 借鉴项 | 价值 | 实现成本 |
|---|---|---|---|
| 1 | **流式 usage 捕获**：stream 时若无 `stream_options` 自动注入 `include_usage:true`，SSE 逐行透传时从尾 chunk 提取 token 数（proxy.go:106-110, 169-200 逐行 Python 等价） | 没有它，流式请求全部漏记账，按人预算失真 | 低（agw_adapter 内 ~40 行） |
| 2 | **超限走推理路径拦截 + 402 + OpenAI 形状错误体**（server.go:67-70, 253-261） | 预算从"事后报表"变"事前闸门"，且 SDK 客户端可见原因 | 低（若已有拦截仅补错误体形状） |
| 3 | **原子写 JSON**：temp 文件 + `os.replace`（store.go:111-136） | key_meta.json 断电/并发损坏是数据事故 | 极低（~10 行） |
| 4 | **timing-safe token 比对**（`hmac.compare_digest`）（server.go:240-245） | admin/panel token 防时序探测 | 极低（1 行换 1 行） |
| 5 | **启动 banner 枚举本机 LAN IPv4 打印全部可达 URL**（main.go:83-89） | 家庭网关"装完不知道地址"是真实痛点 | 低（`socket`/`psutil`-free 可用 `socket.getaddrinfo` 或 UDP connect 技巧，~20 行） |
| 6 | **日志中间件豁免面板轮询路径**（server.go:263-269） | 日志可读性 | 极低 |
| 7 | **请求体上限 `io.LimitReader` 等价 = Content-Length 检查 + read 截断**（server.go:21,72） | 防超大 body 打挂单线程 http.server | 极低 |
| 8 | **面板 HTML 内嵌为 .py 字符串常量**（go:embed 的 Python 等价） | 消灭"cwd 不对找不到 index.html" | 低 |
| 9 | **预算软超发的预扣思路**：转发前用 messages 长度粗估 prompt tokens 预扣、完成后对账 | 堵住"一条长消息冲破预算"（它自己没解决，只是我们顺路能做得比它好） | 中 |
| 10 | **SECURITY.md + README 成本口径免责声明 + .gitignore 密钥分离**（README.md:207-241） | 开源可信度，纯文案 | 极低 |
| 11 | **recent feed 上限滑窗**（200 条进文件）——如我们存明细，给明细设 cap | 防数据文件膨胀 | 低 |

## 5. 我们多余或欠缺的

**对方验证了我们的"多余"其实不多**：四层分组、自助领 key、CIDR 默认，这三个 HomeAPI 差异化feature对方全部没有，且从"给 WiFi 上亲友发 key"的场景看，没有自助领取是明显的使用摩擦（README 教的是人肉发 URL+key）——这不是多余，是护城河。

**可能多余**：
- 若 autojoin 的 IP 限额 3 把 + 幂等之外还有更复杂的领取审批逻辑，参照对方"零审批、人肉发卡"也能活，说明家庭场景流程可以更少。
- 未确认项：若我方记账已按每次请求全量重写大 JSON，可参考对方把 recent cap 200 的做法控制文件体积（家庭量级下两者都可接受，属低风险优化）。

**我们欠缺（对方有、我们未确认有）**：
1. **流式 usage 捕获**（§4#1）——最大嫌疑缺口，优先核查 agw_adapter 对 `stream:true` 的 metering。
2. **402/OpenAI 形状拦截错误**（§4#2）——拦截了但返回非标错误体，客户端只会显示"HTTP 402"而无原因。
3. **timing-safe 比对、原子写、body 上限**（§4#3/4/7）——卫生三件套，逐条对照我方代码。
4. **预算时间窗**：双方都没有"月度重置"；我们有 person/layer，加 per-layer 周期预算是低成本的超越点。
5. **per-client 模型白名单**：对方没有；但"孩子层只能用小模型"对 HomeAPI 是天然需求，属于对方场景想不到、我们场景必然要的feature——建议列入路线图而非借鉴项。

**结论一句话**：AI Hotspot 是"正确但薄"的参照物——它用 1000 行证明零依赖路由器完全够用，在流式计量、拦截语义、工程卫生（原子写/timing-safe/banner）上比 HomeAPI 成熟；但在身份分层、自助发放、安全默认（CIDR）上远不如 HomeAPI。我们的五件套差异化成立，短板集中在计量与拦截的工程细节，且都能低成本补齐。
