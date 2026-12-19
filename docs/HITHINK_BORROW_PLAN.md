# 同花顺金融数据借鉴方案：验证结论、模块设计与开发测试计划（2026-12-19）

> 目标：把 [Hithink-Tech-Org/Financial-API](https://github.com/Hithink-Tech-Org/Financial-API)（同花顺官方金融数据服务，MIT）里对本项目有用的部分借过来 —— 一部分是**数据**（官方接口当数据源），一部分是**不依赖对方数据的工程做法**（限流纪律、文档即契约、数据质量闸门、Agent 结果纪律）。
>
> 状态：**设计待确认，未开发**。本次只新增了验证脚本 `scripts/verify_hithink_source.py` 及其离线自测，没有改任何业务代码。

## 0. 一页结论

1. **不需要 Key 的部分已验证。** 接口从开发机和 NAS 后端容器内都可达（HTTP 200，约 100–210 ms）；错误信封与文档基本一致，有一处差异：缺 Key 时线上返回 `2003`（文档写的是 `2001`），而且 HTTP 状态仍是 200，所以客户端必须看响应体里的 `code`，不能只看 HTTP 状态。
2. **需要 Key 的部分没能验证。** 本机没有 Key；配额和限流阈值在仓库和远端文档里都没有公开。验证脚本已备好，拿到 Key 后一条命令跑完（8 个请求，串行、间隔 1 秒、遇到限流立即停）。
3. **六件可借鉴的事里，三件不依赖 Key 就能做**（文档即契约、数据质量、Agent 结果纪律），而且对照代码核实后每件都有需要纠正的地方，见 §1.3。
4. **同花顺数据源建议先只用在一个地方：宽基 ETF 量能。** NAS 上量能任务现在是每个交易日跑两次（14:00、15:05），日线基准靠雪球匿名接口，约 24 个请求；换成官方批量接口后是 6 个请求，雪球降到 0。范围小、收益明确，就算配额很小也够用。
5. **基金池数据暂不接。** 现有 akshare 免费源工作正常，在配额清楚之前不值得动那条链。
6. **核对时顺带发现两件事**（都不影响现有功能运行，已写进 §3.4 的设计）：12-18 沪深300ETF（510300）全天成交 147 亿，而 14:00 时只有 28.6 亿，14 点那一次采样看不到尾盘的集中放量；自存历史的写入逻辑不区分完整和未走完的 K 线，某天如果只有 14 点那次运行成功，当日还没走完的 K 线可能被当成全天成交额留下。

## 1. 验证结果

### 1.1 已验证（不需要 Key）

| 验证项 | 方法 | 结果 |
|---|---|---|
| 开发机到接口的连通性 | `scripts/verify_hithink_source.py`（2 个请求） | HTTP 200，129 ms / 210 ms |
| NAS 到接口的连通性 | 后端容器内 `docker exec … python -`，1 个请求 | HTTP 200，约 100–140 ms |
| 错误信封的形状 | 同上 | `{"code":2003,"message":"Missing X-api-key","data":null,"request_id":"…"}`，四字段齐全 |
| 无效 Key 的返回 | 带一个无效 Key，1 个请求 | `2003 "Invalid or revoked API key"`，同样 HTTP 200 |
| 与文档的差异 | 对照接口文档总览 | 缺 Key 文档写 `2001`，线上是 `2003`；`code` 是数字（文档示例也是数字） |
| README 接口表与代码的一致性 | 脚本比对 `backend.routers` | 102 条归一化路径、README 86 行：86 行全部能对上真实路由；反向有 11 条真实路由不在表里 |
| README 引用的仓库路径 | 脚本 | 42 个反引号路径全部存在 |
| Agent 工具结果的上限 | 读 `backend/ai_tools/registry.py` | 已有 500 行 / 12000 字符的截断，但完整结果不落盘；行数截断那条路径连提示语都没有 |
| NAS 量能任务现状 | 只读接口 `GET /api/etf-volume/schedules`、只读查询自存历史 | 两个启用的任务：「ETF量能14点」14:00、「ETF量能收盘」15:05；自存历史 35 个交易日，最新 12-18 |
| 自存历史里的全天成交额是否可信 | 只读查历史，再用东财日线核对 510300 最近 8 天 | 8 天全部一致（误差 ≤ 0.1%）。12-18 的 147.15 亿、12-17 的 66.91 亿是真的，不是脏数据 |

### 1.2 没能验证（缺 Key）与补跑方法

以下都要带 Key 才能跑，结论全部空着：

- 快照里的 `turnover` 是不是和腾讯同一时刻的成交额一致（单位、口径、延迟）；
- `historical-batch` 在盘中是否包含当日未走完的一根；`date_ms` 是否是北京时间零点；
- 场外基金的 `thscode` 后缀写法（决定基金池数据能不能接）；
- 各接口对这个账号是否开通（`2004` 表示未授权）；
- 秒级限流和日限额的实际阈值。

补跑方法（Key 不会出现在终端、日志和仓库里）：

```bash
# 二选一提供 Key：环境变量，或写进用户级凭据文件（一行 HITHINK_FINANCE_API_KEY=...，chmod 600）
mkdir -p ~/.config/hithink-finance && chmod 700 ~/.config/hithink-finance
# 把 Key 写入 ~/.config/hithink-finance/credentials.env 后：
python3 scripts/verify_hithink_source.py --auth --save-fixtures tests/fixtures/hithink
```

脚本在带 Key 的模式下共发 8 个请求（含 2 个不需要 Key 的），覆盖五件事：代码后缀规则、ETF 快照对照腾讯、日线批量、交易日历、不存在的标的的错误码。`--save-fixtures` 会把响应体存成离线测试夹具（响应里若回显了 Key 就不存）。遇到 `4001` 立即停止并返回退出码 3，当天不要再跑。

NAS 上的连通性已经验证过，不需要再在容器里跑这个脚本（镜像里也不含 `scripts/` 目录）。M1 做完后，页面上会有「测试连接」按钮，用的是同一套逻辑。

### 1.3 对照本项目代码核实的前提（含 6 处纠正）

之前的分析里有几处想当然，核实后需要改：

| 原先的说法 | 核实结果 | 对计划的影响 |
|---|---|---|
| 「新鲜度检查」可以借鉴 | 项目已经有：`data_source_health._FRESHNESS_RULES` 按 7 个数据源报告「数据末点距今天几天」。对方多出来的是**拒绝在过期数据上继续算** | 只借鉴「闸门」这一半，不重做报告（§3.4） |
| 给文档加链接和锚点检查 | README 加 `docs/` 共 8 个 Markdown 文件，相对链接是 0 个 | 不做，没有收益。改成「README 引用的仓库路径必须存在」 |
| README 接口表 86 行里 1 行对不上 | 按「`X/*` 匹配 `X` 及其子路径」的规则重算，86 行全部对得上；缺口在反方向 | 契约测试的两个方向都要管，先把缺的 11 条补进 README（§3.3） |
| 线上 `code` 是字符串 | 今天录了原始响应，是数字 `2003` | 客户端仍按 `int` 归一（防御），但文档按事实写 |
| Agent 工具「有截断」 | 行数超 500 时只返回 `truncated: true`，没有任何说明；字符数超限时返回说明和前段预览。两种情况完整结果都丢了 | 两条路径都要落盘并给出路径（§3.5） |
| Agent 提示词需要加「数据缺失要说明」 | `backend/ai/discipline.py` 已有这条 | 只补缺的两句：主力净流入不可代填、不作收益承诺 |

另外确认可以直接沿用的东西：`xueqiu_source.py` 的公开接口形状（`available` / `cooldown` / `reset_state`）、密钥「页面填写、存 `system_config`、读取不回显」的现成模式（`ai_api_key`）、`httpx==0.27.0` 已在依赖里、量能基准取数已经排除当日（`_baseline` 里的 `d < quote_date`）。

## 2. 借鉴什么：一张表

| 模块 | 借的是什么 | 需要 Key | 规模 | 建议 |
|---|---|---|---|---|
| M1 数据源客户端 | 官方接口 + 对方的重试分类和限流纪律 | 启用需要 | 中 | 做，默认关闭 |
| M2 接入 ETF 量能 | 快照 + 批量日线，替换 24 个雪球匿名请求 | 启用需要 | 中 | 做，先影子模式 |
| M3 文档即契约 | 「文档改动进 CI」的做法 | 不需要 | 小 | 先做 |
| M4 数据质量 | 过期数据闸门 + 声明式质量检查 | 不需要 | 小到中 | 先做 |
| M5 Agent 结果纪律 | 大结果落盘 + 提示词里的证据规则 | 不需要 | 小 | 先做 |
| M6 基金池数据 | 净值、阶段涨幅、持仓、经理等官方接口 | 需要，且要看配额 | 大 | 后置，见 §3.6 |

明确不借的见 §3.7。

## 3. 模块设计

### 3.1 M1 同花顺数据源客户端

新文件 `backend/data_sources/hithink_source.py`，一个薄的 HTTP 客户端，不做业务计算。接口形状照 `xueqiu_source.py`。

```python
BASE = "https://fuyao.aicubes.cn"   # 不做成配置项：Key 只发往这一个域名
MIN_GAP = 0.25          # 相邻请求最小间隔，约 4 次/秒以内（对方 SDK 的默认值是 5 次/秒）
HTTP_TIMEOUT = 15.0
RETRY_5XX = 2           # 5xxx / 网络错误最多重试 2 次
FAIL_COOLDOWN = 600.0   # 重试用尽后的静默期，与雪球源一致
AUTH_COOLDOWN = 3600.0
MAX_DAILY_REQUESTS = 200   # 自己设的日上限，远低于任何可能的配额

def to_thscode(code: str) -> Optional[str]      # "510300"→"510300.SH"，"159915"→"159915.SZ"；别的前缀返回 None，不猜
def status(key: str) -> tuple[bool, str]        # (现在能不能用, 不能用的原因)，纯内存判断
def cooldown() -> tuple[float, str]             # 给健康面板用
async def get_etf_snapshot(key, codes) -> Optional[dict]     # {code: {price, pct, amount, volume, when}}，一次最多 100 只
async def get_etf_daily(key, codes, start, end) -> dict      # {code: [(日期, 全天成交额)]}，10 只一批
async def get_trading_days(key) -> Optional[list[date]]      # 固定窗口：近一年
def reset_state()
```

**成功与失败的判定。** 成功当且仅当 HTTP 200 且响应体 `code == 0`。其余按类别处理，核心原则是「调用方能修的错不重试」：

| 情况 | 怎么识别 | 动作 |
|---|---|---|
| 缺参、格式、范围、冲突（1001–1004） | `code` | 不重试、不冷却，立刻抛 `HithinkBadRequest`（是我方的 bug，进 error_logs） |
| 未认证、Key 无效、能力未授权（2001 / 2003 / 2004） | `code` | 不重试；冷却 1 小时；健康面板写明原因 |
| 标的不存在、类型不支持（3001 / 3004） | `code` | 不重试，按该标的缺失处理，交给降级链 |
| 数据未就绪（3002） | `code` | 不补零、不造数，按缺失处理，交给降级链 |
| 秒级限流（4001，`message` 含 `rate_limited`） | HTTP 429 + `code` | 冷却 30 秒（±20% 抖动）；之后最小间隔翻倍，封顶 2 秒 |
| 日限额（4001，`message` 含 `daily_limited`） | HTTP 429 + `message` | 熔断到次日北京时间 00:05，状态写进 KV，容器重启不清零 |
| 5xxx、非 JSON、超时 | HTTP 状态或解析失败 | 退避重试 2 次（1 秒、2 秒加抖动），用尽后冷却 600 秒并 `log_source_failure` |
| 重定向（3xx） | HTTP 状态 | 不跟随（Key 不能被带到别的主机），按 5xxx 处理 |

**不触发限流的几道保险**（对应「测试可以慢，但不要触发数据源限流」）：

- 请求全部串行，走一把 `asyncio.Lock`，相邻间隔至少 0.25 秒加 0–0.15 秒抖动；
- 任何 4xx 业务错误码都不重试；
- 进程内计数，一天超过 200 个请求就自己停（量能任务一天只要 6 个）；
- 日限额熔断持久化，重启后不会把同一份额度再撞一遍。

**Key 的存放。** 沿用 `ai_api_key` 的模式：在系统设置页填写，存 `system_config.hithink_api_key`，`GET /api/system/config` 只返回 `hithink_key_set`（是否已配置），不回显。`Settings.HITHINK_FINANCE_API_KEY` 作为只读的环境变量覆盖（配置为空时才用），**不改 `.env`**。保存新 Key 时清掉鉴权类冷却。任何日志和异常文本里只出现 `code` 和 `request_id`，不出现 Key。

**用到的接口和字段。**

| 接口 | 用到的字段 | 备注 |
|---|---|---|
| `GET /api/fund/market/snapshot?thscode=a,b` | `data.timestamp`（毫秒）、`item[].ticker / last_price / price_change_ratio_pct / volume / turnover` | 一次最多 100 只；未知或不支持的代码会被省略，不报错 |
| `GET /api/fund/market/historical-batch?thscodes=…&start=&end=` | `item[].thscode`、`item[].item[].date_ms / turnover` | 10 只一批；空组是 `{timestamp: null, item: []}`；价格为前复权，但成交额不受影响 |
| `GET /api/meta/tickers/search?q=&asset_type=&limit=` | `item[].thscode` | 只给「测试连接」和验证脚本用 |
| `GET /api/a-share/calendar/trading-days` | `item[].date`（`yyyyMMdd`） | 无参数，固定近一年；M6 阶段再接 |

**空值就是空值。** `turnover` 为 `null` 时这一行记「无成交额」，不按 0 处理，也不从别的字段推算。

**时间戳一律按北京时间解释。** `data.timestamp` 转成带时区的 `when`，供量能折算使用；`date_ms` 转成北京时间的日期。镜像里没有 tzdata，用项目现成的 `backend/utils/timezone.py`（固定 UTC+8）。

**登记到现有监控。**

- `data_source_health._collect_cooldowns` 加 `hithink.api`（冷却剩余时间、原因、日限额到几点）；
- `connectivity_service.TARGETS` 加 `fuyao.aicubes.cn`；
- 系统设置页加一张卡片「数据源 · 同花顺金融数据」：密码框、保存、测试连接；`POST /api/system/hithink-test` 只发 1 个请求（代码检索），返回 `{ok, code, latency_ms, request_id, message}`，服务端 10 秒冷却防连点，测试失败不触发 1 小时冷却（否则改对 Key 之后也重试不了）。

涉及文件：新增 `backend/data_sources/hithink_source.py`、`tests/test_hithink_source.py`；修改 `backend/config.py`、`backend/routers/system_config.py`、`backend/schemas/system_config.py`、`backend/services/data_source_health.py`、`backend/services/connectivity_service.py`、`frontend/src/pages/System.tsx`、`frontend/src/types/index.ts`、`README.md`。

### 3.2 M2 接入 ETF 量能

**加一个开关，三种状态。** `system_config.hithink_mode`：`off`（默认，一行逻辑都不变）、`shadow`（两条链都跑，发布旧链的结果，只记录差异）、`preferred`（同花顺排最前）。ETF 量能页面提供选择。

**`preferred` 下的链。**

```
行情：同花顺快照（1 个请求） → 腾讯 → 东财 → 雪球        （每一级只补上一级缺的代码，与现在一致）
日线：同花顺批量日线（10 只一批） → 东财日线 → 雪球日线 → 自存历史
```

请求预算（12 只清单）：

| 场景 | 现在（NAS 实测配置） | `preferred` 之后 |
|---|---|---|
| 一次运行 | 腾讯 1 + 雪球日线 12（东财日线在 NAS 上恒失败，首次多 1 个失败请求） | 同花顺 1 + 2 |
| 每个交易日（14:00 和 15:05 各一次） | 腾讯 2 + 雪球 24 | 同花顺 6，雪球 0 |

**几个必须处理的细节。**

- **快照的时间取上游的。** `_norm_row("hithink", …)` 用 `data.timestamp` 填 `when` 和 `date`。这样非交易时段拿到的上一交易日快照，会被 `build_snapshot` 现有的逻辑（`live = quote_date == sampled_date`）识别成全天数据，折算系数取 1.0，不会被误当成盘中。
- **当日那根 K 线不能进基准。** 现有的 `_baseline` 已经只取 `d < quote_date` 的日子，批量接口在盘中返回的当日未走完的一根会被自动排除。验证脚本会记录「盘中是否包含当日」，实现时据此补测试。
- **空组当缺失。** 批量接口里 `{timestamp: null, item: []}` 的代码交给下一级（东财、雪球、自存历史）。
- **来源要写明。** 卡片的「数据来源」行和页面的来源字段显示「同花顺」「同花顺日线」。
- **降级是自动的。** 没配 Key、冷却中、日限额熔断、`2004` 未授权，任何一种情况下 `hithink_source.status()` 返回不可用，链路和今天完全一样。

**`shadow` 模式与切换标准。** 旧链照常算并发布；另外取一次同花顺的快照和日线（多 3 个请求），把差异写进 KV `hithink_shadow_diffs`（保留 20 个交易日）：每个代码的成交额偏差、两个快照的时间差、日线最近 20 天逐日偏差。页面上一张折叠的小表显示最近几天的最大偏差。

从 `shadow` 切到 `preferred` 的标准事先写死：影子模式跑满 5 个交易日；快照逐代码偏差都在 3% 以内（相当于允许约半分钟以内的行情刷新差）；日线重叠的每一天偏差都在 0.5% 以内；没有出现过 `4001`。任何一条不满足就停下来查原因，不切换。

涉及文件：修改 `backend/services/etf_volume_service.py`（`fetch_quotes`、`fetch_daily`、`_norm_row`、`get_config` / `save_config`、`run_snapshot` 的影子分支）、`backend/routers/etf_volume.py`（返回影子对照）、`frontend/src/pages/EtfVolumePage.tsx`、`frontend/src/api/etfVolume.ts`、`README.md`；测试加在 `tests/test_etf_volume_service.py`。

### 3.3 M3 文档即契约

对方的做法是「文档改动进 CI」：文档里写的接口必须和实现一致，不一致测试就红。本项目最值得管的是 README 的接口表 —— 它被当作对外契约使用（「修复记录 2026-10-03 README 与代码全量对表」就是人工做了一遍）。

新测试 `tests/test_docs_contract.py`，全部离线，只读仓库文件：

| 规则 | 现状 | 说明 |
|---|---|---|
| README 接口表的每一行都对应真实路由 | 86 / 86 通过 | `[x]` 是可选段，`X/*` 匹配 `X` 及其子路径 |
| 每行写的方法都真实存在 | 待实现时核对 | 例如写了 `GET/POST`，两条路由都要有 |
| 每条真实路由要么在表里，要么在测试顶部的豁免清单里 | 11 条不在表里 | 新增接口不写文档就红；豁免必须写原因 |
| README 里反引号引用的仓库路径必须存在 | 42 / 42 通过 | `stats.percentile_rank_inclusive` 这种「模块.函数」写法按去掉了后缀的 `.py` 文件算 |
| README 里的 JSON 代码块必须能解析 | 1 / 1 通过 | 用户会照着复制 |

开发时第一步是把缺的 11 条补进 README，让豁免清单从空的开始：

```
GET    /api/analysis/count          GET    /api/analysis/export        POST   /api/analysis/import
PUT    /api/factors/{id}            DELETE /api/factors/{id}
PUT    /api/push-channels/{id}      DELETE /api/push-channels/{id}    POST   /api/push-channels/{id}/test
PUT    /api/schedules/{id}          DELETE /api/schedules/{id}
GET    /api/system/ai-credential-status
GET    /api/system/error-logs/count GET    /api/system/error-logs/download
GET    /api/system/market-temperature
```

规模很小，但从此「加接口忘写文档」在提交前就会被发现。

### 3.4 M4 数据质量

对方有两样东西：`checks/freshness.py`（数据落后太多就拒绝继续增量更新）和 `checks/quality.py`（声明式的检查清单）。本项目已有新鲜度的**报告**（`_FRESHNESS_RULES`），缺的是**闸门**和**值级检查**。

**(a) 未走完的 K 线不能当全天值入库。** `update_history` 现在把日线返回里的每一根都存成 `full`，不看采样时间。盘中运行的日线接口通常会带上当日还没走完的一根（现有代码算基准时也特意把它排除了）；只要它出现在返回里，就会被存成当天的全天成交额，只走了约四分之三。目前平时看不出来，是因为 15:05 那次运行会用完整的值覆盖它；但如果当天 15:05 那次失败、次日又恰好取不到这只的日线，这个偏低的值就会进基准（偏低约 23%，摊到 10–20 天的基准上影响 1%–2%）。修法：15:00 之前拿到的、日期等于采样日的 K 线不入库。现有的测试只覆盖了「当日 K 线不进基准」，这条要补测试。

**(b) 基准过期要标出来，而不是悄悄算。** `_baseline` 只要求凑够 10 天，不看最近一根是哪天的。日线源停摆两周后，倍数照样算得出来，只是基准整体偏旧。改法：`_baseline` 同时返回基准末点日期和「末点到最后一个交易日之间缺了几个交易日」；缺 1 天以上时，卡片和页面在倍数后面注明「基准截至 12-05，缺 3 个交易日」。保留数字并标注，不拒绝计算（带标注的数字比没有数字有用）。同时把 `etf_volume_history` 加进 `_FRESHNESS_RULES`（阈值 5 天）。

**(c) 声明式的值级检查。** 新文件 `backend/services/data_quality.py`：

```python
CHECKS = [
    Check("etf_volume.full_positive", "error", "全天成交额必须大于 0"),
    Check("etf_volume.a14_le_full",   "error", "14 点成交额不能大于当天全天成交额"),
    Check("etf_volume.outlier",       "warn",  "全天成交额超过自身中位数 50 倍或不足 1/50（单位错或脏数据）"),
    Check("etf_volume.day_shape",     "info",  "14 点成交额占全天的比例不在 55%~95%：尾盘集中放量"),
    Check("nav.series",               "error", "净值序列日期严格递增、无重复、净值大于 0"),
]
def run_checks(history, net_worth_trend) -> list[dict]     # [{check, severity, scope, detail}]
```

阈值来自 NAS 上的真实数据：正常日子里 14 点成交额占全天的 70%–89%；12-17、12-18 的 510300 是 30% 和 19%，对应的正是尾盘的集中放量。真正的 4 倍放量（12-18）不会触发 `outlier`，单位错 100 倍会触发。

结果进两处：`collect_health()` 多一个 `quality` 字段；ETF 量能页面在有 `error` 级问题时显示一条提示。

涉及文件：修改 `backend/services/etf_volume_service.py`、`backend/services/data_source_health.py`、`frontend/src/pages/EtfVolumePage.tsx`；新增 `backend/services/data_quality.py`、`tests/test_data_quality.py`。

### 3.5 M5 Agent 结果纪律

**大结果落盘。** `backend/ai_tools/registry.py` 的 `execute_tool` 有两条截断路径：行数超过 500（只标 `truncated`，没有说明）和序列化超过 12000 字符（返回说明和前段预览）。两种情况下完整结果都丢了，模型只能「缩小范围重试」。改法：截断时把完整结果写到 `data/agent_tool_exports/<工具名>_<时间>.json`，最多保留 100 个文件；返回里加 `saved_path`、`rows_total`，行数截断那条路径补上说明「已返回前 500 行，全量在 …」。放 `data/` 是因为容器只有这个目录是持久化的，换容器不丢。工具结果里只有行情、净值、分析这类只读数据，不含密钥。

**提示词补两句证据规则。** `backend/ai/discipline.py` 已有「数据缺失要显式说明」。缺的是：

- 成交量、成交额、换手率、热度、席位净买入都不是「主力净流入」；没有这个字段的数据源就写「未获取」，不得用相近指标代填或按比例折算（周报那次「全市场主力净流入虚高近 10 倍」就是这类错误）；
- 只给条件判断和依据，不作收益承诺。

两条各配一个测试：前一句在提示词里存在；工具结果被截断时文件确实落盘、路径确实返回。

### 3.6 M6 基金池数据（后置）

场外基金的数据现在走 akshare（东财、蛋卷），免费且工作正常。官方接口的价值是**多一个降级源和交叉校验**，不是替换。它要等两件事：Key 到位并验证过场外基金的 `thscode` 写法；配额清楚。对应关系：

| 现在用的 akshare 函数（调用处） | 官方接口 | 用途 |
|---|---|---|
| `fund_open_fund_info_em`（`ai_tools/data_tools.py`） | `GET /api/fund/performance/nav` | 净值序列；带复权净值，可交叉校验自建的复权净值 |
| `fund_open_fund_rank_em`（`akshare_adapter.py`） | `GET /api/fund/performance/returns`（20 只一批） | 阶段涨幅；不用再拉两万行的全量榜 |
| `fund_fee_em`（`ai_tools/data_tools.py`） | `GET /api/fund/profile/detail` 的 `rate_info` | 费率 |
| `fund_portfolio_hold_em`（`fund_holding_service.py`） | `GET /api/fund/portfolio/holdings` | 持仓 |
| `fund_manager_em`（`fund_manager_service.py`） | `GET /api/fund/managers/*` | 经理（要先从 `profile/detail` 拿经理标识） |
| `stock_sse_deal_daily`、`stock_szse_summary`（周报、`market_service.py`） | `GET /api/a-share-index/prices/snapshot` | 两市成交额，1 个请求替 2 个源 |
| `fund_individual_basic_info_xq`（`fund_tag_service.py`） | 无对应 | 标签保持现状 |

这一阶段不在本计划的开发范围内，只在这里留档。

### 3.7 明确不借鉴的

| 对方的东西 | 不借的原因 |
|---|---|
| Market Dumps（全市场 10 年日 K，约 945 万行 Parquet） | 需要引入 Parquet 读取依赖；本项目的需求是 12 只 ETF × 25 天 |
| MCP 服务、CLI、OAuth 登录 | 本项目是后端直接调 REST，用不上 |
| 本地行情库 marketdb | 没有对应需求 |
| 分钟 K、逐笔、Level-2 | 对方也未公开 |
| 端内专用的数据：宽基 ETF 申购净流入、个股和指数资金流向、成交额预测 | API Key 调不到，文档里明确是客户端专用 |
| 港股、美股行情 | 不在本项目范围 |

## 4. 开发计划（确认后执行）

| 阶段 | 内容 | 需要 Key | 规模 |
|---|---|---|---|
| A1 | M3 文档即契约：补 README 11 行，加契约测试 | 不需要 | 小 |
| A2 | M4 数据质量：完整 K 线规则、基准过期标注、值级检查、健康面板 | 不需要 | 小到中 |
| A3 | M5 Agent 结果纪律：截断落盘、提示词两句 | 不需要 | 小 |
| B | M1 客户端、Key 配置与「测试连接」、健康登记（默认 `off`） | 开发和测试不需要，启用需要 | 中 |
| C0 | 跑 `verify_hithink_source.py --auth`，录制夹具 | 需要 | 小 |
| C1 | M2 影子模式接入，观察 5 个交易日，达标后切 `preferred` | 需要 | 中，含观察期 |
| D | M6 基金池数据 | 需要，且配额明确 | 大，另行计划 |

建议顺序：A1、A2、A3 各自独立成一次提交，先做（都不等 Key）；B 可以紧接着做，做完默认关闭、不影响任何现有行为；Key 到位后跑 C0，通过后进 C1。每个阶段完成后更新 README 和 `docs/CHANGELOG.md`，全量离线测试在两个时区各跑一遍后提交推送。

各阶段的验收标准：

- **A1**：契约测试通过；豁免清单为空；故意删掉 README 一行或改错一个方法名，测试变红。
- **A2**：14:00 采样的当日 K 线不进历史；基准缺交易日时卡片有标注；用 NAS 真实历史的形状构造的用例里，12-18 的 510300 触发 `day_shape`，其余日子不触发任何检查。
- **A3**：501 行的工具结果落盘且返回路径；未截断时不产生文件；超过 100 个文件时最旧的被清掉；提示词包含新增的两句。
- **B**：没有 Key 时所有新接口返回「未配置」，量能结果与改动前逐字节一致；夹具驱动下 2003、4001 两种限流、3002、5xx 重试、非 JSON 各走对分支；Key 不出现在任何日志和异常文本里。
- **C0**：脚本全部通过，或有不符项但已逐条定性（接口问题还是文档问题）。
- **C1**：影子对照满足 §3.2 的切换标准后切换；切换后一周内健康面板没有 `hithink.api` 的冷却或熔断记录，推送卡片内容与影子期一致。

## 5. 测试策略

**全部离线，零真实上游请求。** `tests/conftest.py` 的禁网闸会抓住任何漏网的请求。夹具有三个来源：

1. 对方接口文档里的 JSON 示例（快照、批量日线、交易日历、代码检索）；
2. 已经录好的两份真实错误响应（`tests/fixtures/hithink_noauth_snapshot.json`、`hithink_badauth_snapshot.json`）；
3. 拿到 Key 后由 `--save-fixtures` 录制的真实成功响应。

每个时区各跑一遍（本机时区和 `TZ=UTC`），CI 上是 UTC。镜像里没有 tzdata，所以所有日期换算都走 `backend/utils/timezone.py`，测试里用固定的时间戳断言，不依赖当前时间。

各模块的离线用例：

| 模块 | 用例 |
|---|---|
| M1 | 信封判定（`0` 成功；HTTP 200 但 `code≠0` 是失败）；1xxx / 2xxx / 3xxx 不重试；5xxx 重试 2 次后冷却，冷却期内不再出网；`rate_limited` 冷却且间隔翻倍；`daily_limited` 熔断到次日（两个时区结果相同）且重启后保持；非 JSON、超时、3xx 的处理；解析（`turnover` 为 `null` 记缺失、未知代码被省略、空组、`timestamp` 为 `null`）；`to_thscode` 对未知前缀返回 `None`；Key 从配置或环境变量来、改 Key 清冷却；Key 不进日志 |
| M2 | `off` 时行为逐字节不变；`preferred` 下同花顺成功则腾讯、东财、雪球零调用；部分代码缺失时下一级只补缺的；冷却、熔断、`2004` 时自动落回旧链；当日 K 线不进基准；快照时间取上游（上一交易日的快照按全天处理）；12 只清单恰好 1 + 2 个请求；`shadow` 发布旧链结果且差异写入 KV；卡片来源行 |
| M3 | README 行到路由的归一化规则（可选段、通配、路径参数）；反向覆盖与豁免清单；方法集合；路径存在性；JSON 可解析 |
| M4 | 15:00 前后的入库规则；基准末点与缺口天数（跨周末、跨长假）；五项检查各自的正反例；按 NAS 真实数据形状构造的一组用例 |
| M5 | 两条截断路径的落盘与返回字段；保留上限；提示词句子存在 |

验证脚本自己的判断逻辑已有 21 个离线自测（`tests/test_verify_hithink_script.py`）：用录下来的真实响应和假的传输层把整条路径走一遍，包括「限流后上锁不再发请求」「响应里回显 Key 时不落盘、不打印」。

**离线测试证明不了线上可用。** 线上部分的验证关卡是：

- **G1** 开发机跑 `verify_hithink_source.py --auth`，全部通过或逐条定性；
- **G2** NAS 页面上「测试连接」返回成功，延迟和 `request_id` 正常显示；
- **G3** 影子模式跑满 5 个交易日，对照结果满足切换标准；
- **G4** 切换后一周，健康面板无异常，推送卡片正常。

## 6. 上线、观察与回滚

- A1–A3 是纯内部改动，随常规流程重建后端镜像部署（A1 不涉及镜像）。
- B 和 C1 都需要重建后端和前端镜像（有页面改动）。沿用现有的原地替换流程：先给现镜像打回滚标签，再构建、自检、替换。
- 上线顺序受控：B 部署后 `hithink_mode` 仍是 `off`；C0 通过后由页面切到 `shadow`；观察达标后切 `preferred`。
- 回滚有三层，从轻到重：页面把 `hithink_mode` 切回 `off`（立即生效，链路回到今天的样子）；系统设置里清掉 Key；容器回滚到回滚标签镜像。所有旧数据源都保留，任何一层回滚都不丢功能。

## 7. 边界与风险

**边界。**

- 不注册账号、不代为登录；Key 只由本人通过页面填写或放进用户级凭据文件。
- 不改 `.env`；不动 `data/fund_quant.db` 的表结构（只新增 `system_config` 的两个配置键和两个缓存键）；不影响 NAS 上的其他容器。
- 不替换基金池数据链；不引入 Parquet、DuckDB 等新依赖。
- 测试不碰真实接口；线上验证只用 §5 的 G1–G4，全部是手工触发、数量固定的少量请求。

**风险与应对。**

| 风险 | 应对 |
|---|---|
| 配额未知，可能比预想的小 | 范围只放 ETF 量能（一天 6 个请求）；自设日上限 200；日限额熔断并持久化；熔断后自动落回旧链 |
| 账号对基金行情接口未授权（`2004`） | 自动落回旧链；健康面板和「测试连接」直接显示原因 |
| 文档与线上行为不一致（已发现一处） | 客户端同时看 HTTP 状态和响应体；验证脚本先跑；夹具用真实响应而不是手写 |
| 快照有延迟，和腾讯对不上 | 影子模式先对照 5 个交易日；快照时间取上游的 `timestamp`，不用本机时间 |
| 触发对方限流或封禁 | 串行、间隔 0.25 秒起、4xx 不重试、秒级限流后降速；验证脚本遇 `4001` 立即停 |
| 14 点采样看不到尾盘放量（12-18 的例子） | 已有 15:05 的收盘任务补上全天口径；`day_shape` 检查会把这类日子标出来 |
