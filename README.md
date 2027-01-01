# 在线协作项目管理平台

面向小团队的在线协作项目管理工具：工作区 / 项目 / 四级角色权限、看板四列拖拽流转、任务指派与评论、甘特图、燃尽图、**WebSocket 实时广播与在线状态**、通知中心、全文搜索、操作日志。开箱带演示账号与示例项目，两个浏览器窗口登录不同账号即可看到实时同步。

## 架构

```mermaid
flowchart LR
    U[Vue 3 单页前端<br/>本地 vendored 无 CDN] -->|REST + JWT| API[FastAPI]
    U <-->|WebSocket 房间广播| WS[RealtimeHub<br/>presence 在线状态]
    API --> AUTH[认证<br/>PBKDF2 哈希 + HS256 JWT]
    API --> RBAC[权限校验<br/>owner/admin/member/viewer]
    API --> SM[任务状态机<br/>合法迁移校验]
    API --> STAT[统计<br/>甘特 / 燃尽逐日计算]
    API --> DB[(SQLite WAL<br/>用户/项目/任务/评论<br/>通知/操作日志)]
    API -->|任务变更事件| WS
    WS --> U
```

## 技术栈

| 层 | 技术 |
|---|---|
| 后端 | Python 3.12、FastAPI、Uvicorn |
| 存储 | SQLite（WAL），关系型表结构可迁 PostgreSQL |
| 认证 | 标准库实现：PBKDF2-HMAC-SHA256 密码哈希、HS256 JWT（签名+过期校验） |
| 实时 | WebSocket 按项目分房间广播、presence 在线状态 |
| 前端 | Vue 3（本地 vendored，无构建、无 CDN）、HTML5 拖拽、Canvas 燃尽图 |
| 部署 | Docker / docker-compose |
| 测试 | pytest（12 个用例）+ WebSocket 实机验证脚本 |

## 快速启动

### 方式一：Docker（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

### 方式二：本地运行

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --port 8000
# 打开 http://localhost:8000
```

### 演示账号（密码均为 `demo1234`）

| 账号 | 角色 | 能做什么 |
|---|---|---|
| alice | owner | 全部权限，含删项目、授予 owner |
| bob | admin | 管理成员、删任务 |
| carol | member | 建/改/移动任务、评论 |
| dave | viewer | 只读，写操作会被后端 403 拒绝 |

首次启动自动写入种子数据：1 个工作区、示例项目「官网改版上线」、9 个分布在四列的任务（含依赖、标签、截止日期、评论、通知）。设 `SEED_DEMO=0` 可关闭。

## 功能清单

- **认证**：注册/登录，密码 PBKDF2 加盐哈希，JWT 含过期时间，篡改/过期令牌 401。
- **权限**：工作区与项目两级成员表，`owner > admin > member > viewer`；非成员读不到项目，viewer 不能写，member 不能管成员，admin 不能删项目/授予 owner，全部在后端校验（前端隐藏按钮不算数）。
- **看板**：待办 / 进行中 / 评审 / 完成四列，HTML5 拖拽移动；后端状态机校验合法迁移（不允许待办直接跳完成，评审可打回，完成可重开并清空完成时间、进度置 100）。
- **任务**：指派（校验被指派人是项目成员）、开始/截止日期、优先级、标签、进度、依赖任务、评论。
- **甘特图**：接口返回每任务起止、进度、依赖，前端渲染条形图。
- **燃尽图**：按任务 `created_at` / `completed_at` 逐日真实计算剩余数（含当日新建/完成数与理想线），前端 Canvas 绘制。
- **实时协作**：WebSocket 按项目分房间，任务创建/更新/移动/删除、评论、成员变更即时广播；presence 显示在线成员；连接时校验 JWT 与项目成员身份（非成员 4403 断开）。
- **通知中心**：被指派、自己负责/创建的任务被评论时生成通知，未读数、单条/全部已读。
- **全文搜索**：标题/描述/标签 LIKE 匹配，只搜自己参与的项目。
- **操作日志**：建项目、加成员、任务增删改移、评论全部落库，可在「动态」页查看。
- **并发控制**：任务带 `version` 乐观锁，更新/移动时版本不一致返回 409 提示刷新，避免两人同时拖拽互相覆盖。

## API 一览

| 方法 | 路径 | 说明 | 最低权限 |
|---|---|---|---|
| POST | `/api/auth/register` / `/api/auth/login` | 注册 / 登录，返回 JWT | 公开 |
| GET | `/api/auth/me`、`/api/users` | 当前用户 / 用户列表 | 登录 |
| POST/GET | `/api/workspaces` | 建 / 列工作区 | 登录 |
| POST | `/api/workspaces/{id}/members` | 加工作区成员 | 工作区 admin |
| POST/GET | `/api/projects` | 建项目（需工作区 member+）/ 我的项目 | 登录 |
| GET/DELETE | `/api/projects/{id}` | 项目详情（含成员、在线）/ 删项目 | viewer / owner |
| POST | `/api/projects/{id}/members` | 加/改项目成员角色 | admin（授 owner 需 owner） |
| GET/POST | `/api/projects/{id}/tasks` | 任务列表 / 新建 | viewer / member |
| PATCH | `/api/tasks/{id}` | 改任务（带 version 乐观锁） | member |
| POST | `/api/tasks/{id}/move` | 状态迁移（状态机校验） | member |
| DELETE | `/api/tasks/{id}` | 删任务 | admin |
| GET/POST | `/api/tasks/{id}/comments` | 评论列表 / 发评论（触发通知） | viewer / member |
| GET | `/api/projects/{id}/gantt` | 甘特数据（起止/进度/依赖） | viewer |
| GET | `/api/projects/{id}/burndown?days=14` | 燃尽逐日序列 | viewer |
| GET | `/api/projects/{id}/activity` | 操作日志 | viewer |
| GET | `/api/search?q=&project_id=` | 全文搜索（限参与项目） | 登录 |
| GET/POST | `/api/notifications`、`/read-all`、`/{id}/read` | 通知列表 / 已读 | 登录 |
| WS | `/ws/projects/{id}?token=` | 实时广播 + presence | 项目成员 |

## 测试与验证

```bash
pip install -r requirements-dev.txt
pytest -q                                    # 12 个用例：权限/状态流转/乐观锁/统计/搜索/通知/WS
uvicorn app.main:app --port 8010 &           # 实机验证 WebSocket 广播
python scripts/verify_realtime.py http://127.0.0.1:8010
```

## 设计取舍

- **JWT 与密码哈希用标准库手写**：为了讲清原理（HMAC 签名、exp 校验、PBKDF2 加盐慢哈希），零额外依赖。生产应换成熟库（PyJWT、argon2）并通过环境变量注入高强度 `JWT_SECRET`（默认值为演示用，见 `app/security.py`）。
- **SQLite 单机**：演示与小团队够用，WAL 模式支持并发读；表结构是标准关系型，迁 PostgreSQL 主要换连接层。写并发高时 SQLite 是瓶颈。
- **WebSocket 房间表在进程内存**：单实例没问题；多实例部署时不同实例的连接互不可见，需引入 Redis Pub/Sub 做跨实例广播（面试讲解里展开）。
- **冲突处理用乐观锁而非 OT/CRDT**：任务卡片是结构化字段级编辑，不是多人同时打字，`version` 校验 + 409 提示刷新足够；实时广播保证其他人看到最新状态。
- **搜索用 LIKE**：数据量小够用；量大应换 SQLite FTS5 或 Elasticsearch，并做分词。
- **通知只落库不推送通道**：前端靠 WebSocket 事件触发刷新未读数；离线推送（邮件/移动端）未做。

## 已知限制（如实标注）

- 单进程部署：WebSocket 广播、presence 不跨实例。
- 无文件附件、无子任务、无任务模板；甘特图只画条与依赖标注，不画依赖连线箭头。
- 前端新建工作区/项目、加成员暂无 UI（API 已实现，可用 Swagger `/docs` 操作）；注册新账号后需先经 API 建工作区/项目才能用看板。
- 令牌无刷新/吊销机制，过期需重新登录；无登录限流。
- 演示账号密码公开写在 README，正式部署必须关闭种子（`SEED_DEMO=0`）并改 `JWT_SECRET`。
