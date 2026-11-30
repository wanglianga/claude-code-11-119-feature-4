# 本地双向文件同步（React + TypeScript + FastAPI + SQLite）

同一份策划稿在两台设备分别改过，点同步不该让其中一份悄悄消失。本应用在本地生成**两棵演示目录**（甲端 `rootA`、乙端 `rootB`），以「最近一次两端已核对相同的逐路径内容」为共同基线做双向同步：能选范围、预览差异、执行、取消、处理冲突、查看每端结果，**全部读写真实文件字节**，而不是只改数据库标签。

在此之上，本迭代新增**三副本（甲 A / 乙 B / 丙 C）身份登记与离线重接**子系统（页签「副本与重接」，后端 `backend/app/registry.py`）：离线副本回来时，旧文件重新出现不等于新建。每个文件分配**永不复用的身份**，文件夹路径只是当前位置；改名不换身份、新建换身份；删除知识用「逐身份墓碑」与「检查点」两条路保存，元信息不因几天未连接就失效，重接时区分**未改旧件（保留删除）/ 并发修改（冲突）/ 真正新建（路径占用核对）**，而不是按连接时刻判断谁较新。

## 三副本身份登记与离线重接（本迭代）

### 核心规则如何落地

- **身份与路径分离**：`rg_identities` 给每个文件/目录分配全局唯一 `file_id`，`current_path` 只是当前位置。改名走 `adapter.move` 并携带同一身份；删除后同路径重建一定是**新身份**，旧身份落 `live=0` 墓碑、永不复用。
- **每副本两份本地事实**：不可变的**已确认基线** `rg_replica_baselines`（身份+路径+摘要+已覆盖操作位置 `seq`），与**本地待上传操作** `rg_pending_ops`（带 `dedup_key`，同一操作重报命中同键，绝不重复创建身份）。离线副本的本地改动只真实落盘 + 记待上传，不立即改全局，重接时再核对。
- **删除知识两条路，支持同一种离线重接**：
  - 逐身份墓碑 `rg_tombstones`：对落后副本补差直接，长期累积元信息；记录 `deleted_by` 与各副本 `confirmed_by`。
  - 检查点 `rg_checkpoints`：含**全部存活身份/路径/摘要**与**已覆盖操作位置**，可裁剪旧墓碑；只在存活清单与覆盖位置全部固定（`begin` 冻结 → `publish` 发布）后发布。生成期间到达的新删改 `seq > cover_seq`，进入后续状态，旧检查点抹不掉它们，裁剪也只清覆盖范围内的墓碑。
  - 落后副本重接必须把当前清单与它**仍保有的旧基线、本地待上传操作**完整比较，任何当前文件都要能由旧基线身份或本地操作解释，**不能把本地整目录当新文件上传**；解释不了的文件直接阻塞为「待人工恢复」。
- **三类重接判定（按身份+基线摘要+本地操作，不按连接时刻）**：
  - 未改旧件且登记处已删 → `unchanged_old`，**保留删除**，本地旧件转隔离区并追加确认；
  - 在已删除身份上继续改 / 双方改成不同内容 → `concurrent_modify`，生成**改删/双改冲突**，不自动执行；
  - 删后同名重建或本地新建 → `genuine_new`（新身份），并做**路径占用核对**（同路径已被别的存活身份占用则 `path_occupied` 冲突）。
- **旧基线丢失**：整副本标记 `baseline_missing`，重接时整批 `manual_recovery` 待人工恢复，**不猜**哪些文件是删除后复活；显式「人工恢复」后才解除。
- **会话可中断续跑、幂等**：重接会话 `rg_sessions` 记录清单读取范围（`tombstones@max_seq=` 或 `checkpoint@cover_seq=`）、逐项结论与等待原因；重复执行/中断后续跑不重复建身份。
- **退出与重现**：副本退出登记（`retire`）后旧资格（`epoch`）失效，旧 `epoch` 写回返回 403；重现须重新登记（`epoch+1`），本地真实目录原样保全，旧待上传操作置 `superseded`，基线需人工恢复后才能自动重接。

### 演示剧本（页签「副本与重接」一键触发，均真实落盘）

1. `reg_delete_keep`：A 删共享文件、B 确认；长期离线的 C 未改 → 重接保留删除（旧件转 C 隔离区，墓碑三方确认）。
2. `reg_delete_conflict`：A 删、B 认；离线 C 在原身份上继续改 → 改删冲突，等待人工裁决。
3. `reg_recreate_samename`：C 离线删后新建同名**不同身份** → 真正新建 + 路径占用核对。
4. `reg_baseline_lost`：C 不可变基线丢失后重接 → 整批待人工恢复。
5. `reg_checkpoint_delete_dir`：检查点生成期间又删目录 → 新删除序列号晚于覆盖位置、不进旧检查点、墓碑不被裁剪，旧检查点仍保留。
6. `reg_retired_return`：C 退出后旧资格写回被拒（403），重新登记 `epoch+1` 且本地内容保全。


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

## 界面导览（六个页签）

| 页签 | 能做什么 |
| --- | --- |
| 总览 | 两端状态、基线/冲突/待办计数、阻塞项、**仍待办路径**、演示场景按钮、重置 |
| 副本与重接 | 三副本登记位置/在线状态/登记纪元、离线变更预览、重接待办、墓碑与检查点、身份清单、登记剧本 |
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
# 1) 原两端同步端到端冒烟测试（46 项断言）
cd backend && .venv/bin/python tests/smoke_test.py

# 2) 三副本身份登记/离线重接端到端测试（36 项断言）
cd backend && .venv/bin/python tests/registry_test.py

# 3) 前端类型检查 + 构建
cd frontend && npm run build

# 4) 启动服务联调
cd backend && .venv/bin/uvicorn app.main:app --port 8000
```

本仓库交付前实际执行并通过：

- `tests/smoke_test.py` **46/46 通过**：原有两端路径级同步全部行为（双改/改删冲突、隔离区、传输故障、丢响应核查、取消恢复、重启恢复、路径安全、修订单调）保持不变。
- `tests/registry_test.py` **36/36 通过**：三副本登记与不可变基线；新建换身份、改名不换身份、dedup 重报不重复建身份；A 删 B 认后离线 C 未改→保留删除（墓碑三方确认）、C 改原身份→改删冲突并可裁决收尾；删后同名不同身份→真正新建；同路径占用→路径占用冲突；检查点固定后发布、生成期间删除不进旧检查点且墓碑不被裁剪、旧检查点保留；checkpoint 模式重接且不整目录当新件；基线丢失→整批人工恢复；退出副本旧资格写回 403、重新登记 epoch+1 且本地内容保全。
- `npm run build`（tsc + vite）通过。
- 真实启动 uvicorn 联调：`/api/health` 200、前端静态资源 `/` 200；HTTP 实测 A 删 B 认、C 离线重接后会话 `done`、C 端旧文件确已删除；检查点发布 `cover_seq` 正确，checkpoint 模式重接返回 `checkpoint@cover_seq=` 清单范围。
- 本容器内无 Docker，`docker build` 未实际执行；Dockerfile 的步骤（`npm ci && npm run build`、`pip install -r requirements.txt`、`uvicorn` 启动）与上述已验证的本地命令一一对应。

## API 摘要

**原两端同步**：`GET /api/state`｜`POST /api/scan`｜`GET /api/diff`｜`POST /api/operations`（+`cancel`/`recover`）｜`GET/POST /api/conflicts…`｜`GET /api/vault/{id}`｜`POST /api/adapter/{端}/write|append|delete|mkdir`｜`GET /api/adapter/{端}/requests/{id}`｜`GET/POST /api/quarantine…`｜`POST /api/demo/scenario/{名}`、`POST /api/demo/reset`。

**三副本登记/重接（前缀 `/api/registry`）**：
`GET /overview`；
副本生命周期 `POST /replicas/{id}/offline|online|retire|reregister|baseline-missing|manual-recovery`、`GET /replicas/{id}/tree|pending`；
本地真实改动 `POST /replicas/{id}/local-create|local-modify|local-rename|local-delete`（均带 `dedup_key` 幂等）、`POST /replicas/{id}/confirm-delete/{file_id}`；
墓碑与检查点 `GET /tombstones`、`POST /checkpoints/begin|publish|compact`；
重接 `POST /replicas/{id}/reconnect`（body `mode=tombstone|checkpoint`）、`POST /sessions/{sid}/apply`、`GET /sessions[/{sid}]`、`GET /conflicts`、`POST /conflicts/{cid}/resolve`、`GET /operations`；
演示 `POST /demo/{名}`。

交互式 API 文档（FastAPI 自带，非必需）：`http://localhost:8000/docs`。

## 目录结构

```
backend/app/    db.py(存储) adapter.py(目录适配器) engine.py(两端同步引擎)
                registry.py(三副本身份/墓碑/检查点/离线重接) registry_demo.py(登记剧本)
                demo.py(两端演示数据) main.py(API)
backend/tests/  smoke_test.py（46 项两端断言） registry_test.py（36 项登记/重接断言）
frontend/src/   App + 六个面板（总览/副本与重接/差异/冲突/操作/编辑台）
data/           运行时生成：rootA、rootB、rootC（各含 .sync_reserved 保留区）、blobs、registry_blobs、sync.db
Dockerfile / docker-compose.yml
```
