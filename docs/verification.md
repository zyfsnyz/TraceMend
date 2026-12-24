# TraceMend 验收记录

本文件记录仓库当前的本地实测结果，便于区分“已运行验证”和“仅完成实现”。历史日期段落保留当时快照；当前门禁以下方“当前自动化门禁”为准。

## 当前自动化门禁（2026-12-24）

本轮按外部评审报告逐项修复正确性 Bug、安全短板、性能瓶颈与工程化缺口，并补充回归测试。后端 pytest 全部跑在 `conftest.py` 隔离的临时 SQLite 库与临时 `.env` 上（`PROJECT_ENV`/`BOOTSTRAP_ENV` 指向临时目录，不读取或写入开发库）；下述 E2E 同样使用独立临时目录的临时库启动真实 uvicorn，验收后已清理 Trace。

| 范围 | 命令 | 实测结果 |
|---|---|---|
| 后端单元/接口测试 | `backend/.venv/Scripts/python.exe -m pytest tests -q` | **439 passed in 127.02s**（评审基线为 353 passed / 1 failed） |
| 后端静态检查 | `ruff check app tests alembic` | `All checks passed!` |
| 依赖锁一致性 | `uv lock --check --directory backend` | 通过（Resolved 36 packages） |
| 前端单元/交互测试 | `npm run test -- --run` | **29 个测试文件、106 项测试通过**（评审基线为 20 文件 84 项） |
| 前端 ESLint | `npm run lint` | 通过（exit 0） |
| 前端类型检查与生产构建 | `npm run build`（`tsc -b && vite build`） | 通过（`tsc -b` 零错误） |
| 真实 uvicorn E2E | 隔离临时库启动 uvicorn 后运行 `scripts/e2e_smoke.py --base-url http://127.0.0.1:<随机端口> --cleanup` | **通过（7/7）**：健康检查版本 `0.2.0`、非流式、增量 SSE、MCP `tools/call`、Markdown/PDF 下载与清理 |

### 评审问题逐项回归覆盖

- **核心 6 项**：`tool_calls` 对比忽略随机 `id` 并规范化参数；上游怪异 `usage/content/reasoning` 规整 + `persist_proxy_safely` 隔离落库异常（含流式 gzip SSE）；启动清理遗留 `running` 预留 + `REPLAY_LEASE_SECONDS` 租约回收与同键重试；设置页仅提交改动字段且含 `REDACTED` 的未改 URL 不回写；ingest 时区统一换算 UTC；状态筛选 `error` 覆盖 `failed`。
- **次级后端 9 项**：MCP 复用空 `started_at` Trace；LLM 检测写回前清理悬空 `span_id`；跨 Trace 复用 Span ID 隔离与父子重映射；含 `/` Trace ID 读取/删除（`{trace_id:path}`）；畸形 `X-Upstream-Base` 返回 502；复用 Trace ID 保留 ingest 名称/来源；`/api/health` 与应用版本统一为 `0.2.0`；Trace ID 搜索；写死日期测试改为相对 `datetime.now(UTC)`，`seed_demo.py` 默认日期相对当前时间生成。
- **前端体验**：评论后保持回放位置；`crypto.randomUUID` 非安全上下文回退；启用 `ADMIN_KEY` 时指南页健康检查指向免鉴权的 `/api/health`；`ErrorBoundary` 兜底与 Trace ID URL 编码；风险中心消费列表 `risk_severities` 消除 20 次详情 N+1；新增误报标记/撤销按钮与本地状态更新；设置页主表与路由编辑器仅提交改动字段，含 `REDACTED` 的 URL 不回写。
- **安全**：`ProxySecurityMiddleware` 校验 `Host`（支持精确主机名、`.example.com` 与 `*.example.com` 后缀及 `*`，并对请求头与配置项两侧做 FQDN 尾点归一化）、代理 `Origin` 与 POST `application/json`，支持 `PROXY_API_KEY`、`UPSTREAM_ALLOWLIST`，并在转发前剥离代理访问令牌（专项 `test_proxy_security.py` 覆盖 IPv6/通配 Host、FQDN 尾点、rebinding、跨站 403、Content-Type 415、令牌与白名单等参数化用例）。
- **数据与迁移**：Alembic 基线 + `0002_finding_feedback` + `0003_replay_owner_token` 增量迁移（预建缺 `feedback`/`owner_token` 列的老库升级后可用）；全新空库快速初始化并写入 `alembic_version`；CLI `alembic upgrade head` 未指定 `sqlalchemy.url` 时回退 `Settings().db_url`（读取 `DB_URL` 环境变量）；`RETENTION_DAYS` 启动时按最后活动时间 `coalesce(ended_at, started_at, created_at) < cutoff` 清理过期非 `running` Trace 并显式提交；WAL、`busy_timeout=5000` 与 `ensure_ascii=False` JSON 序列化；长会话前缀链哈希在单一 `BEGIN IMMEDIATE` 写事务内读检查点、算增量并写回 checkpoint，内部 `_proxy_` 键不在 API metadata 中暴露；5000 Span 上限（5001 个 ingest Span 返回 422）。
- **二次独立审查修复（2 P1 + 6 P2，TDD）**：先补 `test_review_fixups.py`（RED 实测 7 failed / 1 passed）与 `SettingsRouteRedacted.test.tsx`（RED 实测 1 failed），修复后全部转绿。覆盖：①同幂等键不同指纹永不删除旧预留、永不重放，租约/启动恢复只标记 `ReplayLeaseExpired` 不提前删 Trace，预留新增 `owner_token` 列与认领原子换 token，迟到旧任务落库/异常清理/快照写入全部校验归属；②保留清理按最后活动时间而非 `created_at`，最近活跃的老会话保留；③前缀哈希读写同事务且 `_proxy_*` 内部键不外泄；④`TRUSTED_HOSTS` 支持 `*.example.com`；⑤Responses 标准 `output` 数组的文本与 `function_call` 工具及 `input` 输入正确落库；⑥Alembic CLI URL 回退；⑦LLM 二阶检测重跑继承误报反馈；⑧路由编辑未改 URL 不回写脱敏值。同时 `get_stats` 的 `total_cost_usd` 改为 SQL `json_extract` 聚合，不再把整列 metadata 读进 Python 内存。
- **代理覆盖面**：新增 `/v1/responses`（非流式）、`/v1/embeddings`、`/v1/models`；MCP Streamable HTTP SSE 响应解析入审计；无 `include_usage` 流式 token 估算并标记 `usage_estimated=true`。
- **锁文件、容器、CI 与字体**：`backend/pyproject.toml` 补齐 `[project]` 并生成真实 `backend/uv.lock`（取消 `.gitignore` 忽略，约 203 KB）；后端 Dockerfile 拷贝 Alembic 目录并以 UID 10001 非 root 运行，前端改用 `nginxinc/nginx-unprivileged:1.27-alpine`（容器内 8080），Compose 改用固定命名卷 `tracemend-data`；新增 `.github/workflows/ci.yml`（后端 ruff/pytest + 真实 uvicorn E2E、前端 test/lint/build）；`NotoSansSC-VF.ttf` 预子集化 **16.95 MB → 3.69 MB**（GB2312 全集 + ASCII/符号 + 仓库文案），`test_reports.py` **8 项通过**且 E2E PDF 报告正常生成。OFL 许可证原样保留。

### 优化后合成数据性能实测（本机进程内，临时库）

测试夹具：同一台 Windows 11 机器、进程内 `ASGITransport`，临时 SQLite 写入 **400 条 Trace / 10,000 个 Span**（含中文 `input/content` 与 token 字段；单条负载体积小于评审的 299 MB 夹具，绝对值不宜直接跨夹具对比）。

| 场景 | 评审记录（299 MB 夹具） | 本轮实测（上述临时夹具） | 关键改动 |
|---|---|---|---|
| `GET /api/stats?days=30` | 约 1.8 s | **平均 15.81 ms**（5 次均值） | 全部改为 SQL `COUNT`/`SUM`/分组/`json_extract` 聚合，不再把 Trace/Span/Finding/metadata 读入内存 |
| `GET /api/traces`（每页 20 条） | 127 ms / 274 KB | **平均 11.19 ms / 8,900 B**（5 次均值） | 聚合 `span_count`/`risk_severities`，`defer(input, output)` 大字段 |
| 每日 Token 预算查询 | 337 ms（阻塞事件循环） | **平均 0.98 ms**（50 次均值），并在 `run_db` 工作线程执行 | 覆盖索引 `ix_spans_budget_usage (kind, started_at, total_tokens, trace_id)`；`EXPLAIN QUERY PLAN` 实测为 `SEARCH spans USING COVERING INDEX ix_spans_budget_usage (kind=? AND started_at>?)` |
| 共享会话 60 轮 Span 增长 | 3,780 个 Span，第 60 轮 223 ms | 前缀延续轮次仅新增当轮新消息 Span 与 1 个 LLM Span（专项测试验证 3 轮仅 3 个 user 消息 Span） | 前缀链哈希比对增量建 Span，非前缀延续不误跳过 |

### 已知未验证 / 未覆盖边界（如实记录）

- 本机未安装 Docker，**未实际执行 `docker build` 或 `docker compose up`**；`deploy/*.Dockerfile`、`deploy/nginx.conf`、`docker-compose.yml` 与 `CI` YAML 已静态修改并用 YAML 解析校验（首轮 GitHub Actions 前端 job 已实测通过；后端 `Pytest` 步骤因直接调用 console script `pytest` 未将 `backend/` 加入 `sys.path` 导致收集阶段 `ModuleNotFoundError: app`，已补 `pythonpath = ["."]` 并改用 `python -m pytest`，本地以直接 `pytest.exe` 复现 8 个收集错误后全量 **439 passed** 修复）；容器非 root 权限与命名卷迁移仍需有 Docker 的环境实跑。
- `uv.lock` 由 `uv lock` 在本机真实解析生成（36 个包，`uv lock --check` 通过）；CI 远程工作流在本提交推送后由 GitHub Actions 首次执行。
- `/v1/responses` 目前覆盖非流式请求，未实现 Responses 流式事件审计；MCP 支持 `POST` 的 JSON 与 SSE 响应审计解析，未接管 `GET` 常驻 SSE 流式订阅；上游地址白名单校验显式 `X-Upstream-Base`/`X-MCP-Upstream` 请求头，不拦截网页中显式配置并保存的网关路由；熔断器状态仍为单进程内存态。

---

## 历史自动化门禁（2026-11-17）

本轮在 Windows 11 本机重新执行，覆盖 Replay Studio 后端接口、前端回放交互与接入指南变更：

| 范围 | 命令 | 结果 |
|---|---|---|
| 后端单元/接口测试 | `D:/python/python.exe -m pytest -q` | **354 项通过** |
| 后端静态检查 | `D:/python/python.exe -m ruff check .` | `All checks passed!` |
| 前端单元/交互测试 | `npm run test -- --run` | **20 个测试文件、84 项测试通过** |
| 前端 ESLint | `npm run lint` | 通过 |
| 前端生产构建 | `npm run build` | 通过，1630 个模块完成转换 |

说明：

- 后端 354 项包含 Replay API 的幂等、状态码、预算/熔断、失败审计与 SSE 归一化等回归测试。
- 最终安全复核新增 RED → GREEN 回归：running 重放 Trace 的同 ID Ingest、DELETE、OpenAI/MCP 代理写入、reanalyze 与 llm-check 均返回 409；真实 paused-guard 竞态证明 `BEGIN IMMEDIATE` 让 Ingest 与预留创建只能有一个赢家。新增 6 项外部写锁心跳测试，覆盖 OpenAI、MCP、llm-check、reanalyze、DELETE 和 Replay reservation；`run_db()` 将 async 路由中的同步数据库锁等待放入工作线程，慢写者不再冻结事件循环，成功/失败快照语义保持不变。`APIToken` 与 `APITOKEN/ACCESSTOKEN/AUTHTOKEN/SESSIONKEY` 均被识别为凭据；官方非凭据参数 `prompt_cache_key` 可正常发往当前上游。终态后同键重试仍返回服务器保存的原始快照。
- `npm run build` 实际执行 `tsc -b && vite build`，因此同时覆盖 TypeScript 构建检查。
- 浏览器端到端验收已执行：真实 Chromium 中打开链路详情，通过时间线选中 LLM Span，修改 `temperature=0.8` 并确认付费后完成单 Span 重放；页面显示“对比状态：不同”、原始/重放输出与脱敏 Diff，结果态锁定参数和提交，只能通过“新实验”恢复。审计 API 确认仅生成 1 个 LLM Span、无工具执行、`parent_id` 正确、18 Token 计入预算。上游使用本地确定性 OpenAI-compatible mock，不调用付费外部模型；幂等伪造/篡改与 SSE 内联错误由自动化测试覆盖。

## 2026-11-11 Windows 11 本机验收

### 自动化测试

| 范围 | 命令 | 结果 |
|---|---|---|
| 后端单元/接口测试 | `D:/python/python.exe -m pytest -q` | 116 项通过 |
| 后端静态检查 | `D:/python/python.exe -m ruff check app tests` | 通过 |
| 前端单元/交互测试 | `npm test -- --run` | 49 项通过 |
| 前端类型检查 | `npx tsc --noEmit` | 通过 |
| 前端 Lint | `npm run lint` | 通过 |
| 前端生产构建 | `npm run build` | 通过，1628 个模块完成转换 |

### 真实端到端脚本

执行：

```bash
python scripts/e2e_smoke.py --cleanup
```

实际通过 OpenAI 非流式代理、增量 SSE 流式代理、MCP `tools/call`、SQLite 落库、Markdown/PDF 下载和 Trace 清理。脚本使用仅监听 `127.0.0.1` 的本地模拟上游，不访问外网，不读取真实密钥。

### 浏览器操作

在 Chromium 中实际完成：

- 总览页指标、趋势和最近链路显示。
- 链路列表搜索“校史”，结果从 2 条缩小到 1 条。
- 风险中心默认展示有风险链路，空状态和筛选状态可切换。
- 详情页 DAG 渲染；点击 DAG 节点会同步单步回放进度。
- 添加 Trace 评论并标记为已解决。
- 下载 Markdown 与 PDF 报告。
- 接入指南显示当前同源代理地址与 OpenAI/MCP 示例。
- 启用真实 `ADMIN_KEY` 后首次访问自动弹出“管理密钥设置”；输入正确密钥后仪表盘、详情、评论和报告下载恢复正常，密钥只保存在该标签页的 `sessionStorage`。

### 独立审查修复

独立代码审查发现并在本轮修复：

- `/v1` 透明代理不再把调用方的 `X-Admin-Key` 转发给上游模型服务，并增加回归测试。
- 启用 `ADMIN_KEY` 后前端可验证、保存、清除管理密钥，所有 API 与报告下载自动附带请求头，避免面板整体 401。
- 报告下载文件名改为纯 ASCII 并带摘要，恶意或多字节 Trace ID 不再触发 `latin-1` 编码 500；前端遇到非法百分号编码的文件名时回退到安全文件名。
- Markdown 报告转义 Trace 名称、Span 内容、评论正文、评论作者和不可信 `span_id` 中的链接、图片与原始 HTML，避免打开报告时加载远程追踪像素。
- PDF 评论区使用纯文本格式而不是 Markdown 转义格式，避免出现字面反斜杠、`**` 和 `<br>`。
- 管理密钥只允许 ASCII 字符：后端在启动时拒绝非 ASCII 配置，前端在提交前直接提示，非 ASCII 请求头稳定返回 401 而不是 500。
- 前端敏感字段展示补充 `admin_key` / `X-Admin-Key` 脱敏。

### PDF 中文字体

下载的 PDF 通过 `pdftotext -enc UTF-8` 能正确提取中文标题和正文；文件内已注册并嵌入 Noto Sans SC 字体子集。视觉排版仍建议在目标 PDF 阅读器中人工抽查。

### Hermes 实机接入

使用隔离 profile，未修改默认 profile：

1. 克隆现有凭据配置。
2. 将克隆 profile 的 OpenAI 兼容 `base_url` 指向 `http://127.0.0.1:8000/v1`。
3. 通过 TraceMend 代理发出一次真实的 `hermes chat` 请求。
4. 请求成功，TraceMend 中生成一条 `completed` 的 Trace：3 个 Span、16,145 tokens；包含 system、user 和模型响应三条记录。
5. 同一轮集成测试也抓到了上游额度耗尽导致的 429 失败重试链路，证明失败请求会被如实记录。

### 二阶 LLM 真实模型验收（2026-11-12）

使用现有 **Agnes** 检测服务，配置为 `CHECK_MODEL_BASE=https://apihub.agnes-ai.com/v1`、`CHECK_MODEL_NAME=agnes-3.0-flash`；密钥只写入被 Git 忽略的本地 `.env`，未打印或提交。

1. 受控矛盾 Trace `llm-live-agnes-001`：工具明确返回“仓库缺货，订单未发货”，最终回答却声称已发货并编造物流单号。`POST /api/traces/{id}/llm-check` 返回 HTTP 200，`llm_finding_count=1`。
2. Agnes 生成一条高风险 Finding：`事实冲突 / 工具返回失败但回答声称成功`，正确定位到 `llm-live-answer` Span，并引用工具返回与最终回答作为证据。
3. 真实 Hermes Trace `8563ae08-2309-4e1e-9040-369581172ff5` 同样完成检测，HTTP 200、`llm_check.status=completed`；模型按保守策略返回 0 条 Finding。
4. 浏览器详情页已实际显示 `llm` 来源、严重度、标题、解释和证据；Markdown 与 PDF 报告均包含该 LLM Finding，PDF 通过 `pdftotext` 复核。
5. 检测响应与 Trace 详情中未出现 `Authorization` 或 `CHECK_MODEL_KEY`。本地证据保存在被 Git 忽略的 `artifacts/llm-live-verification.json`、`artifacts/llm-live-check.png` 和对应报告中。

### 网页配置与轻量网关验收（2026-11-12）

- 后端 `pytest`：**132 项通过**；`ruff check .` 通过。
- 前端：**18 个测试文件、53 项测试通过**；ESLint、TypeScript 类型检查通过；生产构建通过，1629 个模块完成转换。
- 浏览器实际保存默认模型 `agnes-3.0-flash`，刷新后配置仍存在；创建“浏览器验收路由”，完成停用、重新启用和删除，验收路由已清理。
- 使用已保存的 Agnes 检测模型配置执行真实“保存并测试连接”，页面返回“模型连接成功：agnes-3.0-flash”；未读取或输出密钥。
- 总览显示估算成本与设置入口；接入指南显示“先配置连接”、简化 SDK 示例和同源 `/mcp` 地址。1440px 视口无横向溢出。
- 新增回归验证：默认上游与 MCP 密钥不会发送给显式自定义上游；显式上游绕过每日预算；路由 SSE 原字节透传并记录路由与 Token；保存配置不会回显密钥；Compose 持久配置覆盖初始配置。
- 修改后的 Compose YAML 已重新解析通过；`netstat` 确认当前 3000/8000 服务均只监听 `127.0.0.1`。
- 再次执行 `scripts/e2e_smoke.py --cleanup`，非流式、SSE、MCP、SQLite 落库、Markdown/PDF 和清理全部通过。

### 最终安全复核与数据清洗（2026-11-15）

- 针对独立审查发现的问题增加 RED → GREEN 回归：422 不再通过 `detail.input/ctx` 回显密钥；公开 URL 默认遮蔽未明确允许的查询值；跨上游重试和路由密钥注入会统一清理 Authorization、api-key、x-api-key、Cookie 及其他客户端凭据头。
- 响应头前取消会在受保护的清理作用域内关闭上游响应与客户端；下游取消 SSE 记录未完成 Trace，但不误触健康上游熔断。
- 每日 Token 预算和 `today_tokens` 改按 UTC `[今日 00:00, 明日 00:00)` 内每次 LLM Span 的调用时间统计，覆盖跨天复用 Trace ID 和未来时间戳边界。
- 接入示例使用 `your-configured-model` 占位，curl 可省略 `model`；路由编辑可显式清除密钥，价格小数输入不会阻止表单提交。
- 后端实测 **213 项通过**，`ruff check .` 通过；前端 **18 个文件、56 项通过**，ESLint、TypeScript 和生产构建通过，1629 个模块完成转换；`git diff --check` 通过。
- 已删除本机数据库中的 7 条演示/验收 Trace 及其关联数据，复核 `traces/spans/findings/comments/gateway_routes` 均为 0，SQLite `integrity_check=ok`。真实 `.env`、数据库、报告和缓存均由 Git 忽略，不纳入提交。

### 未执行项

- 本机没有安装 Docker，未实际执行容器构建和 `docker compose up`。已验证 Compose YAML 可解析、服务端口映射为 `127.0.0.1`，但容器运行时仍需在安装 Docker 的环境复验。
- Replay Studio 的浏览器端到端操作在该历史节点尚未执行；随后已使用本地确定性 mock 完成 ReplayBar 零 Token 播放、付费确认、单步重放、输出对比与结果态锁定，见上方“当前自动化门禁”。
