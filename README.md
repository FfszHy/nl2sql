# Smart NL2SQL

一套开源的自然语言问数 Agent 架构与参考实现。Agent 从业务目录按需发现指标、表、字段和关联，确认统计口径后执行受权限约束的只读查询，返回结果和审计记录。遇到歧义时，用户确认口径后可沿原查询继续。

想先体验问数，可以用[订单分析示例](example/README.md)。示例提供合成数据、权限配置、业务目录和一个可对账的问题。

## 接入自己的业务

准备 Python 3.11+、Node.js 22.12+、已有业务 PostgreSQL、元数据与检查点 PostgreSQL、支持工具调用的对话模型，以及可签发用户访问令牌的 OIDC 服务。在仓库根目录执行以下命令。

```bash
./start
```

1. **准备已审核的业务目录。** 将 JSON 目录放在 `catalogs/inventory.json`，或用 `./start --catalog catalogs/sales.json` 指定路径。目录声明业务表、字段可见范围、关联和指标。用户访问令牌中的业务角色应与目录中的 `acl_roles` 对应。[目录格式](app/db/onboarding.py#L229)
2. **填写 `.env.enterprise`。** 首次运行会在仓库根目录创建带逐字段注释的配置文件。数据库连接和执行角色向 DBA 索取，OIDC 的发行者、公钥地址和受众向身份管理员索取，对话地址、模型 ID 和 API Key 从模型服务控制台取得。用 `./start --config-help` 可查看各项说明和默认值。
3. **启动并登录问数。** 运行 `./start`。脚本核对现有目录与 PostgreSQL 结构、业务只读执行角色和行级安全策略，按需发布目录，再构建和启动问数页面。打开 `http://127.0.0.1:8000`，通过企业单点登录，或点击「连接」载入身份服务签发的访问令牌。先用有已知答案的问题核对结果、统计口径和可见数据范围。

业务账号需要能切换到低权限执行角色，获准表需有生效的行级安全策略。元数据库需要支持 HNSW 的 `vector` 和 `pg_trgm` 扩展，纯词法检索也需要这两个扩展。

`catalogs/` 默认由 Git 忽略。每次发布以整份清单替换目标元数据库中的当前目录。

### 手动发布已有目录

已有目录仍可通过原命令发布。[目录格式](app/db/onboarding.py#L229) 定义了业务域、表、关联和指标。下列命令使用纯词法目录，配置了向量服务时可省略 `--lexical-only`。

```bash
python -m pip install -e .
python -m app.admin migrate
python -m app.db.onboarding path/to/catalog.json --lexical-only
npm --prefix web ci
npm --prefix web run build
uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log
```

接入新的数据库类型时，需要适配目录读取、查询校验和执行，并验证目标环境的权限隔离。

[MIT 许可证](LICENSE)
