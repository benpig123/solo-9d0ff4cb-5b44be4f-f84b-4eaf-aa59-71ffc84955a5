"""group-plan（group_add 最小组推荐）测试。

覆盖：
* 目标 map 的 host->container 换算与路径规范化；
* 属主 > 主组/补充组 > 其他 的首匹配类与权限位；
* “加组后目录反而不可走”的类切换陷阱，以及求解器对它的规避；
* 最少新增组（基数最小 + 顺序 tie-break）、已有补充组、禁止写负向约束；
* 无解报告（原配置未满足项 + 阻塞原因 + 最优努力子集）；
* 路径缺失 / 祖先目录缺失 / 编号无映射 / 不支持类型 / 候选超 12 / uid=0；
* HTTP ``/group-plan`` 与别名路由、扁平表单、400/422 错误信封；
* 用真实文件系统 + ``os.access`` 对照内核权限位；
* /convert -> /group-plan 端到端链路；
* 随机小规模实例上的最小性不变量。
"""

from __future__ import annotations

import json
import os
import random
import sys
import tarfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from app.groupplan import (  # noqa: E402
    MAX_CANDIDATE_GROUPS,
    PlanAnalysisError,
    PlanSpecError,
    analyze_path,
    canonical_path,
    build_requirements,
    evaluate,
    load_nodes,
    recommend_group_add,
    spec_from_dict,
    spec_from_form,
    solve,
)
from app.mapping import Remapper, parse_map  # noqa: E402
from app.tarremap import convert_tar  # noqa: E402

# 目标映射：容器 [1000,11000) -> 宿主 [100000,110000)
#           容器 [3000,13000) -> 宿主 [200000,210000)
UID_MAP = [{"container_id": 1000, "host_id": 100000, "size": 10000}]
GID_MAP = [{"container_id": 3000, "host_id": 200000, "size": 10000}]
UID_ID = parse_map(UID_MAP)
GID_ID = parse_map(GID_MAP)


def host_uid(cid: int) -> int:
    return UID_ID.container_to_host(cid)


def host_gid(cgid: int) -> int:
    return GID_ID.container_to_host(cgid)


# ---------------------------------------------------------------- 夹具

def build_tar(path, entries, format=tarfile.USTAR_FORMAT):
    """entries 中 uid/gid 一律填“容器内编号”，写入前经目标 map 转宿主号。

    特殊键 ``uid_host``/``gid_host`` 可直接指定 tar 里的宿主号（用于造
    不可映射编号）；``type`` 可为 file/dir/symlink。
    """
    with tarfile.open(path, "w", format=format) as tf:
        for e in entries:
            ti = tarfile.TarInfo(e["name"])
            ti.mode = e.get("mode", 0o644)
            ti.uid = e["uid_host"] if "uid_host" in e else host_uid(e.get("uid", 1000))
            ti.gid = e["gid_host"] if "gid_host" in e else host_gid(e.get("gid", 3000))
            ti.mtime = 1_700_000_000
            kind = e.get("type", "file")
            if kind == "dir":
                ti.type = tarfile.DIRTYPE
                tf.addfile(ti)
            elif kind == "symlink":
                ti.type = tarfile.SYMTYPE
                ti.linkname = e.get("target", ".")
                tf.addfile(ti)
            else:
                data = e.get("data", b"x")
                ti.size = len(data)
                tf.addfile(ti, __import__("io").BytesIO(data))
    return path


def make_spec(**over) -> dict:
    base = {
        "uid": 1001,
        "gid": 3000,
        "existing_groups": [],
        "candidate_groups": [],
        "must_read": [],
        "must_write": [],
        "forbidden_write": [],
    }
    base.update(over)
    return base


def run_plan(tmp_path, entries, spec_dict, maps=(UID_MAP, GID_MAP), name="v.tar"):
    tar = build_tar(str(tmp_path / name), entries)
    return recommend_group_add(str(tar), maps[0], maps[1], spec_dict), tar


# 三个规定场景的精简夹具（与 examples/make_demo_scenarios.py 同构）

TRAP_ENTRIES = [
    {"name": ".", "type": "dir", "mode": 0o755, "uid": 1000, "gid": 3000},
    {"name": "data", "type": "dir", "mode": 0o705, "uid": 1000, "gid": 3200},
    {"name": "data/app.conf", "type": "file", "mode": 0o640, "uid": 1000, "gid": 3201},
    {"name": "data/legacy.cfg", "type": "file", "mode": 0o644, "uid": 1000, "gid": 3200},
]
TRAP_SPEC = make_spec(
    candidate_groups=[3200, 3201, 3205],
    must_read=["data/app.conf", "data/legacy.cfg"],
)

OK_ENTRIES = [
    {"name": ".", "type": "dir", "mode": 0o755, "uid": 1000, "gid": 3000},
    {"name": "conf", "type": "dir", "mode": 0o750, "uid": 1000, "gid": 3202},
    {"name": "conf/app.yaml", "type": "file", "mode": 0o640, "uid": 1000, "gid": 3202},
    {"name": "conf/readonly.yaml", "type": "file", "mode": 0o640, "uid": 1000, "gid": 3202},
    {"name": "data", "type": "dir", "mode": 0o750, "uid": 1000, "gid": 3203},
    {"name": "data/state.db", "type": "file", "mode": 0o660, "uid": 1000, "gid": 3203},
    {"name": "logs", "type": "dir", "mode": 0o750, "uid": 1000, "gid": 3100},
    {"name": "logs/app.log", "type": "file", "mode": 0o660, "uid": 1000, "gid": 3100},
    {"name": "misc", "type": "dir", "mode": 0o750, "uid": 1000, "gid": 3204},
    {"name": "misc/decoy.txt", "type": "file", "mode": 0o640, "uid": 1000, "gid": 3204},
]
OK_SPEC = make_spec(
    existing_groups=[3100],
    candidate_groups=[3202, 3203, 3204, 3205],
    must_read=["conf/app.yaml"],
    must_write=["data/state.db", "logs/app.log"],
    forbidden_write=["conf/readonly.yaml"],
)

NONE_ENTRIES = [
    {"name": ".", "type": "dir", "mode": 0o755, "uid": 1000, "gid": 3000},
    {"name": "locked", "type": "dir", "mode": 0o755, "uid": 1000, "gid": 3210},
    {"name": "locked/secret.key", "type": "file", "mode": 0o600, "uid": 1000, "gid": 3210},
    {"name": "own", "type": "dir", "mode": 0o755, "uid": 1001, "gid": 3000},
    {"name": "own/var.db", "type": "file", "mode": 0o400, "uid": 1001, "gid": 3000},
    {"name": "vault", "type": "dir", "mode": 0o705, "uid": 1000, "gid": 3200},
    {"name": "vault/needs-g.conf", "type": "file", "mode": 0o640, "uid": 1000, "gid": 3200},
]
NONE_SPEC = make_spec(
    candidate_groups=[3200, 3201, 3202],
    must_read=["locked/secret.key", "vault/needs-g.conf"],
    must_write=["own/var.db"],
)


# ---------------------------------------------------------------- 路径/映射

def test_canonical_path_normalization():
    assert canonical_path("./a/b") == "a/b"
    assert canonical_path("/a/b") == "a/b"
    assert canonical_path("a//b/") == "a/b"
    assert canonical_path("a/./b") == "a/b"
    assert canonical_path("a/../b") == "b"
    assert canonical_path(".") == ""
    assert canonical_path("") == ""
    assert canonical_path("/") == ""
    with pytest.raises(PlanSpecError):
        canonical_path("../escape")
    with pytest.raises(PlanSpecError):
        canonical_path("a/../../escape")


def test_target_map_direction_host_to_container(tmp_path):
    tar = build_tar(str(tmp_path / "v.tar"), [
        {"name": ".", "type": "dir", "mode": 0o755, "uid": 1000, "gid": 3000},
        {"name": "f", "type": "file", "mode": 0o644, "uid": 1001, "gid": 3001},
    ])
    # tar 头部确实写的是目标宿主号
    with tarfile.open(tar) as tf:
        f_member = tf.getmember("f")
        assert f_member.uid == host_uid(1001) == 100001
        assert f_member.gid == host_gid(3001) == 200001
    nodes, stats = load_nodes(tar, UID_ID, GID_ID)
    assert nodes["f"].uid == 1001 and nodes["f"].gid == 3001
    assert stats["files"] == 1 and stats["directories"] == 1


# ---------------------------------------------------------------- 首匹配类

def test_owner_class_takes_precedence_over_group(tmp_path):
    # 进程就是属主：即使候选组匹配条目 GID，也只取 owner 位
    r, _ = run_plan(tmp_path, [
        {"name": ".", "type": "dir", "mode": 0o755, "uid": 1001, "gid": 3000},
        {"name": "f", "type": "file", "mode": 0o640, "uid": 1001, "gid": 3200},
    ], make_spec(candidate_groups=[3200], must_read=["f"]))
    assert r["solvable"] and r["group_add"] == []
    checks = r["recommendation"]["checks"]
    target = next(c for c in checks if c["check"] == "read" and c["path"] == "f")
    assert target["verdict"]["class"] == "owner"
    assert target["verdict"]["bits"] == 6 and target["verdict"]["ok"]


def test_primary_and_existing_groups_match(tmp_path):
    r, _ = run_plan(tmp_path, [
        {"name": ".", "type": "dir", "mode": 0o755, "uid": 1000, "gid": 3000},
        {"name": "g-primary", "type": "file", "mode": 0o640, "uid": 1000, "gid": 3000},
        {"name": "g-existing", "type": "file", "mode": 0o660, "uid": 1000, "gid": 3100},
    ], make_spec(existing_groups=[3100],
                 must_read=["g-primary"], must_write=["g-existing"]))
    assert r["solvable"] and r["group_add"] == []
    by_path = {c["path"]: c for c in r["recommendation"]["checks"] if c["check"] != "traverse"}
    assert by_path["g-primary"]["verdict"]["class"] == "group"
    assert by_path["g-existing"]["verdict"]["class"] == "group"
    assert by_path["g-existing"]["verdict"]["bits"] == 6


def test_other_class_fallback(tmp_path):
    r, _ = run_plan(tmp_path, [
        {"name": "f", "type": "file", "mode": 0o644, "uid": 1000, "gid": 9999},
    ], make_spec(must_read=["f"]))
    assert r["solvable"] and r["group_add"] == []
    target = r["recommendation"]["checks"]
    read = next(c for c in target if c["check"] == "read")
    assert read["verdict"]["class"] == "other" and read["verdict"]["bits"] == 4


# ---------------------------------------------------------------- 陷阱三场景

def test_trap_group_downgrades_directory_but_solver_avoids(tmp_path):
    r, tar = run_plan(tmp_path, TRAP_ENTRIES, TRAP_SPEC)
    assert r["solvable"] is True
    assert r["group_add"] == [3201]                    # 最小且避开陷阱组 3200
    assert r["min_new_groups"] == 1
    risk_groups = {(x["group"], x["path"], x["check"]) for x in r["downgrade_risks"]}
    assert (3200, "data", "traverse") in risk_groups
    risk = next(x for x in r["downgrade_risks"] if x["group"] == 3200 and x["path"] == "data")
    assert (risk["from_class"], risk["from_bits"]) == ("other", 5)
    assert (risk["to_class"], risk["to_bits"]) == ("group", 0)

    # 直接用判定器复核三种身份
    spec = spec_from_dict(TRAP_SPEC)
    nodes, _ = load_nodes(tar, UID_ID, GID_ID)
    reqs = build_requirements(spec)
    bad = evaluate(reqs, nodes, spec, (3200,))
    data_trav = [a for a in bad if a.check == "traverse" and a.path == "data"]
    assert data_trav and all(not a.verdict.ok for a in data_trav)
    good = evaluate(reqs, nodes, spec, (3201,))
    assert all(a.verdict.ok for a in good)
    baseline = evaluate(reqs, nodes, spec, ())
    assert not all(a.verdict.ok for a in baseline)


def test_ok_scenario_recommends_minimal_two_groups_with_forbidden(tmp_path):
    r, _ = run_plan(tmp_path, OK_ENTRIES, OK_SPEC)
    assert r["solvable"] is True
    assert r["group_add"] == [3202, 3203]
    assert r["min_new_groups"] == 2
    # 已有补充组 3100 是冗余候选时不会被返回（这里 3100 不在候选里）
    assert r["search"]["redundant_candidates_already_in_identity"] == []
    reqs_report = {q["path"]: q for q in r["recommendation"]["requirements"]}
    assert reqs_report["conf/readonly.yaml"]["satisfied"] is True
    forbidden_target = reqs_report["conf/readonly.yaml"]["target"]["verdict"]
    assert forbidden_target["class"] == "group" and forbidden_target["bits"] == 4
    # logs 走已有补充组
    log_checks = [c for c in r["recommendation"]["checks"] if c["path"] == "logs"]
    assert all(c["verdict"]["class"] == "group" for c in log_checks)


def test_no_solution_reports_original_config_unmet(tmp_path):
    r, _ = run_plan(tmp_path, NONE_ENTRIES, NONE_SPEC)
    assert r["solvable"] is False
    assert r["status"] == "no-solution"
    assert r["group_add"] == [] and r["min_new_groups"] is None
    unmet = r["no_solution"]["original_config_unmet"]
    keys = {(u["path"], u["check"]) for u in unmet}
    assert keys == {
        ("locked/secret.key", "read"),
        ("vault/needs-g.conf", "read"),
        ("own/var.db", "write"),
    }
    codes = {b["reason_code"] for b in r["no_solution"]["blockers"]}
    assert {
        "no-approved-group-matches-entry-gid",
        "owner-bit-missing",
        "no-feasible-subset-with-matching-group",
    } <= codes
    # 12 以内候选全枚举：3 个候选 => 8 个子集
    assert r["search"]["subsets_evaluated"] == 8
    assert r["search"]["subset_space"] == 8
    assert r["no_solution"]["best_effort"] is not None
    # 陷阱死锁同样被降级风险捕获
    assert any(x["group"] == 3200 and x["path"] == "vault" for x in r["downgrade_risks"])


def test_forbidden_write_constraint_interacts_with_read(tmp_path):
    entries = [
        {"name": ".", "type": "dir", "mode": 0o755, "uid": 1000, "gid": 3000},
        {"name": "ro", "type": "file", "mode": 0o640, "uid": 1000, "gid": 3300},
    ]
    # 组位 r--：加 3300 后可读且仍不可写 -> 可行，最小集 [3300]
    d1 = tmp_path / "a"
    d1.mkdir()
    r1, _ = run_plan(d1, entries, make_spec(
        candidate_groups=[3300], must_read=["ro"], forbidden_write=["ro"]))
    assert r1["solvable"] and r1["group_add"] == [3300]

    # 组位 rw-：加 3300 会违反禁止写；不加则读不到 -> 无解
    entries2 = [dict(e) for e in entries]
    entries2[1]["mode"] = 0o660
    d2 = tmp_path / "b"
    d2.mkdir()
    r2, _ = run_plan(d2, entries2, make_spec(
        candidate_groups=[3300], must_read=["ro"], forbidden_write=["ro"]))
    assert r2["solvable"] is False


# ---------------------------------------------------------------- 输入错误

def test_missing_requirement_path_reported(tmp_path):
    tar = build_tar(str(tmp_path / "v.tar"), [
        {"name": ".", "type": "dir", "mode": 0o755},
        {"name": "a", "type": "file", "data": b"x"},
    ])
    spec = spec_from_dict(make_spec(must_read=["ghost"]))
    with pytest.raises(PlanAnalysisError) as ei:
        analyze_path(tar, UID_ID, GID_ID, spec)
    err = ei.value.errors[0]
    assert err["kind"] == "missing-path" and err["path"] == "ghost"


def test_missing_ancestor_directory_reported(tmp_path):
    # 只有文件条目，没有 a/ 目录条目（卷根 "." 缺失按宽容策略跳过）
    tar = build_tar(str(tmp_path / "v.tar"), [
        {"name": "a/b/f", "type": "file", "data": b"x"},
    ])
    spec = spec_from_dict(make_spec(must_read=["a/b/f"]))
    with pytest.raises(PlanAnalysisError) as ei:
        analyze_path(tar, UID_ID, GID_ID, spec)
    assert any(e["kind"] == "missing-path" and e["path"] == "a"
               and e.get("role") == "ancestor-directory" for e in ei.value.errors)


def test_unmappable_id_reports_path(tmp_path):
    tar = build_tar(str(tmp_path / "v.tar"), [
        {"name": "good", "type": "file", "uid": 1001, "gid": 3000},
        {"name": "bad-id", "type": "file", "uid_host": 150000, "gid_host": 200000},
    ])
    spec = spec_from_dict(make_spec(must_read=["good"]))
    with pytest.raises(PlanAnalysisError) as ei:
        analyze_path(tar, UID_ID, GID_ID, spec)
    kinds = {(e["kind"], e["path"]) for e in ei.value.errors}
    assert ("unmappable-uid", "bad-id") in kinds


def test_unsupported_entry_type_rejected(tmp_path):
    tar = build_tar(str(tmp_path / "v.tar"), [
        {"name": "link", "type": "symlink", "target": "x"},
    ])
    spec = spec_from_dict(make_spec())
    with pytest.raises(PlanAnalysisError) as ei:
        analyze_path(tar, UID_ID, GID_ID, spec)
    assert ei.value.errors[0]["kind"] == "unsupported-entry-type"
    assert ei.value.errors[0]["path"] == "link"


def test_too_many_candidates_rejected():
    with pytest.raises(PlanSpecError, match="at most 12"):
        spec_from_dict(make_spec(candidate_groups=list(range(2000, 2013))))  # 13 个


def test_root_uid_rejected():
    with pytest.raises(PlanSpecError, match="non-root"):
        spec_from_dict(make_spec(uid=0))


def test_spec_aliases_and_flat_form():
    spec = spec_from_form(None, {
        "uid": "1001", "gid": "3000",
        "allowed_groups": "[3201, 3202]",
        "read_paths": "a/b.txt\nc.txt",
    })
    assert spec.uid == 1001 and spec.gid == 3000
    assert spec.candidate_groups == (3201, 3202)
    assert spec.must_read == ("a/b.txt", "c.txt")

    spec2 = spec_from_form(json.dumps({
        "process_uid": 1002, "primary_gid": 3001,
        "supplementary_groups": [3100], "approved_groups": [4000],
        "needs_write": ["d/f"], "deny_write": ["d/ro"],
    }))
    assert spec2.uid == 1002 and spec2.gid == 3001
    assert spec2.existing_groups == (3100,) and spec2.candidate_groups == (4000,)
    assert spec2.must_write == ("d/f",) and spec2.forbidden_write == ("d/ro",)


def test_duplicate_candidates_dedup_and_redundant(tmp_path):
    r, _ = run_plan(tmp_path, [
        {"name": "f", "type": "file", "mode": 0o640, "uid": 1000, "gid": 3200},
    ], make_spec(gid=3000, existing_groups=[3200],
                 candidate_groups=[3200, 3200, 3201], must_read=["f"]))
    # 3200 已在已有补充组：文件基线即可读；候选去重后搜索池只剩 3201
    assert r["solvable"] and r["group_add"] == []
    assert r["search"]["searchable_pool"] == [3201]
    assert set(r["search"]["redundant_candidates_already_in_identity"]) == {3200}


# ---------------------------------------------------------------- HTTP

@pytest.fixture()
def client():
    from fastapi.testclient import TestClient
    from app.main import app
    return TestClient(app)


def _post_plan(client, tar_path, spec_dict, url="/group-plan", maps=(UID_MAP, GID_MAP),
               flat=None):
    data = {
        "uid_map": json.dumps(maps[0]),
        "gid_map": json.dumps(maps[1]),
    }
    if flat is not None:
        data.update(flat)
    else:
        data["spec"] = json.dumps(spec_dict)
    with open(tar_path, "rb") as f:
        return client.post(url, files={"file": ("v.tar", f, "application/x-tar")}, data=data)


def test_http_group_plan_trap_ok(client, tmp_path):
    tar = build_tar(str(tmp_path / "trap.tar"), TRAP_ENTRIES)
    r = _post_plan(client, tar, TRAP_SPEC)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["solvable"] is True and body["group_add"] == [3201]
    assert any(x["group"] == 3200 for x in body["downgrade_risks"])


@pytest.mark.parametrize("url", ["/recommend-groups", "/group-add", "/api/group-plan"])
def test_http_alias_routes(client, tmp_path, url):
    tar = build_tar(str(tmp_path / "ok.tar"), OK_ENTRIES)
    r = _post_plan(client, tar, OK_SPEC, url=url)
    assert r.status_code == 200, r.text
    assert r.json()["group_add"] == [3202, 3203]


def test_http_no_solution_returns_200_with_report(client, tmp_path):
    tar = build_tar(str(tmp_path / "none.tar"), NONE_ENTRIES)
    r = _post_plan(client, tar, NONE_SPEC)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["solvable"] is False
    assert len(body["no_solution"]["original_config_unmet"]) == 3


def test_http_missing_path_422(client, tmp_path):
    tar = build_tar(str(tmp_path / "v.tar"), [{"name": "a", "type": "file"}])
    r = _post_plan(client, tar, make_spec(must_read=["ghost"]))
    assert r.status_code == 422
    body = r.json()
    assert body["error_count"] >= 1
    assert body["errors"][0]["kind"] == "missing-path"


def test_http_unmappable_422(client, tmp_path):
    tar = build_tar(str(tmp_path / "v.tar"), [
        {"name": "b", "type": "file", "uid_host": 150000, "gid_host": 200000},
    ])
    r = _post_plan(client, tar, make_spec())
    assert r.status_code == 422
    assert any(e["kind"] == "unmappable-uid" for e in r.json()["errors"])


def test_http_bad_map_400(client, tmp_path):
    tar = build_tar(str(tmp_path / "v.tar"), [{"name": "a", "type": "file"}])
    r = _post_plan(client, tar, make_spec(), maps=("not-json", GID_MAP))
    assert r.status_code == 400


def test_http_too_many_candidates_400(client, tmp_path):
    tar = build_tar(str(tmp_path / "v.tar"), [{"name": "a", "type": "file"}])
    spec = make_spec(candidate_groups=list(range(1, MAX_CANDIDATE_GROUPS + 2)))
    r = _post_plan(client, tar, spec)
    assert r.status_code == 400
    assert "at most 12" in r.json()["detail"]


def test_http_not_a_tar_400(client, tmp_path):
    junk = tmp_path / "junk.tar"
    junk.write_bytes(b"this is definitely not a tar archive" * 20)
    r = _post_plan(client, str(junk), make_spec())
    assert r.status_code == 400


def test_http_flat_form_fields(client, tmp_path):
    tar = build_tar(str(tmp_path / "flat.tar"), [
        {"name": ".", "type": "dir", "mode": 0o755},
        {"name": "f", "type": "file", "mode": 0o640, "uid": 1000, "gid": 3201},
    ])
    r = _post_plan(client, tar, None, flat={
        "uid": "1001", "gid": "3000",
        "candidate_groups": "[3201, 3202]",
        "must_read": "f",
    })
    assert r.status_code == 200, r.text
    assert r.json()["group_add"] == [3201]


def test_http_maps_and_spec_as_uploaded_files(client, tmp_path):
    tar = build_tar(str(tmp_path / "files.tar"), TRAP_ENTRIES)
    with open(tar, "rb") as tf:
        r = client.post(
            "/group-plan",
            files={
                "file": ("trap.tar", tf, "application/x-tar"),
                "uid_map": ("uid_map.json", json.dumps(UID_MAP), "application/json"),
                "gid_map": ("gid_map.json", json.dumps(GID_MAP), "application/json"),
                "spec": ("spec.json", json.dumps(TRAP_SPEC), "application/json"),
            },
        )
    assert r.status_code == 200, r.text
    assert r.json()["group_add"] == [3201]


def test_healthz_and_convert_still_work(client, tmp_path):
    assert client.get("/healthz").json() == {"ok": True}
    tar = build_tar(str(tmp_path / "c.tar"), [
        {"name": "vol", "type": "dir", "mode": 0o750, "uid": 1000, "gid": 3000},
        {"name": "vol/f", "type": "file", "mode": 0o644, "uid": 1001, "gid": 3001,
         "data": b"api"},
    ])
    # 上面 data 键写在文件条目字典里（build_tar 读取 e["data"]）
    with open(tar, "rb") as f:
        r = client.post("/convert", files={"file": ("c.tar", f, "application/x-tar")}, data={
            "src_uid_map": json.dumps(UID_MAP), "src_gid_map": json.dumps(GID_MAP),
            "dst_uid_map": json.dumps(UID_MAP), "dst_gid_map": json.dumps(GID_MAP),
        })
    assert r.status_code == 200, r.text
    with tarfile.open(fileobj=__import__("io").BytesIO(r.content)) as tf:
        assert tf.getmember("vol/f").uid == host_uid(1001)


# ---------------------------------------------------------------- 内核对照

def test_permission_model_matches_kernel_access(tmp_path):
    """把纯判定器的结论与内核 access(2) 对照（当前进程真实身份）。"""
    uid, gid = os.getuid(), os.getgid()
    groups = frozenset(os.getgroups())
    spec = spec_from_dict({"uid": uid, "gid": gid, "existing_groups": list(groups - {gid})})

    def oracle(path, check):
        if check == "read":
            return os.access(path, os.R_OK)
        if check == "write":
            return os.access(path, os.W_OK)
        return os.access(path, os.X_OK)

    cases = [
        (tmp_path / "f644", 0o644, "read"),
        (tmp_path / "f600", 0o600, "read"),
        (tmp_path / "f600w", 0o600, "write"),
        (tmp_path / "d755", 0o755, "traverse"),
        (tmp_path / "d700", 0o700, "traverse"),
    ]
    for path, mode, check in cases:
        if check == "traverse":
            path.mkdir(exist_ok=True)
        else:
            path.write_bytes(b"x")
        os.chmod(path, mode)
        st = os.stat(path)
        node = type("N", (), {"path": path.name, "name": path.name,
                              "is_dir": os.path.isdir(path), "mode": st.st_mode & 0o7777,
                              "uid": st.st_uid, "gid": st.st_gid})()
        from app.groupplan import check_node
        v = check_node(node, check, spec.uid, groups)
        assert v.ok == oracle(str(path), check), (path, check, v, oracle(str(path), check))

    # 系统路径：root:root 的条目对当前非特权进程走 other/组判定
    for path, check in (("/etc/passwd", "read"), ("/", "traverse"), ("/tmp", "write")):
        if not os.path.exists(path):
            continue
        st = os.stat(path)
        node = type("N", (), {"path": path, "name": path, "is_dir": os.path.isdir(path),
                              "mode": st.st_mode & 0o7777, "uid": st.st_uid, "gid": st.st_gid})()
        from app.groupplan import check_node
        v = check_node(node, check, spec.uid, groups)
        assert v.ok == os.access(path, {"read": os.R_OK, "write": os.W_OK,
                                        "traverse": os.X_OK}[check]), (path, v)


# ---------------------------------------------------------------- 端到端

def test_end_to_end_convert_then_plan(tmp_path):
    src_uid = [{"container_id": 1000, "host_id": 100000, "size": 10000}]
    src_gid = [{"container_id": 3000, "host_id": 200000, "size": 10000}]
    dst_uid, dst_gid = src_uid, src_gid
    src_tar = build_tar(str(tmp_path / "source.tar"), [
        {"name": "vol", "type": "dir", "mode": 0o750, "uid": 1000, "gid": 3000},
        {"name": "vol/app.yaml", "type": "file", "mode": 0o640, "uid": 1000, "gid": 3202},
        {"name": "vol/state.db", "type": "file", "mode": 0o660, "uid": 1000, "gid": 3203},
    ])
    converted = str(tmp_path / "converted.tar")
    remapper = Remapper(parse_map(src_uid), parse_map(src_gid),
                        parse_map(dst_uid), parse_map(dst_gid))
    convert_tar(src_tar, converted, remapper)

    spec = spec_from_dict(make_spec(
        candidate_groups=[3202, 3203],
        must_read=["vol/app.yaml"], must_write=["vol/state.db"],
    ))
    result = analyze_path(converted, parse_map(dst_uid), parse_map(dst_gid), spec)
    assert result["solvable"] and result["group_add"] == [3202, 3203]


# ---------------------------------------------------------------- 最小性不变量

def test_minimality_invariant_random(tmp_path):
    """随机实例：若有解，返回集基数必须等于最小可行基数。"""
    rng = random.Random(20261207)
    for trial in range(60):
        n_nodes = rng.randint(1, 6)
        entries = [{"name": ".", "type": "dir", "mode": 0o755, "uid": 1000, "gid": 3000}]
        gids = [3000, 3100] + [rng.choice([3200, 3201, 3202, 3203]) for _ in range(n_nodes)]
        for i in range(n_nodes):
            name = f"d{i}"
            entries.append({"name": name, "type": "dir",
                            "mode": rng.choice([0o755, 0o750, 0o705, 0o700]),
                            "uid": rng.choice([1000, 1001]), "gid": gids[i]})
            entries.append({"name": f"{name}/f", "type": "file",
                            "mode": rng.choice([0o644, 0o640, 0o660, 0o600, 0o400]),
                            "uid": rng.choice([1000, 1001]), "gid": gids[i],
                            "data": b"x"})
        candidates = [3200, 3201, 3202, 3203][: rng.randint(1, 4)]
        spec = spec_from_dict(make_spec(
            uid=1001, gid=3000,
            existing_groups=[3100] if rng.random() < 0.5 else [],
            candidate_groups=candidates,
            must_read=[f"d{i}/f" for i in range(n_nodes) if rng.random() < 0.6],
            must_write=[f"d{i}/f" for i in range(n_nodes) if rng.random() < 0.3],
            forbidden_write=[f"d{i}/f" for i in range(n_nodes) if rng.random() < 0.2],
        ))
        tar = build_tar(str(tmp_path / f"rand-{trial}.tar"), entries)
        nodes, _ = load_nodes(tar, UID_ID, GID_ID)
        reqs = build_requirements(spec)
        outcome = solve(reqs, nodes, spec)
        if outcome.solvable:
            k = len(outcome.chosen)
            assert all(a.verdict.ok for a in outcome.chosen_atomics)
            # 任何更小基数子集都不可行（枚举已按基数升序，这里独立复核）
            import itertools
            for smaller in range(0, k):
                for combo in itertools.combinations(outcome.pool, smaller):
                    assert not all(a.verdict.ok for a in evaluate(reqs, nodes, spec, combo)), \
                        (trial, combo, outcome.chosen)
        else:
            # 无解时全空间确实没有可行子集
            import itertools
            m = len(outcome.pool)
            found = False
            for k in range(0, m + 1):
                for combo in itertools.combinations(outcome.pool, k):
                    if all(a.verdict.ok for a in evaluate(reqs, nodes, spec, combo)):
                        found = True
            assert not found
