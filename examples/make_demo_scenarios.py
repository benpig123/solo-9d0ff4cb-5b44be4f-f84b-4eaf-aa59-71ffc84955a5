#!/usr/bin/env python3
"""生成 group-plan API 的三个自测场景与端到端链路夹具。

用法:
    python3 examples/make_demo_scenarios.py [OUT_DIR]

默认输出到 /tmp/group-plan-demo（不污染仓库；*.tar 已在 .gitignore）。

三个场景（与任务要求的三种自测情况一一对应）:
  trap  —— “加组后目录反而不可走”：候选组 3200 匹配目录 data 的 GID，
           而 data 权限 0o705（group 位 ---、other 位 r-x）；单加 3200
           会让判定类 other->group，目录丢失 x。最小可行推荐是另一个组 3201。
  ok    —— 成功推荐：已有补充组 3100 覆盖 logs/；新组 3202/3203 分别
           覆盖 conf 读（含一个禁止写文件）与 data 写+穿越；另含两个废候选。
  none  —— 无解：所需 GID 不在候选集、属主位缺 w（加组无效）、
           以及“匹配候选组会打断父目录穿越”的死锁，原配置未满足项逐条列出。

另生成 chain/：源宿主 tar + 四张映射，并用 /convert 的同一实现产出
converted.tar（目标宿主编号），供 group-plan 做整条迁移链路演示。
"""

from __future__ import annotations

import json
import os
import sys
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.abspath(os.path.join(HERE, "..", "app"))
sys.path.insert(0, APP_DIR)

from app.mapping import parse_map, Remapper  # noqa: E402
from app.tarremap import convert_tar  # noqa: E402

OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/group-plan-demo"

# 目标映射（三个场景共用）：容器 [1000,11000) -> 宿主 [100000,110000)
#                         容器 [3000,13000) -> 宿主 [200000,210000)
TARGET_UID_MAP = [{"container_id": 1000, "host_id": 100000, "size": 10000}]
TARGET_GID_MAP = [{"container_id": 3000, "host_id": 200000, "size": 10000}]

# 端到端链路用的源映射（源宿主侧段）
SRC_UID_MAP = [{"container_id": 1000, "host_id": 100000, "size": 10000}]
SRC_GID_MAP = [{"container_id": 3000, "host_id": 200000, "size": 10000}]
DST_UID_MAP = TARGET_UID_MAP
DST_GID_MAP = TARGET_GID_MAP

uid_map = parse_map(TARGET_UID_MAP)
gid_map = parse_map(TARGET_GID_MAP)


def U(cid: int) -> int:
    """容器内 UID -> 目标 tar 里应写的目标宿主 UID。"""
    h = uid_map.container_to_host(cid)
    assert h is not None
    return h


def G(cgid: int) -> int:
    """容器内 GID -> 目标 tar 里应写的目标宿主 GID。"""
    h = gid_map.container_to_host(cgid)
    assert h is not None
    return h


def build_tar(path: str, entries: list[dict]) -> None:
    """entries: name/type(dir|file)/mode/uid(容器号)/gid(容器号)/data。"""
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as tf:
        for e in entries:
            ti = tarfile.TarInfo(e["name"])
            ti.mode = e.get("mode", 0o644)
            ti.uid = U(e["uid"]) if "uid" in e else U(1000)
            ti.gid = G(e["gid"]) if "gid" in e else G(3000)
            ti.mtime = 1_700_000_000
            if e["type"] == "dir":
                ti.type = tarfile.DIRTYPE
                tf.addfile(ti)
            else:
                data = e.get("data", b"")
                ti.size = len(data)
                tf.addfile(ti, __import__("io").BytesIO(data))


def write_json(path: str, obj) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")


def scenario_dir(name: str) -> str:
    d = os.path.join(OUT, name)
    os.makedirs(d, exist_ok=True)
    write_json(os.path.join(d, "uid_map.json"), TARGET_UID_MAP)
    write_json(os.path.join(d, "gid_map.json"), TARGET_GID_MAP)
    return d


# ---------------------------------------------------------------- trap 场景
def build_trap() -> str:
    d = scenario_dir("trap")
    entries = [
        {"name": ".", "type": "dir", "mode": 0o755, "uid": 1000, "gid": 3000},
        # 陷阱目录：group 位 ---，other 位 r-x；属组是候选组 3200
        {"name": "data", "type": "dir", "mode": 0o705, "uid": 1000, "gid": 3200},
        # 真正需要的读文件挂在“安全组”3201 上（group r--，other ---）
        {"name": "data/app.conf", "type": "file", "mode": 0o640,
         "uid": 1000, "gid": 3201, "data": b"app-config\n"},
        # 陷阱组 3200 上的旧文件：other 已有 r，无需加组；
        # 一旦加 3200，data 目录反而失去 x
        {"name": "data/legacy.cfg", "type": "file", "mode": 0o644,
         "uid": 1000, "gid": 3200, "data": b"legacy\n"},
    ]
    tar_path = os.path.join(d, "trap.tar")
    build_tar(tar_path, entries)
    spec = {
        "uid": 1001,
        "gid": 3000,
        "existing_groups": [],
        "candidate_groups": [3200, 3201, 3205],
        "must_read": ["data/app.conf", "data/legacy.cfg"],
        "must_write": [],
        "forbidden_write": [],
        # 下面字段仅为脚本/报告可读性，API 会忽略未知键
        "_expect": {"group_add": [3201], "note": "3200 会让 data 目录不可穿越，必须排除"},
    }
    write_json(os.path.join(d, "spec.json"), spec)
    return d


# ---------------------------------------------------------------- ok 场景
def build_ok() -> str:
    d = scenario_dir("ok")
    entries = [
        {"name": ".", "type": "dir", "mode": 0o755, "uid": 1000, "gid": 3000},
        {"name": "conf", "type": "dir", "mode": 0o750, "uid": 1000, "gid": 3202},
        {"name": "conf/app.yaml", "type": "file", "mode": 0o640,
         "uid": 1000, "gid": 3202, "data": b"server: 8080\n"},
        {"name": "conf/readonly.yaml", "type": "file", "mode": 0o640,
         "uid": 1000, "gid": 3202, "data": b"# do not modify\n"},
        {"name": "data", "type": "dir", "mode": 0o750, "uid": 1000, "gid": 3203},
        {"name": "data/state.db", "type": "file", "mode": 0o660,
         "uid": 1000, "gid": 3203, "data": b"SQLite-like-state\n"},
        {"name": "logs", "type": "dir", "mode": 0o750, "uid": 1000, "gid": 3100},
        {"name": "logs/app.log", "type": "file", "mode": 0o660,
         "uid": 1000, "gid": 3100, "data": b"boot ok\n"},
        {"name": "misc", "type": "dir", "mode": 0o750, "uid": 1000, "gid": 3204},
        {"name": "misc/decoy.txt", "type": "file", "mode": 0o640,
         "uid": 1000, "gid": 3204, "data": b"nobody-needs-this\n"},
    ]
    tar_path = os.path.join(d, "ok.tar")
    build_tar(tar_path, entries)
    spec = {
        "uid": 1001,
        "gid": 3000,
        "existing_groups": [3100],
        "candidate_groups": [3202, 3203, 3204, 3205],
        "must_read": ["conf/app.yaml"],
        "must_write": ["data/state.db", "logs/app.log"],
        "forbidden_write": ["conf/readonly.yaml"],
        "_expect": {
            "group_add": [3202, 3203],
            "note": "3100 已覆盖 logs；3204/3205 是废候选；readonly.yaml 组位只有 r",
        },
    }
    write_json(os.path.join(d, "spec.json"), spec)
    return d


# ---------------------------------------------------------------- none 场景
def build_none() -> str:
    d = scenario_dir("none")
    entries = [
        {"name": ".", "type": "dir", "mode": 0o755, "uid": 1000, "gid": 3000},
        # 原因 1：所需 GID 3210 根本不在获准候选里
        {"name": "locked", "type": "dir", "mode": 0o755, "uid": 1000, "gid": 3210},
        {"name": "locked/secret.key", "type": "file", "mode": 0o600,
         "uid": 1000, "gid": 3210, "data": b"secret\n"},
        # 原因 2：进程就是属主，但 owner 位只读 0o400，加组无法改变属主类
        {"name": "own", "type": "dir", "mode": 0o755, "uid": 1001, "gid": 3000},
        {"name": "own/var.db", "type": "file", "mode": 0o400,
         "uid": 1001, "gid": 3000, "data": b"read-only-db\n"},
        # 原因 3：陷阱死锁——唯一匹配候选 3200 能读文件，但会让 vault 目录不可穿越
        {"name": "vault", "type": "dir", "mode": 0o705, "uid": 1000, "gid": 3200},
        {"name": "vault/needs-g.conf", "type": "file", "mode": 0o640,
         "uid": 1000, "gid": 3200, "data": b"needs-group\n"},
    ]
    tar_path = os.path.join(d, "none.tar")
    build_tar(tar_path, entries)
    spec = {
        "uid": 1001,
        "gid": 3000,
        "existing_groups": [],
        "candidate_groups": [3200, 3201, 3202],
        "must_read": ["locked/secret.key", "vault/needs-g.conf"],
        "must_write": ["own/var.db"],
        "forbidden_write": [],
        "_expect": {"solvable": False,
                     "blocker_codes": [
                         "no-approved-group-matches-entry-gid",
                         "owner-bit-missing",
                         "no-feasible-subset-with-matching-group"]},
    }
    write_json(os.path.join(d, "spec.json"), spec)
    return d


# ---------------------------------------------------------------- 端到端链路
def build_chain() -> str:
    d = scenario_dir("chain")
    write_json(os.path.join(d, "src_uid_map.json"), SRC_UID_MAP)
    write_json(os.path.join(d, "src_gid_map.json"), SRC_GID_MAP)
    write_json(os.path.join(d, "dst_uid_map.json"), DST_UID_MAP)
    write_json(os.path.join(d, "dst_gid_map.json"), DST_GID_MAP)

    # 源包：编号是源宿主侧（与源映射 host 段一致）
    src_entries = [
        {"name": "vol", "type": "dir", "mode": 0o750, "uid": 1000, "gid": 3000},
        {"name": "vol/app.yaml", "type": "file", "mode": 0o640,
         "uid": 1000, "gid": 3202, "data": b"chain-app\n"},
        {"name": "vol/state.db", "type": "file", "mode": 0o660,
         "uid": 1000, "gid": 3203, "data": b"chain-state\n"},
    ]
    # build_tar 按“目标映射”换算；链路源包需要直接写源宿主号，这里单独构造
    src_tar = os.path.join(d, "source.tar")
    src_uid = parse_map(SRC_UID_MAP)
    src_gid = parse_map(SRC_GID_MAP)
    with tarfile.open(src_tar, "w", format=tarfile.USTAR_FORMAT) as tf:
        for e in src_entries:
            ti = tarfile.TarInfo(e["name"])
            ti.mode = e["mode"]
            ti.uid = src_uid.container_to_host(e["uid"])
            ti.gid = src_gid.container_to_host(e["gid"])
            ti.mtime = 1_700_000_000
            if e["type"] == "dir":
                ti.type = tarfile.DIRTYPE
                tf.addfile(ti)
            else:
                data = e["data"]
                ti.size = len(data)
                tf.addfile(ti, __import__("io").BytesIO(data))

    converted = os.path.join(d, "converted.tar")
    remapper = Remapper(parse_map(SRC_UID_MAP), parse_map(SRC_GID_MAP),
                        parse_map(DST_UID_MAP), parse_map(DST_GID_MAP))
    stats = convert_tar(src_tar, converted, remapper)

    spec = {
        "uid": 1001,
        "gid": 3000,
        "existing_groups": [],
        "candidate_groups": [3202, 3203],
        "must_read": ["vol/app.yaml"],
        "must_write": ["vol/state.db"],
        "forbidden_write": [],
        "_expect": {"group_add": [3202, 3203], "convert_stats": stats},
    }
    write_json(os.path.join(d, "spec.json"), spec)
    return d


def main() -> int:
    os.makedirs(OUT, exist_ok=True)
    paths = [build_trap(), build_ok(), build_none(), build_chain()]
    print(f"demo scenarios written under {OUT}")
    for p in paths:
        print(" -", p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
