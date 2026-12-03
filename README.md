# AI 记账助手（AI Accounting Assistant）

广东金融学院第二十一组智能体项目。

面向个人记账场景的智能体：用户可以用一句话描述消费，或上传小票、支付截图；系统把内容转换为结构化账目，经确认后保存，并提供账目查询、分类统计与预算提醒。

后端接口与数据层已完成，Streamlit 前端已接入；文本抽取、自然语言查账、小票识别都走大模型，没有接入模型时接口返回 400 并提示去配置密钥。

## 技术栈

- Python 3.11+
- FastAPI + Pydantic v2
- 大模型：OpenAI 兼容接口（默认 DeepSeek 官方地址）
- SQLite（Python 标准库 `sqlite3`，不需要单独的数据库服务）
- Uvicorn
- Streamlit（前端页面）

## 架构简述

```text
浏览器（Streamlit）→ HTTP/JSON → FastAPI → SQLite 文件
                                   ↘ OpenAI 兼容接口（文本 / 视觉）
```

- **前端**：`frontend/app.py` 单入口 + `views/` 六个页面，只通过 `api_client.py` 访问后端，不直接读写数据库。
- **后端**：`backend/app` 分层为 `api/routes`（HTTP）、`operations.py`（原生 SQL）、`ai/`（抽取与对话）、`core/`（配置、数据库、错误、密钥）。
- **存储**：SQLite 文件（`DB_PATH`），启动时按 `schema_sqlite.sql` 建表并补齐缺失列，不需要独立数据库服务。
- **模型**：文本抽取、查账解析、小票识别、多轮对话共用一个 OpenAI 兼容客户端；密钥可来自 `.env` 或设置页（加密入库）。

数据模型、关键流程与降级策略见 [`docs/design.md`](docs/design.md)。

## 当前进度

版本：`v0.1.0`（2026-11）

- 已完成记账核心接口：一句话解析、保存账目、账目查询、分类统计。
- 已支持收入：账目带 `direction`（expense / income），收入有独立类别（工资/奖金/理财/红包/退款/其他收入），
  统计、趋势、导出都可按方向区分；一句话里的「工资到账 8000」会解析成收入草稿。
- 已完成预算接口：按月设置总预算或类别预算，返回已用比例和超支状态。
- 数据层直连 SQLite 文件，全部使用原生 SQL；应用启动时按 `schema_sqlite.sql` 自动建表并补齐缺失的列与索引。
- 接口统一使用 `snake_case`；金额以「分」为单位存储，时间统一使用 UTC。
- 错误响应统一为 `{code, message, detail}`，参数校验、404、405 使用同一结构。
- 已提供小票/支付截图上传接口：校验文件类型与大小后交给视觉模型抽取；未接入视觉模型时接口直接报错提示配置。
- 大模型走 OpenAI 兼容接口；配置项见 `backend/.env.example`，接入状态可查 `GET /ai/status`。
- 智能助手支持多轮对话：后端把历史随请求带给模型，模型不可用时退回本地单轮解析。
- 分析接口已具备：CSV 批量导入（UTF-8 / GBK、逐行校验、坏行不写库）、月度趋势（环比与 3 个月移动平均）、按条件导出 CSV。
- 设置接口已具备：模型密钥加密入库、只回显掩码、连通性测试与一键清空，改配置不需要重启。
- Streamlit 前端位于 `frontend/`，覆盖记账、查账、统计、预算、智能助手与设置六个功能区。
- 服务启动后可访问 `/docs` 查看交互式接口文档，`GET /openapi.json` 可取完整契约。

## 项目结构

```text
ai-Accounting-Assistant/
├── backend/                        # 后端服务：接口按业务分文件，基础件集中
│   ├── app/
│   │   ├── main.py                 # 入口：建表、CORS、异常处理器、挂路由
│   │   ├── api/
│   │   │   ├── main.py             # 路由汇总，把各业务 router 挂到 api_router
│   │   │   ├── dependencies.py     # 路由依赖：请求级数据库连接
│   │   │   └── routes/             # 一个业务一个文件
│   │   │       ├── transactions.py # 记账：解析、保存、列表、删除
│   │   │       ├── receipts.py     # 小票识别
│   │   │       ├── query.py        # 自然语言查账
│   │   │       ├── stats.py        # 分类统计
│   │   │       ├── analytics.py    # 分析：CSV 导入、月度趋势、导出
│   │   │       ├── settings.py     # 设置：AI 模型与 API Key 配置
│   │   │       ├── budgets.py      # 月度预算
│   │   │       ├── agent.py        # 智能助手
│   │   │       └── meta.py         # 类别、健康检查、AI 状态
│   │   ├── core/
│   │   │   ├── config.py           # 配置：数据库路径、脚本路径、版本号
│   │   │   ├── database.py         # SQLite 连接、启动建表与补列
│   │   │   ├── settings.py         # AI 配置：密钥加密存取与内存缓存
│   │   │   └── errors.py           # 统一错误结构 {code, message, detail}
│   │   ├── ai/
│   │   │   ├── client.py           # 模型传输与协议：超时、重试、错误归类、响应解析
│   │   │   ├── cleaning.py         # 模型输出字段清洗
│   │   │   ├── prompts.py          # 提示词与渲染
│   │   │   ├── rules.py            # 问句关键词判断
│   │   │   ├── text_extract.py     # 一句话记账抽取
│   │   │   ├── receipt_extract.py  # 小票识别
│   │   │   ├── query_parse.py      # 查账问句解析
│   │   │   ├── chat.py             # 多轮对话编排
│   │   │   ├── memory.py           # 多轮历史窗口
│   │   │   ├── agent.py            # 多轮查账工具调用循环
│   │   │   ├── tools.py            # 查账工具 schema 与分发
│   │   │   └── tool_queries.py     # 查账工具执行与参数校验
│   │   ├── models.py               # 类别与来源枚举、数据库行结构
│   │   ├── schemas.py              # 接口请求与响应模型
│   │   ├── operations.py           # 全部 SQL 与数据库行映射
│   │   ├── analytics.py            # pandas 侧：CSV 解析、月度聚合、导出拼接
│   │   └── utils.py                # 时区校验、金额元分换算
│   ├── schema_sqlite.sql           # 建表脚本，应用启动时读取执行
│   ├── sample.csv                  # 示例流水，可通过 /analytics/import 导入演示
│   ├── selfcheck.py                # 端到端自检脚本：健康、写入、统计、清理
│   ├── .env.example                # 环境变量示例
│   └── Dockerfile
├── frontend/                       # 前端页面
│   ├── app.py                      # 入口：页面配置、侧边栏导航与页面分发
│   ├── config.py                   # 后端地址、时区、类别与图表配色
│   ├── api_client.py               # 接口请求封装与错误转换
│   ├── formatting.py               # 金额、时间格式化与 CSV 导出
│   ├── components.py               # 全局样式、空状态、进度条等通用组件
│   ├── views/                      # 六个功能页：record / query / stats / budget / assistant / settings
│   └── .streamlit/config.toml      # 主题色、上传大小与图表配色
└── docs/                           # 接口文档
```

## 依赖

| 端 | 依赖 |
|---|---|
| 后端 | `fastapi`、`uvicorn[standard]`、`cryptography`、`python-dotenv`、`httpx`、`python-multipart`、`pandas` |
| 前端 | `streamlit`、`pandas`、`altair`、`requests` |

运行环境要求 Python 3.11+。

## 启动方式

后端（端口 8000）：

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\pip.exe install fastapi "uvicorn[standard]" cryptography python-dotenv httpx python-multipart pandas
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

启动前先按下一节「接入大模型」把 `backend/.env` 准备好；应用启动时会自动建表。

前端（端口 8501）：

```powershell
cd frontend
python -m venv .venv
.\.venv\Scripts\pip.exe install streamlit pandas altair requests
.\.venv\Scripts\python.exe -m streamlit run app.py
```

前端默认请求 `http://127.0.0.1:8000`，可用环境变量 `API_URL` 覆盖（例如后端换了端口时）。

## 接入大模型

1. 打开 `backend/.env.example`，填写两项：

   - `AI_API_KEY`：DeepSeek 密钥，在 https://platform.deepseek.com 申请；
   - `DB_PATH`：SQLite 数据库文件位置，不填默认是 `backend/ledger.db`，不需要装数据库服务。

2. 保存后把文件重命名为 `.env`（同在 `backend/` 目录，文件名以点开头）。
   想保留模板的话，复制一份再改名。

3. 重启后端：在后端终端按 `Ctrl + C` 停掉当前进程，再执行启动命令：

   ```powershell
   .\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```

接入模型后，项目可以完成以下功能：

- 一句话记账：把「昨天午饭在沙县吃了 23 块」转成金额、商户、类别、时间四个字段的待确认草稿；
- 自然语言查账：把「这个月吃饭花了多少」转成类别与时间条件，直接返回合计、笔数和明细；
- 小票/截图识别：上传消费凭证图片，识别金额、商户与交易时间；
- 智能助手：多轮对话，能接着上一轮继续追问。

默认使用 DeepSeek 官方接口的 `deepseek-flash` 模型，文本与图片由同一个模型处理，不需要分开配置。

确认接入是否成功：访问 `http://127.0.0.1:8000/ai/status`，`configured` 为 `true` 说明密钥已生效；
或调用 `POST /transactions/parse`，返回的 `engine` 恒为 `llm`；没有接入模型时接口返回 400 `AI_NOT_CONFIGURED`，提示去配置密钥。

想换模型或网关时，在 `.env` 里追加下面几项，平时不需要写：

| 变量 | 默认值 | 作用 |
|---|---|---|
| `AI_BASE_URL` | `https://api.deepseek.com/v1` | OpenAI 兼容地址 |
| `AI_MODEL` | `deepseek-flash` | 文本与图片共用这一个模型 |
| `AI_TIMEOUT` / `AI_RETRIES` | `15` / `1` | 单次请求超时（秒）与重试次数；对话里的工具循环另用更短的预算 |
| `AI_THINKING` | 关闭思考 | 设 `on` 打开深度思考 |

### 配置 API Key

除了在 `backend/.env` 里写死密钥，也可以从页面或接口填写并管理密钥：保存后加密存进数据库，
后端所有模型调用立即改用这份配置，不需要重启。

1. 先给后端一个加密密钥：在 `backend/.env` 里补一行 `APP_SECRET`，值用下面的命令随机生成。
   同一串要长期保留，换掉之后数据库里已保存的 API Key 将无法解密，需要在页面重新填一次。

   ```powershell
   cd backend
   .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))"
   ```

   把输出整行填到 `.env`：

   ```text
   APP_SECRET=生成的随机字符串
   ```

2. 启动后端后，打开 `http://127.0.0.1:8000/settings`，在后端自带的配置页里填 API Key，保存后立即生效，不需要重启。
   Streamlit 前端也有「⚙️ 设置」页，做的是同一件事，两边改的是同一份配置。

   ```http
   PUT /settings/ai
   Content-Type: application/json

   {"api_key": "sk-...", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-flash"}
   ```

   `base_url` 与 `model` 不传时沿用当前值。

3. 相关接口：

   - `GET /settings`：后端自带的配置页（填写入口），页面里调用下面三个接口；
   - `GET /settings/ai`：查看当前配置，只返回掩码（例如 `sk-…4f2a`），不回显明文密钥；
   - `POST /settings/ai/test`：用当前密钥或请求体里的临时密钥发一次最小请求，返回是否成功、耗时与错误原因；
   - `DELETE /settings/ai`：删除数据库里的配置，回落到 `.env` 的 `AI_API_KEY`。

配置优先级：数据库（页面 / 接口保存）优先，`backend/.env` 兜底；两处都没有密钥时
`GET /ai/status` 的 `configured` 为 `false`，AI 相关接口会返回 400 并提示去配置密钥。
数据库不可用时也会回落 `.env`，不影响主流程。

## 团队分工

| 成员 | 负责模块 | 主要产出 | 答辩主讲 |
|---|---|---|---|
| `parandoctor`（组长） | 后端与 AI 接入 | FastAPI 接口、数据层、大模型接入、多轮对话、后端重构与 README 维护 | 整体架构、AI 调用与降级策略 |
| `K931K` | 前端 | Streamlit 六个功能页、预算 / 查账 / 统计交互、主题样式、前端模块化与 bug 修复 | 前端结构、交互设计与指标口径 |
| `hjt_0123` | 数据库 | 建表脚本 `schema_sqlite.sql`、索引与字段设计、MySQL 迁移至 SQLite、示例数据 `sample.csv` | 数据模型与索引设计 |
| `wuwu57` | 测试与文档 | 接口测试报告、缺陷记录、方案文档维护 | 测试覆盖与典型缺陷 |
| `5050-all` | 前端初版与素材 | 初版 Streamlit 页面、页面截图与演示素材 | 演示与素材准备 |

> 分工按仓库提交记录与文档整理，答辩前请各自确认所负责的部分。

## 功能清单与验证方式

### 必做功能（MVP）

| 功能 | 入口 | 操作步骤 | 预期结果 |
|---|---|---|---|
| 一句话记账 | 记账页 | 输入「午饭 25」→ 点「识别文字」→ 补商户 → 点「保存账单」 | 提示保存成功，统计页出现该笔 25 元账目 |
| 收入记账 | 记账页切换「入账」 | 「工资到账 8000」/「收到红包 200」→ 识别 → 保存 | 账目 `direction=income`，统计页按收入口径汇总 |
| 小票 / 截图识别 | 记账页 | 上传小票或支付截图 → 点「识别小票」 | 已接入视觉模型时回填金额、商户、时间；未接入时提示去配置模型 |
| 分类统计 | 统计页 | 切换时间范围（本月 / 上月 / 近 30 天 / 今年 / 自定义） | 显示总支出、笔数、类别数与最大类别，柱状图和饼图按类别分布 |
| 自然语言查账 | 查账页 | 输入问题或点「这个月吃饭花了多少钱」 | 返回结论、合计金额、命中笔数与时间范围，明细与统计页口径一致 |
| 预算与超支提醒 | 预算页 | 选月份 → 设置总预算 2000 元、购物预算 50 元 | 进度条显示已用比例；接近上限标黄，超出标红并显示超支金额 |

### 增强功能

| 功能 | 入口 | 操作步骤 | 预期结果 |
|---|---|---|---|
| 月度趋势 | 统计页 | 向下滚动查看趋势区 | 近 6 个月支出折线图，数值与各月账单一致 |
| 环比 | 统计页 | 切换「本月 / 上月 / 近 30 天」 | 总支出旁显示与上一等长周期的涨跌百分比 |
| 导出明细 | 统计页 | 点「导出 CSV」 | 下载文件可用 Excel 打开，中文不乱码 |
| 删除账单 | 统计页 | 选择一条 → 删除这笔账单 → 确认 | 列表消失，数据库同步删除 |
| 智能助手 | 智能助手页 | 点示例问法或输入「午饭 25」 | 已接入模型时多轮回复；未接入时提示去配置模型 |
| CSV 批量导入 | 接口 `POST /analytics/import` | 上传 `backend/sample.csv` | 返回 `imported` / `failed` / `total`；校验失败的行只给原因，不写库 |
| 月度趋势接口 | 接口 `GET /analytics/trend?months=6` | 直接请求 | 返回 6 个连续月份，含环比与移动平均，数值与统计页一致 |
| 模型配置接口 | 接口 `/settings/ai` | 先配 `APP_SECRET`，再 `PUT` 密钥 | 返回掩码（如 `sk-…4f2a`）；`POST /settings/ai/test` 给出连通性与耗时 |

### 工程与降级验证

| 项目 | 验证方式 |
|---|---|
| 端到端自检 | 后端启动后执行 `python backend/selfcheck.py --base-url http://127.0.0.1:8000`：健康检查 → 类别 → 写入一笔自检账目 → 统计可见 → 删除清理，全部输出 `[PASS]`、退出码 0 |
| 自动建表 | 换空数据库文件启动后端，`GET /health` 返回 ok，表自动创建 |
| 接口文档 | 启动后访问 `/docs`，记账 / 查账 / 小票 / 智能助手 / 统计 / 分析 / 设置 / 预算 / 元数据 / 运维 十组路由齐全 |
| AI 接入状态 | `GET /ai/status` 的 `configured` 为 `true` 说明密钥生效 |
| 未接入模型报错 | 不填 `AI_API_KEY` 启动，`/transactions/parse` 等接口返回 400 `AI_NOT_CONFIGURED`，提示去配置；手工记账、统计等不依赖模型的接口仍可用 |
| 统一错误结构 | 任意非法请求返回 `{code, message, detail}` |
| 示例数据 | `backend/sample.csv` 可通过 `POST /analytics/import` 导入用于演示 |
| 导入导出闭环 | `POST /analytics/import` 导入 `sample.csv`，再 `GET /analytics/export` 下载，行数与 `sample.csv` 一致 |
| 密钥不落明文 | `PUT /settings/ai` 后直接查库，`ai_settings.key_ciphertext` 是密文，接口只回掩码 |

已知限制：所有 AI 功能（一句话记账、小票识别、自然语言查账、多轮对话）都依赖已接入的模型，未配置时接口返回 400 提示去配置；视觉模型可以与文本模型分开配置（`AI_VISION_*`）；分析的「趋势 / 按条件导出」目前只有后端接口，前端统计页用的是前端聚合实现；Docker 一键启动尚未完成（见下节）。

## 待开发领域

| 领域 | 当前状态 | 计划 |
|---|---|---|
| 前端（Streamlit） | 按视图拆分为 `views/`：记账、查账、统计、预算、智能助手、设置六个功能区；查账、删除、密钥配置与示例数据导入均已接入真实接口 | 优化交互细节 |
| 分析前端 | 后端 `/analytics/*` 三个接口已可用；CSV 导入已接入设置页，趋势与按条件导出还没有独立页面 | 在统计页旁增加「分析」页，接趋势与导出 |
| 设置前端 | 已完成：`/settings/ai` 密钥保存、连通性测试、清除与掩码展示，以及示例数据导入 | 支持多模型预设 |
| 账单删除 | 前端已调用 `DELETE /transactions/{id}`，删除前二次确认 | 支持批量删除与撤销 |
| 数据库 | 已接入 SQLite，启动时自动建表并补齐索引 | 补充迁移脚本，支持表结构调整与生产实例部署 |
| Docker 部署 | Dockerfile 已准备 | 完成镜像构建、容器编排、环境变量与数据卷联调 |
| AI 文本抽取 | 已接入大模型，输出 JSON 后统一校验；未配置密钥时接口提示去配置 | 补抽取准确率评测集，按错误类型迭代提示词 |
| 小票/图片识别 | 图片交给 `deepseek-flash` 直接识别；识别失败时返回空草稿由用户补全 | 补真实小票样本，验证金额与日期识别率 |
| 自然语言查账 | 后端 `/query/parse`、`/query/ask`：问句转类别与时间区间并直接返回结果 | 前端已接入 `/query/ask`，支持快捷问题 |
| 预算管理 | 后端已实现：按月设置总预算/类别预算并给出超支状态 | 前端预算页已接入，后续支持修改历史与提醒推送 |
