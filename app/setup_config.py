"""Local configuration reference for the first-run setup wizard."""

_SECTIONS = (
    ('PostgreSQL 连接', {
        'business_dsn': (
            '必填。连接已存放业务数据的 PostgreSQL 库。请 DBA 提供能切换到只读执行角色的低权限登录连接。'
            '格式如 postgresql://业务用户名:密码@db.example.com:5432/inventory。'
        ),
        'metadata_dsn': (
            '必填。连接保存业务目录、审计和查询结果的元数据库。请 DBA 提供目标库与运行连接；'
            '该库的 PostgreSQL 服务需要支持 HNSW 的 vector 扩展和 pg_trgm，使用纯词法检索也需要两者。'
            '格式同 EDA_BUSINESS_DSN，库名例如 eda_metadata。'
        ),
        'checkpoint_dsn': (
            '必填。连接保存问数进度和澄清状态的检查点库。请 DBA 提供目标库与运行连接。'
            '格式同 EDA_BUSINESS_DSN，库名例如 eda_checkpoints。'
        ),
        'executor_role': (
            '可选，默认 agent_ro_executor。请 DBA 确认业务连接可以 SET ROLE 到这个数据库角色，'
            '该角色有批准表的 SELECT、所属 schema 的 USAGE，并受有效行级安全策略约束。'
            '填 PostgreSQL 角色名，例如 inventory_reader。目录 ACL 使用 OIDC 角色。'
        ),
        'migration_dsn': (
            '使用低权限元数据库运行账号时必填。填 DBA 提供的同一元数据库迁移连接，'
            '该账号应能创建和升级 Agent 表、写入业务目录，并有安装缺失扩展所需的权限。'
            '只有 EDA_METADATA_DSN 的账号本身具备这些权限时才可留空。'
        ),
        'checkpoint_migration_dsn': (
            '使用低权限检查点运行账号时必填。填 DBA 提供的同一检查点库迁移连接，'
            '该账号应能创建和升级检查点表。'
            '只有 EDA_CHECKPOINT_DSN 的账号本身具备这些权限时才可留空。'
        ),
        'catalog_business_dsn': (
            '可选。业务库有专用的目录结构读取账号时，填 DBA 提供的同一业务库连接。'
            '留空使用 EDA_BUSINESS_DSN。目录发布可用该账号读取物理结构，问数运行仍使用业务连接。'
        ),
    }),
    ('身份与企业登录', {
        'oidc_issuer': (
            '必填。向身份管理员索取签发访问令牌的 HTTPS issuer，例如 https://login.example.com/realms/company。'
            '填写与访问令牌 iss 声明一致的完整地址。'
        ),
        'oidc_jwks_url': (
            '必填。身份管理员提供的 HTTPS 签名公钥地址，通常可在 OIDC 发现文档中找到 jwks_uri。'
            '例如 https://login.example.com/realms/company/protocol/openid-connect/certs。'
        ),
        'oidc_audience': (
            '必填。向身份管理员索取签发给本问数 API 的资源标识，例如 smart-nl2sql-api。'
            '填写签发的访问令牌 aud 声明中包含的值。'
        ),
        'oidc_algorithm': (
            '可选，默认 RS256，另支持 ES256。请身份管理员确认签发的访问令牌 alg 与配置一致。'
        ),
        'oidc_roles_claim': (
            '可选，默认 roles。访问令牌中顶层业务角色字段名；其值为字符串数组，'
            '例如 ["inventory_analyst"]。角色值需要和业务目录的 acl_roles 对应。'
        ),
        'oidc_orgs_claim': (
            '可选，默认 allowed_org_ids。访问令牌中顶层组织范围字段名；其值为字符串数组，'
            '例如 ["org-demo"]。这些值要与业务行级策略使用的组织标识对应。'
        ),
        'oidc_client_id': (
            '可选。启用网页单点登录时，填写身份管理员为此网页注册的公开客户端 ID。'
            '该客户端使用 PKCE S256 并登记实际页面地址作为回调，例如 http://127.0.0.1:8000/。'
            '与 EDA_OIDC_AUTHORIZATION_ENDPOINT 和 EDA_OIDC_TOKEN_ENDPOINT 一起填写。'
            '三项留空时可在问数页面手动载入真实访问令牌。'
        ),
        'oidc_authorization_endpoint': (
            '可选。启用网页单点登录时填身份服务的 HTTPS 授权地址，通常取自 authorization_endpoint。'
            '与 EDA_OIDC_CLIENT_ID 和 EDA_OIDC_TOKEN_ENDPOINT 一起填写。'
        ),
        'oidc_token_endpoint': (
            '可选。启用网页单点登录时填身份服务的 HTTPS 令牌交换地址，通常取自 token_endpoint。'
            '身份服务需允许问数网页的来源进行令牌交换。与 EDA_OIDC_CLIENT_ID 和 EDA_OIDC_AUTHORIZATION_ENDPOINT 一起填写。'
        ),
        'oidc_scope': (
            '可选，默认 "openid profile"。用于网页单点登录；如身份管理员要求额外 scope，'
            '按其提供的值填写，多个 scope 用空格分开。'
        ),
    }),
    ('对话模型', {
        'chat_base_url': (
            '必填。从模型服务控制台或接入文档复制支持工具调用的 OpenAI 兼容 HTTPS API 根地址，'
            '例如 https://model.example.com/v1。程序会追加 /chat/completions。'
        ),
        'chat_model': (
            '必填。填模型服务提供的可调用模型 ID，按其控制台或接入文档中的原始名称填写。'
            '问数模型需要支持工具调用。'
        ),
        'chat_api_key': (
            '必填。填从模型服务控制台获得并获准调用该模型的 API Key，只保存在本地配置。'
        ),
        'chat_max_tokens': (
            '可选，留空由模型服务决定。限制模型每次响应的生成 token 数，填写正整数，'
            '例如 4096；设置时需考虑本部署所用模型支持的范围。'
        ),
        'chat_temperature': (
            '可选，留空使用模型服务默认值。控制生成随机性；程序接受 0 至 2，'
            '例如 0.2。以供应商对具体模型的参数约束为准。'
        ),
        'chat_read_timeout_seconds': (
            '可选，默认 35 秒，范围 1 至 600 秒。模型服务的单次读取超时。'
            '模型首个响应较慢时按已知响应时长调整，例如 90。'
        ),
        'chat_thinking': (
            '可选。留空由模型服务决定；服务支持 thinking 参数时可填 enabled 或 disabled。'
            '填 disabled 时，EDA_CHAT_REASONING_EFFORT 留空。'
        ),
        'chat_reasoning_effort': (
            '可选，默认不发送推理强度。仅在模型服务支持该参数且思考模式未关闭时填写，'
            '例如 low，具体取值请查所用模型的接入文档。'
        ),
    }),
    ('向量检索', {
        'embedding_base_url': (
            '可选。填向量服务提供的 OpenAI 兼容 HTTPS 根地址或 /embeddings 地址。'
            '与 EDA_EMBEDDING_MODEL 和 EDA_EMBEDDING_API_KEY 一起填写，三项留空使用词法检索。'
        ),
        'embedding_model': (
            '可选。启用向量检索时填向量服务的模型 ID，并确认返回 1024 维向量。'
            '与 EDA_EMBEDDING_BASE_URL 和 EDA_EMBEDDING_API_KEY 一起填写。更换模型后重新发布目录。'
        ),
        'embedding_api_key': (
            '可选。启用向量检索时填向量服务的 API Key。'
            '与 EDA_EMBEDDING_BASE_URL 和 EDA_EMBEDDING_MODEL 一起填写。'
        ),
        'embedding_batch_size': (
            '可选，默认 10，范围 1 至 128。批量生成目录向量时，按向量服务允许的单批文本数调整。'
        ),
        'embedding_request_dimensions': (
            '可选，默认 false。模型接收 dimensions 参数且需要显式输出维度时填 true；'
            '程序会请求 1024 维。服务默认就返回 1024 维时可留空。'
        ),
    }),
    ('加密与运行限制', {
        'data_key': (
            '必填。用于加密结果缓存和检查点的 Fernet 密钥。首次部署可按 ./start 的提示生成；'
            '已有部署继续使用原密钥，共用元数据库或检查点的进程需使用同一密钥。'
        ),
        'pg_cost_limit': (
            '可选，默认 500000。PostgreSQL EXPLAIN 估算的总成本上限，单位是优化器成本。'
            '请 DBA 根据真实计划评估；填写大于等于 1 的整数。'
        ),
        'pg_large_relation_rows': (
            '可选，默认 1000000。超过此预估行数的无过滤顺序扫描会被拦截。'
            '请 DBA 根据计划与数据库规模评估；填写大于等于 1 的整数。'
        ),
        'pg_nested_loop_rows': (
            '可选，默认 10000000。嵌套循环的计划行数或两端预估行数乘积达到该值会被拦截。'
            '请 DBA 根据计划评估；填写大于等于 1 的整数。'
        ),
        'readiness_timeout_seconds': (
            '可选，默认 2 秒，范围大于 0 且不超过 30 秒。'
            '设置 /readyz 数据库连接探针的等待预算，按部署网络延迟调整。'
        ),
        'result_ttl_seconds': (
            '可选，默认 900 秒，范围 60 至 86400 秒。按部署对结果可重新读取时长的要求配置。'
        ),
        'max_query_seconds': (
            '可选，默认 180 秒，范围 15 至 600 秒。设置一次问数执行阶段的超时预算，'
            '包括模型往返和数据库查询。'
        ),
        'max_concurrent_queries': (
            '可选，默认 5，范围 1 至 8。按数据库与模型服务的并发容量配置查询名额。'
        ),
        'strict_model_results': (
            '可选，默认 true。默认仅将列名、类型、行数和截断状态等结果摘要交给模型。'
            '填 false 时，响应可附带最多 5 行经脱敏处理的预览，使用前请确认业务数据政策。'
        ),
    }),
)

FIELD_GUIDES: dict[str, str] = {
    field: guide for _, fields in _SECTIONS for field, guide in fields.items()
}


def render_config_template() -> str:
    """Return a dotenv template whose assignments never contain deployed values."""
    lines = [
        '# Smart NL2SQL 本地配置',
        '# 按注释填写必填项。可选项留空时沿用默认值。',
        '# 一行一个 EDA_变量；凭据只填在此文件。配置完成后执行 ./start。',
    ]
    for title, fields in _SECTIONS:
        lines.extend(('', f'# {title}', ''))
        for field, guide in fields.items():
            lines.extend(f'# {sentence}。' for sentence in guide.rstrip('。').split('。'))
            lines.extend((f'EDA_{field.upper()}=', ''))
    return '\n'.join(lines).rstrip() + '\n'


if __name__ == '__main__':
    print(render_config_template(), end='')
