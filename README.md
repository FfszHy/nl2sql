# Smart NL2SQL

一套开源的自然语言问数 Agent 架构与参考实现。Agent 从业务目录按需发现指标、表、字段和关联，确认统计口径后执行受权限约束的只读查询，返回结果和审计记录。遇到歧义时，用户确认口径后可沿原查询继续。

## 接入自己的业务

1. **配置环境。** 准备 Python 3.11+ 和 Node.js 22.12+。用 `python -m pip install -e .` 安装后端，参照 [环境模板](.env.example) 在 `.env.enterprise` 中填写业务库的只读连接、运行时存储、身份认证和模型服务。
2. **编写业务目录。** 参考 [合成目录示例](evals/golden/catalog.json)，填写本企业获准查询的表、字段、关联、角色和指标口径。例如接入库存业务时，登记库存快照表、仓库关联，以及「可用库存」的计算公式和统计时点。
3. **发布并启动。** 在仓库根目录运行下列命令，将 `path/to/catalog.json` 替换为自己的目录文件路径。

```bash
python -m app.admin migrate
python -m app.db.onboarding path/to/catalog.json --lexical-only
npm --prefix web ci
npm --prefix web run build
uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log
```

打开 `http://127.0.0.1:8000`，使用已授权的身份提问。先用有已知答案的问题核对结果、统计口径和用户的数据可见范围。

接入新的数据库类型时，需要适配目录读取、查询校验和执行，并验证目标环境的权限隔离。

[MIT 许可证](LICENSE)
