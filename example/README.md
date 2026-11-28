# 订单分析示例

用同一套问数 Agent 查询订单、退款、客户、地区和客户等级历史。五张表包含 39 行合成数据，覆盖不同组织、跨月支付、同一订单多笔退款和等级变更，适合验证指标口径及数据访问范围。

- [setup.sql](setup.sql) 建表、导入合成数据并配置业务只读角色和行级安全策略。
- [catalog.json](catalog.json) 定义表和字段的业务含义、关联路径、指标口径及可访问角色。
- [.env.enterprise.example](.env.enterprise.example) 提供演示连接和身份服务的配置占位值。全部可用字段见[项目根目录模板](../.env.enterprise.example)。

## 1. 准备演示数据库

在专用 PostgreSQL 实例中建一个空库。实例需要支持 `vector`（含 HNSW）和 `pg_trgm` 扩展。以下命令从仓库根目录执行，示例使用本机的 `postgres` 管理员。数据库地址、端口或账号与示例不同时，修改命令和后续连接字符串。 [PostgreSQL psql 文档](https://www.postgresql.org/docs/current/app-psql.html)

```bash
createdb -h 127.0.0.1 -U postgres nl2sql_example
psql -X -h 127.0.0.1 -U postgres -d nl2sql_example \
  --single-transaction --set=ON_ERROR_STOP=1 --file=example/setup.sql
```

脚本会为 `example_agent_login` 提示输入并确认数据库密码，请保存到自己的密码管理工具。`example_agent_ro` 是它在查询事务中切换到的只读角色。请在尚无 `eda_gold` schema 和这两个角色的实例运行一次。

## 2. 填写配置

如果根目录还没有 `.env.enterprise`，执行以下命令。已经有配置时，请先确认演示使用单独的数据库和配置，避免启动时替换原来的已发布目录。

```bash
cp -n example/.env.enterprise.example .env.enterprise
```

1. 将业务连接字符串中的 `YOUR_EXAMPLE_LOGIN_PASSWORD` 换成刚设置的密码。元数据和检查点连接填演示库管理员的密码。密码在连接 URI 中含 `@`、`#` 等特殊字符时需要 URL 编码。这个专用演示库可以共用地址。正式接入时分别配置低权限运行账号和迁移账号。
2. 根据自己的身份服务填写 `EDA_OIDC_*`，并给测试用户分配顶层声明 `roles: ["golden_analyst"]`、`allowed_org_ids: ["north"]`。通过该身份服务登录，获取用户的访问令牌。业务角色 `golden_analyst` 对应目录权限，数据库执行角色 `example_agent_ro` 负责执行只读查询。
3. 填入自己的对话模型地址、模型 ID 和 API Key。`EDA_DATA_KEY` 可先留空，在启动提示中输入「新建密钥」。模板默认启用词法检索。要使用混合检索，再按根目录模板配置向量服务。

## 3. 启动并核对结果

```bash
./start --catalog example/catalog.json
```

等待终端显示问数地址。打开 `http://127.0.0.1:8000`，在「连接」中载入访问令牌，再提交下面的问题。

> 按支付日期统计，2026 年第一季度已支付订单的原始金额合计是多少？不扣退款。

`north` 的预期金额为 **1125.00**。数据里还有一个 `south` 组织的已支付订单，可以用于核对行级权限是否生效。
