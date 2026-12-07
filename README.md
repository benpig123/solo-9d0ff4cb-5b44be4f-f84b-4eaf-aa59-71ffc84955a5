# rootless-tar-remapper · group-plan

容器卷跨宿主迁移工具服务，提供两个 API：

1. **`POST /convert`** —— 源宿主 TAR 经源/目标两端 `uid_map/gid_map` 换算属主，
   输出可 `tar --numeric-owner` 解包的新 TAR（既有能力，18 个测试）。
2. **`POST /group-plan`**（本次新增）—— 上传**转换后的未压缩 TAR** 与**目标
   `uid_map/gid_map`**，填写容器内进程的非 root UID、主 GID、已有补充组、
   至多 12 个获准加入的候选组，以及 `must_read / must_write / forbidden_write`
   路径；按 Unix 首匹配权限类判定沿途目录搜索权与文件读写权，枚举候选组子集，
   返回可直接填进 Docker Compose `group_add` 的**最少新增组**；无解时返回
   原配置下未满足的要求与阻塞原因。

## 目录

- [换算与映射语义](#换算与映射语义)
- [快速开始（Docker Compose）](#快速开始docker-compose)
- [group-plan API](#group-plan-api)
  - [请求规格](#请求规格)
  - [判定模型](#判定模型)
  - [最小组搜索](#最小组搜索)
  - [响应](#响应)
  - [错误响应](#错误响应)
  - [调用示例](#调用示例)
- [convert API（既有）](#convert-api既有)
- [自测：三种规定情况与实测结果](#自测三种规定情况与实测结果)
- [测试](#测试)
- [实现文件](#实现文件)
- [未完成项 / 限制](#未完成项--限制)

---

## 换算与映射语义

每段映射为 `{"container_id": C, "host_id": H, "size": N}`（也接受 `"C:H:N"`
字符串，与 `/proc/<pid>/uid_map` 每行同构），可有多段：

```
源宿主 UID  --src_map-->  容器 UID  --dst_map-->  目标宿主 UID
```

`/convert` 走完整链路；`/group-plan` 消费 `/convert` 的产物（条目编号已是
**目标宿主侧**编号），只用**目标 map** 的 `host -> container` 方向把条目
UID/GID 换回容器内编号，再与请求里的容器内进程身份比较。任一环找不到映射
即报错并带路径。

## 快速开始（Docker Compose）

```bash
docker compose up -d --build     # 服务监听 8080 -> 容器 8000，带 /healthz 健康检查
curl -s http://localhost:8080/healthz
```

本地无 Docker 时的等价跑法（Dockerfile 的 CMD 正是这条）：

```bash
pip install -r app/requirements.txt
cd app && uvicorn app.main:app --host 0.0.0.0 --port 8000
```

一键生成三套自测夹具并对运行中的服务跑全部核对：

```bash
bash examples/group_plan_demo.sh http://localhost:8080
# 夹具与完整响应写到 /tmp/group-plan-demo/
```

---

## group-plan API

### 请求规格

`POST /group-plan`（别名 `POST /recommend-groups`、`POST /group-add`、
`POST /api/group-plan`），`multipart/form-data`：

| 字段 | 说明 |
|---|---|
| `file` | 转换后的**未压缩** TAR；限普通文件与目录，应含卷根（`.`）与各级目录 |
| `uid_map` | 目标 uid_map，JSON 数组（段对象或 `"C:H:N"`） |
| `gid_map` | 目标 gid_map，同上 |
| `spec` | JSON 对象（推荐），schema 见下；也可用字段名 `request`/`plan`/`payload`；`spec` 与两个 map 字段既可以是 JSON 字符串表单字段，也可以直接以文件上传（`-F uid_map=@uid_map.json`） |

`spec` 字段（完整示例见 [`examples/group_plan.example.json`](examples/group_plan.example.json)）：

```json
{
  "uid": 1001,
  "gid": 3000,
  "existing_groups": [3100],
  "candidate_groups": [3202, 3203, 3204, 3205],
  "must_read": ["conf/app.yaml"],
  "must_write": ["data/state.db", "logs/app.log"],
  "forbidden_write": ["conf/readonly.yaml"]
}
```

| 键（含别名） | 约束 |
|---|---|
| `uid`（`process_uid`/`container_uid`） | 必填，容器内**非 root** UID，必须 ≥ 1（uid=0 直接 400，root 绕过权限位） |
| `gid`（`primary_gid`） | 必填，主 GID，≥ 0 |
| `existing_groups`（`supplementary_groups`/`groups`…） | 已有补充组 GID 数组，可空 |
| `candidate_groups`（`allowed_groups`/`approved_groups`…） | **获准加入的组，最多 12 个**；重复值去重；与主组/已有组重复的候选标记为 `redundant`，不参与新增 |
| `must_read`（`read_paths`/`read`…） | 须可读的文件路径数组 |
| `must_write`（`write_paths`/`write`…） | 须可写的文件路径数组 |
| `forbidden_write`（`must_not_write`/`no_write`/`deny_write`…） | 禁止写的文件路径数组（负向约束：生效写位必须关闭） |

路径按卷内相对 POSIX 路径规范化：折叠 `./`、重复斜杠、`.`/`..`，去掉前导
`/`（容器挂载点前缀）；`"."`/`""` 表示卷根；`../` 逃逸卷根判 400。
除 `spec` JSON 外，也支持把 `uid/gid/existing_groups/candidate_groups/
must_read/must_write/forbidden_write` 拍平成表单字段（列表接受 JSON 数组
或逗号/换行分隔）。map 字段也接受 `target_uid_map`/`target_gid_map` 别名，
文件字段也接受 `tar`/`archive`/`upload`。

### 判定模型

对归档中每个条目（先用目标 map 把 `uid/gid` 换成容器内编号），进程的有效
组集合为 `{主 GID} ∪ 已有补充组 ∪ 本次候选子集`。对每个条目**只取先匹配
的一类**权限位：

1. 进程 `uid == 条目 uid` → **owner** 位 `(mode >> 6) & 7`；
2. 否则 `条目 gid ∈ 有效组集合`（主组或任一补充组）→ **group** 位
   `(mode >> 3) & 7`；
3. 否则 → **other** 位 `mode & 7`。

原子检查：

- 每个 `must_read`/`must_write` 路径：从卷根到父目录的**每一级目录都需要
  search（`x`）**（目标本身若是目录，进入它也要 `x`）；目标文件分别需要
  `r`（bit 4）/`w`（bit 2）。
- 每个 `forbidden_write` 路径：只要求生效位中**不含 `w`**（不强制穿越/读）。
- 路径缺失（要求文件本身或任一中间目录不在包内、中间层级是文件）、条目
  UID/GID 无映射、出现 symlink/设备等非普通文件/目录类型、重复路径，都在
  分析阶段收集为 422 错误并**逐位置报出**（错误上限 100 条）。

> **关键陷阱——加组可能让目录反而不可走。** 加组会把某条目的判定类从
> `other` 切到 `group`；若 group 位比 other 位严（典型目录 `0o705`：
> group=`---`、other=`r-x`），加入匹配其 GID 的组后目录的 `x` 反而丢失。
> 本服务对每个候选子集都用**加组后的完整身份**重算全部检查（不是按需求
> GID 贪心），并在响应 `downgrade_risks` 中列出“单加某组就把基线已通过
> 的检查打挂”的候选组（含类与权限位变化）。

### 最小组搜索

候选 ≤ 12 ⇒ 子集空间 ≤ `2^12 = 4096`。按子集基数 `k = 0,1,…,m` 升序
枚举（同基数按候选在请求中的顺序组合），第一个满足**全部**原子检查与
负向约束的子集即全局基数最小解；同基数取请求顺序最前者（确定性
tie-break）。返回的 `group_add` 就是可填进 Compose 的 GID 列表（Docker
`group_add` 接受数字 GID）。

找不到可行子集时 HTTP 仍为 **200**，`solvable=false`，并给出：

- `no_solution.original_config_unmet`：**原配置**（不新增任何组）下未满足
  的原子要求（路径、检查类型、命中类、生效位、mode、条目 uid/gid、原因）；
- `no_solution.blockers`：逐条阻塞原因码，如
  `owner-bit-missing`（进程即属主但 owner 位缺权，加组无效）、
  `group-bit-missing`（已匹配主组/补充组但组位不足）、
  `no-approved-group-matches-entry-gid`（所需 GID 不在 12 个候选内）、
  `no-feasible-subset-with-matching-group`（有匹配候选但联合约束无解，
  常见于类切换打断父目录穿越）、`forbidden-write-already-granted`；
- `no_solution.best_effort`：枚举中满足原子检查最多的子集及其未满足项，
  供值班员评估“差一点”的配置。

### 响应

有解（节选，trap 场景真实响应）：

```json
{
  "solvable": true,
  "status": "recommended",
  "min_new_groups": 1,
  "group_add": [3201],
  "identity": {"uid": 1001, "gid": 3000, "existing_groups": [],
              "candidate_groups": [3200, 3201, 3205],
              "effective_groups_before": [3000]},
  "archive": {"entries": 4, "directories": 2, "files": 2, "root_entry_present": true},
  "search": {"candidate_count": 3, "searchable_pool": [3200, 3201, 3205],
             "subsets_evaluated": 3, "subset_space": 8},
  "downgrade_risks": [
    {"group": 3200, "path": "data", "check": "traverse",
     "from_class": "other", "from_bits": 5, "from_mode": "0705",
     "to_class": "group", "to_bits": 0, "to_mode": "0705"}
  ],
  "baseline": {"satisfied": false, "unmet_count": 1, "unmet": [ /* data/app.conf read 被拒 */ ]},
  "recommendation": {"group_add": [3201], "min_new_groups": 1,
                    "requirements": [ /* 每个要求的穿越+目标判定 */ ]}
}
```

无解（none 场景真实摘要）：

```json
{
  "solvable": false,
  "status": "no-solution",
  "group_add": [],
  "min_new_groups": null,
  "no_solution": {
    "original_config_unmet": [
      {"path": "locked/secret.key", "check": "read",
       "verdict": {"ok": false, "class": "other", "bits": 0, "mode": "0600",
                   "entry_uid": 1000, "entry_gid": 3210}},
      {"path": "vault/needs-g.conf", "check": "read",
       "verdict": {"ok": false, "class": "other", "bits": 0, "mode": "0640",
                   "entry_uid": 1000, "entry_gid": 3200}},
      {"path": "own/var.db", "check": "write",
       "verdict": {"ok": false, "class": "owner", "bits": 4, "mode": "0400",
                   "entry_uid": 1001, "entry_gid": 3000}}
    ],
    "blockers": [
      {"path": "locked/secret.key", "reason_code": "no-approved-group-matches-entry-gid"},
      {"path": "vault/needs-g.conf", "reason_code": "no-feasible-subset-with-matching-group"},
      {"path": "own/var.db", "reason_code": "owner-bit-missing"}
    ]
  }
}
```

### 错误响应

- `400`：映射表非法/不是 JSON、`spec` 非法（缺 uid/gid、uid=0、候选 > 12、
  id 非整数、路径逃逸）、上传不是合法未压缩 tar、缺少 `file`/map 字段。
  形如 `{"detail": "invalid plan spec: at most 12 approved candidate groups ..."}`。
- `422`：归档分析失败，与 `/convert` 同构的逐位置信封：

```json
{
  "detail": "group plan analysis failed; fix the reported paths, ids or entry types",
  "error_count": 3,
  "errors": [
    {"path": "does/not/exist", "requested": "does/not/exist", "kind": "missing-path",
     "requirement": "read", "message": "..."},
    {"path": "does", "kind": "missing-path", "role": "ancestor-directory", "...": "..."}
  ]
}
```

`kind` 取值：`missing-path`、`not-a-directory`、`unmappable-uid`、
`unmappable-gid`、`unsupported-entry-type`、`duplicate-path`、`invalid-path`。

### 调用示例

最小手工调用（`converted.tar` 是 `/convert` 或既有迁移流程产出的目标宿主
编号包；map 用目标运行时的 `uid_map/gid_map`）：

```bash
curl -sS http://localhost:8080/group-plan \
  -F "file=@converted.tar" \
  -F 'uid_map=[{"container_id":0,"host_id":200000,"size":65536}]' \
  -F 'gid_map=[{"container_id":0,"host_id":200000,"size":65536}]' \
  -F "spec=$(cat examples/group_plan.example.json)" \
  | jq '{solvable, group_add, downgrade_risks}'
```

三种规定情况的可复现夹具由 [`examples/make_demo_scenarios.py`](examples/make_demo_scenarios.py)
生成（用映射库反推 tar 宿主号，保证编号自洽），一键脚本
[`examples/group_plan_demo.sh`](examples/group_plan_demo.sh) 会逐场景调用
真实 HTTP 服务并用 `jq` 核对预期；陷阱对照可用
[`examples/trap_contrast.py`](examples/trap_contrast.py) 查看
`group_add=[] / [3200] / [3201]` 三种身份下的逐条判定。

整条迁移链路（源包 → `/convert` → 产物 → `/group-plan`）也在演示脚本的
`chain` 场景中实时走通。

---

## convert API（既有）

`POST /convert`，`multipart/form-data`：

| 字段 | 说明 |
|---|---|
| `file` | 源宿主导出的未压缩 tar |
| `src_uid_map` / `src_gid_map` / `dst_uid_map` / `dst_gid_map` | 四张 JSON 映射数组 |

成功 `200 application/x-tar`（响应头 `X-Entries-Converted`、
`X-Hardlinks-Relocated`）；失败 `422`（无法映射 / 链接目标缺失 / 路径重复）
或 `400`（映射非法、tar 非法），JSON 逐路径列错，不产出 tar。

```bash
curl -sS -o converted.tar \
  -F "file=@volume.tar" \
  -F 'src_uid_map=[{"container_id":0,"host_id":100000,"size":65536}]' \
  -F 'src_gid_map=[{"container_id":0,"host_id":100000,"size":65536}]' \
  -F 'dst_uid_map=[{"container_id":0,"host_id":200000,"size":65536}]' \
  -F 'dst_gid_map=[{"container_id":0,"host_id":200000,"size":65536}]' \
  http://localhost:8080/convert
tar --numeric-owner -xpf converted.tar
```

也可直接用 [`examples/convert.sh`](examples/convert.sh)（映射可用环境变量
`SRC_UID_MAP` 等覆盖）。设计要点：两遍扫描先验后产、硬链接后置拓扑排序、
流式 1 MiB 分块、只重写 uid/gid 并重算校验和（支持 GNU base-256 与 PAX）。

---

## 自测：三种规定情况与实测结果

> 交付环境：Linux 6.8（容器内）、Python 3.11.2、FastAPI 0.165.2、
> pytest 9.2.0、GNU tar 1.34、curl/jq；**无 docker CLI/daemon**、
> 进程为非 root（uid 1001）且外层容器封禁 user namespace。

### 1. 加组后目录反而不可走（trap）—— 已正确规避 ✔

夹具 `trap/`：目录 `data` 权限 `0o705`、属组 GID 3200（候选组）；
`data/app.conf` 为 `0o640`、属组 3201（另一候选），须读；
`data/legacy.cfg` 为 `0o644`、属组 3200。真实服务响应：

```
{"solvable":true,"group_add":[3201],"min_new_groups":1,
 "risks":[{"group":3200,"path":"data","check":"traverse",
           "from_class":"other","from_bits":5,"to_class":"group","to_bits":0}]}
```

[`examples/trap_contrast.py`](examples/trap_contrast.py) 的逐条内核式判定：

- 原配置 `[]`：`data` 走 other 位 `r-x(5)` 可穿越；`app.conf` 走 other
  `---(0)` 读被拒；
- 贪心加陷阱组 `[3200]`：`data` 切到 group 位 `---(0)`，**两个要求路径的
  穿越同时 DENY**（目录反而不可走），整组不可行；
- 求解器返回 `[3201]`：`data` 仍走 other `r-x`，`app.conf` 走 group `r--(4)`
  可读，`legacy.cfg` 走 other `r` 可读，全部 OK。

### 2. 成功推荐（ok）—— 最少 2 组，负向约束成立 ✔

夹具 `ok/`：`conf/` 与 `conf/app.yaml`（0750/0640，GID 3202）须穿越+读；
`conf/readonly.yaml`（0640，GID 3202）列入**禁止写**；`data/` 与
`data/state.db`（0750/0660，GID 3203）须穿越+写；`logs/` 与 `logs/app.log`
（GID 3100）由**已有补充组**覆盖；候选另含两个无关废组 3204/3205。

真实服务响应与脚本核对：

```
{"solvable":true,"group_add":[3202,3203],"min_new_groups":2,
 "baseline_unmet":4,"forbidden_check":[true]}
PASS: ok.group_add = [3202,3203]
PASS: ok.forbidden_holds = [true]
```

即：新增恰好 2 组；`readonly.yaml` 在 3202 生效的 group 位只有 `r--(4)`，
禁止写约束满足；3100 无需重复加入；废候选未被选中。

### 3. 无解（none）—— 200 + 完整原配置未满足清单 ✔

夹具 `none/` 同时埋了三类结构性无解：所需 GID 3210 不在候选、进程是
`own/var.db`（0400）属主但 owner 位只读、`vault/`（0705, GID 3200）的
唯一匹配候选 3200 会打断目录穿越（陷阱死锁）。真实服务：

```
{"solvable":false,"status":"no-solution","group_add":[],
 "original_config_unmet":[
   {"path":"locked/secret.key","check":"read","cls":"other","bits":0},
   {"path":"vault/needs-g.conf","check":"read","cls":"other","bits":0},
   {"path":"own/var.db","check":"write","cls":"owner","bits":4}],
 "blockers":[
   {"path":"locked/secret.key","reason_code":"no-approved-group-matches-entry-gid"},
   {"path":"vault/needs-g.conf","reason_code":"no-feasible-subset-with-matching-group"},
   {"path":"own/var.db","reason_code":"owner-bit-missing"}]}
PASS: none.solvable = false
PASS: none.unmet_count = 3
```

8 个候选子集（3 个候选）全部枚举；`downgrade_risks` 同时报出
`3200 vault traverse other(5)->group(0)`。

### 4. 端到端链路与边界实测 ✔

- `chain`：演示脚本先对运行中的服务 `POST /convert`（源包 + 四张映射，
  HTTP 200，10240 字节产物），再把产物 `POST /group-plan`（仅目标两张
  map）→ `group_add=[3202,3203]`，脚本 7 项断言全部 `PASS`
  （`ALL DEMO CHECKS PASSED`，日志 `/tmp/group-plan-demo/demo-run-final.log`）。
- 真实 HTTP 边界：缺失路径 → `422` 且列出目标文件与两级缺失祖先；
  13 个候选 → `400 at most 12`；`uid=0` → `400`；非法 map JSON → `400`；
  垃圾 tar → `400 invalid tar`；别名 `/recommend-groups` 与扁平表单字段
  均 `200` 且结果一致；`/openapi.json` 列出全部 5 条路由。
- 内核权限对照：`tests/test_group_plan.py::test_permission_model_matches_kernel_access`
  用当前进程真实身份对自建 0644/0600/0755/0700 条目及 `/etc/passwd`、`/`、
  `/tmp` 调用 `os.access(R/W/X)`，与纯判定器结论逐条一致（PASSED）。

## 测试

```bash
pip install -r app/requirements.txt -r app/requirements-dev.txt
pytest tests/ -q
# 实测：51 passed in ~9.5s（tests/test_remap.py 18 个 + tests/test_group_plan.py 33 个）
```

新增 `tests/test_group_plan.py`（33 用例）覆盖：路径规范化、map 方向、
首匹配三类、陷阱规避、最小基数与 tie-break、已有/冗余组去重、禁止写约束
与读要求的联合、无解报告与阻塞码、各类 400/422、全部 HTTP 路由/别名/扁平
表单、内核 `os.access` 对照、`/convert→/group-plan` 端到端，以及 60 个
随机实例上的“返回集必为最小可行基数”不变量。原 `tests/test_remap.py`
18 个用例（含 512 MiB 流式内存上界、硬链接、base-256/PAX、HTTP）保持全绿。

## 实现文件

| 文件 | 内容 |
|---|---|
| `app/app/groupplan.py` | 新增。领域核心：规格解析与别名、路径规范化、tar 装载与目标 map 换算、首匹配权限判定、子集枚举求解、降级风险、阻塞分析、响应组装（仅用标准库 + 既有 `mapping`/`tarremap`） |
| `app/app/main.py` | 新增 `POST /group-plan` 处理器及 `/recommend-groups`、`/group-add`、`/api/group-plan` 别名；保留 `/convert` 与 `/healthz` |
| `docker-compose.yml` | 既有服务增加 `/healthz` 健康检查；`8080:8000`、512m 上限不变 |
| `examples/make_demo_scenarios.py` | 生成 trap/ok/none/chain 四套自洽夹具 |
| `examples/group_plan_demo.sh` | 一键起服务后的三场景 + 链路实测与断言 |
| `examples/trap_contrast.py` | 陷阱三种身份判定对照 |
| `examples/group_plan.example.json` | spec 字段示例 |
| `tests/test_group_plan.py` | 33 个新测试 |
| `app/requirements-dev.txt` | pytest/httpx（仅测试用；生产镜像仍只装 `requirements.txt`） |

## 未完成项 / 限制

- **本环境未能实际 `docker compose up --build`**：交付容器内没有 docker
  CLI/daemon（`docker: command not found`），也无 root 安装途径；
  Compose/Dockerfile 已做 YAML 解析、路径与 `COPY` 源核对、全部 Python
  文件编译、shell 语法检查，且用 Dockerfile 同款命令
  `uvicorn app.main:app --host 0.0.0.0 --port 8000` 在裸环境起服务，
  通过真实 HTTP + curl 完成了全部三场景与边界实测。镜像构建与
  `docker compose` 编排本身建议在有 Docker 的宿主上按上面的命令复验一次。
- **任意补充组的内核级模拟未做**：外层容器封禁 unprivileged user
  namespace（`unshare -U` EPERM），当前进程非 root 且无 `CAP_SETGID`，
  无法 `setgroups` 到任意 GID；权限模型改用 `os.access` 真实内核对照
  （覆盖 owner/other 类与 r/w/x 位）+ 33 个纯模型/HTTP 用例 + 60 个随机
  最小性不变量保证；陷阱的类切换规则是内核 `inode_permission`
  owner→group(含 supplementary)→other 语义的直接转录。
- `group_add` 输出为**数字 GID**（任务输入即容器内编号）；不解析组名
  （Compose 也接受 GID 字符串/数字）。
- `/group-plan` 只做决策，不另行产出重映射 TAR；编号换算在内存中完成，
  TAR 解析只读头部与元数据（`tarfile.getmembers` 对可 seek 文件跳过数据），
  上传仍落临时盘、请求结束即删。
- 归档要求严格限普通文件/目录；symlink/硬链接/设备等在 `/group-plan`
  判 422（`/convert` 仍支持硬链接与 symlink 的换算）。卷根 `.` 条目缺失时
  按“容器挂载点自身可穿越”宽容跳过根这一级，其余中间目录缺失仍报错。
- 服务无鉴权/TLS，定位为内网值班工具；Compose 已绑定 `8080` 端口，
  生产暴露前应放在反向代理/内网之后。
