# AI Fund Assistant — 基金量化交易系统

> FastAPI + React 基金量化分析平台。11 因子配置体系（加权总评 ±8.5）、双层评分、场外申购可执行性约束、Web 管理、流式 SSE 推送、自动化信号推送、数据源连通性检测、AI 多模型配置、信号回测评分、投资复盘与基金 PK。

---

## 系统架构

```
AI_Fund_Assistant/
├── backend/                    # FastAPI 异步后端
│   ├── main.py                 # 应用入口 + 生命周期管理 + 路由挂载
│   ├── config.py               # .env → Settings
│   ├── database.py             # SQLAlchemy 异步引擎 + 迁移
│   ├── models/                 # ORM 模型
│   ├── schemas/                # Pydantic Schema
│   ├── routers/                # API 路由（13 个模块：基金/因子/分析/回测/AI对话/AI Agent/Skills/持仓/推送/调度/报告/系统配置/调休）
│   ├── services/               # 业务逻辑层（连通性检测、缓存、变更检测、复盘、基金PK、ETF扫描、概念映射、市场环境、错误日志等）
│   ├── engines/                # 因子引擎 + 评分引擎 + 质量过滤 + 报告引擎 + 影子口径层
│   │   ├── factor_engine.py    # 17 个因子计算函数（默认 11 + 可扩展 6）+ 信号规则 + 截面标准化（data_valid 剔除数据不足基金）
│   │   ├── quality_filter.py   # 第零层质量过滤（前置否决/因子修正/偏置/动态阈值/场外申购约束）
│   │   ├── scoring_engine.py   # 加权评分 + 信号判定
│   │   └── report_engine.py    # 报告生成（Markdown / HTML）
│   ├── data_sources/           # 多数据源适配器（AKShare/JoinQuant）
│   ├── llm/                    # AI 大模型接入（DeepSeek/智谱GLM/通义千问/OpenAI）
│   ├── ai/                     # Agent 内核（ReAct 工具调用循环、因子诊断统计、调仓引擎）
│   ├── ai_tools/               # Agent 只读工具注册表（15 个内置工具）
│   ├── patch/                  # 东方财富反爬虫补丁
│   ├── push/                   # 推送机器人（飞书等）
│   ├── scheduler/              # 定时任务调度（APScheduler）
│   └── utils/                  # 通用工具（并发控制：线程池隔离 + 超时保护 + 信号量限流）
├── frontend/                   # React + TypeScript + MUI + Tailwind
│   ├── src/pages/              # 16 个管理页面（含信号回测、ETF 扫描、投资复盘、基金详情、我的持仓、AI 工作台）
│   ├── src/components/         # 图表组件（ECharts）、AI 对话、信号指示器等
│   ├── src/api/                # API 客户端
│   ├── src/hooks/              # 自定义 Hooks（当前只有 AI 对话 useAIChat；分析走 src/api + 页面内逻辑）
│   └── nginx.conf              # Nginx（API 反向代理 + SPA）
├── android/                    # Android 原生客户端（Kotlin/Compose，独立构建，不参与 Docker 部署；服务器地址在 App 内配置）
├── tests/                      # pytest 用例（39 个文件；conftest 默认屏蔽重接口数据源，零真实上游请求）
├── docs/                       # CHANGELOG / 量化裁定 / 审查报告 / 架构图
├── docker-compose.yml          # 生产部署（backend + frontend 两个服务）
├── docker-compose.dev.yml      # 开发模式（源码挂载 + --reload + DEBUG）
├── docker-compose.qnap.yml     # QNAP Container Station：拉 GHCR 现成镜像，绝对路径挂载
├── deploy.sh                   # 一键部署脚本（预置 data/ 与 fund_name_cache.json + 等健康检查）
├── .env.example
└── backend/requirements.txt
```

---

## 核心功能

- **11 因子配置体系**：短期/中期动量、波动率倒数、回撤修复度、收益风险比、动量加速度、趋势一致性、MACD 信号（自研 7 + MACD）+ 大盘估值分位、市场情绪、资金面（市场环境 3，共享 MarketRegimeService 快照）；扩展因子（净值价格百分位/股债性价比 FED/6 个月动量/信息比率/最大回撤/规模稳定性 6 个）可在因子管理页启用
- **-1~+1 因子评分**：信号规则映射 + 滚动百分位 / 截面 Z-score 标准化，加权总评 -8.5~+8.5（钳位 = active 因子总权重 8.3）。两点必须知道口径：① **加权总评是「池内相对分」**（6 个截面 z 因子权重合计 5.2/8.3，当日池内均值 0），跨日/跨池不可直接比较，各展示面（仪表盘、历史报告、飞书推送、AI 简报与 Skill、Agent 工具）统一由 `scoring_engine.score_caliber_note(pool_size)` 标注当日参与标准化的只数，`pool_size` 随结果落 `analysis_results`（旧行 NULL → 文案明说"样本数未记录"），`<20` 追加"池子偏薄"；② **只有 7 个计算函数真的读 `signal_rules`**（默认 11 因子里是 `drawdown_recovery` + 3 个 market 因子；扩展因子里是 `price_percentile` / `fed_model` / `momentum_6m`），其余 10 个因子的得分由计算函数（截面因子再经 z 分档）直接给出，`/api/factors` 以 `signal_rules_effective` 透出，因子页对无效因子打「规则不适用」chip、库里遗留的规则数组在启动时由幂等迁移清空
- **可调评分阈值**：前端 Web UI 五档对称阈值（强烈加仓 → 强烈减仓，末档 catch-all -8.5；正式路径信号由第零层动态阈值决策，五档仅旧计算路径生效）
- **多数据源链**：AKShare → JoinQuant（聚宽），自动降级恢复
- **Web 管理界面**：仪表盘（含市场概况、资金流、板块排行）、基金池、基金详情、因子管理、推送配置、报告配置、调度计划、评分配置、质量过滤配置、历史报告、信号回测、投资复盘、ETF 扫描、我的持仓、AI 工作台、系统设置（共 16 个页面）
- **基金详情模块**：阶段涨幅排序展示、季度持仓明细（可展开）、基金经理信息，含调仓 diff 和经理变更标注
- **一键批量导入**：自动识别 ETF/场外类型，自动从天天基金抓取相关主题标签
- **数据导出/导入**：支持历史报告导出备份（JSON 格式，含全部因子评分及信号）与恢复导入；基金池支持 JSON 格式一键导出，便于数据迁移与备份
- **"先展示缓存，手动/定时触发刷新"模式**：仪表盘行情数据、基金阶段涨幅均持久化缓存到数据库，页面加载直接展示缓存数据 + 时间戳；数据仅在手动手动刷新或定时推送任务触发时更新，推送后自动同步仪表盘缓存
- **定时分析**：交易日自动执行 + 手动触发
- **流式分析**：手动触发时分块处理基金数据，SSE 逐块推送结果至仪表盘，实时展示进度与中间结果
- **投资复盘**：选区间一键复盘——组合等权收益 vs **含息基准（沪深300 价格指数 + 可配股息率）**、逐只基金涨跌/评分变化/信号（始→末）、区间首日信号**同向率双口径**（绝对口径 buy 涨/sell 跌，量的是市场 beta；超额口径 = 跑赢/跑输基准，才量得出选基能力），生成 Markdown 报告并支持一键 AI 解读
- **多渠道推送**：飞书机器人富文本卡片推送（含市场全景概览 + 逐只基金分析），推送内容严格跟随报告配置项过滤，未启用的报告项不会推送
- **AI 多模型配置**：支持 DeepSeek、智谱 GLM、通义千问、OpenAI 四种模型，系统设置页可视化配置供应商/API Key/Base URL，并支持**模型 ID 覆盖**（如 glm-4-plus / qwen-max / deepseek-reasoner，留空用预设默认）
- **AI Skills 分析技能**：可导入的提示词扩展包，前端一键启停/删除；对话时按序注入系统提示词，支持 `{{fund_pool}}`（基金池+最新分析）/ `{{market_regime}}`（市场环境）/ `{{fund:<id>}}`（单基金详情）三个数据占位符自动渲染；填写 `tool_spec`（JSON）可将 Skill 注册为 Agent 可按需调用的工具 `skill_<id>`，详见下方「AI Skills」章节
- **AI 分析 Agent（/ai-workbench 工作台）**：基于工具调用（ReAct）的多轮分析智能体，只读查询真实数据（15 内置工具：最新信号/基金池/持仓/因子统计/回测/市场环境/场外申购状态等），统计口径全部由 Python 引擎产出、AI 仅负责解读；SSE 流式推送思考轮次/工具调用/结果/增量文本，前端可视化时间线。内置三个一键任务：**因子诊断**（RankIC/胜率/whipsaw 解读因子与策略效果；诊断**没有独立前端表**，结果就是 Agent 输出的 Markdown 表，口径行随表一起给出）、**调仓分析**（基于真实持仓或基金池等权近似，产出卖出/买入/观察/加仓四清单 + 组合约束与换仓代价）、**今日简报**（信号概况+调仓摘要+市场环境生成每日行动 Markdown 简报）
- **因子诊断的 IC 统计口径（Q12）**：T+h 前瞻收益若逐日取样，相邻样本重叠 h−1 天、RankIC 序列自相关，`IR=mean/std` 会被放大 ≈√h（horizon=20 约 4.5 倍）。因此 `backend/ai/factor_audit.py` 默认**每 h 个有效交易日取一个非重叠样本**（`audit(overlapping_ic=True)` 可回退旧口径并在报表里明写"逐日重叠周期"），同时给出 `days`（独立周期数）与 `n_days_valid`（重叠口径原始长度）、`rank_ic_ir_annualized = IR × √(252/h)`、双侧 Student-t p（正则化不完全贝塔函数），并对同窗口全因子做 **Benjamini–Hochberg** 校正落 `rank_ic_q_bh` / `significant`；独立周期 <8 只出过程量、caveat 明写"不要据此调整因子权重"，IC 零方差时 IR/p/q/significant 一律 `None` 而非"✓"。**全部在已落库样本上做纯 Python 统计，零上游请求**
- **我的持仓（/positions）**：手动建仓/编辑/删除（含**首次买入日期**：持有期/阶梯赎回费约束的唯一输入，可补录历史、可清除回"未知"，未来日期拒收），或一键导入支付宝/天天基金 CSV（表头别名自动识别、带引号千分位金额、`2026/9/3`「2026年9月3日」式日期宽松解析、池外代码逐行跳过提示）；未录入持仓时调仓分析自动降级为「基金池等权近似」口径并标注
- **AI 每日简报调度**：调度计划新增 `ai_daily_brief` 任务类型——不跑全量分析（复用最新落库结果，防连打行情源），由 Agent 生成简报后推送飞书；生成或推送失败全程静默（仅记 error_logs），不触发调度重试
- **信号回测**：历史信号与基金净值按日期对齐（非交易日信号前向对齐下一交易日），next-bar 执行 + 几何复利模拟仓位策略累计收益，信号有效性评分（买入看 N 日上涨/卖出看 N 日下跌），ECharts 双轴图表+评分明细表格
- **基金 PK**：投资复盘页「基金 PK」Tab——选 2~10 只基金对比双窗口（近 N 年/成立以来）年化收益、最大回撤、夏普，**基准归因 Beta/Alpha(年化)/信息比率**（区分真选股能力与纯 Beta；基准侧含股息，否则 Alpha 被系统性高估约一个股息率），规模变化倍数与机构占比（季报，识别份额膨胀与申赎敏感），无风险利率 2% 口径；支持一键 AI 解读
- **收益口径统一（Q11）**：`backend/services/caliber_service.py` 是复盘 / 基金 PK / 建议回填**唯一**的口径源 —— 场外净值走**分红复权**（复用因子链的 `build_forward_adjusted_nav`，除息日不再被记成一天真实下跌）、基准走**价格指数 + 股息率常数**（默认 2.7%/年，按区间交易日累乘前缀因子折算，任意窗口比值自动等价于"区间天数 × 单日股息"）。两个键即两条回滚路径：`review_nav_adjusted=0` 回裸单位净值、`benchmark_dividend_yield_pct=0` 回纯价格指数；**股息是常数、复权只在已取回的序列上做变换，上游预算 0 新增请求**。含"区间收益/年化/超额"的报告头部统一固定三行口径（净值口径 / 基准口径 / 计息口径），由后端生成随 `report.caliber.lines` 返回，前端与 AI 每日简报都照抄同一份，不再各自硬编码
- **自动全量回测**：开关控制每周日 00:00（Asia/Shanghai）自动对全部活跃基金跑一遍信号回测；周末低峰逐只随机间隔（默认 20~60s 可调）防数据源封禁，60 只基金约 30~60 分钟（12 小时兜底上限）；结果逐基金落库覆盖并标注完成时间，信号回测首页批量展示，支持手动立即触发
- **东方财富反爬虫补丁**：NID 授权令牌 + User-Agent 轮换 + 请求频率控制 + 全局默认请求超时（20s，防止死连接无限挂起耗尽线程池导致仪表盘数据更新 TimeoutError）
- **市场数据缓存**：5 分钟 TTL 缓存，大幅提升仪表盘加载速度
- **数据源连通性检测**：一键测试东方财富系列域名 + AI API 可达性，SSRF 防护，结果含延迟与状态汇总
- **AI 开关可控**：顶栏 AI 开关一键启停，配置持久化至数据库
- **场外交易提示、高低估区间与申购可执行性约束**：场外基金提示申购/赎回可执行性（暂停申购/限大额/封闭期/暂停赎回自动阻断对应操作提示）与申购费率；且**暂停申购/封闭期会在信号层将买入降级为观望**（第零层质量过滤开关 `otc_pause_veto_buy`，默认开，卖出信号不受影响）；跟踪指数（沪深300/中证500/上证50/中证1000/中证800）自动叠加**高低估区间提示**（该指数 PE 在乐咕月频全历史序列里的分位：<30% 低估——定投加码，>70% 高估——减投/止盈；卡片与提示都带样本月点数，中证1000 只有 145 点、上证50 有 262 点，置信度不同；中证800 2026-11-15 增补——乐咕有数据、温度计同源，基准含"中证800×N%"的主动基金即刻映射，池内提示覆盖 10 → 14 只；取数失败与温度计同样落错误日志 `valuation.leigu`——数据停更时错误铃铛能直接看到是哪个源断了，而不是只能看到旧数字）；盘中估值偏离 ≥1% 时给 15:00 择时提示（未知价原则：15 点前按当日净值成交）；仪表盘新增指数高低估卡片
- **市场温度计（中证800，只作行动参考）**：`backend/services/market_temperature_service.py` 从乐咕取中证800 的 **PE + PB 月频全序列（238 点，2007-01 起）**，温度 = (PE 分位 + PB 分位)/2，**主口径为滚动 10 年分位**（同一份数据用扩展窗口当下是 41.0°，与主口径差 11.5° —— 窗口是这套数字最大的不确定性来源，所以卡片把参照值一并给出并标注不可跨口径比）；输出参考权益仓位（100−温度）、五档行动文案、与上一月末点的环比及 5°/10° 调仓迟滞。**上游成本 = 2 个请求**（PE 表自带点位列，无需额外取行情），类级缓存 1h + 失败冷却 120s，与指数估值共用乐咕限流预算。展示位两处：仪表盘「市场温度计」卡片 + 飞书「市场环境」区块一行（推送项 `market_temperature`，报告配置页可关）。**明确不进生产信号**：卡片同时显示「分档 → 其后 12 个月指数收益」的历史证据（用同一次取数现算，同时给重叠 n 与独立 n 两栏），全期非重叠独立观测只有 14 个、分档后每档个位数 —— 方向性成立但样本撑不起自动买卖；也不参与 `quality_filter` 的阈值折算，数字与推导见「市场温度计的历史回放口径」一节
- **美股择时风险面板（标普500 + 纳斯达克100，给"本月动作"但不给仓位比例）**：`backend/services/us_market_timing_service.py` 取新浪 `.INX`/`.NDX` 美元价日线全历史 + CBOE VIX 官方 CSV，自己按 YYYY-MM 聚成**月末点**（不用 pandas `resample`——pandas 只是 akshare 的传递依赖、requirements 未 pin），趋势 = 末点收盘 vs **MA12**（MA18 只作对照），综合状态五档（趋势完好 / 主线上破位 / 趋势全面破位 / 两指数分化 / 样本不足）；**每档配一条「本月动作」**（载荷 `action`：做什么 / 恢复条件 / 别做什么），动作只控制**月频节奏**不给权益比例 —— `all_ok` = 本月不需要动作（也别因"趋势完好"临时加码），`main_break` = 暂停新增买入、**存量一份不卖**（不动存量就避开 <365 天 0.5% 赎回费档，也不吃 `ndx` −0.97pp/年 的负技巧），`both_break` = 停买 + 进入减仓评估窗口（**减多少由回撤承受力定，面板不给数字**；真要减先减持有满 1 年的份额，0.25% 而非 0.5%），`split` = 分敞口各自动（持纳指看纳指100，不许取平均或挑好看的），`warmup` = 明确不出行动参考；`next_check` 钉住"下一决策点 = 下一个月末收盘后"，月内盘中跌破/站回 MA12 都不作为动作依据。破位档的动作文案必须同屏假保护案例（2018-Q4 择时档比持有害 4.8pp）—— 只报保护不报少赚就是在推销择时；VIX 分四位（低位 ≤15 / 正常 / 偏高 ≤30 / 恐慌 >30）并带方向（±0.5 抖动带，防月末噪声）。**上游成本 = 3 个请求**（新浪 2 + CBOE 1），类级缓存 1h + 失败冷却 120s，命中缓存 0 请求；**VIX 单独 try**：它是境外源，失败只把面板标成 `vix_available=false` 降级为"只报趋势"，不进冷却、不带走趋势层。展示位两处：仪表盘**「美股市场」**卡片（卡顶就是「本月动作」横幅，状态色区分：绿=不用动 / 橙=停买 / 红=减仓评估 / 灰=无结论；与「A 股市场」分区，两块都是市场层参考）+ 飞书「市场环境」区块一行（`- 美股择时：<状态> → **<本月动作>** ｜ …`，推送项 `us_market_timing`，报告配置页可关；**趋势完好时不播代价，破位或加仓触发时必须播**）。**为什么没有仓位数字**：2026-10-11 预注册判据回放（人民币口径 + 本仓真实场外申赎费 + 减仓现金按 1.5% 计息）判外部模板的三档矩阵（100/75/50）**不过** —— 相对"静态同权重"基线的超额只有标普 +0.11pp/年（噪声级）、纳指100 −1.25pp/年；破位的价值只在风险端（回撤 −55.8%→−42.0%、−25.6%→−18.6%），代价是年化少赚 0.5~3 个点。判据否掉的是"仓位该到哪个数"，没否掉"破位当月先停买"，所以留动作、去比例。唯一有统计底气的进攻动作是 `VIX>30 且已回落` 的逆向加仓提示（后 1 月 +2.64%/胜率 80%，但 22 年仅 n=5 ⇒ 卡片与推送都标"假设级"，仍上行那格含 −16.7% 的接刀月所以不点亮），触发时它会拼进动作正文，避免"横幅说停买、VIX 格子说可补"的自相矛盾。全部数字、复现脚本与判据见「美股择时风险面板的历史回放口径」一节与 `docs/US_TIMING_REPLAY_2026-10.md`
- **场内 ETF 交易提示**：基金池内 ETF 的 buy/sell 信号叠加场内执行提示——溢价追高警示（价格 > IOPV 1%）、折价低成本窗口、流动性不足阻断（日成交额 < 1000 万）、放量流出预警（量比 > 2 且主力净流出）、放量流入确认；数据来自全市场 ETF 快照，零新增请求
- **潜力 ETF 扫描**：/etf-scan 页面单次请求扫全市场 ~1600 只 ETF，三榜单（量价齐升/资金流入 Top20/换手异动），与基金池交叉标注「已持有」，一键加池；场外基金无盘中量价数据不适用。**空结果三态可分辨**（2026-10-17）：开关关闭→橙色「到 系统设置 → 功能开关 打开」且不出表格；快照不可用→红色错误带**实际熔断源与剩余秒数**；快照到手但全是无字段降级行→黄色说明「收到 N 行、其中 M 行缺场内量价字段被跳过」；只有真正参与排名却未命中阈值才显示「当前 N 只参与排名，无一命中该榜量价阈值」
- **错误日志与告警**：系统功能报错自动记录（限流/超时/网络/数据缺失分类，60s 节流去重；保留期 30 天且上限 2000 条，写入时自动清理超期记录）；**数据源被限流是最关键分类**，记录触发模块与接口（如 `akshare.stock_zh_a_spot_em`、`realtime.eastmoney`、`patch.nid_auth`），用于排查哪个模块触发限制。前端右上角铃铛实时告警（60s 轮询未读徽标，点击看最近 10 条）；系统设置页支持分类筛选、**下载日志文件**与清空
- **提示功能开关**：系统设置页两个独立开关——「场内提示与扫描」「场外提示与高低估」，关闭后对应模块不再生成提示且**不发起其数据源请求**（省资源），立即生效
- **主动基金高低估近似映射**：基准为宽基组合的主动基金，取基准中占比最高的支持指数近似映射（≥70% 视为直接跟踪、20~70% 标注"近似"、<20% 不提示）；固收+/偏债 基金权益占比低自动排除
- **概念板块映射（渐进获取）**：同花顺 375 概念板块成分映射表——起步数据内置（WorkBuddy 抓取的各板块核心成分，零网络导入），渐进任务每轮抓 20 个最久未更新板块（防封禁 sleep），副标签真概念优先、关键词规则回退永不空窗；系统设置页显示映射进度与手动抓取按钮
- **重仓股重叠度与组合 X 光**：基金 PK 选定基金自动计算共同重仓排行（Jaccard 重叠矩阵）；**组合 X 光透视**（借鉴 fundadvisor portfolio_xray 可解释扣分制）——持仓穿透到个股（HHI/等效持股数）、两两基金重叠矩阵、经理/公司单点依赖告警（经理两档：≥50% 罚 15、≥35% 罚 8；公司 ≥60% 罚 10）、100 分制多样化评分（逐项引用扣分原因），REST `/api/funds/xray` + PK Tab + AI Skill 三通道
- **调仓建议自进化**：调仓工单（Agent「调仓分析」任务与「AI 每日简报」两条投递路径，`GET /api/ai/agent/rebalance` 只读不记账）落库 → **满 30 个净值日**后回填 → 双口径命中率 → 止盈/止损阈值保守校准（上下限约束）。
- **基金评审团（2026-11-22，借鉴 UZI-Skill investor-panel 架构）**：`GET /api/analysis/panel/{fund_id}` 对单基金召集 **13 位规则评委**（五派：G 宽基配置 3 人——温度纪律官/格雷厄姆交叉官/指数估值官；Q 风险控制 3 人——回撤/波动率/规模健康；A 主动质量 3 人——信号质量/超额收益/一致性；R 赛道结构 3 人——赛道集中/风格漂移/池内拥挤；M 资金面观察员 1 人）投票，每位评委的 pass/fail **引用具体数据**（如"温度 75°≥70 高估线""规模 1.5 亿<2 亿"）；按基金类型（股基/债基/海外）差异化派系加权 → 共识 verdict（加码倾向/持有观望/减配倾向）+ 分歧度。三处有意的架构差异：评委是**确定性规则引擎**（可测试、零 LLM 成本）而非 LLM role-play；评委回答"基金"而非个股（规则全部引用基金可观测字段）；数据缺失的评委**显式弃权**而不是给假结论。**零新增上游请求**：温度/指数估值走类缓存，回撤/超额用回测落库数据，规模用季报，资金面走快照衍生缓存。`?log=true` 把共识落 `advice_log(source='panel')` → 与调仓引擎进同一套命中率考核，`advice-stats.by_source` 可对比两套引擎谁更准；AI 侧注册为原生 Skill「基金评审团」（Agent 工具化，引导词要求呈现冲突/弃权原因/低置信标注）。**2026-11-29 修复一个连锁 bug**：`exposure_tags` 实际落库是字符串（`"光模块/CPO×3 27.0%, ... (覆盖87%)"`）而非 JSON，此前按 JSON 解析永远失败被吞掉，**赛道三位评委一直在误弃权**（当时测试用的是不存在的 JSON 假数据，所以没测出来）；修好解析后又暴露第二个（占比被重复乘 100 显示成 1760%）——现在解析器与周报模块共用（`weekly_report_service.parse_exposure`）
- **AI 分析硬门控纪律（2026-11-22，借鉴 UZI-Skill HARD-GATE prompt 工程）**：对话助手与工具 Agent 两条链路的系统提示词统一注入「分析纪律」——①数据纪律（每个数字可追溯，区分"数据显示"与"推断"）②表达纪律（禁空泛话术清单："基本面良好/前景广阔/值得关注/谨慎乐观"，分档结论必须引用触发数据）③矛盾纪律（指标冲突必须写进结论，禁止和稀泥）④缺口纪律（缺失/降级/样本不足显式说明并降置信度）⑤建议纪律（带时效与依据、多空两面同屏，只报单面等于推销）
- **基金池周度复盘（2026-11-29）**：`GET /api/analysis/weekly-report` —— 与外部“市场周报”的定位不同：落到**自选基金池**，且**事实层 / 叙事层严格分离**。默认纯数据无 LLM，每个数字带来源口径，不预测、不荐方向（外部周报的“下周配置方向”是实质荐股、依据链最弱，这里砍掉）。**事实层**（`backend/services/weekly_report_service.py`）八块：①主要指数周涨跌 + 逐日（`stock_zh_index_daily` 自算，实测 5 指数与外部周报逐位一致）；②板块（**两个口径并存各自标注**：同花顺行业 5 日排行 1 请求拿全 90 行业 作周度口径；东财细分板块当日快照——周涨跌需逐板块拉日线 = 496 请求/周，违反防封约束所以不做）；③大盘资金流**四档**（主力 = 超大单 + 大单，同屏超大单 vs 小单才看得出“机构买、散户卖”的结构；口径必须标注——东财口径与新闻稿常引的“沪深两市”口径数值不同，不可直接比）；④情绪（涨停家数 + 昨涨停股今日平均表现）；⑤全 A 估值（**只取 PB 分位**：同源 PE 接口的分位列实测为 NaN，不拿 NaN 当 0 分位展示）；⑥**池内基金周榜**；⑦**赛道-基金映射**（本周强/弱行业前后 20% × 季报赛道暴露 → “谁吃到了、谁踏空”，纯数据映射不下判断）。**上游预算**：默认约 10 个市场层请求 + 池内每基金 1 个（走已有主备降级链），类级缓存 1h。
  - **可选增强（默认全部关闭）**：`policy=true` 新闻联播政策信号（标题级摘录 + 关键词匹配，实测本周 84 条标题命中 1 条 = 11-27 国常会，无误报）；`calendar=true` 下周事件日历（**不让 LLM 编日期**：非农按规律推算、FOMC 按美联储年度会议日历表、解禁取东财汇总，每个事件标注来源；无稳定来源的事件不收录）；`narrate=true` AI 综述（**数字回查**：LLM 写的每个数字必须能在 facts 里对账，对不上的就地标注「未经核实」并同屏显示可信度）；`save=true` 本周精简事实并入历史（复用通用 KV 缓存，约 400 字节/周）→ 历史足 4 周后出“上一次 PB 分位在这个位置是哪周”对照（只报事实不推断）。
  - **P3：定时生成 + 前端入口（2026-11-29）**：左侧栏「周度复盘」页面（报告本体是后端渲染的 HTML，iframe 呈现，不在前端重做一套排版）；配置卡（开关 / 时间 / 四个增强项）与「立即生成」分开：打开已存报告 0 上游请求，生成才发请求；**定时任务周六 HH:MM（默认 09:00，开关默认关闭）**——定在周六而非周五收盘后：场外基金净值通常当晚更新，周五 17:00 生成会让池内周榜缺最后一天；与周六 01:00 建议回填、周日 00:00 自动回测错开；结果落盘 `data/weekly_reports/`（每周一个 HTML + 一个运行状态 JSON，容器重建不丢；保留最近 60 周）；**部分失败语义**：事实层成功即落盘报告，叙事/日历挂了只记错误不覆盖上一份好报告；页面顶部显示“最近一次生成”状态与每个失败步骤。实测（全开关）：生成约 8 分钟（主要耗时是东财全市场 ETF 快照的超时重试），前端超时放宽到 12 分钟；即使页面关闭后端也会跑完并存档。接口：`GET|PUT /api/weekly-report/config`、`GET /api/weekly-report/status`、`POST /api/weekly-report/run`、`GET /api/weekly-report/reports[/{week}]`。  - **实测抓出的坑**（都已修并用测试锁定）：`stock_zt_pool_em` 的 `date` 必须是紧凑 `YYYYMMDD`，传带横线的 ISO 串东财**不报错静默返回空表**（曾让整个情绪块误报“本周无数据”）；周窗口必须**截至 end 日期截断**（否则周三生成周报会把周五收盘算进“本周”）；周末非交易日请求时东财会静默回落到最近交易日且不标注日期（所以用新浪交易日历确定目标日）。
  - **首次定时运行静默失败（2026-12-12，已修）**：调度入口落盘那行写成了 `await ws.save_run(session, result)`，而 `save_run` 是同步函数、只收 `result`——报告已渲染完却被 `TypeError` 丢掉，`last_run.json` 不更新，页面停在上一期；异常只进容器日志，**告警铃不响**。此前端到端验证走的是「立即生成」（路由里调用正确），没有任何用例执行到调度任务的函数体。现在：任务体整体 try/except 并落 `error_logs`；**三个入口**（定时任务 /「立即生成」/ 只读接口 `GET /api/analysis/weekly-report`）共用 `filed_week_end()` 算归档键，且 `save_weekly_facts` 在存储入口把键归一到所在周的周日——此前调度按生成日（周六）、手动按周日、只读接口不传 `week_end` 时按"今天"（哪天调用存哪天），同一周在周度历史里存成多条（NAS 实测 12-05≡12-06、12-12≡12-13 各两份）；只读接口 `calendar=true` 且不传 `week_end` 还会直接在 `end + timedelta` 上 `TypeError` 500。列表时间走 `format_beijing`（镜像无 tzdata 时 `time.localtime` 实为 UTC，早 8 小时）；池内落后榜剔除周涨跌为 `None` 的基金（不再以"—"垫底）。回归用例直接驱动 `_run_weekly_report()`，换回旧代码即报出线上那个 `TypeError`。
  - **双口径并存**（Q7）：`hit_abs` 绝对涨跌（牛市近乎恒真，量的是 beta）与 `hit_excess` 相对沪深300 同区间超额（量的是选基能力）都落库，校准只用当前口径，默认 `excess`；口径开关 `system_config.advice_hit_mode`（改回 `abs` 即整链回滚旧口径，历史两列都在，无需重算）；
  - **超额基准只用于与沪深300 可比的标的**（Q15）：`advice_log.benchmark_kind` 在**落库那一刻**按 `fund_asset_class` 锁死（`hs300_excess` / `abs`），QDII 海外、债券、商品、货币记 `abs` —— 它们的 `benchmark_change_pct` 与 `hit_excess` 一律留 **NULL**（"没比"而不是"与 0% 比"），既不参与超额命中率分母（`stats()` 的分侧计数本就排除 NULL），也不进 `calibrate()`，避免用沪深300 的涨跌去评价一只美元债基、再把阈值往错误方向收。`GET /api/analysis/advice-stats` 增 `by_kind`（`hs300_comparable` / `abs_only`）分栏，手动回填返回 `abs_only_evaluated`；`benchmark_kind` 为 NULL = 改造前的旧行 = 按可比处理（回滚语义）。复盘链同步：`review_service` 的超额口径跳过 `abs` 样本并在摘要里点名"另有 N 只与沪深300 不可比（海外/债券/商品）未计入该分母"，基准列显示「仅绝对涨跌」；改前 `advice_log` 为 0 行，是零成本统一口径的窗口。
  - 窗口固定为「建议日 → 其后第 30 个净值日」，未走完的样本本轮跳过（同一批样本不会每轮被重复拉净值）；同基金同日同方向只记一条，回填按基金去重取数、基金之间随机等待 10~30s，**不新增上游请求**；
  - 每周六 01:00 自动回填（无到期样本时 0 请求），也可 `POST /api/analysis/advice-eval` 手动；`GET|PUT /api/analysis/advice-hit-mode` 读写口径；持仓页「建议命中率与阈值校准」卡同时显示两个口径的命中数并标出校准用的是哪个。 `advice_log.source`（rebalance/panel）标注建议来源，`stats.by_source` 按来源拆分命中率——评审团共识与调仓引擎同榜考核。
- **调仓工单的权重口径与执行成本**（Q10）：四清单权重按**市值**三档推导 —— 实时净值市值 → 成本市值 → 份额×组合平均单位价值，每只标 `weight_basis` 并把缺档的代码列进 caveat（旧口径 `shares*cost_nav or 1.0` 的哨兵会把漏填成本的那只压到 ≈0.006% 权重）。净值**只读** `FundRealtimeService.peek_cached_nav()`（7 天龄上限的既有估值缓存，未命中不回退拉取）⇒ **权重计算零新增上游请求**。卖出/换仓附**持有期与阶梯赎回费**：唯一输入是 `user_positions.first_buy_date`（可空，持有期按自然日），费率阶梯**按份额档位分别取**（Q15，7 档：场内 ETF / 货币基金 / 纯债 A / 纯债 C / QDII 海外 / 权益 A / 权益 C，档位判定唯一真相在 `backend/utils/fund_asset_class.py`，工单每行带 `fee_profile` + `fee_profile_label`）。权益 A 类默认 `[[7,1.5],[365,0.5],[null,0.25]]`；适用费率 ≥`redemption_fee_penalize_pct`（默认 1.0 ⇒ 权益 A 只有 7 日内 1.5% 那档拦人）的卖出**降级为观望**并给出"再持有几日出档"。旧口径把这套权益阶梯套到所有基金，于是**场内 ETF（只有券商佣金、无赎回费）与满 30 天普遍 0 费的债券/C 类**也被按 0.5%/0.25% 计费，把本可执行的卖出误降级成观望 —— 现这些 0 费档走 `ZERO_FEE_NOTES`（不惩罚、文案单独说明"场内份额卖出只有券商佣金，未计入"），C 类/债券各自的短持有期档仍能正常拦人。未填首买日一律显示"持有期未知，未做赎回费约束"（**不默认 0 天**，那会把全池建议拦光）。回滚键两个：`redemption_fee_enabled=0`（工单逐字回到旧样子）、`redemption_fee_ladder`（单条列表 = 全档共用旧行为）；`redemption_fee_ladder` 是 list、`redemption_fee_ladders` 是 dict，配置页都不渲染，需经 `quality_filter_config` JSON 覆盖。
- **影子评分层（2C 新口径的取证地基）**：同一轮分析用两套口径各算一次，**新口径只写 `analysis_results.shadow_score/shadow_direction/shadow_variant/shadow_detail` 四个可空新列**（启动迁移、不回填历史），生产 `weighted_score/signal_direction/operation_advice` 保持旧口径 —— 2A/2B 之后评分结构要改（Q2/Q3/Q4/Q1），而库里样本只有 6 个信号日，改完无法证明变好，所以先并行对照。影子吃的是**质量过滤修正后**的同一份因子输入，分差只反映口径差异；三类失败（开关关闭 / 变体注册表为空 / 变体内部抛异常）一律收敛成"没有影子"并记 warning，**影子崩了不会崩生产那一行**（实测：崩变体后生产列照常落库）。附带两个元数据新列 `pool_size`（本轮截面样本基金数，同一个 2.5 分在 50 只池和 8 只池不是一回事）与 `factor_coverage`（有效权重和/总权重）。上游成本 **0 新增请求**（配置一轮读一次 DB、加权纯 Python、报表 3 条本地 SQL（日期/明细/休市日各一次，全是本地表））。
  - 新口径按名注册进 `backend/engines/shadow_scoring.py` 的变体表即可参与对照，不必再改分析链；开关与变体名在 `system_config.shadow_scoring_enabled / shadow_variant`（回滚 = 置 0，关闭时影子列显式写 NULL，不留上一轮的旧对照）。开关默认**开**：判据一要连续 5 个交易日的对照样本才有结论，而开着是零上游请求、零生产信号影响。
  - **2C 新口径已注册为变体 `caliber_2c`**（`backend/engines/shadow_variants.py`，生产未切）：市场三因子退出加权和 + 参考权重成对下移（影子侧 8.3 → 6.0；只清权重不改 ref 会让 `scale=total/ref` 掉到 6.0/8.3=0.72（源码注释里的 0.78 是「只清市场三因子」那一步），等于把门槛一起缩 28%）+ 趋势改乘性位（只收 short/mid/accel，先查 `data_valid`）+ 单簇权重上限（默认 35%×8.3≈2.905，当前动量簇 2.9 不触发，是后续配权的护栏）+ 覆盖率折算门槛 + 五档只渲染措辞。覆盖率低于 `shadow_2c_min_coverage` 时影子方向记 **`skip`**（"新口径本轮不落库"，不洗成观望）。4 个参数在后端归到「影子口径2C」分组，越界自动钳位并在 `shadow_detail.params_clamped` 留痕。⚠️ **已知缺口**：前端 `QualityConfig.tsx` 的 `CATEGORY_ORDER` 只列了 9 组，这一组渲染不出来（不在清单里的分类会被分组逻辑丢掉），当前只能经 `quality_filter_config` JSON 改。
  - **切换判据**（写死不在页面拍脑袋）：判据一 = 末尾**连续 5 个交易日**的**合并**分歧比例，其 **Wilson 单侧 95% 置信上界 < 15%**（报表自动判定；不是"每个单日都 <15%"，也不是"点估 <15%" —— 14 只/日的池子里单日粒度是 7.1%/只，逐日比例比的是当天几只踩在门槛上。样本不够时上界必然压不进线，`n≤15` 时零分歧也判不满足，薄池不下结论）；判据二 = 影子口径在 Q6 新基线上的超额不劣于旧口径（**报表不自动判定**，影子没有独立回测曲线，硬算就是编数字）。取舍过程与刻度表见 `docs/QUANT_DECISIONS_2026-10.md` §3「判据一口径定案」。
  - `GET|PUT /api/analysis/shadow-config`、`GET /api/analysis/shadow-divergence?days=1..60`；「评分配置」页「影子评分口径」卡显示日分歧表（日期列标「窗口」/「休市」、影子/总行、比例（只作观察）、**其中 skip**、平均分差、最大绝对分差、方向迁移矩阵、池规模/覆盖率）、判据窗口 chip（`k/n` + 点估 + 95% 上界）、按 `original_score` 的分档迁移、按变体的日期区间、当前口径说明与 4 个参数 chips，以及「解读注意」（判据口径与容忍次数、小样本日、多变体混窗、池 <20、覆盖率 <85%、零分歧、判据二）。注册表为空时明示「内置的 2C 新口径没被注册进来，这不是故障而是还没有可对比的口径」，不出全零表。
- **原生 AI Skill 双件套**（启动自动补种 ai_skills 表，可在设置页停用）：「组合X光透视」（Agent 工具化——调用即返回真实穿透数据 + 解读框架，非纯提示词）、「调仓建议自进化」（命中率统计查询）
- **双层基金标签**：主标签（天天基金 F10 官方类型 + 业绩基准定位解析 + 名称关键词，稳定不漂移）+ 副标签（库内持仓赛道暴露反推，随季报变动）；主副标签不一致时前端高亮"漂移"警示（如固收+ 基金当前重仓算力）；互认基金（968 开头）名称解析兜底
- **并发控制架构**：独立线程池隔离（akshare 专用 16 workers，与 asyncio 默认线程池隔离）+ 全局信号量限流（并发 5）+ 强制超时保护（25s）+ asyncio.Lock 双重检查防止缓存穿透，根治 40-60 只基金批量分析时的线程池耗尽与超时堆积问题
- **共享数据缓存复用**：国债收益率、沪深300基准、指数估值（PE）、ETF 行情、基金名称等全市场共享数据类级缓存（1h TTL），51 只基金并发分析时只发 1 次网络请求，其余命中缓存
- **批量并发获取**：分析流程与基金详情刷新均采用 `asyncio.gather` 并发获取（替代串行 for 循环），每只基金使用独立 DB session 避免并发冲突，51 只基金分析耗时从 15+ 分钟降至 2-4 分钟
- **调休/节假日日历自动同步**：从互联网官方通知源（默认 NateScarlet/holiday-cn，溯源国务院放假安排 gov.cn）同步当年+次年调休日历到 `holiday_calendar` 表。后台可配置同步地址、自动同步时间、开关；自动同步成功后**不再关闭开关**，改为按 `holiday_last_sync_at` 做 7 天节流（次年安排要到当年才公布，一次性同步必然拿不到，节流窗口过后自愈），亦支持后台手动触发（不受开关与节流限制）。抓取用 requests 手动跟随重定向（上限 5 跳，每一跳落地前重新做 SSRF 校验）。后端 API 配置（暂无独立前端页面）

---

## 快速启动

### Docker 部署（推荐）

```bash
# 1. 配置环境变量（数据库/端口等基础项；AI Key 与飞书 Webhook
#    不在 .env 配置，启动后在 Web 界面「系统设置/推送配置」中填写）
cp .env.example .env

# 2. 一键启动
docker compose up -d
#    或 ./deploy.sh（多做几件事：检查 compose V1/V2、建 data/、
#    预置 fund_name_cache.json —— 该文件不存在时 Docker 会把它挂成目录，容器内写缓存直接报错；
#    再等 /health 就绪。开发模式：./deploy.sh dev）

# 3. 访问 Web 界面 → http://localhost（前端 Nginx :80，反代 /api 到 backend:8000）
#    ⚠️ http://localhost:8000 只是后端 API：backend 镜像里没有 frontend/dist，
#    根路径返回 "Frontend not built" 的 404，不是页面坏了

# 查看日志
docker compose logs -f backend
docker compose logs -f frontend
```

首次启动自动建表、执行迁移、写入默认因子配置。开发模式在**另一个文件**：
`docker compose -f docker-compose.dev.yml up`（源码挂载 + `--reload` + `FUND_QUANT_DEBUG=true`）；
`docker-compose.yml` 只有生产 backend + frontend 两个服务。

> ⚠️ `DEBUG=true` 会让 SQLAlchemy `echo` 把所有 bind 参数写进 `data/logs/app.log`（保留 7 天），
> 其中包含 AI API Key —— 只在本地排障时开，别在 NAS 上常开。

### 现成镜像部署（GHCR，QNAP / Container Station）

push 到 `main` 后 `.github/workflows/docker-publish.yml` 会构建并推送两个镜像：
`ghcr.io/<owner>/ai_fund_assistant/backend`（linux/amd64 + arm64）与
`.../frontend`（**仅 amd64**）。生产机（x86 QNAP）不必在本地编译，直接拉镜像：

```bash
docker pull ghcr.io/<owner>/ai_fund_assistant/backend:latest
docker pull ghcr.io/<owner>/ai_fund_assistant/frontend:latest
docker compose -f docker-compose.qnap.yml up -d
```

`docker-compose.qnap.yml` 的 `env_file` / `volumes` 全是**绝对路径**（Container Station 会把相对路径
解析到 `/tmp/`），换机器部署时改这几行即可；镜像包若保持 GHCR 默认的 private，生产机要先
`docker login ghcr.io`（PAT 需 `read:packages`）再 pull。

### NAS 本地构建（QNAP，无 GHCR / 无 git）

没有外网或不想走 GHCR 时，可以在 NAS 上直接 `docker compose build`。两个坑必须处理：

1. **镜像源**。`docker-compose.yml` 的构建参数已默认清华源
   （apt `mirrors.tuna.tsinghua.edu.cn` / pip `pypi.tuna.tsinghua.edu.cn` /
   npm `registry.npmmirror.com`）。实测 NAS 上 npm 官方源要 6 分钟，镜像源几十秒。
2. **基础镜像**。`python:3.9-slim` / `node:20-alpine` / `nginx:alpine` 走 docker.io 在
   QNAP 上解析元数据会超时。先把它们从 `docker.m.daocloud.io/library/` 拉下来并打上官方 tag：

```bash
docker pull docker.m.daocloud.io/library/python:3.9-slim
docker tag  docker.m.daocloud.io/library/python:3.9-slim python:3.9-slim
# node:20-alpine / nginx:alpine 同理
```

`backend/Dockerfile` 刻意**不使用** `# syntax=docker/dockerfile:1` —— 该指令会让 buildkit 先联网拉
前端镜像，QNAP 上直接失败；而 Dockerfile 里没有 heredoc / `RUN --mount`，用不到新语法。

若宿主机 8000 端口已被别的容器占用，用一份不提交 git 的 override 换端口（`!override` 不能省，
compose 对 `ports` 是追加语义）：

```yaml
# docker-compose.nas.yml
services:
  backend:
    ports: !override
      - "32803:8000"
```

```bash
docker compose -f docker-compose.yml -f docker-compose.nas.yml up -d
```

版本号徽标靠构建参数注入（NAS 无 git，`.git_sha` 不会自动生成）：

```bash
docker compose build --build-arg APP_BUILD_SHA=$(git rev-parse --short HEAD)
```

### 本地开发

```bash
# 后端
pip install -r backend/requirements.txt
uvicorn backend.main:app --reload --host 0.0.0.0 --port 8000

# 前端
cd frontend
npm install
npm run dev   # http://localhost:5173（API 默认代理到 8000）

# 测试与构建（CI 闸门跑的就是这两条）
PYTHONPATH=. python -m pytest -q
TZ=UTC python3 -m pytest -q          # 本机回归必须再按 UTC 跑一遍：runner 是 UTC，
                                     # 东八区本机跑绿 ≠ CI 绿（时间断言要与落库时钟同源）
cd frontend && npx tsc --noEmit && npm run build
```

- **CI（`.github/workflows/ci.yml`）**：push / PR 到 `main` 时跑两条 job —— `backend-tests`（python 3.9 对齐后端
  `python:3.9-slim`，`PYTHONPATH=. pytest -q`）与 `frontend-build`（node 20 对齐前端 `node:20-alpine`，`npm ci && npm run build`）。
  测试用例本身**零真实上游请求、不依赖 .env**（`tests/conftest.py` 全局屏蔽"单次请求量大"的申购状态全表与乐咕 PE 历史两个调用源，
  红线是"测试可以慢但不要触发限流"），所以 CI 不会去打数据源。lint / type-check 工具链（ruff、mypy、eslint）尚未接入，属后续项。

---

## 功能使用指南

> 推荐日常节奏：工作日盘中看仪表盘实时估值 → 每日收盘后定时分析+推送（自动）→ 周末看投资复盘和全量回测。

### 1. 基金池管理（/funds）

- **添加基金**：单个添加（输入 6 位代码自动识别名称/类型）或「批量导入」（JSON 格式 `{"items":[{"code":"004011","name":"华泰柏瑞易利灵活配置混合C"}]}`，已存在的自动跳过）。
- **双层标签（自动生成）**：导入后后台自动补全，无需手填。
  - 主标签（彩色，置于标签行首位并子串去重——如已有 `混合型-偏股` 不再重复显示 `混合`/`偏股`）：官方类型 + 业绩基准定位（如 `固收+/偏债`、`红利/高股息`），来自天天基金 F10 官方档案，稳定不漂移；
  - 副标签（赛道 chips，统一实心青色、全量展示不折叠，如 `光模块/CPO×3 26.6%`）：当前持仓赛道暴露，来自最新季报持仓反推，随季报变动；`×N` = 该赛道覆盖的前十大重仓只数，`%` = 合并持仓市值占比（赛道按并集归类，同一基金各赛道占比之和不必等于 100%；行尾 `(覆盖NN%)` = 已归类赛道占前十大重仓的比例，其余为未匹配任何赛道的持仓），悬停任一 chip 可见口径说明；
  - **「漂移」警示**：主副标签不一致时高亮（如固收+ 基金重仓算力），提示风格漂移风险。
- **刷新标签**：单只点「刷新主题」；数据不正确时重新刷新即可（重抓 F10 + 持仓）。
- 香港互认基金（968 开头）自动标记「互认基金」+ 名称解析兜底。

### 2. 仪表盘与实时估值（/dashboard）

- **实时估值列**：场外基金的当日涨跌估算。触发时机为页面加载/刷新（不轮询）与定时推送前预热；鼠标悬停可看**数据来源**（官方估值/持仓自算）、**覆盖率**与**行情时间**。
- 数据源三级降级：天天基金官方估值 → 持仓自算（季报 top10 × 个股实时行情，东财→腾讯→新浪）→ ETF 直接行情。任一源故障自动切换，互不影响。
- 口径提醒：估值为盘中参考（日均误差 0.5~1pp、方向命中 75~90%），**不能当净值用**；所有信号计算基于收盘净值的**分红复权序列**（见「因子评分体系」的净值口径）。
- 「大盘估值分位」卡片显示沪深300 PE 的**近10年**分位与参与计算的历史样本数（月频主源≈120 点，日频降级源≈2400 点，两者置信度不同，必须随行展示）。

### 3. 分析与定时推送（/schedule）

- **手动分析**：仪表盘「触发分析」按钮，SSE 流式逐只推送进度与结果。
- **定时自动分析**：/schedule 页新建调度（cron 或每日时点）+ 选择推送渠道，A 股交易日自动执行（节假日闸门），结果推送飞书。
- **任务类型**：调度支持两种——`analysis_push` 分析推送（全量多因子分析 + 按报告配置推送，默认）与 `ai_daily_brief` AI 每日简报（不跑全量分析，Agent 解读信号概况/调仓摘要/市场环境生成简报并推送，需已配置 AI Key）。
- **当日熔断防封禁**：同一计划当日连续失败 3 次即停止当天后续重跑（跨日自动清零）并写入错误告警 —— 小时级 cron 在数据源被风控时原本会一天补跑十几轮全量分析，越重试越容易被封。启动时同样先预热市场缓存再拉起调度器，避免两拨行情源同时打外部接口。
- 推送内容跟随「报告配置」勾选项（含「前十大持仓涨跌」，推送时自动附带 top10 实时涨跌表格与持仓加权涨跌）。

### 4. 投资复盘（/review）

1. 选**起始/结束日期**（默认最近 30 天）→ 点「开始复盘」；
2. 三张汇总卡：组合等权区间收益、**基准同期（沪深300+股息 x%/年）**（跑赢/跑输 pp）、**信号同向率（超额口径为主，绝对口径作对照）**——下跌市里绝对口径会集体走低、超额口径才看得出选基能力；
3. 明细表：逐只涨跌（分红复权口径）、净值、评分变化、信号迁移（始→末）；
4. 点「AI 解读」将完整报告发给 AI（用你配置的模型）生成风险解读与观察点；
5. 「口径设置」开关：净值分红复权 / 基准股息率（0~10，0 = 纯价格指数）即时生效，只影响此后生成的报告。
- 口径（Q11，报告头部固定三行）：净值=场外分红复权（前复权）/场内 ETF 前复权；基准=沪深300 价格指数 + 股息按区间交易日折算；组合=等权买入持有（期间无调仓假设）、满仓假设不涉及现金利息。

### 5. 信号回测与自动全量回测（/backtest）

- **单基金回测**：选基金 + 天数（30~1500）→ 运行。ECharts 三条曲线（净值 / 策略 / **静态半仓基准**）+ 逐点有效性评分。信号次日生效（next-bar）、几何复利；非交易日信号自动对齐下一交易日。
  - **仓位状态机**（可关，回滚键 `backtest_carry_position`）：hold 期间延续上一笔仓位而非强制回到 50%，"观望"不再等于半仓调仓；
  - **三条基线**：满仓买入持有（=净值曲线）/ 静态半仓（恒 50% 权益、全程不调仓、不计费）/ 策略。头条指标为 **超额收益 vs 静态半仓**（`excess_vs_static_half`），策略跑不赢"买入一半躺着不动"就没什么好庆祝的；
  - **样本下限**（可关，`backtest_min_signals` / `backtest_min_coverage_pct`）：非 hold 信号 <8 个或信号只覆盖 <30% 交易日时标「样本不足」，曲线仅作过程展示不构成结论；
  - 现金腿**不计息**（口径头三行明示：净值口径 / 基准口径 / 是否计息），回测全程零额外上游请求。
- **自动全量回测**：
  1. 打开「自动全量回测」开关（每周日 00:00 自动运行）；
  2. 「间隔下限/上限(秒)」控制每只基金之间的随机等待（默认 20~60s，周末低峰防封禁；60 只基金约 30~60 分钟，12 小时兜底）；
  3. 结果逐基金落库并标注**完成时间**，批量结果表实时刷新；单只失败标红不影响其余；
  4. 也可点「立即全量回测」手动触发（运行中返回 409 互斥）。
- 回撤落差口径说明：表中"回撤落差"为策略累计收益的峰谷百分点差，跨基金对比有效，非严格回撤率。

### 6. AI 对话、Agent 工作台与 Skills（/system 配置 + /ai-workbench）

- **模型配置**：供应商下拉（DeepSeek/智谱 GLM/通义千问/OpenAI）+ API Key + Base URL；「模型 ID 覆盖」可填具体型号（如 `glm-4-plus`、`qwen-max`），留空用预设默认。
- **AI 工作台（/ai-workbench）**：基于工具调用（ReAct）的多轮分析智能体界面。左侧历史会话列表，右侧三个一键任务卡（因子诊断 / 调仓分析 / 今日简报）+ 自由提问输入框。运行时 SSE 流式推送：思考轮次、工具调用（参数 JSON 可折叠）、结果摘要（耗时/字符数）、增量文本；Markdown 结果表格化渲染。所有数据查询走只读工具，统计口径由 Python 引擎产出，AI 仅解读；未配置 AI Key 或未启用时优雅提示错误。
- **AI Skills（分析技能）**：导入的提示词扩展包，启用后在 AI 对话中自动注入。
  - 入口：系统设置页「AI 分析技能」→「新建（填入示例）」或「导入 JSON」；
  - JSON 格式：`[{"name":"…","description":"…","system_prompt":"…","enabled":true}]`（按名称 upsert）；
  - 提示词内可写数据占位符：`{{fund_pool}}`（基金池+最新评分）、`{{market_regime}}`（市场环境）、`{{fund:<id>}}`（单基金详情），对话时自动渲染为真实数据；
  - **Skill-as-tool**：额外填 `tool_spec`（JSON：`{"description":"…","parameters":{…}}`）即把该 Skill 注册为 Agent 可按需调用的工具 `skill_<id>`（工具化 Skill 在列表显示徽标，不再无条件全量注入对话，改由 Agent 判断何时拉取本技能指导）；
  - 随时 Switch 启停 / 删除，立即生效。适合导入分析框架、输出规范类技能；含可执行脚本的第三方技能包（如 SkillHub）不适用本系统。

### 7. 推送与系统设置

- **推送渠道**：/push 配置飞书机器人 Webhook（支持签名密钥），多渠道可选。
- **数据源连通性**：/system 一键测试东财系列域名 + AI API 可达性。
- **数据源运行时健康**：/system 上方卡片显示当前哪些源在冷却（剩余秒数）、调度器哪个计划已触发当日熔断、各缓存的新鲜度与 TTL —— 全部读自进程内存，**零网络请求**（`GET /api/system/data-source-health`）。排查"仪表盘一片空"先看这里，不要反复点连通性测试去捅正在冷却的源。
- **质量过滤**：/quality-config 49 个数值参数分 10 组（前置否决棺材钉/心电图/清盘、净值新鲜度、因子修正、动态阈值、市场环境阈值调节、持有期与赎回费、固定偏置、影子口径2C，含场外申购降级开关 `otc_pause_veto_buy` 与市场三因子适用范围开关 `market_factors_a_share_only`），改动下次分析生效；`threshold_ref_total_weight` 配置后买卖阈值随因子总权重等比折算（本库已配 8.3，边界锚定当前口径）。三类不在页面上渲染的值需经 `quality_filter_config` JSON 覆盖：list 型（赎回费阶梯回滚键 `redemption_fee_ladder`）、dict 型（分档阶梯 `redemption_fee_ladders`，渲染入口只接受 `isinstance(default_val, (int, float))` 的键）、以及「影子口径2C」那一组 4 参数（前端 `CATEGORY_ORDER` 只列了 9 组，这是已知缺口）。

---

## 因子评分体系

### 默认因子集（11 个，总权重 8.3，评分钳位 ±8.5）

自研基金因子（7 个，基于基金净值序列）+ 市场环境因子（3 个，共享 MarketRegimeService 快照；**只对 A 股标的表态**，见下）+ MACD。

| # | 因子 | code | 权重 | 标准化 | 数据/公式 |
|---|------|------|------|--------|----------|
| 1 | 短期动量 | short_momentum | 1.2 | 截面 Z-score | `nav/nav(-20) - 1` |
| 2 | 中期动量 | mid_momentum | 1.2 | 截面 Z-score | `nav/nav(-60) - 1` |
| 3 | 波动率倒数 | inv_volatility | 1.0 | 截面 Z-score | `1 / (std(60日收益)×√252)` |
| 4 | 回撤修复度 | drawdown_recovery | 0.8 | 无（规则） | `nav / 252日最高`，>0.95→+1 |
| 5 | 收益风险比 | return_risk_ratio | 0.8 | 截面 Z-score | `mean(60日收益) / std` |
| 6 | 动量加速度 | momentum_accel | 0.5 | 截面 Z-score | `mom20 - mom60`，正值=加速 |
| 7 | 趋势一致性 | trend_consistency | 0.5 | 截面 Z-score | `sign(mom20)+sign(mom60)` 归一 |
| 8 | MACD信号 | macd_signal | 0.5 | 无（函数内置档） | DIF>DEA 且柱放大 +1 / DIF>DEA 且柱收敛 +0.5 / DIF<DEA 且柱下移 -1（**从来没有量能项**，场外基金没有可靠的分钟级成交序列，旧文档写的"金叉放量"按实现更正） |
| 9 | 大盘估值分位 | market_valuation | 0.8 | 无（规则） | 沪深300 PE 近10年分位（负向） |
| 10 | 市场情绪 | market_sentiment | 0.5 | 无（规则） | 全市场涨跌家数比 |
| 11 | 资金面 | market_fund_flow | 0.5 | 无（规则） | 两融余额 7 日变化率 |

每因子评分 -1.0 ~ +1.0，加权求和。市场因子快照缺失时降级中性 0 分。

**市场三因子只给 A 股标的打分**（Q15）：#9–#11 读的是 A 股环境（沪深300 PE 分位、全市场涨跌家数比、两融余额变化），
合计 1.8/8.3 ≈ **22% 权重**。此前它们对纳指 QDII、美元债、黄金 ETF 同样加分或减分 —— 用 A 股天气给海外基金打分，
既进不了选股逻辑又会把总分拽离该标的的真实驱动。现在 `market_factors_a_share_only=1`（默认）时，非 A 股标的
（`fund_asset_class.classify_asset` 判为 overseas/bond/commodity/money_market）这三个因子记
`data_valid=False` + score 0，**不加分也不减分**：
- 用"不表态"而不是"跳过因子"，是因为 `total_weight` 由因子配置的 weight 直接求和（与 `data_valid` 无关）⇒
  `scale = total_weight / threshold_ref_total_weight` 这把尺子不随基金类型漂移，买卖阈值仍锚定 8.3 口径；
- 代价体现在 `factor_coverage`（有效权重和/总权重）上 —— 海外标的约 0.78，仪表盘与分歧报表据此提示"该只基金只有这些因子在说话"；
- 三者 `normalization="none"` 必须保持：截面 Z-score 会把"全池同分"重算成 0 或 NaN，那样就分不清"不表态"和"中性"；
- 回滚：`quality_filter_config` 里置 `market_factors_a_share_only: 0` ⇒ 全池共用（旧行为）。缺资产类别标记（`asset_class` 为空）
  的基金按"适用"处理，即改造前行为。

**17 个计算函数里只有 7 个真的读 `signal_rules`**：默认 11 因子中是 4 个 —— #4 `drawdown_recovery` 与 #9–#11 三个市场因子
（映射写在 DB 里，可在因子页编辑）；扩展因子里是 `price_percentile` / `fed_model` / `momentum_6m` 三个。
其余 10 个因子的得分由计算函数直接给出（截面因子再走 z 分档），编辑它们的规则数组不产生任何效果 —— 因子页对这些行打
「规则不适用」chip（判据来自 `factor_engine.SIGNAL_RULES_INERT_FACTORS`，与函数源码互验并有测试守着），库里历史遗留的规则数组已在启动时清空。

**净值口径（2026-10-01 审查起）**：#1–#8 与 `price_percentile` 等基于净值的因子统一吃**分红复权净值**
（`build_forward_adjusted_nav`：由 pingzhongdata 的「日增长率」自末值回推，纯 Python、零额外请求）；裸单位净值在
除息日会把分红记成一天暴跌（实测 004815 真实 +0.74% → -3.80%）。前端展示与 `FundData.close` 仍是官方单位净值。
⚠️ 升级后分红型场外基金的因子值与总分会变，与历史记录不同口径，跨期比较注意。

可手动启用的扩展因子：`price_percentile`（价格百分位）、`fed_model`（股债性价比，场外基金无 PE 自动降级中性）、`momentum_6m`、`info_ratio`（基准硬编码沪深300，主题基金参考性有限）、`max_drawdown`、`size_stability`（**当前不建议启用**：深交所接口给的是"基金份额"（份），计算前须 × 最新净值换成元才匹配 2 亿~50 亿的档位，且日频份额只有场内 159xxx 有序列，覆盖率与区分度未做过启用前检查）。

### 使用注意（重要）

- **截面 Z-score 因子需要足够大的基金池**：它衡量的是池内相对排名，无绝对价值判断。
  - 基金池 < 5 只：得分为纯池内排名（2 只时两基金 z=±1，即使两者动量都为正，也必有一只拿满档负分），系统会输出警告日志
  - 基金池 = 1 只：全部截面因子取中性 0.0
  - **建议基金池 ≥ 10 只**，否则请在因子管理页停用截面因子或改用规则型因子
- **动量系 4 因子同源**（#1/#2/#6/#7 全部由 20/60 日动量派生，合计权重 3.4）：本体系为动量主导设计；若希望降低动量集中度，可停用动量加速度/趋势一致性
- **总分是「池内相对分」，不是绝对刻度**：6 个截面 z 因子（权重 5.2/8.3）在当日池内均值 0，池子构成一变分数就变。
  因此跨日比较、跨池比较、以及持仓页的「分差」列都只能用于**排序候选配对**，不能读成"多 3 分就值 3 分"；
  每条 `analysis_results` 落 `pool_size` 作为证据，展示面统一附 `score_caliber_note(pool_size)` 文案（<20 提示池子偏薄，旧行 NULL 明说"样本数未记录"）
- **信号判定不使用静态五档阈值**：最终方向/强度由第零层质量过滤的动态阈值决定（基础买 1.5 / 卖 -1.5，规模冲击/仓位漂移/市场估值分位上调买入阈值；配置 `threshold_ref_total_weight` 后阈值随因子总权重等比折算，增删因子不再整体平移边界），五档配置仅旧计算路径生效

### 第零层：质量过滤

前置否决（棺材钉/心电图形态、清盘风险）→ 因子修正（动量稳定性缩放波动率得分、超额持续性提升趋势一致性权重）→ 固定偏置（机构认可度/内部人增持）→ 动态阈值决策 → **信号后处理：场外申购可执行性约束**（暂停申购/封闭期时买入降级为观望并附警告，限大额仅警告，卖出信号不受影响；开关 `otc_pause_veto_buy` 默认开）。参数在「质量过滤配置」页调整，详见 `backend/engines/quality_filter.py` 的 `QUALITY_CONFIG`。

清盘风险/规模冲击/仓位漂移/机构认可度四项读 `fund_quarterly`（按 `effective_date <= 今天` 取已披露报告期），该表由「刷新数据」在写 pingzhongdata 扩展缓存时同源落库，不额外发起请求；未跑过详情刷新时表为空，四项按中性处理。

棺材钉形态要求**恢复期完整观测**：20 日暴跌 ≥20% 之后必须再看满 60 个交易日才判定"是否恢复"；恢复期还没走完（昨天刚暴跌）不否决，只在 `quality_warnings` 标注「棺材钉形态待确认：…之后仅观测 N 个交易日」，观望位因此看得见理由（回滚键 `coffin_nail_require_full_recovery_window=0` 回到"样本不足也否决"）。

**净值新鲜度门槛**：评分前按**交易日**核对净值 as-of 日期（`fund_data.date`）与今天的披露缺口——落后 >5 个交易日只在 `quality_warnings` 标注"以下信号基于旧净值"，>10 个交易日直接跳过评分并记 `analysis.data_missing` 告警（上游静默回旧缓存、基金停披时不再产出"今天的陈旧信号"）。QDII/跨境/96 开头互认基金 T+2 才披露是常态，两档各放宽 5 个交易日。缺口计数用库内 `holiday_calendar`（一轮一次 DB 查询，**零额外上游请求**），周末与调休补班周六都不计；每次评分所用净值日期落 `analysis_results.nav_as_of_date`。回滚键 `nav_staleness_max_trading_days=0`（关闭判定，as-of 列仍继续落库）。

### 实时净值预估（展示层，不参与信号）

仪表盘"实时估值"列与报告"前十大持仓涨跌"为盘中估算：场外基金优先天天基金官方估值（fundgz），不可用时按最新季报 top10 持仓 × 个股实时涨跌加权自算（东财→腾讯→新浪三级个股源）；持仓只覆盖股票仓位的一部分，未覆盖的 `R_stock - 覆盖率` 份额按当日指数涨跌补齐（`est_model=position_aware`，R_stock 取该基金最新已生效季报股票仓位），缺季报仓位时回退旧口径（覆盖率 ≥50% 归一法、<50% 指数混合）。**分析信号始终基于官方净值计算**，估算值仅供盘中参考。

### AI Skills 分析技能

Skill 是一段可启停的**系统提示词扩展包**，用于给 AI 对话注入专业分析框架。管理入口：系统设置页「AI 分析技能」区块（新建/导入/启停/删除）。

**调用逻辑**：

```
用户消息 → 构建系统提示词：
  ① 基础角色提示词（量化助手身份与注意事项）
  ② 系统数据上下文（基金池最新分析 + 评分阈值）
  ③ 会话上下文（单基金/基金池/市场）
  ④ 启用的 Skills（按创建顺序，占位符已渲染为真实数据）→ LLM
```

**数据占位符**（写在 skill 的 system_prompt 里，注入前自动渲染；数据缺失降级为"（数据暂不可用）"不阻塞对话）：

| 占位符 | 渲染内容 |
|--------|---------|
| `{{fund_pool}}` | 全部活跃基金 + 最新评分/方向/强度 |
| `{{market_regime}}` | 沪深300 PE 分位、涨跌家数比、两融 7 日变化 |
| `{{fund:<id>}}` | 指定基金最新分析详情（评分/信号/因子/建议） |

**导入格式**（前端「导入 JSON」粘贴，按名称 upsert；`tool_spec` 可选，填后即注册为 Agent 工具 `skill_<id>`）：

```json
[
  {
    "name": "深度基本面分析",
    "description": "从持仓/风格/风险维度深度分析",
    "system_prompt": "你将扮演资深基金分析师…\n\n{{fund_pool}}\n\n{{market_regime}}",
    "enabled": true,
    "tool_spec": "{\"description\": \"获取本技能指导（需要时调用）\", \"parameters\": {\"type\": \"object\", \"properties\": {}}}"
  }
]
```

---

## API 概览

| 路径 | 方法 | 说明 |
|------|------|------|
| `/api/funds` | GET/POST | 基金池列表 / 新增 |
| `/api/funds/import` | POST | 批量导入 |
| `/api/funds/lookup-name` | GET | 按代码查名称与类型（新增基金时的即时校验，单只请求） |
| `/api/funds/{id}` | PUT/DELETE | 更新 / 删除 |
| `/api/funds/batch` | PATCH | 批量启用/停用 |
| `/api/funds/detail` | GET | 基金阶段涨幅列表（优先缓存） |
| `/api/funds/detail/status` | GET | 基金详情缓存状态 |
| `/api/funds/{id}/holdings` | GET | 基金最新季度持仓 |
| `/api/funds/{id}/manager` | GET | 基金经理信息 |
| `/api/funds/change-summary` | GET | 持仓调仓 + 经理变更摘要 |
| `/api/funds/refresh-details` | POST | 触发后台刷新所有基金详情（阶段涨幅 + 扩展数据 + 持仓 + 经理），立即返回，前端轮询进度 |
| `/api/funds/refresh-details/status` | GET | 查询后台刷新进度（status/total/done/current/message/updated_at） |
| `/api/funds/{id}/refresh-themes` | POST | 重新抓取天天基金主题标签 |
| `/api/funds/realtime` | GET | 实时净值预估（场外 fundgz/持仓自算，场内 ETF 行情；force 跳过缓存） |
| `/api/funds/export` | GET | 基金池导出 JSON（与 import 配套迁移/备份） |
| `/api/funds/extended-detail` | GET | 基金扩展详情（累计收益走势 / 规模变动 / 持有人结构 / 资产配置，仅活跃基金） |
| `/api/funds/etf-scan` | GET | 全市场 ETF 扫描三榜单（量价齐升/资金流入/换手异动，交叉标注已持有）。返回体自带空原因字段：`enabled`/`reason`（开关关闭）、`error`（快照不可用，含熔断源与剩余秒数）、`snapshot_rows`/`skipped_no_fields`（收到多少行、多少行因缺场内量价字段未参与排名） |
| `/api/funds/holding-overlap` | GET | 重仓股重叠度排行（基金 PK 页抱团识别） |
| `/api/funds/xray` | GET | 组合 X 光：个股穿透 HHI / 两两 Jaccard 重叠 / 经理公司集中度 / 多样化评分 |
| `/api/funds/concept-map/*` | GET/POST/DELETE | 概念板块成分映射：progress 进度 / import 起步数据 / fetch 手动抓取 / export 导出 / 清空 |
| `/api/analysis` | GET | 查询分析结果 |
| `/api/analysis/latest` | GET | 最新分析结果 |
| `/api/analysis/summary` | GET | 市场概况汇总（信号TOP10 + 资金流 + 板块排行 + 涨跌分布 + 成交额） |
| `/api/analysis/trigger` | POST | 手动触发分析（同步返回全部结果） |
| `/api/analysis/trigger-stream` | POST | 手动触发分析（SSE 流式推送，逐块返回结果） |
| `/api/analysis/refresh-summary` | POST | 后台刷新行情缓存数据（资金流 + 板块排行 + 涨跌分布 + 成交额） |
| `/api/analysis/export` / `import` | GET/POST | 历史报告导出备份 / 恢复导入（JSON，含全部因子评分与信号） |
| `/api/analysis/market-regime` | GET | 市场环境快照（PE 分位 / 涨跌家数比 / 两融 7 日变化） |
| `/api/analysis/compare` | GET | 基金 PK（2~10 只：双窗口年化/回撤/夏普 + Beta/Alpha/信息比率 + 规模与机构占比） |
| `/api/analysis/advice-eval` | POST | 回填到期建议的实际表现并尝试阈值校准（每周六 01:00 自动跑，无到期样本时 0 请求；这里的手动入口同一条链） |
| `/api/analysis/advice-stats` | GET | 建议命中率与阈值校准状态（`by_mode` 里 `abs`/`excess` 双口径并存，历史两列都已在库；`by_kind` 拆出与沪深300 可比 / 仅绝对涨跌两只分母，Q15） |
| `/api/analysis/panel/{fund_id}` | GET | 基金评审团：13 位规则评委投票 + 按类型加权共识 + 分歧度（零新增上游请求，数据缺失评委显式弃权）；`?log=true` 共识落 advice_log 进命中率闭环 |
| `/api/analysis/weekly-report` | GET | 基金池周度复盘（`fmt=html`默认可视化页面 / `json` 结构化；`week_end=YYYY-MM-DD`；四个默认关闭的增强开关 `policy` / `narrate` / `calendar` / `save`；`force=true` 突破 1h 缓存） |
| `/api/weekly-report/config` | GET/PUT | 周报调度配置（开关/周六时间/四个增强项）；PUT 后自动重新注册定时任务 |
| `/api/weekly-report/status` | GET | 最近一次生成状态（含分步骤错误与数字回查结果）+下次运行时间+已存报告数 |
| `/api/weekly-report/run` | POST | 立即生成一次（用已保存的开关；归档到本周周日；约 3~8 分钟，前端超时 12 分钟） |
| `/api/weekly-report/reports[/{week}]` | GET | 已存报告列表 / 打开（零上游请求；week 键校验 YYYY-MM-DD 防路径穿越） |
| `/api/analysis/advice-hit-mode` | GET/PUT | 命中口径读写：`excess`=相对沪深300超额（默认）/ `abs`=绝对涨跌旧口径（Q7 回滚键，只影响此后回填；QDII/债券/商品的 `benchmark_kind=abs` 由代码档位单独决定，不受该开关影响） |
| `/api/backtest/{id}` | GET | 信号回测（含有效性评分） |
| `/api/factors` | GET/POST | 因子列表 / 新建；配套 `/api/factors/{id}` PUT 编辑 / DELETE 删除（两者对不存在的 id 一律 404。删除**不校验权重**：直接删掉一个还带权重的 active 因子会让总权重从 8.3 往下掉，而阈值按 `total_weight / threshold_ref_total_weight` 等比折算 ⇒ 门槛跟着缩，等于变相放宽信号。要下线一个因子先把权重置 0 或停用（加权只读 `status="active"` 的因子，停用即置 `disabled`） |
| `/api/factors/export` | GET | 因子导出 JSON |
| `/api/factors/import` | POST | 因子导入 JSON |
| `/api/report-config` | GET/PUT | 报告配置项（19 项开关。分组口径两处不一致，改配置前要知道：报告引擎文档串按 5 基金 + 9 市场，推送侧 `push_service.FUND_ITEMS/MARKET_ITEMS` 按 7 基金（多 `top10_change`/`fund_daily_change`）+ 12 市场（多 `fund_realtime_top10`/`market_temperature`/`us_market_timing`）——同一项在两份清单里的维度归属可以不同） |
| `/api/analysis/review` | GET | 投资复盘（start_date/end_date/fund_ids） |
| `/api/analysis/caliber` | GET/PUT | 收益口径（净值分红复权开关 + 基准股息率，Q11 回滚键） |
| `/api/analysis/shadow-config` | GET/PUT | 影子评分开关与口径变体（注册表 + 切换判据常量 + `variant_descriptions` 口径说明 + `caliber_params` 各变体参数取值/区间/越界标记；`system_config.shadow_scoring_enabled`，非法变体名 400） |
| `/api/analysis/shadow-divergence` | GET | 每日口径分歧报表（days=1..60，旧→新方向迁移矩阵、分档迁移、按变体统计；判据一自动判定 = 末尾连续 5 个**A 股交易日**（读库内 `holiday_calendar`，休市轮次标 `trading_day=false` 不计）的合并分歧率 Wilson 单侧 95% 上界 < 15%，输出 `criterion_rows/criterion_divergent/criterion_pct/criterion_upper_pct/criterion_tolerance(-1=零分歧也不可)/criterion_tolerance_note/consecutive_days/criterion_window_complete`；纯本地 SQL） |
| `/api/backtest/batch/results` | GET/DELETE | 自动回测批量结果（逐基金完成时间） |
| `/api/backtest/batch/config` | GET/PUT | 自动回测配置（开关/防封间隔） |
| `/api/backtest/batch/run` | POST | 手动触发全量回测（409=运行中） |
| `/api/backtest/batch/status` | GET | 全量回测是否仍在后台运行（前端据此分开两个轮询，不必每秒拉逐基金结果表） |
| `/api/backtest/config/measurement` | GET/PUT | 回测度量口径（Q6：`backtest_carry_position` 仓位延续 / 样本下限）与默认值，保存即对下一次回测生效 |
| `/api/backtest/config/fee` | GET/PUT | 回测费率参数（调仓成本口径） |
| `/api/ai/chat` | POST | AI 对话 |
| `/api/ai/conversations` | GET | 会话历史（按 conversation_id） |
| `/api/ai/skills` | GET/POST | AI Skill 列表 / 新建 |
| `/api/ai/skills/import` | POST | Skill 批量导入 JSON（按名称 upsert） |
| `/api/ai/skills/{id}/toggle` | PATCH | Skill 启用/禁用 |
| `/api/ai/skills/{id}` | PUT/DELETE | 更新 / 删除 Skill（含 `tool_spec` 工具化注册） |
| `/api/ai/agent/run` | POST | AI 分析 Agent（SSE 流式，ReAct 多轮工具调用；内置任务 factor_audit/rebalance/daily_brief + 自由提问） |
| `/api/ai/agent/tools` | GET | Agent 内置工具清单（15 个；工具化 Skill 按运行注入，不在此静态清单） |
| `/api/ai/agent/conversations` | GET | Agent 会话列表（按 conversation_id 分组，含预览/轮次/最近时间） |
| `/api/ai/agent/factor-audit` | GET | 因子诊断统计（RankIC/胜率/whipsaw，纯 Python 引擎；IC 走**非重叠周期**采样，返回 `days`/`n_days_valid`/`sampling`、`rank_ic_ir_annualized`、`rank_ic_p_value`、`rank_ic_q_bh`、`significant`，无前端诊断表，结果由 Agent 以 Markdown 表输出） |
| `/api/ai/agent/rebalance` | GET | 调仓分析四清单（真实持仓或基金池等权近似） |
| `/api/positions` | GET/POST | 我的持仓列表 / 建仓 |
| `/api/positions/{id}` | PUT/DELETE | 编辑 / 删除持仓 |
| `/api/positions/import-csv` | POST | 支付宝/天天基金 CSV 批量导入（表头别名识别、池外代码逐行跳过） |
| `/api/push-channels` | GET/POST | 推送渠道列表 / 新建；配套 `/api/push-channels/{id}` PUT/DELETE、`/{id}/test` POST 发一条测试消息 |
| `/api/schedules` | GET/POST | 调度计划列表 / 新建；配套 `/api/schedules/{id}` PUT/DELETE |
| `/api/system` | GET/PUT | 系统配置（AI 开关、模型、API Key） |
| `/api/system/scoring-config` | GET/PUT | 评分阈值配置 |
| `/api/system/quality-config` | GET/PUT | 质量过滤参数配置（**API 元数据** 49 个数值参数分 10 组：前置否决棺材钉/心电图/清盘、净值新鲜度、因子修正、动态阈值、市场环境阈值、持有期与赎回费、固定偏置、影子口径2C；含场外申购降级开关与市场三因子适用范围开关 `market_factors_a_share_only`。页面按 `CATEGORY_ORDER` 只渲染 9 组，「影子口径2C」与非数值型键（list 型 `redemption_fee_ladder`、dict 型 `redemption_fee_ladders`）都不在页面上，需经 `quality_filter_config` JSON 覆盖） |
| `/api/system/error-logs` | GET/DELETE | 错误日志查询（分类/模块筛选）/ 清空；配套 `/error-logs/count` 未读徽标、`/error-logs/download` 下载、`POST /error-logs` 前端异常上报 |
| `/api/system/feature-flags` | GET/PUT | 提示功能开关（「场内提示与扫描」「场外提示与高低估」，关闭即停发对应数据源请求） |
| `/api/system/index-valuations` | GET | 宽基指数高低估分位卡片（该指数 PE 在乐咕**月频全历史序列**的分位 + 样本月点数；`?force=true` 突破 1h 缓存）；配套 `/api/system/market-temperature` GET 中证800 市场温度计（PE+PB 滚动 10 年分位 → 参考权益仓位 + 五档行动参考 + 分档历史证据，同样 `?force=`，**只读展示用，不产出基金级信号**） |
| `/api/system/us-market-timing` | GET | 美股择时风险面板（标普500 + 纳斯达克100：**本月动作 `action`（做什么/恢复条件/别做）+ `next_check`（下一月末复核）** + 美元价月末点 vs MA12/MA18 的趋势档 + VIX 水平与方向 + 逆向加仓提示 + 防御的历史代价；动作是月频节奏规则，同样 `?force=` 突破 1h 缓存，**只读展示用，不产出权益比例**；VIX 境外源失败时自动降级为只报趋势） |
| `/api/system/connectivity` | GET | 数据源连通性测试（主动打一次外部接口，注意别在冷却期反复点） |
| `/api/system/data-source-health` | GET | 数据源运行时健康快照（冷却/降级/调度器当日熔断/缓存新鲜度，零网络请求） |
| `/api/holiday` | GET | 查看已同步的调休/节假日日历（`?year=2026`） |
| `/api/holiday/config` | GET/PUT | 调休同步配置（同步地址 / 自动同步时间 / 开关 / 最近同步时间） |
| `/api/holiday/sync` | POST | 后台手动同步调休日历（不受自动开关限制，可指定 year/url） |
| `/health` | GET | 健康检查 |

---

## 数据源链

```
请求数据 → DataSourceManager
  主 → AKShare（东财，按 fund_type 路由 ETF/OTC，另一方自动降级）
  备 → JoinQuant 聚宽（需账号，jqdatasdk）
```

任一源连续失败后降级，冷却期满（`_RECOVERY_COOLDOWN` = 5 分钟）由 `adapter.probe()` 决定复原还是继续冷却（探测未通过则重新计时，不会一到点就撞回被封接口）。

**「这个代码没有记录」不是源故障**：`get_fund_data` 抛 `NoDataError` 表示确定性空结果（如已清盘代码），降级链不 `mark_degraded`、
也不轮询备源（两家源覆盖的是同一个公募基金全集，主源说没有时备源基本也没有，为死代码逐个请求只是徒增上游压力），直接上抛交调用方
按无数据跳过并归 `data_missing` 埋点。旧实现把任何异常都当源坏了 —— 池里一只清盘代码就能让 AKShare 整源降级 5 分钟，之后的基金全打备源并推"数据源故障"告警。

**数据源合约**（`backend/data_sources/base.py`）：`available` 属性**必须是纯内存判断**，不得发起网络请求 —— 它在 async 路径被降级链高频读取；真实连通性校验放 `async probe()`，实现要求单次、轻量、自带失败冷却，不得成为新的请求风暴源（限流/jitter/退避等防封禁预算一律保留）。运行时冷却与降级状态可在 /system「数据源运行时健康」卡片只读查看。

基金导入时自动根据代码前缀标记场内/场外类型（fund_type），查询时直接路由到对应接口，无需轮询降级。

---

## 配置说明

### 环境变量

| 环境变量 | 必填 | 默认值 | 说明 |
|---------|------|--------|------|
| `FUND_QUANT_DATABASE_DIR` | 否 | `data/` | 数据库目录 |
| `FUND_QUANT_DATABASE_NAME` | 否 | `fund_quant.db` | 数据库文件名 |
| `FUND_QUANT_HOST` | 否 | `0.0.0.0` | 服务监听地址 |
| `FUND_QUANT_PORT` | 否 | `8000` | 服务监听端口 |
| `FUND_QUANT_DEBUG` | 否 | `false` | 调试模式 |
| `FUND_QUANT_CORS_ORIGINS` | 否 | `http://localhost:5173,...` | CORS 允许的来源 |
| `JOINQUANT_USER` | 否 | — | 聚宽账号（备用数据源） |
| `JOINQUANT_PASSWORD` | 否 | — | 聚宽密码 |

> AI 模型/API Key 通过 Web 界面「系统设置」配置（存 system_config 表）；飞书 Webhook 及签名通过「推送配置」渠道管理——三者均**不再从 .env 读取**（旧 `DEFAULT_AI_MODEL` / `DEFAULT_AI_BASE_URL` / `FEISHU_WEBHOOK_URL` / `FEISHU_WEBHOOK_SECRET` 已移除）。时区由 docker-compose 的 `TZ=Asia/Shanghai` 注入。完整项见 `.env.example`。

### 运行时配置（数据库存储）

以下配置存储在 `system_config` 表中，可通过前端「系统设置」页面动态调整：

- AI 开关（`ai_enabled`）
- AI 模型名称（`ai_model`，支持 deepseek / glm / tongyi / openai）
- AI API Key（`ai_api_key`）
- AI API 基础 URL（`ai_base_url`）
- 系统设置页提供可视化配置卡片，支持预设模型快速切换
- 评分阈值（`scoring_thresholds`，五档对称阈值 JSON，末档 heavy_sell 为 catch-all `min_score=-8.5`，对齐钳位下界；旧值 -6.4 由启动迁移自动归一）
- 质量过滤参数（`quality_filter_config`，49 个数值参数覆盖 10 组：棺材钉 / 心电图 / 清盘 / 净值新鲜度 / 因子修正 / 动态阈值 / 市场环境阈值 / 持有期与赎回费 / 固定偏置 / 影子口径2C；非数值键同样在这份 JSON 里覆盖：list 型回滚键 `redemption_fee_ladder`、dict 型分档阶梯 `redemption_fee_ladders`）
- ⚠️ **关键约束**：`quality_filter_config.base_sell_threshold` 必须等于五档阈值的中性下界 **-1.5**（对应「适度减仓 / 卖出」）。若写成 `-3.0`，`(-3.0, -1.5]` 整个区间会被错归「观望」，导致**永久不出现卖出信号**。当前配置：`{"base_buy_threshold": 1.5, "base_sell_threshold": -1.5, "threshold_ref_total_weight": 8.3}`（参考总权重配置后，买卖阈值随 active 因子总权重等比折算，调权重不再平移边界；详见文末「修复记录」）。
- 调休/节假日同步配置（键名 → 默认值）：
  - `holiday_sync_url` → `https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/{year}.json`（数据源地址，`{year}` 占位符在抓取时替换为年份；可选 timor.tech 等兼容格式）
  - `holiday_auto_sync_time` → `03:00`（每日自动检查时间，HH:MM）
  - `holiday_auto_sync_enabled` → `true`（自动同步开关；成功后保持开启，由 `holiday_last_sync_at` 做 7 天节流）
  - `holiday_last_sync_at` → 空（最近一次同步时间，ISO 时间戳）
  - 同步数据落 `holiday_calendar` 表（`holiday_date` 唯一，`is_off_day` 表示休市/补班开市），通过 `GET/PUT /api/holiday/config` 与 `POST /api/holiday/sync` 管理。

---

## 性能优化与并发控制

针对 40-60 只基金批量分析时出现的线程池耗尽、超时堆积、调度计划严重延迟等问题，系统实现了完整的并发控制架构。

### 核心组件：`backend/utils/concurrency.py`

| 组件 | 作用 |
|------|------|
| `_AKSHARE_POOL` | akshare 专用独立线程池（16 workers），与 asyncio 默认线程池隔离，防止 akshare 卡死耗尽默认池 |
| `_AKSHARE_SEM` | 全局信号量（并发 5），替代原全局时间戳串行限流，允许合理并发 |
| `run_with_timeout()` | 强制超时保护（默认 25s），超时后释放线程槽位，防止死连接无限挂起 |
| `run_batch_with_timeout()` | 批量并发 + 超时的备用工具；**当前全仓无调用方**（实际批处理走 `asyncio.gather` + `run_with_timeout`），列在这里只是说明它不是链路上的限流点 |
| `random_ua()` / `rotate_ua_for_akshare()` | User-Agent 轮换，降低反爬风险 |
| `shutdown_pool()` | 应用关闭时清理线程池 |

### 共享数据缓存（asyncio.Lock + 双重检查）

以下全市场共享数据使用类级缓存 + asyncio.Lock 双重检查模式，51 只基金并发时只发 1 次网络请求：

| 缓存项 | TTL | 锁粒度 | 说明 |
|--------|-----|--------|------|
| 基金名称（场外） | 1h | 全局锁 | `fund_open_fund_rank_em` 批量拉取，内存 + JSON 文件双重持久化 |
| 基金名称（ETF） | 1h | 全局锁 | `fund_etf_spot_em` 批量拉取 |
| 国债收益率 | 1h | 全局锁 | 复用 `_index_value_cache` 中的 000300 数据，0 次额外请求 |
| 沪深300基准 | 1h | 全局锁 | `stock_zh_index_daily`，全市场共享基准 |
| 指数估值（PE） | 1h | 按 index_code 分锁 | `stock_zh_index_value_csindex`，同指数多 ETF 不重复请求 |
| 沪深300 PE 历史序列（估值分位） | 6h | 类级 | 主源 `stock_index_pe_lg`（乐咕月频）→ 降级 csindex；长表序列，1h 快照 TTL 若不带这层缓存，每天 24 次快照就拉 24 遍同一段历史 |
| 失败冷却（负缓存） | 120s | 类级 | 指数估值 / 场外申购状态整批取数失败（含"接口通了一行没有"）后静默 2 分钟；`MarketService` 的降级链失败记忆默认**不随定时推送清空**，只有手动「刷新数据」传 `include_failures=True` 才解除 |

### 批量并发获取

- **分析流程**（`analysis_service.py`）：`asyncio.gather` 并发获取基金数据，季度数据加载 + 因子计算保持串行（AsyncSession 非并发安全）
- **基金详情刷新**（`fund_refresh_task.py`）：`asyncio.gather` + `Semaphore(5)` 并发刷新，每只基金独立 `async_session_factory()` 避免 AsyncSession 并发冲突
- **仪表盘资金流**（`market_service.py`）：信号量并发限流替代全局时间戳串行，超时从 45s 降至 25s

### Docker 构建优化

镜像源是**构建参数**而不是写死的 `sed`（`backend/Dockerfile`）：默认走官方 `deb.debian.org` / `pypi.org`，
因为 CI 与 GHCR 的 runner 在海外，那才是它们的速度来源；国内设备本地构建才在
`docker-compose.yml` 的 `build.args` 里传 `APT_MIRROR_HOST=mirrors.aliyun.com` +
`PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/` 切阿里云（构建时间从 20+ 分钟降到 2-3 分钟）。
另保留 `gcc/g++/libffi-dev` 构建链：`py-mini-racer` 等依赖没有 aarch64 预编译 wheel，删掉这层
arm64 镜像直接构建失败 —— 别把它当"精简镜像"清理掉。

### 性能基准（51 只基金）

| 场景 | 优化前 | 优化后 |
|------|--------|--------|
| 仪表盘数据加载 | TimeoutError（线程池耗尽） | < 1s |
| 基金详情批量刷新 | 严重延迟 / 无响应 | 60-90s |
| 全量分析任务 | 15+ 分钟（含 229 次超时重试） | 2-4 分钟（0 次超时） |
| 共享数据网络请求 | 51 次/项（缓存穿透） | 1 次/项 |

---

## 关键设计原则

1. **价值为主，动量辅助**：PE 低估 + 高 FED + 动量确认
2. **可配置**：所有因子参数、信号阈值、权重在 UI 中可调
3. **数据容错**：多源链自动降级
4. **前后端解耦**：因子配置 → 因子引擎 → 评分引擎 → 报告引擎，各层独立
5. **异步非阻塞**：FastAPI + 异步 SQLAlchemy + aiosqlite
6. **API 调用缓存**：高频数据源 API 自动缓存（全量基金列表 1h TTL），避免重复请求触发限流
7. **配置不写死**：敏感信息通过 `.env`，运行时配置通过数据库存储
8. **缓存优先展示**：仪表盘行情数据、基金阶段涨幅均持久化缓存，页面加载直接展示 + 时间戳，手动/定时触发刷新
9. **安全加固**：连通性测试含 SSRF 防护（内网地址校验），反爬虫补丁自动加载
10. **线程池隔离**：akshare 调用使用专用独立线程池，与 asyncio 默认线程池隔离，防止数据源卡死拖垮整个应用
11. **共享数据复用**：全市场共享数据（国债收益率、基准指数、估值）类级缓存 + asyncio.Lock 双重检查，避免 N 只基金 N 次重复请求
12. **强制超时保护**：所有外部数据调用均通过 `run_with_timeout` 包裹，超时后释放资源，永不无限挂起
13. **失败也要有记忆**：取数失败必须推进负缓存/冷却时间戳，否则前端轮询会把一次风控抖动放大成请求风暴；部分成功**按 key 合并**
    （指数按名、基金按代码）沿用上一轮条目而不是整表覆盖；行情五板块全空的帧**不落库、不推进 `updated_at`**
    （"全 None + 刚刚更新"会让故障伪装成数据已最新）
14. **缺数据必须可区分**：因子 `data_valid=False`（数据不足取的中性 0）从计算一路透传到落库 JSON、schema、报告、AI/Skill 上下文与推送；
    市场环境的估值分位随 `valuation_sample_points` 一起出，否则两个 0.4 不是同一个置信度
15. **防封禁白名单跟着上游主机走**：`eastmoney_patch._TARGET_DOMAINS` 决定哪些请求获得 UA 轮换 / `nid18` Cookie / Referer / 抖动 / 兜底超时。
    akshare 的接口散在 push2、push2his、**push2delay**、datacenter(-web)、api.fund、fundf10 等多个主机上，**接一条新 akshare 接口就要核对它实际打的主机在不在名单里** ——
    漏配不报错，只会静默裸 UA 直连，被 RST 后表现为"该功能恒空"。同一主机名同步进 `connectivity_service.TARGETS`，否则连通性诊断看不到这一路。
    推论：**任何对上游的手工探测必须走应用内已打补丁的链路**，`curl`/裸 `requests` 探测会把探测机自己打进黑名单
16. **空结果要能自证原因**：任何"0 条"端点都得把 *为什么是 0* 放进返回体（关闭→`reason`、源不可用→`error` 带熔断源与剩余秒数、
    收到但无字段→`snapshot_rows`/`skipped_no_fields`），前端逐态渲染。同形的空态会把"功能被关"读成"策略没选出东西"

---

## 修复记录（2026-07-22）

### 1. 信号永远无卖出（已修复，两次根因）

- **一次根因（2026-07-19）**：`backend/engines/quality_filter.py` 中 `QUALITY_CONFIG["base_sell_threshold"] = -3.0` 与五档阈值的「适度减仓」边界 `-1.5` 不一致，导致 `determine_signal` 要求 `score <= -3.0` 才卖出；实测最低分仅 `-2.3`，整个 `(-3.0, -1.5]` 区间被错归「观望」，永久不出现卖出信号。
- **一次修复**：代码默认值改为 `-1.5`（commit `caf53a5`），并**固化进数据库** `system_config.quality_filter_config = {"base_buy_threshold": 1.5, "base_sell_threshold": -1.5}`，使前后台一致、防止前台「保存」覆盖回旧值。
- **验证**：修复后 025657（国金智远量化选股混合A）等 `score <= -1.5` 的基金正确判为「适度减仓 / 卖出」。
- **二次根因（2026-08-15 复现）**：阈值改回 -1.5 后**仍 0 卖出**。因子计算与数据获取完全正常（数据非瓶颈），但当时激活的 7 因子中 6 个是截面相对 z-score（同一基金池内互相抵消≈0），唯一绝对因子 `drawdown_recovery` 在普涨市恒为 +1.0（白送 +0.8 地板），`trend_consistency`(权重0.5) 是唯一可负项（最差 -0.5）。理论最低加权分≈-0.5，远低于卖出阈值 -1.5 → 卖出在数学上不可达。
- **二次修复**：激活因子集须含「双向绝对因子」。已在 `backend/database.py` 的因子种子（`new_factors_config` 迁移块 + 空库初始化块）中补齐 `macd_signal`（金叉+1.0 / 死叉-1.0，权重 0.5，normalization=none）。`init_db` 的迁移块对已有库「缺失则补齐」——自动激活该因子且**不破坏用户已调的权重/启用状态**；新库亦默认含之。走弱基金（死叉 + 相对池最弱）加权分可落到 -1.5 以下，卖出信号恢复。
- **验证**：因子集含 macd_signal 后，普涨市仍 0 卖出（正确，不该卖）；分化市中走弱的基金能被正确判为「适度减仓 / 卖出」。

### 2. 历史报告导出接口 500（已修复）

- **根因**：`backend/routers/analysis.py` 的 `export_analysis` 调用 `payload.model_dump_json(indent=2, ensure_ascii=False)`。Pydantic v2 的 `model_dump_json()` 不接受 `ensure_ascii` 参数（`ensure_ascii` 是 `json.dumps` 的参数），抛 `TypeError` → `GET /api/analysis/export` 返回 500。
- **修复**：改为 `json.dumps(payload.model_dump(), ensure_ascii=False, indent=2)`（commit `27e0990`）。

### 已知问题（后续处理情况）

- **因子标准化不一致（2026-09 已修复）**：落库分值与按 `raw_value` 重跑截面 Z-score 曾存在偏差。已修复：`data_valid` 标记将数据不足基金**剔除出截面池**（不再以 0.0 哨兵值污染同池标准化），winsorize 改用 MAD 稳健界（单点离群真正钳位）；见 commit `f4ca015`。
- **部分基金因子塌缩（已缓解）**：价格历史不足或抓取超时的因子现以 `data_valid=False` 显式标记，剔除出截面池并按中性处理，报告低分统计同步采用 data_valid 口径；根因仍是数据完整性（akshare 超时/历史短），属外部约束。

---

## 修复记录（2026-08-05）

### 1. 定时推送周一不触发（已修复）

- **根因**：`backend/scheduler/task_scheduler.py` 的推送闸门用 `is_trading_day()`（内部 `chinese_calendar.is_workday`）判断，该方法会**额外跳过调休休息日**（如 2026-02-16、02-23、04-06、05-04、10-05 等调休周一），导致「调度计划填写 mon-fri 但每周一都没推送」。
- **修复**：推送闸门改为仅跳过周末（`if date.today().weekday() >= 5: return`），用户的 mon-fri 星期计划被如实尊重；调休周一虽非交易日，但属用户显式配置的工作日，照常推送（commit `0018a4c`）。
- **前端配套**：`frontend/src/pages/SchedulePlan.tsx` 的 cron 占位符从 `0 50 14 * * mon-fri`（6 字段非法）修正为 `50 14 * * mon-fri`（5 字段标准 APScheduler cron）。

### 2. 新增调休/节假日日历自动同步（新功能）

- **需求**：27 年调休无法预测，需从互联网官方通知源读取调休安排，后台可配置自动同步时间及地址，同步成功后不再自动同步，后期可手动触发。
- **实现**（commit `32dce80`）：
  - 新增 `backend/models/holiday_calendar.py`：`holiday_calendar` 表（`holiday_date` 唯一，`is_off_day` 区分休市/补班开市，`holiday_name`/`source`/`synced_at`）。
  - 新增 `backend/services/holiday_sync_service.py`：抓取并解析 NateScarlet/holiday-cn（默认，溯源 gov.cn）与 timor.tech 两种 JSON 格式；`sync_holiday_calendar` 幂等 upsert 当年+次年；`auto_sync_if_enabled` 仅在开关开启时执行，同步成功后自动置 `enabled=false`（只同步一次）。〔该语义已在 2026-10 审查中更正：`requests` 无 `resolution_callback`，当年的实现每次调用恒抛 TypeError，同步从未成功；现改为手动跟随重定向 + 7 天节流，见文末「修复记录（2026-10-02）」〕
  - 新增 `backend/routers/holiday.py`：`GET /api/holiday`（查看）、`GET/PUT /api/holiday/config`（配置）、`POST /api/holiday/sync`（手动同步，绕过开关）。
  - `backend/scheduler/task_scheduler.py` 注册 `holiday_auto_sync` 每日任务（在 `holiday_auto_sync_time` 触发）。
  - `backend/database.py` 迁移写入默认配置（`holiday_sync_url` / `holiday_auto_sync_time=03:00` / `holiday_auto_sync_enabled=true` / `holiday_last_sync_at`）。
- **验证**：py_compile + 导入冒烟 + upsert 幂等 + 自动同步成功后开关置 false 均通过；真实网络抓取受沙箱代理限制未实跑（生产环境按默认地址可达）。
- **说明**：当前推送闸门仍为「仅跳过周末」；`holiday_calendar` 数据尚未回接到推送闸门（如需「调休周一补班开市也推送 / 调休周六休市不推送」可后续接线，本次未改动用户既定行为）。

---

## 修复记录（2026-09）

### 1. 全项目四维审查（后端/量化/基础设施/前端）

分批修复：数据源降级链与断供埋点、量化配置真生效（signal_rules 注入、data_valid 截面池、MAD winsorize、阈值折算、复盘净值窗口锚定、回测陈旧信号丢弃）、realtime 同步 sqlite3 旁路收敛、SPA 目录穿越与 SSRF 等安全项、前端构建阻断与展示层修复。

### 2. 量化配置六项整改（commit `a0d3d3e`）

- **评分口径统一 ±8.5**：前端仪表盘/表头/文案/飞书推送全部对齐钳位范围（= 因子总权重 8.3 取整 8.5），评分配置输入框放宽至 ±9。
- **五档末档 catch-all -6.4 → -8.5**：与钳位下界对称；旧值在前端输入范围外且语义误导（真实卖出边界仍由质量过滤 -1.5 决定，行为不变）。启动迁移自动归一存量库。
- **场外申购可执行性约束（第零层新增）**：暂停申购/封闭期 → 买入信号降级为观望（附警告），限大额 → 仅警告；开关 `otc_pause_veto_buy`（默认开），复用申购状态 1h 缓存，数据源失败自动跳过不阻塞分析。
- **`threshold_ref_total_weight=8.3`**：买卖阈值随因子总权重等比折算，此后增删因子不再整体平移边界。
- **质量过滤配置页补「市场环境阈值」分组**（7 组 38 参数全量可见）；清理 `buy_threshold`/`sell_threshold` 死配置键（种子与存量行均删，真正生效的是五档与质量过滤动态阈值）。

### 3. 其他

- 基金池标签排版整改：主标签前置去重、赛道 chips 全量展示统一配色、覆盖率与 ×N/% 口径 Tooltip 说明。
- 错误日志测试隔离：pytest 埋点写入重定向临时库，不再污染生产 `error_logs`（并一次性清理历史污染行）。

---

## 修复记录（2026-10-02）

外部审查报告 `docs/CODE_REVIEW_2026-10-01.md`（2 P0 / 27 P1 / 19 P2 / 5 P3）逐条核实后的**第一批整改**，
完整逐条说明见 `docs/CHANGELOG.md` 同日期小节。

### 1. 三条"纸面防线其实从未生效"

- **调休同步从未成功**：`fetch_holiday_json` 把 httpx 独有的 `resolution_callback` 传给 `requests.get`，每次调用恒抛 `TypeError`，
  被按年 `except` 吞进 errors 列表 → `holiday_calendar` 一次也没落过库。改为 requests 手动跟随重定向（≤5 跳，逐跳 SSRF 校验）。
- **自动同步"成功后关开关"**：次年安排当年才公布，一次性同步必然拿不到，跨年后交易日闸门只能回退 `chinese_calendar`
  （年份覆盖到期即退化成"周一至周五"，法定节假日照跑整轮全量分析）。改为保留开关 + `holiday_last_sync_at` 7 天节流。
- **AI token 预算形同虚设**：流式不带 `stream_options` 时 usage 恒为 0，Agent 的 `token_spent += (p+c) or 1` 只等于轮数（≤15），
  12 万预算与 `budget_exhausted` 事件永远不可达。现默认索要 usage，端点不认识时自动降级并记住，两头都拿不到则按
  `estimate_tokens`（CJK 1 字≈1 token，其余 4 字符≈1，宁高不低）估算。

### 2. 三条"看起来对"的静默错数据

- **场外净值改为分红复权口径**（`build_forward_adjusted_nav`，纯 Python、零额外请求）：裸 DWJZ 在除息日把分红记成暴跌
  （实测 004815 真实 +0.74% → -3.80%），动量/回撤/波动/MACD/截面分位同时被污染。展示字段仍是官方单位净值。
  ⚠️ **分红型场外基金的信号会因此漂移**，历史 `analysis_results` 与新记录不同口径。
- **估值分位从未算出过真实值**：csindex 单源 + `_MIN_PE_POINTS=250` 门槛永远过不了。现主源乐咕月频滚动 PE、窗口近 10 个日历年，
  并新增 `valuation_sample_points`（本地实测：分位 0.5833 / PE 12.48 / 120 样本）。
- **失败不留记忆 + 部分成功整表覆盖**：指数估值/申购状态失败不推进时间戳（前端轮询放大成请求风暴）→ 120s 负缓存；
  指数按名、阶段涨幅与扩展详情按代码合并；行情五板块全空帧不落库、不推进 `updated_at`；
  `MarketService.clear_cache(include_failures=)` 默认保留失败记忆，只有手动刷新才解除。

### 3. 契约与展示口径

- `NoDataError`：代码级空结果不再降级整源、不再轮询备源，分析侧降为 info 日志并归 `data_missing` 埋点。
- `data_valid` 全链路透传（落库 JSON → schema → 报告重建 → Agent 工具 → AI/Skill 上下文 → 推送），`quality_filter` 重建波动率因子时不再洗回 True。
- AI 提示词里的因子明细从未出现过（对 `{code: {name,score}}` 形态恒抛 `TypeError` 被静默吞）→ 抽出 `top_factor_lines_for_prompt`，兼容三种历史形态。
- PK 表亏损基金没有年化收益（`total <= 0 → None`）→ 只对净值归零判无定义。
- 回测页三项一次性加载与运行期轮询拆成两个 effect，空闲期不再常驻定时器。

### 4. 回归与第二批

- `pytest -q` 499 passed（新增 `tests/test_no_data_error.py`、`tests/test_cache_merge_and_negative_cache.py`，
  conftest 补 `real_valuation_services` fixture：驱动服务内部逻辑时解除 autouse 网络补丁，网络层仍由用例 stub，零真实请求）；
  `npm run build` 通过，前端改动均浏览器实测取证。
- **第二批 14 项量化口径变更**（市场三因子去重、回测基线、建议命中率、调仓权重与赎回费阶梯、复权口径统一等）
  当时**只做设计与取证**：`docs/QUANT_DECISIONS_2026-10.md`；〔已于同日按 2A/2B/2C/2D 四批开发完成，见下方「第二批」小节〕

---

## 修复记录（2026-10-02 第二批：量化口径 14 项）

设计、逐条取证与回滚键见 `docs/QUANT_DECISIONS_2026-10.md`（§0.1 是落点索引），逐条说明见 `docs/CHANGELOG.md`
同日期小节。按用户裁定的顺序开发：**2A 度量（Q6/Q7/Q11）→ 2B 防线（Q8/Q9/Q10）→ §3 影子评分层 → 2C 评分结构（只入影子）→ 2D 卫生（Q5/Q12/Q13/Q14）**。

- **2A 度量先准**：回测无信号日沿用最近信号仓位、三条基线（满仓/静态半仓/策略）与样本下限闸门，头条指标改 `excess_vs_static_half`；
  建议命中率改**超额口径**（与沪深300 比同区间）+ 固定"其后第 30 个净值日"窗口，`advice_hit_mode` 一键回滚；
  复盘/PK/回填三条链路统一到**分红复权 + 基准含息**（`caliber_service` 唯一口径源，报告头三行口径由后端生成、前端与 AI 照抄）。
- **2B 防线补齐**：棺材钉恢复期未观测满 60 交易日**不判定**只标注；净值 as-of 落后 >5 交易日标注 / >10 跳过评分并埋点
  （交易日计数走库内 `holiday_calendar`，零上游请求），落 `analysis_results.nav_as_of_date`；
  调仓工单改**市值权重**（净值只读 `FundRealtimeService.peek_cached_nav()` 缓存，**禁止为权重逐只拉净值**）+ 去 `1.0` 哨兵
  + 持有期/阶梯赎回费门槛（`first_buy_date` 为唯一输入，未填显示"持有 —"、不得默认 0 天）。
- **§3 影子评分层**：同一轮用两套口径各算一次，新口径**只写 `shadow_*` 可空列**，生产 `weighted_score/signal_direction` 一字不动；
  变体注册表 + 每日分歧报表（3 条本地 SQL：日期 + 明细 + 库内休市日）+ `GET|PUT /api/analysis/shadow-config`、`GET /api/analysis/shadow-divergence` + 「评分配置」页影子口径卡。
  报表里判据一的样本窗口**按 A 股交易日历数**（读库内 `holiday_calendar`，周末与法定节假日轮次仍展示但标 `trading_day=false`、不进连续，
  漏跑一个真实交易日同样打断连续）——否则长假里手点五轮就能把判据一刷满。
- **2C 评分结构新口径 `caliber_2c`（注册为影子变体，生产未切）**：市场三因子退出加权和（Q2，影子侧参考权重成对 8.3→6.0）、
  动量簇权重上限 + 趋势改乘性符号位（Q3）、阈值按有效权重折算且覆盖率 <60% 记 `skip`（Q4）、五档只驱动建议措辞（Q1）。
  **生产 `threshold_ref_total_weight` 仍是 8.3**；切换判据：连续 5 个**交易日**的合并分歧率 Wilson 单侧 95% 置信上界 <15%（2026-10-02 定案，替代原"逐日 <15%"），或影子在 Q6 新基线上的超额不劣于旧口径（判据二仍需人工另跑）。
- **2D 卫生**：Q5 池内相对分标注、Q12 IC 非重叠采样 + 年化 IR + BH 校正、Q13 死配置清扫（`signal_rules` 适用性 / 分位单一定义 /
  MACD 文档 / `size_stability` 量纲 / 删除 `FundData.pb` 与 `volume_history`）、Q14 CI（pytest + npm build 两条 job）。
- **回归**：`pytest -q` **789 passed**（`TZ=UTC` 实测；本批 2A~2D 落地当时是 777，判据一定案又补了薄池/单日翻转用例），
  `tsc --noEmit` 干净，`vite build` 通过，前端改动逐页浏览器实测取证；
  全流程**零新增上游请求**（除既有的推送路径），未放宽任何限流/jitter/退避/冷却/熔断参数。
- **仍待用户处理**：`013149` / `162719` 两条持仓的**首次买入日期为空**，需在「我的持仓」行尾编辑里补录；补录前这两只的
  持有期与赎回费约束按设计不生效（显示"持有 —"）。

---

## 市场温度计的历史回放口径（为什么只做成"看"的）

2026-10-09 用乐咕中证800 的 **238 个月末点（2007-01 → 2026-10，含点位 + PE + PB，一次抓取即得）**
做了完整回放，结论决定了这个功能的边界：**只作市场层行动参考，不进生产信号**。

- **预热**：温度至少需 60 个月历史 ⇒ 有效起点 **2012-01**，之前没有温度可言（早期草稿里
  "2007-2010 策略年化 +2.5%" 那种行是预热伪值，作废）。
- **窗口是主变量**：同一份数据，扩展窗口当前 **41.0°**、滚动 10 年 **52.5°**，差 **11.5°**；
  且扩展窗口口径下 **>70° 档 n=0** —— "温度 >80 止盈"这类规则在长窗口里**永远不会触发**。
- **分档 → 其后 12 个月指数收益（滚动 10 年口径，point-in-time 计算，不用未来值定当位）**：

  | 温度档 | 重叠 n | 均值 | 中位 | 胜率 | 最差 |
  |---|---|---|---|---|---|
  | 0-20 | 54 | +19.5% | +10.1% | 72% | −13.7% |
  | 20-30 | 25 | +8.9% | +7.4% | 68% | −23.4% |
  | 30-50 | 51 | +9.1% | +7.8% | 72% | −17.2% |
  | 50-70 | 25 | **−15.8%** | −17.2% | **12%** | −36.3% |
  | >70 | 11 | −6.8% | −9.6% | 36% | −21.3% |
  | 无条件 | 166 | +7.7% | — | 60% | — |

  方向性成立（高温档随后一年明显更差），但**非重叠独立观测全期只有 14 个**（步长 12 月取样），
  分档后每档 1~6 个 —— 50-70 与 >70 各只有 1~2 个，统计上不足以下"期望收益"结论。
- **组合回放**（仓位 = 100−温度，10° 迟滞，债腿 3% 年化，起点 2012-01，无成本）：
  年化 **+6.04% / 最大回撤 −21.0% / 调仓 49 次（累计换手 8.1×）**；
  **静态同权重基线**（固定权益 65% = 策略平均仓位，非择时）+4.36% / −28.4%；
  买入持有 +4.27% / **−44.2%**。⇒ 真择时增量 **+1.68pp/年**（对静态基线），
  主要产出是**回撤从 −44% 压到 −21%**，不是收益。
- **两项会让收益端优势进一步变薄**：① 按 Q11 的 2.7% 股息常数把满仓也补上股息后，
  对持有的领先从 +1.77pp 缩到约 **+0.83pp/年**（择时时常只有半仓，吃不满股息）；
  ② 场外按 0.65%/单位单边费用计，年化从 +6.04% 降到 **+5.66%**。
- **分阶段**：只在下跌段跑赢（2015-17 +4.5pp、2017-19 +3.7pp、2022-24 +6.0pp），
  上涨段一律跑输（2012-15 −1.4pp、2019-22 −0.9pp、2024-26 −0.9pp）。
- 复现口径：`stock_index_pe_lg("中证800")` + `stock_index_pb_lg("中证800")`（akshare 1.18.63，
  走 py_mini_racer 日期 token，非东财域名），按 `日期` 内连接对齐；分位一律用
  `backend/utils/stats.percentile_rank_inclusive`（`<=` 含自身），且第 i 期只用 `[:i+1]` 的历史。
  仪表盘卡片里的「分档证据」表就是这段逻辑的在线版本（`forward_return_by_zone`），
  所以它随取数每天自己重算，不是硬编码常量。

---

## 美股择时风险面板的历史回放口径（为什么给动作而不给仓位数字）

2026-10-11 用**新浪美元价日线（`.INX` 2004-01 起 / `.NDX` 2014-02 起 / `.IXIC` 作含 GFC 的长窗代理）+ CBOE VIX 官方 CSV（1990 起）+ 中行 USDCNY（1994 起）**做了完整回放，
判据在跑之前定死（预注册），**三标的全部裁定"只做展示层，不输出权益比例"**。
被否掉的是"权益该到 100/75/50 哪个数"，**没有被否掉的是"破位当月先停买、不动存量"** —— 那是回放里成本最低且不依赖预测的那一半（见 `docs/US_TIMING_REPLAY_2026-10.md` §7），所以面板保留「本月动作」这一层。
完整数字、事件研究逐次明细与复现方法在 `docs/US_TIMING_REPLAY_2026-10.md`，脚本是
`scripts/us_timing_replay.py`（主表）与 `scripts/us_timing_checks.py`（币种翻档 / VIX 格子 / 收益归因），
两者只读 `data/us_timing_cache/` 里的缓存 CSV，**零上游请求**。

- **四处口径修正**（都是对本项目致命的，外部模板没有）：① 收益走**人民币**（QDII 持有人看到的是美元价回 × USDCNY，2022 年两口径差 9 个点；但**信号仍用美元价**，币种切换只让趋势翻档 2.7~5.0%，省掉一个 FX 请求 ⇒ 上游 4→3）；
  ② 减仓后的现金按**国内货币基金 1.5%/年**计息，不是 0% 也不是美元国债；
  ③ 调仓费用用本仓 `holding_fee.DEFAULT_FEE_LADDER` 的真实阶梯（申购 0.1%、赎回 <365 天 0.5% / ≥365 天 0.25%），约为常见文档 10bps 的 6 倍；
  ④ **无未来函数** + **配对基线**：第 t 月末定仓只作用于 t+1 月，且持有/静态两条基线必须在策略同一段月份上重算，否则差额全是样本长度差。
- **主结果（MA12·VIX30 三档，人民币口径含费）**：

  | 标的 | 窗口 | 持有 CAGR/回撤 | 择时 CAGR/回撤 | vs 持有 | **vs 静态同权** | 回撤改善 | 判据 |
  |---|---|---|---|---|---|---|---|
  | 标普500 | 2005-01~2026-09（261 月） | 9.54% / −55.8% | 9.05% / −42.0% | −0.49pp | **+0.11pp** | 24.7% | 三条过但噪声级 → 不给仓位 |
  | 纳指100 | 2015-02~2026-09（140 月） | 21.47% / −25.6% | 18.45% / −18.6% | −3.02pp | **−1.25pp** | 27.3% | ①③不过 → 不给仓位 |
  | 纳指综合 | 2005-01~2026-09（261 月） | 12.97% / −54.9% | 11.68% / −44.6% | −1.29pp | **−0.26pp** | 18.8% | ①③不过 → 不给仓位 |

  参数敏感性九格（MA10/12/18 × VIX25/30/35）：标普 7/9 为正但区间只有 +0.26~−0.08pp，**纳指100 是 0/9 为正**，纳指综合 3/9 ⇒ 判据③不同向。
- **归因（同批月份加法拆解）**：标普的择时技巧 **+0.30pp** 被 −0.60pp 现金拖累吃掉；**纳指100 的技巧本身是 −0.97pp**（挑的月份不如随机同权重），费率只占 −0.28pp。⇒ 措辞只能是"风险状态"，不能是"这个月拿多少仓"。
- **破位的价值在风险端且是真的**：标普回撤 −55.8%→−42.0%、纳指100 −25.6%→−18.6%；纯趋势 MA12 半仓更是风险端最优（改善 37.5%、比三档少 6 次调仓）。分段看 GFC/2022 保护到位，**2018-Q4 反而比持有差 4.8pp 且回撤更深**（月度均线在快速 V 型里滞后），2023-26 AI 牛市少赚 19pp 是常态成本。
- **VIX 逆向加仓只有"回落"那半格成立**：`VIX>30 且已回落` 后 1 月 **+2.64%/胜率 80%（22 年仅 n=5）**，而 `VIX>30 且仍上行` 只有 +0.84%≈基准且最差 **−16.7%**（2008-09）、−11.4%（2020-02）—— **VIX 首次破 30 的那个月往往是下跌中继**。所以面板的加仓提示带方向条件，且界面与推送都如实标注样本量与"假设级"。
- **与 A 股温度计的分工**：那张量的是**估值**（PE/PB 分位 → 参考权益仓位），这张量的是**趋势与恐慌**（美元价 MA + VIX），两把尺不同名、不同形、不互相覆盖；美股这张**不下仓位数字**，因为它没通过预注册判据。

---

## 修复记录（2026-10-03 README 与代码全量对表）

用 `PYTHONPATH=. python3 -c "from backend.main import app"` 导出真实路由（**112 条 `/api/*`**）与 README 端点表做集合差，
再逐条核对数字型陈述，改动全部有代码/DB 依据：

- **补端点**：`/api/funds/lookup-name`、`/api/funds/xray`、`/api/analysis/advice-eval`、`/advice-stats`、`/advice-hit-mode`、
  `/api/backtest/batch/status`、`/api/backtest/config/measurement`，并把 `push-channels`/`schedules` 的配套子路径写进同一行；
  反向差集为空 ⇒ 表里没有已不存在的端点。
- **修错**：路由模块 15 → **13**（`routers/__init__.py` 的 `include_router` 数）；报告配置项"8 基金 + 9 市场"→ 写清两处口径不一致
  （`report_engine` 文档串 5+9，`push_service.FUND_ITEMS/MARKET_ITEMS` 7+10）；`run_batch_with_timeout()` 标为**全仓无调用方**；
  Dockerfile 镜像源片段改成 `APT_MIRROR_HOST`/`PIP_INDEX_URL` 构建参数的真实机制；`factor_engine` 行由"11 因子"改"17 个计算函数（默认 11 + 扩展 6）"。
- **部署链补全**：README 此前完全没提 GHCR —— 现补 `.github/workflows/docker-publish.yml`（backend amd64+arm64 / frontend 仅 amd64）
  与 `docker-compose.qnap.yml` 的拉取流程、`deploy.sh` 的预置动作、dev compose 是独立文件；并更正"`localhost:8000` 能看 Web"
  （backend 镜像内无 `frontend/dist`，根路径是 404 提示，Web 入口只有 :80）。
- **确认无误**（未改）：48 数值参数 / 10 分组（API 侧）、16 页面、17 报告项、15 Agent 工具、17 计算函数、7 个读 `signal_rules`
  的因子、6 截面 z 因子权重 5.2、总权重 8.3、钳位 ±8.5、批处理 20~60s 与熔断阈值 3、回测样本下限 8/30%、调休默认源与 03:00、
  环境变量表 8 项与 `.env.example` 逐字一致。
- **顺带发现的前端缺口**（本次只写进文档，未改代码）：「影子口径2C」这一组在 `QualityConfig.tsx` 的 `CATEGORY_ORDER`（9 项）里没有，
  分组逻辑会把不在清单里的分类直接丢弃 ⇒ 那 4 个参数在页面上改不了，只能经 `quality_filter_config` JSON。
- **第二轮核查再修 5 处**：分歧报表是 **3 条本地 SQL**（日期 + 明细 + `holiday_calendar` 休市日），不是 2 条；
  共享缓存与架构图里的「指数估值（PE/PB）」改回 PE —— `FundData.pb` 已在 Q13 随"把滚动市盈率当市净率"的错误赋值一起删除（源码里几处
  `PE/PB` 注释同样过时）；组合 X 光的经理集中度是**两档**（≥50% 罚 15 / ≥35% 罚 8）而非一句"≥35% 告警"；
  `src/hooks/` 目前只有 `useAIChat`，"分析 hook"并不存在；`caliber_2c` 那句 `scale=0.72` 补上算式，
  并说明源码注释里的 0.78 是"只清市场三因子"那一步（8.3→6.5），两个数不是打架而是两步。
- **第三轮核查（verb 级重跑 + 参数抽验）**：把上面的集合差改成**按方法（GET/POST/PUT/DELETE）逐条比对**再跑一遍，
  代码侧 112 条路由全部有文档落点，文档侧多出的只有 `/api/funds/concept-map/*` 这种**一行通配写法**（progress/import/fetch/export/清空
  五条真实子路由），以及 `push-channels`/`schedules`/`error-logs`/`analysis/export|import` 写在同行说明里的子路径 —— 不是缺端点。
  唯一没落字面的是 `PUT|DELETE /api/factors/{id}`（原写"因子 CRUD"），已展开并把**删除不校验权重**这个坑写清：
  删掉一个还带权重的 active 因子会让 `total_weight` 掉，而阈值按 `total_weight / threshold_ref_total_weight` 等比折算 ⇒ 门槛一起缩、变相放宽。
  抽验通过的参数：akshare 线程池 16 workers / 信号量 5 / `DEFAULT_TIMEOUT=25s`（`utils/concurrency.py`，`SEM_QUEUE_TIMEOUT=120s` 排队上限）、
  概念板块起步 375 + `FETCH_BATCH_SIZE=20`、回填 `EVAL_HORIZON_TRADING_DAYS=30`（窗口取的是**净值日**序列第 30 个点，README 的"30 个净值日"是对的）、
  回填任务 `day_of_week="sat" hour=1`、赎回费阶梯 `[[7,1.5],[365,0.5],[null,0.25]]`、`shadow-divergence` 的 `days=1..60` 与
  `WILSON_Z_ONE_SIDED_95=1.645` / `TOLERANCE_IMPOSSIBLE=-1`、Agent 工具注册表 **15 个且零 hidden**、`tests/test_*.py` **39 个文件**、前端 `pages/` **16 个**。

---

## 修复记录（2026-10-09 市场温度计 + 指数估值口径修正）

- **新增市场温度计（只作行动参考）**：`backend/services/market_temperature_service.py`
  （乐咕中证800 的 PE+PB 月频序列 → 滚动 10 年分位温度 + 参考权益仓位 + 五档行动 + 5°/10° 迟滞 + 分档历史证据，
  边界与函数分工见模块文档串）；`GET /api/system/market-temperature`（`?force=` 突破 1h 缓存）；
  仪表盘「市场温度计」卡片（含口径行与独立样本数，取不到数时整卡不渲染）；
  推送侧 `MARKET_ITEMS` 加 `market_temperature`，文本走 `format_temperature_line()` 拼在飞书「市场环境」区块内，
  `report_config` seed 第 18 项（老库靠逐条补齐逻辑自动出现，报告配置页无需改代码即可勾选）。
  **上游成本 = 乐咕 2 个请求**，与指数估值共用域名和限流预算，缓存/失败冷却同构。
  设计依据与全部回放数字见「市场温度计的历史回放口径」一节。
- **修一个真实的口径错**：`IndexValuationService` 输出的字段名 `percentile_1y` 与卡片文案"近一年 PE 分位"
  都不符合实际算法 —— 它算的是**乐咕 2007 起月频全序列**（各指数 145~262 个月末点不等）的分位。
  字段改名为 `pe_percentile` 并新增 `sample_points` / `series_start` 让置信度可见，
  连带改了 9 处消费点（service 产出与 hint、`system_config` 端点文档串、`types/index.ts`、`Dashboard.tsx` 卡片、
  `test_index_valuation` / `test_cache_merge_and_negative_cache` / `test_fund_tags` 三处 mock 行、README 两处文案）。
  行为未变，只是不再把 19 年月频分位说成"近一年"。
- **温度计文案把"读数时效"和"样本范围"拆开**：首版 `caliber` 写成"月频 238 点（2007-01-31 起，2011-12-30 后有效）"，
  被读成"数据是 2007-2011 年的"—— 实际那是**算分位用的历史窗口**与**60 点预热后首个可算月**，读数一直是序列末点（当月至今）。
  现 `caliber` 只讲当期读数（`滚动 120 个月末点分位 · (PE+PB)/2 · 窗口 2016-11-30 ~ 2026-10-09（当月至今）`），
  历史范围挪到新字段 `sample_note` 并渲染在**分档证据区**下方（预热起点/证据末点这类信息本来就属于证据表，不属于读数）；
  卡片标题同时拆出"读数 {date} · 取数 {updated}"两个时刻，推送行补 `{date} 读数`。
  两处单测断言 `date ∈ caliber`、`date ∈ 推送行`，防止再退化成只有历史区间的表述。
- **`updated` 走北京时（NAS 部署前自查发现）**：新服务初版用 `time.strftime(..., time.localtime(fetched_at))`
  渲染缓存取数时刻，而 QNAP 容器时钟是 UTC —— 界面会显示比实际早 8 小时的"取数 14:30"。
  这个坑本仓 2026-08-28 已在 `error_log_service` 修过一次（`backend/utils/timezone.py` 文档串即那次留的规矩：
  全项目时间戳统一走该模块），故补 `format_beijing(ts)` 把 epoch 显式按 +8 渲染，`timezone.py` 里唯一需要
  "epoch → 展示串"的场景此前没有出口。用例 `test_updated_is_beijing_even_in_utc_container` 在用例内临时
  `TZ=UTC + time.tzset()` 再断言（本机是 +8，不钉 TZ 的话旧写法也能蒙过），固定 epoch 1.8e9 → `2027-01-15 16:00:00`。
- **测试防线**：`tests/conftest.py` 的 autouse 屏蔽清单加 `MarketTemperatureService.get_temperature`
  （同一个 legulegu 域名），配套 `real_temperature_service` fixture 供驱动服务本体的用例解除屏蔽；
  新增 `tests/test_market_temperature.py` 17 例（窗口/预热/point-in-time 无前视/对齐拒短序列/
  迟滞三档/缓存与失败冷却/读数日期与北京时），全部走 `run_with_timeout` stub ⇒ **零真实请求**。
  `TZ=UTC` 全量 **806 passed**（原 789 + 17），`tsc --noEmit` 与仪表盘浏览器实测通过。
- **端点总数 112 → 113**（新增 `/api/system/market-temperature`），报告配置项 17 → 18。

---

## 修复记录（2026-10-11 美股择时风险面板：从调研到只做展示层）

用户要求"加美股温度计用来择时判断何时加减仓"，先调研再落地。**结论是判据不允许出加减仓建议**，
所以这一轮交付的是"面板 + 证据"，不是"信号"。数字与推导见上一节与 `docs/US_TIMING_REPLAY_2026-10.md`。

- **P0 先判后做**：`scripts/us_timing_replay.py`（主表 + 分段 + 三条判据）与 `scripts/us_timing_checks.py`
  （币种翻档 / VIX 方向格子 / 持有→静态→无费择时→实盘的加法拆解）只读 `data/us_timing_cache/` 的缓存 CSV，
  **零上游请求**；两份脚本可离线复现 README 与 docs 里的每个数字。判据是预注册的（跑之前定死），
  不是事后挑出来的：三标的相对"静态同权"超额 +0.11 / −1.25 / −0.26pp/年 ⇒ 只做展示层。
- **新增 `backend/services/us_market_timing_service.py`**：`month_end_series`（按 YYYY-MM 取末值 + 距日历月末 >5 天
  即剔掉未收盘当月）、`rolling_mean`、`vix_state`（±0.5 抖动带防噪声翻向）、`_evaluate_index`、`_state_key`
  （两指数不同向单列 `split`，不合成一个数）、`build_payload`、`format_us_timing_line`。
  缓存纪律与温度计同构（类级 1h + 失败冷却 120s，"接口通了但聚不出月末点"等同失败进冷却，防请求风暴）。
  **VIX 单独 try 且不进冷却**：境外源挂了只让面板降级成"只报趋势"，不阻塞趋势层 —— 这是设计不是缺陷。
- **不用 pandas `resample`**：pandas 在本仓只是 akshare 的传递依赖、`requirements.txt` 未 pin，而 `'ME'`  freq 需要
  pandas ≥ 2.1。生产代码改用自己按 `calendar` + YYYY-MM 分组聚合，测试与生产走同一条路径。
- **端点与展示**：`GET /api/system/us-market-timing`（`?force=` 突破缓存，只读）；仪表盘市场区拆成
  **「A 股市场」/「美股市场」** 两块，新卡含趋势档 + 两层均线读数 + VIX 水平与方向 + 仅 `VIX>30 且回落` 点亮的
  逆向加仓提示 + **防御的历史代价同屏**（不报少赚就是推销择时）；配色按"风险是否触发"而不是涨跌方向，
  避免 A 股红涨绿跌被读成"破位=该买"。
- **推送侧**：`push_service.MARKET_ITEMS` 加 `us_market_timing`，独立的 try 块（美股失败不影响其余市场环境行），
  趋势完好时不播代价；`database.py` 第 19 条 seed `美股择时面板(标普500/纳指100)`（`enabled=True`，报告配置页可关）。
- **红线测试**：`tests/test_us_market_timing.py` 26 例，其中 `test_no_position_numbers_anywhere` 机检
  载荷与推送行都不得出现 `suggested_equity_pct` 这类键或"参考权益仓位/仓位\s*\d"字样 —— 防后人手滑加回 100/75/50；
  `conftest.py` 把 `UsMarketTimingService.get_panel` 加进 autouse 屏蔽清单（单次 3 个大请求，其中 VIX 还是境外源），
  并提供 `real_us_timing_service` fixture：用例只需 stub 模块级 `_fetch_all`，即可覆盖缓存命中/TTL/失败冷却/
  聚合空值等同失败/VIX 降级五条路径，仍然 **零真实请求**。
- **顺带修掉一处日期时间炸弹**：`tests/test_ai_agent.py` 的种子把 `analysis_date` 写死成 `date(2026, 9, 10)` /
  `date(2026, 9, 20)`，而 `t_get_analysis_stats` 的窗口是 `beijing_today() - days` —— 从 2026-10-11 起 sell 行整行落窗外，
  `signal_distribution` 少一档，CI 会天天红（本机 10-10 全绿正是这种"今天刚好还在窗口里"的假通过）。
  改成 `date.today() - timedelta(days=25/20)` 并在用例里写明原因。
- **实测取证**：`TZ=UTC pytest -q` **832 passed**（806 → +26 新用例）；`npm run build`（`tsc && vite build`）✓；
  浏览器实跑 dev server 取到**真实上游数据**（标普500 7651.54 / MA12 7166.42 / VIX 16.34，与外部 FRED 报告逐位吻合，
  两个独立源交叉验证），并用 XHR 打桩回放三种状态（`both_break` + 逆向加仓触发、`main_break` + VIX 缺数降级 +
  单指数样本不足），控制台除既有 React Router future-flag 警告外无新增 error/warn；报告配置页可见第 19 项开关。
- **端点总数 113 → 114**（新增 `/api/system/us-market-timing`），报告配置项 18 → 19。

## 修复记录（2026-10-11 续：美股面板只有读数、看不出该做什么 → 加「本月动作」层）

用户反馈"现在看不出是要做什么操作，也没有相关建议"。裁定方式：**补动作层，但不补仓位数字** ——
判据否掉的是"权益该到 100/75/50 哪个数"（标普 vs 静态同权 +0.11pp/年、纳指100 −1.25pp/年），
而"破位当月先停买、存量不动"是回放里成本最低且不依赖预测的那一半，两者不是一回事。

- **`STATE_ACTIONS` 五档状态各配四条**：`short`（横幅上一句话）、`do`（本月做什么）、
  `restore`（什么条件下恢复）、`avoid`（这一档最容易被做错的反面动作）。
  口径纪律：`main_break` 只挡**新增资金**（动存量要吃 <365 天 0.5% 赎回费档 + `ndx` −0.97pp/年 负技巧），
  `both_break` 才进"减仓评估"且**减多少由回撤承受力定，面板不给数**；真要减先减持有满 1 年的份额（0.25% 而非 0.5%）。
  `avoid` 与代价同屏：`main_break` 带 2018-Q4 假保护（择时档比持有害 4.8pp），`both_break` 带"破位即全退"的真实代价
  （回撤 −17.6%/改善 68.5%，但年化只有 8.23%、21 年累计费率 7.75%）。
- **动作与逆向加仓必须拼在一起下发**：`VIX>30 且已回落` 触发时把例外追加进 `action.do`
  （闲钱补一笔、不动底仓、不加杠杆、n=5 假设级），否则会出现"横幅说停买、旁边 VIX 格子说可补"的自相矛盾。
- **覆盖缺口不许被"不需要动作"掩盖**：一只指数未预热/缺数时下发 `action.coverage_warning`，
  点明本月动作只覆盖有数的指数；`warmup` 档则明确 `short = 不出行动参考`，且推送继续返回 None。
- **`next_check` 把复核时点钉死在月末收盘后**（由决策月推月），月内盘中跌破/站回 MA12 都不作为动作依据 ——
  月频信号最容易被误用成的就是"今天跌了所以今天动"。
- **展示与推送**：仪表盘美股卡顶部加动作横幅（绿=不用动 / 橙=停买 / 红=减仓评估 / 灰=无结论 + do/restore/avoid 三行），
  推送行改成 `- 美股择时：<状态> → **<本月动作>** ｜ …`，尾注从"仅风险参考非仓位建议"改成
  "月频节奏参考、不给仓位比例"（口径变了，文案也要跟着变，不然旧句会暗示我们连节奏都不敢给）。
- **红线仍生效且更严**：`test_no_position_numbers_anywhere` 现在也扫 `action` 文本；
  新增 5 条例动作用例（五档齐全 / main_break 只停买 / 加仓例外拼接 / 缺数告警 / next_check 推月），
  `tests/test_us_market_timing.py` 26 → **31 例**。
- **实测取证**：`TZ=UTC pytest -q` **837 passed**（832 → +5），`npm run build` ✓（`tsc` 无错）；
  浏览器真实态 = `all_ok`「本月不需要动作」+ 绿 tint `rgba(46,125,50,.08)`，
  XHR 打桩回放 `main_break`（橙）/`both_break`（红）/`split`（浅橙）/`warmup`（灰）四态横幅与配色、
  `coverage_warning`、VIX 缺数降级均正确；控制台仅两条既有 React Router future-flag 警告；
  13:13 重启后 **CBOE 真实取数失败一次** —— 卡片自动显示"VIX 缺数（境外源失败，已降级为只报趋势）"、
  趋势与本月动作照常下发，降级路径在真实故障下也验过（VIX 单独 try ⇒ 不设 120s 冷却，缓存到期或 `?force` 重取时自动恢复）；
  面板走缓存复用（第二次取数时刻 `13:09:08` 未变 ⇒ 本轮 **0 新增上游请求**）。

---

## 修复记录（2026-10-17 第五轮全量审查：三处把「A 股口径」套到所有基金上）

第五轮审查（框架 / 逻辑 / 功能模块 / 策略 / 代码质量，项目同时管 A 股与美股基金）**没有框架级 P0**，
落地的三项来自同一个从未被检验的隐含假设 —— **库里的基金都是 A 股股权类**。按用户裁定的顺序实施（#1 赎回费 → #2 基准 → #3 市场因子），
全部改完再统一测试。

- **单一真相 `backend/utils/fund_asset_class.py`**（新增，**零上游请求**：只用库里已有的名称/官方类型/标签/代码文本）：
  `classify_asset(name, fund_type_official, tags, code)` 判序 **货币 → 商品 → `96` 前缀互认 → 海外关键词 → 债券 → 回落 A 股股权类**，
  对外只给五个出口：`a_share_market_proxy`（#3 市场三因子是否适用）、`hs300_comparable` / `benchmark_kind`（#2 基准是否可比）、
  `fee_profile` / `share_class`（#1 费率取哪一档）。三件事共用一份判据，否则"什么算 A 股股权类"会在质量过滤、命中率、赎回费里各写一套。
  两条踩过的坑写在源码里：**`tags` 只辅助货币/商品，不参与海外判定**（标签是"持仓暴露"，池内 6 只 `混合型-偏股` 因"含港股/QDII跨境"
  被误判成海外，白占 QDII 档费率并退出 A 股因子，而官方类型才是资产类别真相）；**商品判在债券之前**（黄金 ETF 的官方类型是 `指数型-其他`，
  而 `债券型-混合二级` 必须走债基阶梯）。识别不出来一律回落 `a_share_equity` = 改造前行为 —— 宁可保留旧行为，也不让信号无声漂移。
- **池内现状**（本地开发库 57 只 active 实查，纯 SQL）：A 股股权 47 / 海外 6 / 商品 3 / 债券 1 ⇒ **10 只（17.5%）**此前同时被
  套着 A 股基准、A 股市场因子与权益 A 类赎回费；费率档位落点：场内 7 / 权益 C 27 / 权益 A 18 / QDII 4 / 债券 C 1。

### #1 赎回费阶梯按份额档位分档（原来全池一条 `[[7,1.5],[365,0.5],[∞,0.25]]`）

- **7 档阶梯**（`backend/ai/holding_fee.py:DEFAULT_FEE_LADDERS`，可在 `quality_filter_config.redemption_fee_ladders` 覆盖）：
  场内份额与货币基金 **全持有期 0%**；债券型 `<7天 1.5% / <30天 0.5% / ≥30天 0.1%`；债券C 与 权益C `<7天 1.5% / <30天 0.5% / ≥30天 0%`；
  QDII/海外 与 权益A 沿用 `[[7,1.5],[365,0.5],[∞,0.25]]`。
- **误判在哪**：惩罚闸门是"适用费率 ≥ `redemption_fee_penalize_pct` ⇒ 卖出降级为观望"。默认 1.0% 时，**场内 ETF 持有 3 天被按 1.5% 赎回费拦人**
  （它根本没有赎回费，只有券商佣金）；而一旦把惩罚档配到 0.5%/0.25%，债券与 C 类满 30 天的份额也被按不存在的费率拦下并给出"再等 N 日出档"。
- **0 费不是"没数据"**：0 费档走 `ZERO_FEE_NOTES` 点名原因（`场内份额：卖出不产生基金赎回费（只有券商佣金，未计入）` / `货币基金：赎回免费率`），
  工单每行带 `fee_profile` + `fee_profile_label`（持仓 chip 显示「赎回费按『债券C类』档算」），阶梯全文由后端 `ladders_text` 生成
  （同值档位合并点名），**前端不复制口径字符串**，避免两处翻译漂移。
- **回滚**：`redemption_fee_enabled=0` 整段撤掉（工单逐字回到 Q10 旧样子）；`redemption_fee_ladder` 写成单条列表 ⇒ 全档共用同一条 = 改造前行为；
  无真实持仓（等权近似）或 `fund=None` 回落 `equity` 档，未填首买日仍显示"持有期未知，未做赎回费约束"。

### #2 命中率与复盘的沪深300 基准只在可比域用

- `advice_log` 新增 `benchmark_kind`，在**落库那一刻**由同库 `funds` 表文本判据锁死（`hs300_excess` / `abs`）—— 口径跟着当时的资产类别走，
  事后改基金池或标签不会重写历史样本的判定依据。海外/债券/商品/货币记 `abs`。
- **不可比样本的 `benchmark_change_pct` 与 `hit_excess` 一律留 NULL，不写 0**：写 0 等于"与 0% 比"，那会把一只美元债基的命中判成 A 股牛市的函数。
  而 `stats()` 的分侧计数本来就排除 NULL ⇒ **超额分母自动只剩可比样本，`calibrate()` 零改动继承这个过滤**，不需要新增特判。
  `record_outcome` 的 `comparable = kind != abs and bench_change is not None` 同样守住"拿不到基准也不写错值"（缺基准时退化成绝对口径，不是"与 0 比"）。
- **回填与展示**：`abs` 样本回填时不再取基准序列（省一次共享缓存的读）；`GET /api/analysis/advice-stats` 加 `by_kind`
  （`hs300_comparable` / `abs_only`），手动回填返回 `abs_only_evaluated`，持仓页据此显示两个分母而不是让用户猜命中率是拿什么算的。
- **复盘链同步**（Q11 的超额口径）：`_signal_hit_stats` 跳过 `abs` 样本并计 `excess["abs_only_skipped"]`，摘要点名
  「另有 N 只与沪深300 不可比（海外/债券/商品）未计入该分母 —— 绝对口径量的是市场方向（beta），这一行才量得出选基能力」，
  明细基准列 `abs` → 「仅绝对涨跌」（旧行 `NULL` → `—`）。
- **零成本窗口**：改造前 `advice_log` 为 **0 行**，不需要迁移历史；`benchmark_kind IS NULL` = 改造前的行 = 按可比处理（回滚语义与 `advice_hit_mode` 一致，
  两个开关互不覆盖：`advice_hit_mode` 只管"校准用哪一列"，QDII/债券走 `abs` 由代码档位决定）。

### #3 市场三因子只给 A 股标的表态

- 三因子（大盘估值分位 0.8 + 市场情绪 0.5 + 资金面 0.5）读的是**A 股体温**，合计 **1.8/8.3 ≈ 22% 权重**，足以翻转阈值边缘的信号；
  此前对纳指 QDII、美元债、黄金 ETF 同样加减分。现在 `market_factors_a_share_only=1`（默认）时，非 A 股标的在
  `calculate_market_valuation / calculate_market_sentiment / calculate_market_fund_flow` 首行早退，记 **`data_valid=False` + 0 分**。
- **用"不表态"而不是"跳过因子"**：`total_weight` 由因子配置的 weight 直接求和、与 `data_valid` 无关 ⇒
  `scale = total_weight / threshold_ref_total_weight` 这把尺子不因某只基金退出市场择时而漂移（买卖阈值仍锚定 8.3 口径）；
  代价如实反映在 `factor_coverage`（海外标的 ≈ 6.5/8.3 = 0.78）。三者 `normalization="none"` 必须保持：截面 Z-score 会把"全池同分"重算掉，
  那就分不清"不表态"和"中性"了。**生产权重与阈值一个都没动。**
- 开关由 `analysis_service._inject_regime_params` 经 `params["_market_factors_a_share_only"]` 注入，资产类别标记由
  `_tag_asset_class(fund, fd)` 在两条取数路径上打（并发批处理 + 流式各一处）；**缺键/缺标记一律按适用**（外部直调因子、历史数据 = 改造前行为）。
- 回滚：`quality_filter_config` 置 `market_factors_a_share_only: 0` ⇒ 全池共用。与 2C 影子口径不冲突：`caliber_2c` 是"市场三因子对**所有**基金退出加权和"（影子侧，ref 成对下移 8.3→6.0），
  #3 是"生产侧对**非 A 股**标的不表态（权重仍在分母）"，两件事并存、不互相抵消。

### 回归与取证

- **上游成本 0 新增请求**（三项判据只用库内 `funds` 表文本与既有 `MarketRegimeSnapshot`），并写成静态测试 `test_no_upstream_requests_added` 守住；
  未放宽任何限流 / jitter / 退避 / 冷却 / 熔断参数。
- `TZ=UTC python3 -m pytest -q` **956 passed**（837 → +119：新增 `tests/test_asset_class_calibers.py` 119 例，A 池内真实文本快照 /
  B 阶梯解析与渲染 / C `_fee_policy`+`_fee_gate` 九种情形 / D 基准口径落库与回填、`calibrate` 不受不可比样本影响、存量库加列迁移 /
  E 市场因子 gate 与阈值折算 / F 复盘跳过与披露 / G 源码接线计数 + 零上游请求），`tsc --noEmit` 干净，`npm run build` ✓。
- 两处既有断言按新口径同步：`tests/test_advice_hit_mode.py` 的 `record_outcome` 返回值增 `benchmark_kind`；
  `tests/test_positions_rebalance.py` 的阶梯文案改成合并点名后的多档文本。
- 质量过滤参数 48 → **49 个数值参数**（新增 `market_factors_a_share_only`，归「市场环境阈值」组，后端 `PARAM_META` 仍 10 组）；
  `redemption_fee_ladders` 是 dict、`redemption_fee_ladder` 是 list，都不在配置页渲染，需经 `quality_filter_config` JSON 覆盖。
  实查 `/quality-config` 页面只渲染 **45** 个数值输入：「影子口径2C」组的 4 项不在前端 `CATEGORY_ORDER` 里（待裁定），其余 9 组全在。

**实跑（不是单测）暴露并已修掉的两处** —— 都属于"新库/干净临时库看不见，存量库或空数据才炸"这一类：

- **存量库迁移写错表**：`advice_learning_service._init` 原先把两张表的加列一起 `ALTER TABLE advice_outcomes`，
  于是**新建库**（`_SCHEMA` 直接建齐）一切正常，只有**存量库**在 `stats()` 里炸 `no such column: a.benchmark_kind`
  → `GET /api/analysis/advice-stats` 500。现改为 `_MIGRATIONS` 按表配对（`advice_outcomes` 补 `hit_abs/hit_excess`，
  `advice_log` 补 `benchmark_kind`），且 `ALTER` 失败时先查 `PRAGMA table_info` 确认列真不在才继续吞掉异常 —— 别把 SQL 错误咽成"已存在"。
  回归用 `TestLegacyDbMigration`（构造改造前的老 schema）钉住：返回的加列集合、幂等、per-table 反向断言、迁移后 `stats()` 可用。
- **空分析窗口把"没算过"渲染成"约束已关闭"**：`RebalanceService.analyze()` 里 `fee_policy` 原先算在早退之后，
  近 30 天无分析记录时返回 `fee_policy: {}`，前端那一行显示"赎回费约束已关闭（redemption_fee_enabled=0）"—— 假的口径宣称。
  费用阶梯量的是**配置**而不是这一轮有没有记录，故把 `self._fee_policy(...)` 上移到所有早退之前（并删掉后面重复计算的那次），
  前端守卫同时改成 `rb?.fee_policy?.ladders`：拿不到阶梯就整行不显示，而不是显示"已关闭"。
  `tests/test_positions_rebalance.py::test_no_analysis_rows` 补断言 `fee_policy["enabled"] is True` 且 `ladders` 非空。

**浏览器实测取证**（dev server :5173 + uvicorn :8000，`/positions` → 「调仓建议」，信号窗口 120 天取真实库数据）：

- 工单头部渲染 `赎回费按份额档位分列（7 档），≥1% 降级观望`，其 Tooltip 逐字给出七档阶梯 + 三个参数名（`redemption_fee_ladders` /
  `redemption_fee_penalize_pct` / `redemption_fee_enabled=0` 回滚路径）；持仓 chip 的 Tooltip 由后端 `fee_profile_label` 同源渲染：
  013149 → `持有期未知｜赎回费按「债券C类」档算`、162719 → `…「权益A类」档算`（道琼斯石油按"商品优先于海外"落商品类，商品场外沿用权益 A 阶梯，与 QDII 档数值相同）。
- 卖出行的费用降级文案、`按份额档位`工单原文段、以及命中率卡「另有 N 条基准不可比（海外/债券/商品），未计入超额分母」这一行，
  因 `advice_log` 现为 0 行、真实样本还不足以触发，改用**打桩响应**验证前端契约渲染（其余字段仍走真实端点）。
- 控制台只剩两条既有 React Router future-flag 警告与一条 `validateDOMNesting`（`ListCard` 里 Chip 落在 Typography 的 `<p>` 内，
  `9d0c5e1a` 起就有，不属本轮改动）；本轮未新增错误。

---

## 修复记录（2026-10-17 续：潜力 ETF 扫描恒「0 条数据」—— 三层根因）

用户报告：`/etf-scan` 打开就是「扫描全市场 0 只 ETF」＋「当前无符合条件的 ETF」，看不出是没选出来还是没数据。
排查结论是**三件事叠在一起**，而页面把它们渲染成了同一个样子。

### 根因一：功能开关本身是关的（配置直因，不是代码 bug）

`system_config.etf_hints_enabled = "false"`（开发库该行写入于 2026-09-24，生产同样为 false），
端点第一行短路。唯一写入者是 `PUT /api/system/feature-flags`（系统设置页「场内提示与扫描」）。
**但短路返回体里一个说明字段都没有**：`{"enabled": false, "scanned": 0, "movers": [], ...}`，
而前端 `ETFScanPage.tsx` 从来只读 `scanned/movers/inflow/unusual/error`，**从不读 `enabled`** —— 于是"功能被关"被渲染成"策略没选出东西"。

### 根因二：三态同形的可观测性缺陷

开关关闭 / 快照不可用 / 真无符合条件三种完全不同的状态共用一套空表格文案；
且熔断态错误文案写死「约 10 分钟后自动恢复」，与真实冷却（按源各自 600s、每次失败续期）无关。

### 根因三：akshare 的 ETF 快照域名根本不在防封禁白名单里（把开关打开后仍然 0 的那一层）

- 现场：开关置 true 后 `scanned=0`，`error="ETF 全市场快照不可用"`，`/api/system/data-source-health` 显示 `realtime.eastmoney` 在冷却；
- 链路事实：本仓锁定的 akshare 1.18.63 里，`fund_etf_spot_em` 打的是 **`push2delay.eastmoney.com/api/qt/clist/get`**
  （`akshare/fund/fund_etf_em.py:51`），经 `fetch_paginated_data`（`akshare/utils/func.py:18`，`pz=100` 分页、页间 `random.uniform(0.5,1.5)` 睡眠）
  → `session.get(url, params=params, timeout=timeout)`（`akshare/utils/request.py:52`）**不带任何 headers**
  ⇒ 出网 UA 是裸 `python-requests/2.x`；
- 而 `backend/patch/eastmoney_patch.py` 的 `_TARGET_DOMAINS` 历史上只列了 fund / fundf10 / api.fund / push2 / push2his / datacenter(-web)，
  **没有 push2delay** ⇒ 那 ~14 个分页请求把 UA 轮换、`nid18` Cookie、0.5~2s 抖动、兜底 20s 超时**整套防封禁措施全绕空**。
  旧 `error_logs` 里 `akshare.fund_etf_spot_em rate_limit`（2026-10-02 15:38、16:55）就是同一条链路在报警，只是当时没人往域名名单上想；
- 列映射本身没问题：`f8 换手率 / f10 量比 / f184 主力净流入-净占比 / f402 基金折价率 / f441 IOPV / f297 数据日期`
  与 `_get_etf_spot()` 读取的中文列名逐一对得上，所以不是"字段解析错导致榜单空"。

### 改动（四处，均为可观测性与域名，不动任何防封禁强度）

1. `_TARGET_DOMAINS` 补 `push2delay.eastmoney.com`（`backend/patch/eastmoney_patch.py:33-36`），
   并同步进连通性诊断目标 `connectivity_service.TARGETS`（`backend/services/connectivity_service.py:21-23`）——
   否则"一键连通性测试"永远看不到扫描实际依赖的那一路。
2. `scan_potential()` 返回值加 `snapshot_rows` / `skipped_no_fields`（`backend/services/etf_signal_service.py:120-194`）：
   腾讯降级行不含量比/换手，会被 `_row_with_fields` 整批跳过，以前 `scanned=0` 把"收到 1366 行但全无字段"和"根本没收到"混为一谈。
3. `/api/funds/etf-scan`：关闭态给 `reason`（指向系统设置里的开关名）；不可用态由新增的 `_spot_source_status()`
   把**正在熔断的源名与剩余秒数**写进 `error`（`backend/routers/fund.py:442-505`）。
4. 前端按态渲染（`frontend/src/pages/ETFScanPage.tsx:97-190` + `api/fund.ts` 的 `ETFScanResult`）：
   关闭→橙色提示且不渲染表格；不可用→红色错误 + 「快照不可用，见上方提示」；降级快照→黄色「收到 N 行、其中 M 行缺场内量价字段被跳过」；
   参与排名但未命中→「当前 N 只参与排名，无一命中该榜量价阈值（不是数据源问题）」。

### 取证

- **单测**（零真实上游请求：`_get_etf_spot` 全部 monkeypatch，关闭态用例把快照入口换成"调用即失败"以锁定短路不发请求）：
  新增 `tests/test_etf_scan_states.py`（三态返回体 + 计数口径 6 例）、`tests/test_url_safety.py::TestEastmoneyPatchInjection`
  （3 例：push2delay 命中即注入 Mozilla UA + `nid18` Cookie + 兜底超时；仿冒主机不注入凭据；Referer 只给 fundf10）、
  `TestEastmoneyHostMatch.test_push2delay_matched`，`tests/test_etf_signal.py` 补降级快照自证例。
  `TZ=UTC pytest -q` ⇒ **967 passed**；`tsc --noEmit` 与 `npm run build` 均 exit 0。
- **浏览器实测四态**（vite :5173 + uvicorn :8000，dev server 未停）：① 关闭态只见橙色提示、无 Tabs 无表格；
  ② 熔断态红字实跑文案「ETF 全市场快照不可用：eastmoney 熔断中（剩余 520 秒）…」；
  ③ 降级快照态（页面侧 XHR 桩到本地临时端口，桩服务用完即删、未进仓库）显示「收到 1366 行快照，全部缺场内量价字段 → 未参与排名」；
  ④ 正常榜单态两行数据、`已持有` chip、`加池` 按钮、涨跌幅/换手/量比/成交额格式均无回归。控制台无新增错误。
- **本轮未能证实的一条（诚实标注）**：今天（2026-10-17 周六）本机对东财 push2/push2delay **全部 `RemoteDisconnected`**——
  排查过程中用 `curl` 裸探测上游（不经补丁）把开发机自己打进了黑名单，这是应当避免的操作，教训已写进「关键设计原则 15」。
  因此"补丁生效后东财是否放行 push2delay 分页"**只能等交易日+冷却解除后复验**；应用侧日志显示链路行为正确：
  `fund_etf_spot_em 疑似被限连 (attempt 1/2) … 跳过重试直接降级（防加重封禁）` → `数据源 [eastmoney] 熔断 600s`，即失败即退，没有重试风暴。

### 交易日复验清单

1. 系统设置 → 功能开关 打开「场内提示与扫描」（**生产库当前仍是 false，属配置变更，需你确认后再动**）；
2. `/etf-scan` 应 `scanned > 0` 且三榜单有内容；若仍空，看返回体是 `error`（源问题，看熔断剩余秒数）还是 `skipped_no_fields≈snapshot_rows`（拿到的是降级行）；
3. `/api/system/data-source-health` 与 `/api/funds/etf-scan` 各一次即可，别连续重扫（全市场快照 = ~14 个分页请求，60s 缓存内重复点击只是在烧防封禁预算）。

