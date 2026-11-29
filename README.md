# 本地双向文件同步（React + TypeScript + FastAPI + SQLite）

同一份策划稿在两台设备分别改过，点同步不该让其中一份悄悄消失。本应用在本地生成**两棵演示目录**（甲端 `rootA`、乙端 `rootB`），以「最近一次两端已核对相同的逐路径内容」为共同基线做双向同步：能选范围、预览差异、执行、取消、处理冲突、查看每端结果，**全部读写真实文件字节**，而不是只改数据库标签。

## 快速开始

### 方式一：Docker（一键）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

单容器包含前端构建产物 + FastAPI 后端；数据（两端目录、SQLite、冲突库）落在命名卷 `sync-data`。

### 方式二：本地开发

```bash
# 后端（Python 3.12）
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --reload --port 8000

# 前端（Node 22，另开一个终端）
cd frontend
npm install
npm run dev        # http://localhost:5173 ，已配置 /api 代理到 8000

# 或者构建后由后端直接托管（http://localhost:8000）
npm run build
```

首次启动自动生成两棵演示目录并登记基线；数据默认在 `./data/`（可用环境变量 `DATA_DIR` 改）。

### 测试账号

**无需账号**：本地单用户演示应用，无登录鉴权，打开即用。

## 界面导览（五个页签）

| 页签 | 能做什么 |
| --- | --- |
| 总览 | 两端状态、基线/冲突/待办计数、阻塞项、**仍待办路径**、演示场景按钮、重置 |
| 差异预览 | 选同步范围（路径前缀）→ 从真实文件核算差异 → 逐路径动作预览 → 执行（可选冲突副本方式、故障注入） |
| 冲突处理 | 三栏对照（基线“旧”/甲端/乙端）、副本获取路径、输入合并稿或采用某一端、改删冲突可确认删除 |
| 操作记录 | 每个操作号下逐路径状态、**两端确认标记、请求号**、日志；取消、从同一操作事实恢复 |
| 模拟编辑台 | 在任一端写入/追加/删除/建目录（都经过目录适配器）、按请求号查询、查看在册路径与隔离区（恢复/彻底清除） |

## 需求到实现的对应

- **目录适配器**（`backend/app/adapter.py`）：登记相对路径、内容摘要（sha256）、每路径单调修订；模拟改写/删除也经过它。写入 = 先写临时对象并回读核完整摘要（`stage`），提交时按预期修订原子核对（`commit`，`os.replace`）。每个请求有**请求号**，提交成功后丢响应可按 `GET /api/adapter/{端}/requests/{请求号}` 查到真实结果（幂等重放）。
- **只处理普通文件和目录**：符号链接、路径越界（`..`/绝对路径/保留区）、文件与目录同名 → 先列为阻塞，绝不执行。
- **共同基线**（`backend/app/engine.py`）：一侧改另一侧未改→传播；一侧删另一侧未改→删除；改删并发或双改不同→冲突；首次出现且只在一端→复制；**缺扫描结果不等于文件不存在**——凡涉及“不存在”的判定都经适配器 `stat` 实际核对。
- **冲突副本两种方式**（执行同步时可选）：
  - `vault` 集中到服务端冲突库：少占两端空间，但取得另一版需通过应用（`GET /api/vault/{id}`）；
  - `both_ends` 两端保留区各留不可变副本（`.sync_reserved/conflicts/…`，只读文件）：离开应用也能各自查看，但多占两端空间。
  两种方式都不覆盖原件、不丢任一内容；副本位于适配器保留区，**不再参与普通扫描**。
- **冲突解决**：记录基线/甲/乙三份字节与获取路径；用户输入合并稿（或采用某一端、改删冲突确认删除）后原子写入两端、两端确认一致才更新基线；**未处理冲突不影响其他路径完成**。
- **复制**：先写临时对象并核完整摘要，提交时再次核源与目标修订；**删除**：先转可恢复隔离区（`.sync_reserved/quarantine/`），不直接永久清除，可恢复或显式彻底清除。
- **逐路径事实**：每个文件单独记两端确认与操作号，两端都核对后才更新该路径基线；取消/中断留下明确的部分完成；服务重启把在途操作标记为“已中断”，按请求号核查事实后可**从同一操作事实恢复继续**，且所有提交都按预期修订核对，不会覆盖后来的改动。

## 演示剧本（对应题目要求的五个场景）

1. **传到一半源变化**：总览 → 点「一键演示：传输中途源变化 + 丢响应 + 同步期间编辑」。`media/notes.txt` 在暂存后、提交前被改 → 该项失败、目标未写入半成品，路径留在“仍待办”。
2. **目标提交后丢响应**：同一演示中 `readme.md` 目标已提交但响应丢失 → 引擎按请求号核查到已提交事实 → 继续两端确认并完成（操作日志可见全过程）。
3. **改删冲突**：点「甲端改写 docs/plan.md，乙端删除它」→ 差异预览执行 → 冲突处理页处理（合并稿/采用甲端/确认删除）。
4. **空目录**：点「仅乙端新增空目录」→ 执行同步 → 甲端真实出现空目录。
5. **同步期间编辑另一文件**：一键演示中乙端在同步进行期间新建 `docs/during-sync.txt`（不在本批计划内）→ 操作结束后它出现在“仍待办路径”，再点一次同步即收齐；也可用「甲端新增 8 份文件并慢速同步」场景，在执行期间到模拟编辑台改任何文件，观察计划过期跳过/待办变化。

随时可点「**从真实文件重新核算差异**」：差异永远按当前真实文件字节重算。

## 验证方式与结论（实际执行过的）

```bash
# 1) 后端端到端冒烟测试（46 项断言，覆盖上述全部场景）
cd backend && .venv/bin/python tests/smoke_test.py

# 2) 前端类型检查 + 构建
cd frontend && npm run build

# 3) 启动服务联调
cd backend && .venv/bin/uvicorn app.main:app --port 8000
```

本仓库交付前实际执行并通过：

- `tests/smoke_test.py` **46/46 通过**：初始基线建立；双改冲突（旧/甲/乙）+ vault 副本字节获取 + 合并稿解决；改删冲突 + 确认删除 + 隔离区恢复；新文件复制、空目录同步；传输中途源变化（目标无半成品）+ 丢响应按请求号核查完成 + 同步期间编辑另一文件进入待办；取消留下明确部分完成 + 恢复继续；模拟重启后从同一操作事实恢复；路径越界拒绝、符号链接与文件/目录同名阻塞；修订单调递增与预期修订核对。
- `npm run build`（tsc + vite）通过。
- 真实启动 uvicorn 联调：一键故障演示后 `media/notes.txt` 目标端保持旧内容、`readme.md` 经请求号核查后两端一致、`docs/during-sync.txt` 进入待办；再次同步后 `diff -r rootA rootB`（排除保留区）**两棵树字节一致**；前端静态资源 200。
- 本容器内无 Docker，`docker build` 未实际执行；Dockerfile 的步骤（`npm ci && npm run build`、`pip install -r requirements.txt`、`uvicorn` 启动）与上述已验证的本地命令一一对应。

## API 摘要

`GET /api/state` 总览（含仍待办路径）｜`POST /api/scan` 重新核算｜`GET /api/diff?scope=` 差异预览｜`POST /api/operations` 执行（scope/faults/conflict_mode）｜`GET /api/operations/{id}` 明细｜`POST .../cancel` `POST .../recover`｜`GET/POST /api/conflicts…` 冲突与解决｜`GET /api/vault/{id}` 冲突库副本｜`POST /api/adapter/{端}/write|append|delete|mkdir` 模拟编辑｜`GET /api/adapter/{端}/requests/{请求号}`｜`GET /api/quarantine`、`POST .../restore|purge`｜`POST /api/demo/scenario/{名}`、`POST /api/demo/reset`。

交互式 API 文档（FastAPI 自带，非必需）：`http://localhost:8000/docs`。

## 目录结构

```
backend/app/    db.py(存储) adapter.py(目录适配器) engine.py(同步引擎) demo.py(演示数据) main.py(API)
backend/tests/  smoke_test.py（46 项端到端断言）
frontend/src/   App + 五个面板（总览/差异/冲突/操作/编辑台）
data/           运行时生成：rootA、rootB（各含 .sync_reserved 保留区）、blobs、sync.db
Dockerfile / docker-compose.yml
```
