# 自定义巡检资源 · 双版控制台探针演练（Flask + SQLite）

本地演练项目：模拟 Kubernetes 自定义巡检资源（CR）换主探针期间，**v1 旧控制台**
里还留着没填完的表单这一场景。两版网页共用同一条资源（同一份 SQLite 数据）。

## 要解决的问题

- v1 旧控制台打开时只显示**当时的主探针**地址供编辑；
- v2 新控制台可以增删备用探针、切换主探针、修改任意探针地址；
- 旧表单保存时只改**打开时那台探针**：
  - 它还在（即使已被换成备用探针）→ 正常保存，并明确提示改了哪台、它当前是什么角色；
  - 它的地址在表单打开后被别人改过、它已被删除、或被同名重建 →
    **拒绝写入、退回旧表单提示刷新，当前生效配置保持原样**；
- 可以按当前配置对内置 HTTP 样例发起真实探测，并查看历史结果。

## 启动方式（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000  （根路径自动跳转到 v2 控制台）
```

- 数据落在命名卷 `probe-data`（容器内 `/data/probes.db`），容器重建不丢数据；
- 端口、数据库路径、样例地址、探测超时均可通过 `docker-compose.yml` 的环境变量调整。
- 请求限额同样由环境变量配置：`RATE_LIMIT_MAX_REQUESTS`（默认 8，Compose 里设为 4）
  与 `RATE_LIMIT_WINDOW_SECONDS`（默认 30）。

无 Docker 时本地直跑：

```bash
pip install -r requirements.txt
python wsgi.py            # 默认 0.0.0.0:8000，SQLite 落在 instance/probes.db
```

## 页面与接口

| 页面 | 说明 |
| --- | --- |
| `/v2/probes` | v2 新控制台：探针列表、改地址、换主、删除、新增备用探针 |
| `/v1/probes` | v1 旧控制台：只渲染打开时的主探针地址编辑表单 |
| `/runs` | 按当前配置探测一轮（按钮 POST）+ 各源额度看板 + 最近 20 条探测历史（含限额跳过） |
| `/sample/ok` `/sample/status/503` `/sample/error` `/sample/slow` | 内置 HTTP 样例：200 / 503 / 500 / 睡眠 8s（制造超时） |
| `/sample/redirect?to=<url>` | 内置 307 重定向样例（仅允许 http/https 目标），用于演示跨源跳转的逐跳占额 |

表单动作均为 POST 后 302 + flash 提示（PRG 模式），刷新页面不会重复提交。

## 关键实现

### 数据模型（`app/db.py`、`app/repository.py`）

- `probe` 表：`name` 唯一，`role` 受 CHECK 约束只能是 `primary` / `standby`，
  带 `created_at`（默认 `datetime('now')`，**删除后同名重建会得到新的时间戳**）；
- `config_meta.resource_version`：每次写入递增，页面展示“资源版本”，便于感知配置已变更；
- `probe_run` 表：每轮探测的历史（记录时的探针名、角色、地址、结果、状态码、耗时、错误）；
- 不变量：任意时刻恰好一台主探针。换主在一个事务里把旧主降为备用、新主升为主；
  主探针禁止删除（先换主再删），因此资源永远有主。

### v1 旧表单的并发安全（核心）

打开 v1 时把三个快照值放进 hidden 字段随表单回传：

```
opened_name        探针名（用户可见的标识）
opened_created_at 打开时刻的 created_at（识别“同名重建”的稳定身份）
opened_url         打开时刻的地址（乐观锁，识别“被别人改过”）
```

服务端 `repository.v1_save()` 在 `BEGIN IMMEDIATE` 事务里按顺序判定：

1. 按名查不到 → `missing`：探针已删除，拒绝，提示刷新；
2. `created_at` 对不上 → `recreated`：同名但不是同一台（删除后重建），拒绝，提示刷新；
3. 当前地址 ≠ 快照地址 → `changed`：打开后被 v2 改过，**不覆盖**，拒绝，提示刷新；
4. 同一台且地址未被他人改动 → 更新地址并回报它**当前的角色**
   （可能已从主探针变成备用探针），提示“改了哪台 + 当前角色”。

所有写操作走 `BEGIN IMMEDIATE` 串行化，配合乐观锁，并发保存时最多一个成功，
其余收到“地址已被其他控制台改动”的刷新提示（见 `tests/concurrency_drill.py`）。

### 探测（`app/prober.py`）

- 每次按**当前**配置逐台 GET（2xx 视为成功，默认 4 秒超时，可用 `PROBE_TIMEOUT` 调）；
- 连接失败 / 超时 / 非 2xx 都算失败并保留错误信息，结果写 `probe_run` 历史；
- 容器内通过 `SAMPLE_BASE_URL=http://localhost:8000` 访问自身的内置样例。

### 请求限额（`app/ratelimit.py`、`app/prober.py`）

需求：同一 HTTP 源在任意 30 秒窗口内最多发起 N 次请求，避免多台探针同时压同一后端。

- **源的定义**：`scheme://host:有效端口`（`source_key()`）。主机名小写、剥离默认端口
  （`http://h/` 与 `http://h:80/` 同源），路径与查询串不参与；不同协议/主机/端口即不同源。
- **额度来源**：`RATE_LIMIT_MAX_REQUESTS`（N，默认 8）、`RATE_LIMIT_WINDOW_SECONDS`
  （窗口，默认 30），均从环境变量读，非法值回退默认。
- **逐跳占额**：自定义 `RateLimitAdapter(HTTPAdapter)` 挂在 requests 的 Session 上，
  在每个 HTTP 事务 `send` 前先 `acquire()`。requests 跟随重定向时每一跳都会重新走
  `send`，所以初始请求和 307/302 后的每一跳都按**各自的目标源**分别占额；跳转上限与
  超时沿用 requests 默认值（30 跳）和现有 `PROBE_TIMEOUT`，未自定义。
- **失败也计数**：额度在请求**发出之前**就占用，因此连接拒绝、读超时等失败照样消耗额度。
- **并发共用额度**：所有巡检线程共用同一份账本。`acquire()` 在一个 `BEGIN IMMEDIATE`
  事务里完成“清窗口外旧账 → 计数 → 插入”，SQLite 写锁把并发占额串行化，
  不会有两个线程同时占到同一条额度。
- **重启仍计入**：尝试记录落在新表 `rate_limit_attempt(source, attempted_at)`，
  用墙上时钟（`time.time()`）而非内存，进程/容器重启后窗口内的尝试继续计数
  （数据库在 `probe-data` 卷里）。
- **额度用尽的语义**：某一跳 `acquire` 抛 `RateLimitExceeded` 时该跳根本不发，
  这台探针立即停止并写一条 `rate_limited=1` 的历史（单列记录 `limited_source`），
  `probe_all()` 循环不中断，其他探针继续检查。
- **巡检页展示**：`/runs` 顶部有各源“窗口内已用 / 剩余 / 最近尝试”额度看板，
  历史表新增“被限额的目标源”列与黄色“限额跳过”标签；POST 后的 flash 会汇总
  本轮被限额跳过的探针及目标源。
- **schema 迁移**：`probe_run` 新增 `rate_limited` / `limited_source` 两列，
  对旧库用 `ALTER TABLE` 增量迁移（SQLite 不支持 `ADD COLUMN IF NOT EXISTS`）。

### 目录结构

```
app/
  __init__.py          Flask 工厂、配置（含限额环境变量）、蓝图注册、初始建表
  db.py                SQLite 连接（每请求一个）+ schema 与旧库增量迁移
  repository.py        资源业务规则、v1 乐观锁保存、探测历史落库
  ratelimit.py         源归一化 + 滑动窗口占额（SQLite 持久化账本）
  prober.py            HTTP 探测：限额适配器、逐跳占额、限额跳过落历史
  blueprints/
    sample.py          内置 HTTP 样例（含 /sample/redirect 重定向样例）
    probes_v1.py       v1 旧控制台
    probes_v2.py       v2 新控制台
    probe_run.py       探测执行、额度看板与结果页
  templates/           base / v1 / v2 / runs 四个模板
wsgi.py               入口（waitress）+ 首次播种内置初始配置
Dockerfile, docker-compose.yml, requirements.txt
tests/                端到端、并发、限额三个演练脚本（不打进镜像）
```

## 实测

仓库内三个演练脚本（仅用标准库 + 应用自身代码，自动起停真实 HTTP 服务）：

```bash
python tests/e2e_drill.py         # 7 组场景 39 项断言
python tests/concurrency_drill.py # 40 次并发换主 + 8 路并发旧表单保存
python tests/ratelimit_drill.py   # 限额 7 组场景 29 项断言
```

> 跑 e2e 时若想避免探测场景撞到限额，可放大 N：
> `RATE_LIMIT_MAX_REQUESTS=20 python tests/e2e_drill.py`。

端到端覆盖并已通过的场景：

1. 初始资源 1 主 2 备，v1 页面只出现主探针、表单带 name/created_at/url 快照；
2. **换主后保存旧表单**：v2 把 `probe-backup-a` 升为主、`probe-main` 降为备用后，
   用换主前打开的 v1 表单保存 → 成功，提示“修改的是 probe-main，当前角色【备用探针】”，
   地址落库且角色不被改回；
3. 旧表单打开后地址被 v2 改动 → 保存被拒，提示刷新，库里保留 v2 写入的地址；
4. 打开时的探针被删除 → 保存被拒，提示刷新，其余配置不受影响；
5. **同名重建**：删除 `probe-main` 后用同名新增，`created_at` 变化被识别，
   旧表单保存被拒，重建探针的地址不被覆盖；
6. 真实探测：200 判成功、503 判失败记录状态码、`/sample/slow` 超时判失败并记录错误，
   结果页可见成功/失败标签与历史；
7. 资源版本号随每次写入递增。

并发演练结果：40 次跨线程换主后仍恰好 1 台主探针；8 路并发旧表单保存
恰好 1 路成功、7 路被乐观锁拒绝，最终地址与唯一成功的提交一致。

限额演练（`tests/ratelimit_drill.py`，29 项断言全过）覆盖并已验证：

1. **源归一化**：默认端口等价（`http://h/` = `http://h:80/`）、主机大小写不敏感、
   路径/查询不参与源、不同端口是不同源；
2. **连接失败计数**：打一个无监听端口，前 N 次连接失败各占一条额度，第 N+1 次
   根本不发并记为“限额跳过”，账本恰好 N 条；
3. **超时计数**：上限设为 2，两次慢请求超时占满后，第三个请求被限额、服务器收不到；
4. **滑动窗口**：1 秒窗口下窗口外旧账过期，额度自动恢复；
5. **重启留存**：同一 DB 文件重新 `create_app`（模拟进程重启、内存状态全空）后，
   窗口内已有的 3 条尝试仍在，第 4 次成功、第 5 次被限额；
6. **并发争用**：8 个线程各跑一轮、每轮 10 个探针打同一源（80 次尝试机会，N=6），
   实际发出的请求恰好 6 次、74 次被限额且目标源都正确；另一源（不同端口）额度独立，
   成功 6 次、自身超限 2 次，没有任何一条限额记录误指向被争用的源；
7. **跨源重定向**：首跳与重定向目标各占各的额度；目标源预先占满后，首跳正常发出、
   第二跳未发出（目标服务器 0 新增请求），历史里 `limited_source` 记录的是第二跳的源。

真实服务演示（waitress 起在 :8800，N=4/30s，另起一个 :9099 当第二源）实测到：

- 第 1 轮 4 个探针（3 个同源 + 1 个跨源 307）全部发出，账本
  `:8800 = 4/4`、`:9099 = 1/4`，额度看板与历史正确；
- 第 2 轮 `:8800` 已耗尽，4 台探针全部“限额跳过”，flash 汇总探针名与目标源，
  账本不增加、第二源没有来自探针的新请求；
- 占满 `:9099` 后再跑跨源探针：首跳 `:8800` 占额并发出，重定向第二跳因 `:9099`
  额度满而未发，历史单列 `limited_source=http://127.0.0.1:9099`；
- 杀掉进程用同一 DB 重启后，窗口内账本保留，探针立即按剩余额度被限额。

> 本沙箱环境没有 Docker daemon（`docker` 命令不存在），镜像未在此处实际构建/`compose up`；
> Dockerfile 未改动、`docker-compose.yml` 已通过 YAML 与环境变量静态检查，
> 应用本身用与容器相同的入口（`wsgi.py` + waitress）和等价本地 Python 环境
> 完成了上述全部实测。在有 Docker 的机器上 `docker compose up --build` 后
> 打开 http://localhost:8000/runs 即可复现页面演示。

## 余项 / 可继续增强

- 未接入真实 K8s CRD，目前用 SQLite 模拟一条资源；接真实集群时把 `repository.py`
  换成 CR 的 apiserver 客户端即可，乐观锁可对应 CR 的 `resourceVersion`；
- 没有鉴权/用户体系，flash 文案用“其他控制台”代指并发修改方；
- 探测历史固定保留最近 20 条展示，未做分页/清理任务；
- 限额账本只在每次占额时顺带清理窗口外旧行，没有独立的定时清理任务；
  高并发下 `rate_limit_attempt` 表会持续写入，长期运行可加定期 VACUUM/归档；
- 限额是**单进程内基于 SQLite 写锁**的串行占额；若以后横向扩成多副本部署，
  需要把账本换成共享存储（Redis/数据库行级锁）才能跨实例共用额度；
- 表单为传统服务端渲染（无 JS 框架），删除有浏览器确认框，未做 XHR 局部刷新；
- 未实现自动化 UI 测试（如 Selenium/Playwright），交互由端到端 HTTP 脚本覆盖；
- e2e 演练的“同名重建”场景依赖 `created_at` 时间戳区分新旧实体，而 schema 用的是
  SQLite 秒级 `datetime('now')`，删除与重建落在同一秒时该断言会偶发失败
  （改动前的基线上同样存在，与本次限额功能无关），后续可改成亚秒级时间戳或自增身份列。
