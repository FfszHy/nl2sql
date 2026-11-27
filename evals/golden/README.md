# 双语黄金评测

数据集包含 52 种业务场景，每种各有中英文问题，共 104 条。场景覆盖支付日期边界、复合 OR、退款去重、客户等级快照、0% 和 NULL、多条地区关联、澄清恢复和有审计的拒答。数据表、目录和参考答案使用合成零售数据。

合成目录为已支付订单数和原始付款额发布中英文条件组。最高值、均值、客户去重、仅用金额筛选等问法有独立对照。目录命中测试验证口径适用性，真实模型通过率仍由问数结果与参考值对账得出。

参考答案由 Python 直接对固定明细计算。问题明确指定输出列名及顺序，评估按列名和业务值对账，允许结果行采用任意顺序。比率用十进制比较，容差为 0.000001，金额和整数采用精确比较。题目指定唯一业务日期时，评分也核对审计中的物理日期字段、包含起始日和排他结束日，空结果同样适用。澄清根据预先指定的业务角色匹配选项，并核对审计记录。拒答样本要求审计中出现 `NO_VERIFIED_RESULT`，接口不交付结果。报告保存每题的 trace ID、结果 ID 和耗时，以及总体、业务类别和语言的通过率。

## 本地合成评测

在仓库根目录安装项目依赖，并在 `.env.enterprise` 填写 `EDA_CHAT_BASE_URL`、`EDA_CHAT_MODEL` 和 `EDA_CHAT_API_KEY`。向量检索可另填 `EDA_EMBEDDING_BASE_URL`、`EDA_EMBEDDING_MODEL` 和 `EDA_EMBEDDING_API_KEY`。向量配置留空时使用词法检索。同名环境变量优先于文件配置。模型接口与思考模式的配置见[项目 README](../../README.md#模型服务)。

```bash
python -m evals.golden.local --check
```

`--check` 只验证本地模型配置的格式。凭据权限、模型额度与问数表现需要实际运行才能验证。

实际运行需要一个本地测试 PostgreSQL 15+ 实例，支持 `pg_trgm` 和 `pgvector`。将 `EDA_EVAL_PG_ADMIN_DSN` 设为该实例管理库的 PostgreSQL URL，写明用户名、库名及本地 Unix socket 或回环地址。账户需要创建和清理临时数据库、角色并安装所需扩展的权限。每次运行会新建独立数据库和只读执行角色，装载合成业务数据与 RLS 策略，并在结束时清理。评测使用进程内应用、临时库连接和临时签发的合成身份，连接已配置的对话模型和可选的向量服务。

可先验证本地数据库、目录发布和合成数据的 RLS。预检以词法模式发布临时目录，校验两个合成组织及空授权的可见数据。预检不调用对话或向量服务，输出 `preflight_ready` 清单。实际运行会使用新的输出目录，并验证模型和混合检索表现。

```bash
run_dir=$(mktemp -d /tmp/eda-golden.XXXXXX)
python -m evals.golden.local --preflight --full --concurrency 1 --min-accuracy 0.90 --output "$run_dir/preflight"
```

先用单题验证模型接口与工具调用。用例编号可通过 `python -m evals.golden.run --list` 查询。

```bash
run_dir=$(mktemp -d /tmp/eda-golden.XXXXXX)
python -m evals.golden.local --run --case gross.q1.zh --output "$run_dir/smoke"
```

全量运行覆盖 104 题，会消耗所配置模型的调用额度。

```bash
python -m evals.golden.local --run --full --output "$run_dir/full"
```

输出目录必须是新路径。`--concurrency` 默认为 1，上限取自 `EDA_MAX_CONCURRENT_QUERIES`。可用 `--min-accuracy` 设置 0 至 1 之间的通过率门槛。

输出目录保留以下文件。临时数据库清理后，trace ID 与结果 ID 仍可用于定位报告中的用例。

- `golden-report.json` 记录用例结果、分类通过率、trace ID 与结果 ID。
- `run-manifest.json` 记录模型地址、模型名、思考设置、用例编号、输入来源指纹和运行状态。运行期间来源发生变化时，该轮无法作为有效的验收结果。
- `catalog.json` 保留该轮提交的合成业务目录快照。

指定 `--min-accuracy` 后，`run-manifest.json` 会在开跑前保存 `accuracy_gate`。`scope` 标识全量 (`full_corpus`) 或选题 (`selection`)，`min_accuracy` 是预设门槛。完整跑完且源码指纹一致后，`observed_accuracy` 和 `threshold_met` 记录实际通过率及判定。`status: completed` 表示评测正常结束，低于门槛时命令仍返回非零退出码。

本地报告按题保存 `chat_attempts`。每次对话请求记录耗时、HTTP 状态、成功或故障类型、成功解析的工具调用数量，以及有重试时计划等待的毫秒数。整题时长见 `elapsed_ms`，也包含检索、数据库执行、重试等待和结果获取。计时记录不含提示词、响应正文和请求头。

逐题报告的 `observed_stages` 记录实际观察到的阶段。本地评测在 `tool_validation` 记录已处理的工具、步骤、结果和校验原因码。已标记的语义校验拒绝还会记录固定的 `validation_rule`，例如 `group_dimensions`、`source_filter` 或 `result_projection`。先提交契约再执行的暂存 SQL 也记录实际执行结果，沿用该次工作流的步数。资产检索和字段披露还会记录实际使用的模式，例如 `hybrid` 或 `lexical_fallback`。工具参数校验失败时，`input_issues` 只记录工具结构中已声明的字段路径和固定原因码。同批被跳过的后续工具不计入。报告用固定代码区分步骤耗尽、无可验证结果和澄清来源。

### 限流与续跑

`--stop-on-rate-limit` 在连续多个用例的首次模型调用持续收到 HTTP 429 时停止启动新题。已开始的用例可以完成，清单记录 `provider_rate_limited`，分数仍是部分结果。对并发敏感的模型账号可使用 `--concurrency 1`。

```bash
python -m evals.golden.local --run --full --concurrency 1 --stop-on-rate-limit --output "$run_dir/full"
python -m evals.golden.local --resume-from "$run_dir/full" --output "$run_dir/continued"
```

续跑使用新输出目录并保留原报告。语料、模型配置、运行时限制、门槛和源文件指纹需一致。已完成题目沿用原判分，未完成或因 HTTP 429 中断的题目重新进入评测，并发可降低。

主动中断时，向对应的 Python 评测进程发送一次 `SIGINT`，等待进程退出并确认清单写为 `incomplete`，再使用续跑命令。正常收尾会清理临时数据库和角色。强制终止可能使清单停留在 `started` 并留下临时库，此时先核对进程及数据库状态。

## 评测已启动的服务

为专用评测环境创建空的 PostgreSQL 业务库，并参照项目 README 配置执行角色、元数据库和检查点。此处将 `EDA_EVAL_PG_ADMIN_DSN` 指向该空业务库，使种子脚本能创建 `eda_gold` schema、RLS 策略和授权。执行角色默认使用 `agent_ro_executor`。

```bash
python -m evals.golden.fixture
python -m app.admin migrate
python -m app.db.onboarding evals/golden/catalog.json
uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log
```

为 API 客户端提供 `EDA_EVAL_TOKEN_ZH` 与 `EDA_EVAL_TOKEN_EN`。也可用 `EDA_EVAL_API_TOKEN` 提供单个访问令牌。测试身份需要 `golden_analyst` 角色，`allowed_org_ids` 应仅包含 `north`。使用独立的中英文令牌时，对应的 locale 分别为 `zh-CN` 和 `en-US`。夹具含第二个组织的不同金额，用于检验 RLS 是否影响计算结果。

```bash
python -m evals.golden.run --list
python -m evals.golden.run --case gross.q1.en --case repeat.march_zero.zh
python -m evals.golden.run --category point_in_time --report /tmp/eda-point-in-time.json
python -m evals.golden.run --report /tmp/eda-golden.json
```

`--list` 只列题。其他命令通过服务 API 发问，从 SSE 读取结果引用，在需要时提交澄清选择，并使用同一令牌获取结果。可按语言、类别和题号筛选。可用 `--min-accuracy` 指定 0 至 1 之间的通过率门槛，低于门槛时返回非零退出码。门槛由评测环境指定。

## 报告与回归

两种入口共用判分规则。报告标记是否覆盖全量语料，并保留 `passed`、`detail`、trace ID 和结果 ID。`failure_detail` 记录失败类别及类型，`failure_counts` 按这两项汇总失败题数。澄清诊断按 `join-` 保留前缀区分服务端关联选择、模型问题和无法识别的来源。结果诊断区分列或类型不符、缺行或多行、同等行数下的分组差异，以及数值和 NULL 不匹配。诊断字段只记录计数、固定分类和黄金用例定义的列名。

```bash
python -m unittest evals.golden.test_golden -v
python -m unittest evals.golden.test_fixture_live -v
```

协议测试使用模拟 HTTP 响应。设置 `EDA_TEST_POSTGRES_DSN` 后，夹具测试会在该临时测试集群创建并清理独立的评测数据库与角色，验证两种租户范围及空权限范围。真实模型准确率来自已配置模型的 API 评测报告。
