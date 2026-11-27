# 企业智能问数 Agent

面向 PostgreSQL 的企业问数工作台。LangGraph 按需查找业务资产、关系路径和字段，确认口径后，通过只读与行级权限网关运行查询。结构化澄清使用持久化检查点恢复，结果经独立授权接口交付。[技术方案](docs/新版重构技术方案.md)

## 本地运行

准备 Python 3.11+、Node.js 22.12+、采用 UTF-8 编码的 PostgreSQL 15+、支持 OpenAI 兼容工具调用的模型服务，以及企业 OIDC 服务签发的访问令牌。数据库需要 `pg_trgm` 和支持 HNSW 索引的 `pgvector`，迁移账号需要能安装尚未启用的扩展。

先确认 `python3 --version` 为 3.11 或更新版本。如果系统默认指向旧版，将下方 `python3` 换成已安装的新版本解释器。命令从源码目录执行，服务从该目录读取迁移文件和前端构建产物。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
test -e .env.enterprise || cp .env.example .env.enterprise
```

在 `.env.enterprise` 填写连接和凭据。`EDA_DATA_KEY` 使用 Fernet 生成，部署副本必须使用同一密钥。OIDC audience 使用 API 资源标识，roles 和 `allowed_org_ids` 由可信发行者签发，缺省权限为空。环境变量可以覆盖文件配置。

### 模型服务

对话模型通过 `EDA_CHAT_BASE_URL`、`EDA_CHAT_MODEL`、`EDA_CHAT_API_KEY` 配置。`BASE_URL` 填供应商 API 根路径，应用会附加 `/chat/completions`。以下以华东师范大学平台为例，在 `.env.enterprise` 补上平台令牌，并按账户的总额度分配并发。[华东师大模型与限额](https://developer.ecnu.edu.cn/vitepress/llm/model.html)

```dotenv
EDA_CHAT_BASE_URL=https://chat.ecnu.edu.cn/open/api/v1
EDA_CHAT_MODEL=ecnu-max
EDA_CHAT_API_KEY=
EDA_MAX_CONCURRENT_QUERIES=3
```

首次验证接口可设置 `EDA_CHAT_THINKING=disabled`，并留空 `EDA_CHAT_REASONING_EFFORT`。要开启思考，设置 `EDA_CHAT_THINKING=enabled`。`ecnu-max` 支持 `low`、`high`、`max`，`ecnu-plus` 支持 `low`、`medium`、`xhigh`。建议先用 `low` 验证工具往返。开启思考时可先让平台使用默认采样参数。修改 `.env.enterprise` 后重启服务，并用新查询验证。[华东师大思考模式文档](https://developer.ecnu.edu.cn/vitepress/llm/thinking.html)

```dotenv
EDA_CHAT_THINKING=enabled
EDA_CHAT_REASONING_EFFORT=low
```

思考模式下，工具调用对应的推理字段随已加密的查询检查点保留，并在同一模型配置下原样返回给该模型服务。它不出现在界面、查询结果或审计摘要中。

`EDA_CHAT_READ_TIMEOUT_SECONDS` 控制等待模型响应数据的单次读取时限，默认 35 秒。`EDA_MAX_QUERY_SECONDS` 从获得查询执行名额并启动工作流后开始计时，默认 180 秒。澄清后恢复执行时重新计时。模型响应较慢时，可结合单次读取速度和多轮工具调用的耗时分别调整两项。

连接同一元数据库的服务副本共用 `EDA_MAX_CONCURRENT_QUERIES`，所有副本应配置相同值。容量用尽时，查询保留原有检查点，稍后重连可继续；等待用户澄清时释放名额。降低并发上限前先排空旧副本正在运行的查询。独立的评测或其他部署使用同一模型账户时，其并发也要计入账户的总额度。

向量检索可单独配置 `EDA_EMBEDDING_BASE_URL`、`EDA_EMBEDDING_MODEL`、`EDA_EMBEDDING_API_KEY`，模型需返回 1024 维。华东师大平台可选 `ecnu-embedding-small`，使用同一 API 根路径。示例配置留空时使用词法检索。启用或切换向量服务后，使用不带 `--lexical-only` 的命令重新发布目录。[华东师大文本向量接口](https://developer.ecnu.edu.cn/vitepress/llm/api/embedding.html)

创建元数据和检查点数据库，并准备业务库的只读执行角色。用批准的目录清单运行以下词法启动流程。

```bash
python -m app.admin migrate
python -m app.db.onboarding path/to/catalog.json --lexical-only
npm --prefix web ci
npm --prefix web run build
uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log
```

打开 `http://127.0.0.1:8000`。配置浏览器 OIDC 参数后可通过企业 SSO 登录。身份提供方需要登记站点回调地址，在令牌端点允许该来源，并为公开客户端启用 PKCE S256。生产同源入口使用 HTTPS。反向代理仅记录回调路径，避免将授权码和状态参数写入访问日志。也可通过「连接」填入访问令牌，令牌仅保留在当前页面内存。前端开发可单独运行 `npm --prefix web run dev`，Vite 将 `/api` 转发到本地 8000 端口。[OAuth 公开客户端要求](https://www.rfc-editor.org/rfc/rfc9700.html#section-2.1.1)

部署探针可使用 `/healthz` 检查服务进程，并使用 `/readyz` 检查元数据、业务只读角色和检查点运行表。任一数据库探针失败或超时，`/readyz` 返回 `503`。实际模型连通性和问数能力由黄金评测验证。

## 数据库与权限

- 业务库连接使用低权限登录角色。登录角色可以切换到 `agent_ro_executor`，执行角色需要已批准业务表的 `SELECT` 和 schema 的 `USAGE`，并保持非超级用户、无 `BYPASSRLS`。业务源应启用实际行级策略。执行时通过事务内 `app.current_user_id` 和 JSON 数组 `app.allowed_org_ids` 传入本次范围。策略可用 `jsonb_array_elements_text(NULLIF(current_setting('app.allowed_org_ids', true), '')::jsonb)`，并在缺少设置时拒绝。`EDA_PG_COST_LIMIT`、`EDA_PG_LARGE_RELATION_ROWS` 和 `EDA_PG_NESTED_LOOP_ROWS` 可设置计划拦截的阈值。
- 业务只读事务使用请求身份的 IANA 报表时区，来自 OIDC 的 `zoneinfo`，缺省为 `UTC`。`timestamptz` 的日期边界和默认分桶与该时区一致，澄清续跑沿用原请求时区，成功查询的审计记录保存 `execution.business_timezone`。使用固定企业日历的业务字段和 RLS 策略应在时间表达式中显式指定对应时区。
- 元数据和 LangGraph 检查点使用与业务角色分开的连接。元数据和检查点可以分别使用 `EDA_MIGRATION_DSN` 与 `EDA_CHECKPOINT_MIGRATION_DSN` 执行迁移，再由 `EDA_METADATA_DSN` 和 `EDA_CHECKPOINT_DSN` 使用独立运行账户。检查点运行连接经过事务池时，迁移使用 `EDA_CHECKPOINT_MIGRATION_DSN` 指定直连。目录发布读取 `EDA_METADATA_DSN`。分离运行与发布账号时，在发布命令前加 `EDA_METADATA_DSN="$eda_catalog_publisher_dsn"`，将该命令指向有目录写权限的账号。`EDA_CATALOG_BUSINESS_DSN` 可指定独立的业务库结构读取连接。
- 正在执行的查询每条占用一个元数据事务，用于查询互斥和共享并发名额。终态审计或澄清检查点持久化后，先释放事务和名额，再投递相应的 SSE 事件。为目录读取和审计写入保留额外的元数据库连接容量。元数据会话的事务空闲时限要覆盖 `EDA_MAX_QUERY_SECONDS` 和终态提交所需时间。[PostgreSQL 事务级 advisory lock](https://www.postgresql.org/docs/current/functions-admin.html#FUNCTIONS-ADVISORY-LOCKS)
- 目录文件格式见 `app/db/onboarding.py` 的 `CatalogManifest`。业务域、别名、指标公式、数据粒度、关联和口径随目录发布。指标可声明 `time_field` 和 `required_filters`。执行网关校验时间区间与必需条件，空结果诊断也保留这些必需条件。`required_filters` 使用 schema 限定的已授权公开字段。未声明等级的列默认禁止披露。可用 `--lexical-only` 初始化无向量目录，配置文本向量服务后可重新发布目录并同步向量。
- 范围限定的枚举字典使用 `app.tools.probing.scope_key`，由用户 ID、去重排序后的组织 ID 和报表时区生成。旧范围键的条目可用新键重新发布，缺少对应条目时按既有字典和有界探测顺序取值。
- 指标可在目录中发布 `intent_aliases` 或 `intent_patterns`。匹配任一完整别名或任一条件组后，原问题可以绑定该指标。每组的 `all_of` 词语都必须出现，并且 `none_of` 中的词语均不能出现。比较使用当前别名规则，词语可在问句中分开出现。把容易同时出现在度量和筛选条件里的宽泛别名改为条件组，保留其他明确的完整别名。
- 可在指标的 `time_field.partition_offsets` 配置分区日期减业务日期的有效天数区间，使用整数 `min_days` 和 `max_days`。发布方负责确认该范围覆盖指标数据。分区列须是独立的公开非空 `DATE`，业务时间列须是公开 `DATE`。附加分区裁剪使用同一输入的业务日期边界加上相应偏移，窗口可以更宽。空结果诊断只报告放宽的业务条件，移除因放宽而失去依据的可选裁剪。其他情况可省略附加裁剪。
- 指标检索按原问题核对有权限的发布规则，优先返回精确命中，再按混合排序补足摘要。超过请求摘要条数的匹配仍保留指标 ID 和版本。若匹配数量超过工具容量，系统要求明确指标名称。提交契约前须读取命中候选的完整定义，执行前复核绑定。没有适用发布口径的明确临时计算可使用已披露公开字段。
- 第一次提交临时计算口径时，服务端会用原问题核对可见的正式指标定义。命中时提示通过指标检索读取定义，表搜索仍返回表摘要。系统按已提交的契约继续运行已有查询。
- 混合资产检索使用加权 RRF。优先保留原问题匹配的已发布指标。如果剩余至少两个候选名额且最接近的授权向量结果落在返回范围之外，最后一个名额给该结果，保留原评分和请求上限。
- 已读取的指标用同一个发布别名或同一组必需词命中原问题时，系统会检查题面中的完整名称能否消歧。条件组先应用自身的排除词，再按归一化后的必需词匹配，词序不影响判断。仍有多个候选时，请用户确认指标及版本，然后按该选择继续。
- 关系可声明 `role_aliases`，用于从原问题识别唯一的业务角色。当契约实际需要使用而且无法确定角色时，系统发起一次结构化澄清。
- 目录可为关系设置 `requires_target_terminal: true`，只在寻径请求明确包含该关系的目标表时提供这条关系。只用于指定时点统计的表可据此避免进入其他问题的桥接路径。互斥口径可声明相同的 `exclusive_group`，同一关联路径和契约只能采用组内一个关系。旧目录默认允许原有桥接和组合方式。
- 指标可发布 `calculation`，用已授权的公开物理字段声明计算类型和聚合表达式。单一度量填写 `numerator`，比例同时填写 `denominator`。网关在提交和执行阶段校验同一版本的计算定义，允许 SQL 通过别名或 CTE 引用同一表达式。
- 同一 `WHERE` 中的复合 `OR` 需要保留已提交的各分支。对已披露的整数和 `numeric` 字段，网关在能根据分支条件证明额外阈值会缩小已确认范围时拦截。由分支共同保证的冗余阈值和单独提交的全局阈值允许执行。
- 比例指标还可在 `calculation.population_keys` 发布参与计数的实体键。分子和分母使用同一个按实体键和报表维度预聚合的输入。按维度出数时，契约的 `group_by` 声明输出列和物理表达式。全周期出一个比例时，`group_by` 留空。
- 新提交的全范围单值比例显式传入 `group_by: []` 时，最终结果只包含分子、分母和比例。辅助列留在输入查询，最终比例组件按全范围计算。已有检查点使用其先前确认的契约。
- 需要完整分组结果的普通汇总可通过 `group_by` 声明结果维度和列名。网关核对实际聚合层的维度、结果列与契约度量，并拦截聚合后的筛选和截断。旧契约可继续省略该字段。
- 版本表关联可声明 `on_predicates`，用关联两端的公开字段表达有效区间。网关要求查询保留目录指定的关联类型、完整连接键和 `ON` 条件。使用 `LEFT` 时会保留无匹配版本的主表行。
- 固定报表时点使用目录关联的 `snapshot_window`，填写右侧版本表的 `valid_from` 和 `valid_until` 两个公开 `DATE` 字段名。系统从原问题或用户确认绑定一个快照日期，并校验半开区间和无结束日期的版本。报表快照日期单独记录在契约中，事件时间范围仍由 `time_anchor` 约束。
- 关系基数由目录声明或从已验证的唯一外键目标推断。寻径可据此识别会额外扩大粒度的共享维表绕路，并保留同粒度的不同业务角色。指标的 `source_policies` 可配置次级数据源的必需筛选和预聚合键，执行时校验次级来源先筛选、先聚合，再按完整键关联。可选的 `join_type` 支持 `LEFT` 或 `INNER`，未指定时沿用既有校验。指定 `LEFT` 时，网关检查连接所在查询的 `WHERE`，并在外层 CTE 或子查询直接传递右侧字段时继续检查。能确定会排除未匹配行的直接比较或判空条件会被拒绝。
- 结果缓存按用户、租户范围、角色、目录版本和有效期校验，业务明细加密存储。模型执行回执默认只带结果引用和结构统计，关闭 `EDA_STRICT_MODEL_RESULTS` 可启用最多五行脱敏摘要。审计表为追加写，审计摘要和 SQL 只向当前调用者推送。

### 运行账户授权示例

运行账户应使用普通非对象所有者角色。生产环境可将迁移连接仅注入迁移任务，服务进程使用运行连接。迁移完成后，在元数据库用对象所有者执行以下授权，按实际环境替换角色名。

```sql
GRANT USAGE ON SCHEMA public TO metadata_app;
GRANT SELECT ON public.meta_catalog_revision, public.meta_domains, public.meta_subject_clusters,
    public.meta_tables, public.meta_columns, public.meta_relations, public.meta_knowledge_assets,
    public.meta_enum_dict, public.v_searchable_assets TO metadata_app;
GRANT SELECT, INSERT, DELETE ON public.query_results TO metadata_app;
GRANT UPDATE (ciphertext, expires_at) ON public.query_results TO metadata_app;
GRANT INSERT (trace_id, user_id, user_roles, rls_scope, user_query, audit_payload)
    ON public.audit_query_logs TO metadata_app;
GRANT SELECT (trace_id, user_id, user_roles, rls_scope, audit_payload)
    ON public.audit_query_logs TO metadata_app;
```

元数据连接的 `search_path` 应能解析已安装的 `pgvector` 和 `pg_trgm` 扩展。按默认迁移安装在 `public` 时可用 `pg_catalog, public`。在检查点数据库授权 LangGraph 运行表，检查点迁移与运行连接的 `search_path` 应包含 `public`。检查点迁移任务使用两条数据库连接，分别持有迁移锁和执行迁移 SQL。

```sql
GRANT USAGE ON SCHEMA public TO checkpoint_app;
GRANT SELECT, INSERT, UPDATE ON public.checkpoints, public.checkpoint_blobs,
    public.checkpoint_writes TO checkpoint_app;
```

### 灰度审计抽检

迁移完成后，由元数据库管理员将抽检视图授权给专用登录账号。授予该账号抽检权限时，应确认它可查看这一元数据库内所有问数的抽检字段。[PostgreSQL 视图权限](https://www.postgresql.org/docs/15/sql-createview.html#SQL-CREATEVIEW-NOTES)

```sql
GRANT USAGE ON SCHEMA public TO audit_reviewer;
GRANT SELECT ON public.v_query_audit_review TO audit_reviewer;
```

将 `EDA_AUDIT_REVIEW_DSN` 注入抽检命令的执行环境，使用该账号连接元数据库。开始和结束时间填写本次灰度的带时区时间戳，结束时刻不计入区间。命令按审计落盘时间从近到远抽取记录。`--status failed` 可单独检查失败样本。

```bash
python -m app.admin audit-sample \
  --since '2026-11-26T09:00:00+08:00' --until '2026-11-26T11:00:00+08:00' --limit 20
```

抽检输出包括 trace ID、完成或失败状态、目录版本、SQL 哈希、执行行数、修复次数以及澄清和探针计数。视图只公开这些审计元数据。已授权的问数发起者可在原查询的审计抽屉查看具体计算依据。正式准确率仍由黄金集对账得出。

### 灰度部署验收

1. 分开配置迁移、目录发布、元数据、检查点、业务只读和审计抽检账号。按前文授权并执行迁移、发布已批准的业务目录，再用运行账号启动灰度服务。确认 `/healthz` 和 `/readyz` 都返回 `200`。[启动命令](#本地运行) · [运行账户授权](#运行账户授权示例)
2. 用企业 OIDC 签发两枚组织范围互不重叠的访问令牌。以两个身份在目标 PgBouncer 路径并发执行同一条已知口径的查询，核对各自的数据，并确认双方均无法凭对方的 trace ID 或结果 ID 读取状态或结果。重复查询，核对连接已归还及复用后的隔离。
3. 提交一次需要澄清的请求，用原发起身份沿同一条 trace 恢复并核对结果。另检查空结果和有数据结果的原口径与审计摘要，区分实际零值和无有效样本。空结果诊断会报告完成的探针和已知的未完成数量，主查询结果仍可读取。使用 `python -m app.admin audit-sample` 抽检该时段的 trace、状态和目录版本。[抽检命令](#灰度审计抽检)
4. 用计划上线的真实模型配置，在独立合成环境运行 `python -m evals.golden.local --run --full`，用 `--min-accuracy` 传入部署方在运行前确定的门槛，并指定新的 `--output` 目录。核对清单的全量范围与达标判定。目标环境的身份、连接及审计检查通过，且黄金评测达到门槛后，再扩大灰度流量。[评测命令与报告](evals/golden/README.md#本地合成评测)
5. 回退或降低并发上限前，停止向旧副本分配新查询，等待正在执行的请求排空。回退时切到与当前数据库兼容的上一验收版本和配置，再核对探针并重复两种身份的隔离检查。

## 验证

```bash
python -m unittest discover -s evals -v
npm --prefix web test
npm --prefix web run build
```

离线用例覆盖模型工具编排、澄清恢复、访问令牌验证、SQL 门控、目录与向量客户端。可选 PostgreSQL 验收使用专用测试库及其测试角色，详见 `evals/` 中的用例配置。真实模型验收使用 [中英双语黄金评测](evals/golden/README.md)，包括 52 种业务场景、104 条题目和独立计算的参考结果。

两租户 API 并发测试使用 `TEST_EDA_POSTGRES_DSN` 连接可建测试角色的专用库，并用 `TEST_PG_GATEWAY_PROXY_DSN` 指定通往同一数据库和登录账号的 PgBouncer 单后端事务池。

本地容量测试对该专用池使用 `pool_mode = transaction`、`default_pool_size = 1` 和 `reserve_pool_size = 0`。测试以两个应用实例共享三个问数名额，校验第四个请求的同 trace 恢复、结果权限及业务连接归还。

```bash
python -m unittest evals.test_runtime_postgres.PostgresRuntimeTests.test_three_admitted_http_traces_fill_a_single_backend_pool -v
```
