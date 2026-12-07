"""容器卷换宿主后的 ``group_add`` 最小新增组推荐。

业务背景
--------
容器卷迁到新宿主后，tar 里记录的是**目标宿主侧**数字属主；目标容器运行时
的 ``uid_map/gid_map``（与 :mod:`app.mapping` 同构，段为
``{"container_id": C, "host_id": H, "size": N}`` 或 ``"C:H:N"``）把宿主
编号映回容器内编号。值班员在请求里填写容器内进程的非 root UID、主 GID、
已有补充组、至多 12 个获准加入的候选组，以及三类路径要求：

* ``must_read``      —— 服务必须能读的已有文件；
* ``must_write``     —— 服务必须能写的已有文件；
* ``forbidden_write`` —— 服务**不得**写的文件（负向约束）。

判定规则（严格按 POSIX 首匹配类）
--------------------------------
对每个条目，按以下顺序只取第一个匹配的权限类：

1. 进程 UID == 条目 UID            → owner 位（``mode >> 6``）；
2. 进程主 GID 或任一补充组（含本次新增）== 条目 GID → group 位（``mode >> 3``）；
3. 否则                            → other 位（``mode & 7``）。

沿途每一级目录都需要 search（``x``）；目标文件按要求需要 ``r`` / ``w``；
``forbidden_write`` 要求生效位中不含 ``w``。

关键陷阱
--------
加入一个组会让条目的判定类从 ``other`` 切到 ``group``。若该条目 group 位
比 other 位更严格（典型如目录 ``0o705``：group 为 ``---``、other 为
``r-x``），“加组”反而会让原本可穿越的目录不可走。因此本模块对每个候选
子集都用**加组后的完整身份**重新计算全部判定（而不是按需求 GID 贪心），
枚举最多 ``2**12 = 4096`` 个子集，按基数升序返回第一个可行的最小集合；
并额外输出 ``downgrade_risks`` 指出“单加某组就会把原本 OK 的检查打挂”
的候选组。
"""

from __future__ import annotations

import itertools
import json
import posixpath
import tarfile
from dataclasses import dataclass
from typing import Any

from .mapping import IdMap, MapError, parse_map
from .tarremap import TarFormatError

MAX_CANDIDATE_GROUPS = 12
MAX_ERRORS = 100

# 检查类型 / 要求类型
TRAVERSE = "traverse"
READ = "read"
WRITE = "write"
FORBIDDEN_WRITE = "forbidden-write"

POSSIBLE_REQUIREMENTS = (READ, WRITE, FORBIDDEN_WRITE)

# 请求字段别名：同一语义接受多种常见命名，方便不同调用方对接。
UID_KEYS = ("uid", "process_uid", "container_uid", "run_uid", "user_uid")
GID_KEYS = ("gid", "primary_gid", "process_gid", "run_gid", "primary-group")
EXISTING_GROUPS_KEYS = (
    "existing_groups", "supplementary_groups", "supp_groups",
    "current_groups", "extra_groups", "groups", "suppl_groups",
)
CANDIDATE_GROUPS_KEYS = (
    "candidate_groups", "allowed_groups", "approved_groups",
    "addable_groups", "groups_to_add", "candidates", "candidate_gids",
)
MUST_READ_KEYS = ("must_read", "read_paths", "must_read_paths", "read", "needs_read", "require_read")
MUST_WRITE_KEYS = ("must_write", "write_paths", "must_write_paths", "write", "needs_write", "require_write")
FORBIDDEN_WRITE_KEYS = (
    "forbidden_write", "must_not_write", "must-not-write", "no_write",
    "deny_write", "forbid_write", "forbidden_write_paths", "read_only_paths",
)
UID_MAP_KEYS = ("uid_map", "target_uid_map", "uid-map")
GID_MAP_KEYS = ("gid_map", "target_gid_map", "gid-map")


class PlanSpecError(ValueError):
    """请求规格本身不合法（缺字段、超过 12 个候选、uid=0 等）。"""


class PlanAnalysisError(Exception):
    """归档/映射/路径分析失败；``errors`` 为可 JSON 序列化的逐位置错误。"""

    def __init__(self, errors: list[dict[str, Any]], total: int | None = None):
        super().__init__(f"group plan analysis failed with {total or len(errors)} error(s)")
        self.errors = errors
        self.total = total or len(errors)


# ---------------------------------------------------------------- 路径/值规范化

def canonical_path(raw: Any) -> str:
    """把请求路径或 tar 成员名规范化为卷内相对 POSIX 路径。

    折叠 ``./``、重复斜杠与 ``.``/``..``；去掉前导 ``/``（容器挂载点前缀）。
    卷根返回空字符串 ``""``。逃逸出卷根（``../x``）抛 :class:`PlanSpecError`。
    """
    if raw is None:
        raise PlanSpecError("path must not be null")
    s = str(raw)
    if "\x00" in s:
        raise PlanSpecError(f"invalid path {raw!r}: NUL byte")
    s = s.strip()
    if not s:
        return ""
    while s.startswith("./"):
        s = s[2:]
    if s == ".":
        return ""
    s = s.lstrip("/")
    if not s:
        return ""
    norm = posixpath.normpath(s)
    if norm == ".":
        return ""
    if norm == ".." or norm.startswith("../"):
        raise PlanSpecError(f"path {raw!r} escapes the volume root")
    return norm


def ancestor_chain(path: str) -> list[str]:
    """``path`` 的全部祖先目录键（含卷根 ``""``，不含 path 自身）。

    例：``a/b/c`` → ``["", "a", "a/b"]``；``a`` → ``[""]``；``""`` → ``[]``。
    """
    if not path:
        return []
    parts = path.split("/")[:-1]
    chain: list[str] = [""]
    cur = ""
    for part in parts:
        cur = part if not cur else f"{cur}/{part}"
        chain.append(cur)
    return chain


def coerce_id(value: Any, what: str) -> int:
    """把 int / 数字字符串 / ``{"gid": N}`` 之类的表示转成非负整数 id。"""
    if isinstance(value, bool):
        raise PlanSpecError(f"{what} must be an integer, got boolean")
    if isinstance(value, int):
        iv = value
    elif isinstance(value, str):
        text = value.strip()
        try:
            iv = int(text, 10)
        except ValueError:
            raise PlanSpecError(f"{what}={value!r} is not an integer id") from None
    elif isinstance(value, dict):
        for key in ("gid", "uid", "id", "group_id", "container_id", "value"):
            if key in value:
                return coerce_id(value[key], what)
        raise PlanSpecError(f"{what} object {value!r} has no integer id field")
    else:
        raise PlanSpecError(f"{what} must be an integer id, got {type(value).__name__}")
    if iv < 0:
        raise PlanSpecError(f"{what} must be >= 0, got {iv}")
    return iv


def _split_text_list(text: str) -> list[str]:
    """扁平表单字段里的列表：优先 JSON 数组，否则按换行/逗号/空白切分。"""
    text = text.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        pass
    else:
        if isinstance(parsed, list):
            return [str(x) for x in parsed]
        return [str(parsed)]
    items: list[str] = []
    for line in text.splitlines():
        for chunk in line.split(","):
            chunk = chunk.strip()
            if chunk:
                items.append(chunk)
    return items


def parse_id_list(value: Any, what: str) -> list[int]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [coerce_id(v, what) for v in value]
    if isinstance(value, str):
        return [coerce_id(v, what) for v in _split_text_list(value)]
    return [coerce_id(value, what)]


def parse_path_list(value: Any, what: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    if isinstance(value, str):
        return _split_text_list(value)
    return [str(value)]


def _first_key(d: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


@dataclass(frozen=True)
class PlanSpec:
    uid: int                                  # 容器内非 root UID（>=1）
    gid: int                                  # 容器内主 GID
    existing_groups: tuple[int, ...]          # 已有补充组（去重）
    candidate_groups: tuple[int, ...]         # 获准加入的候选组（去重、<=12）
    must_read: tuple[str, ...]
    must_write: tuple[str, ...]
    forbidden_write: tuple[str, ...]

    def base_groups(self) -> frozenset[int]:
        """不加任何新组时进程已匹配的全部 GID（主组 + 已有补充组）。"""
        return frozenset({self.gid, *self.existing_groups})


def spec_from_dict(d: dict[str, Any]) -> PlanSpec:
    """从 JSON 对象构造 :class:`PlanSpec`，接受字段别名。"""
    if not isinstance(d, dict):
        raise PlanSpecError("spec must be a JSON object")

    uid_raw = _first_key(d, UID_KEYS)
    gid_raw = _first_key(d, GID_KEYS)
    if uid_raw is None:
        raise PlanSpecError("missing required field: uid (container-internal non-root UID)")
    if gid_raw is None:
        raise PlanSpecError("missing required field: gid (container-internal primary GID)")
    uid = coerce_id(uid_raw, "uid")
    gid = coerce_id(gid_raw, "gid")
    if uid == 0:
        raise PlanSpecError("uid must be a non-root UID (got 0); root processes bypass these checks")

    existing = parse_id_list(_first_key(d, EXISTING_GROUPS_KEYS), "existing_groups")
    candidates_raw = parse_id_list(_first_key(d, CANDIDATE_GROUPS_KEYS), "candidate_groups")
    if len(candidates_raw) > MAX_CANDIDATE_GROUPS:
        raise PlanSpecError(
            f"at most {MAX_CANDIDATE_GROUPS} approved candidate groups are allowed, "
            f"got {len(candidates_raw)}"
        )

    def dedupe(ids: list[int]) -> tuple[int, ...]:
        seen: set[int] = set()
        out: list[int] = []
        for g in ids:
            if g not in seen:
                seen.add(g)
                out.append(g)
        return tuple(out)

    return PlanSpec(
        uid=uid,
        gid=gid,
        existing_groups=dedupe(existing),
        candidate_groups=dedupe(candidates_raw),
        must_read=tuple(canonical_path(p) for p in parse_path_list(_first_key(d, MUST_READ_KEYS), "must_read")),
        must_write=tuple(canonical_path(p) for p in parse_path_list(_first_key(d, MUST_WRITE_KEYS), "must_write")),
        forbidden_write=tuple(
            canonical_path(p) for p in parse_path_list(_first_key(d, FORBIDDEN_WRITE_KEYS), "forbidden_write")
        ),
    )


def spec_from_form(spec_text: str | None, form: dict[str, Any] | None = None) -> PlanSpec:
    """从 multipart 表单构造规格。

    优先用 ``spec``（或 ``request``/``plan``）字段里的 JSON 对象；
    否则把扁平字段（``uid``/``gid``/``existing_groups``/...）组装成 dict。
    ``form`` 可传入 ``Request.form()`` 得到的多值映射，用于识别别名字段。
    """
    form = dict(form or {})
    json_text = spec_text
    if json_text is None:
        for k in ("spec", "request", "plan", "group_plan", "payload"):
            if form.get(k):
                json_text = str(form[k])
                break
    if json_text:
        try:
            payload = json.loads(json_text)
        except json.JSONDecodeError as e:
            raise PlanSpecError(f"spec field is not valid JSON: {e}") from None
        return spec_from_dict(payload)

    payload: dict[str, Any] = {}
    for target, keys in (
        ("uid", UID_KEYS),
        ("gid", GID_KEYS),
        ("existing_groups", EXISTING_GROUPS_KEYS),
        ("candidate_groups", CANDIDATE_GROUPS_KEYS),
        ("must_read", MUST_READ_KEYS),
        ("must_write", MUST_WRITE_KEYS),
        ("forbidden_write", FORBIDDEN_WRITE_KEYS),
    ):
        val = _first_key(form, keys)
        if val is not None:
            payload[target] = val
    return spec_from_dict(payload)


def parse_map_text(text: str, field: str) -> IdMap:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise MapError(f"{field} is not valid JSON: {e}") from None
    try:
        return parse_map(data)
    except MapError as e:
        raise MapError(f"{field}: {e}") from None


# ---------------------------------------------------------------- 归档装载

@dataclass(frozen=True)
class Node:
    path: str          # 规范化卷内键，卷根为 ""
    name: str          # tar 中的原始名字
    is_dir: bool
    mode: int          # 权限位（0o0000..0o7777，含 setuid/setgid/sticky）
    uid: int           # 已换成容器内编号
    gid: int


def _analysis_err(errors: list[dict[str, Any]], **kw: Any) -> None:
    if len(errors) < MAX_ERRORS:
        errors.append(kw)


def load_nodes(tar_path: str, uid_map: IdMap, gid_map: IdMap) -> tuple[dict[str, Node], dict[str, int]]:
    """读取未压缩 tar，仅接受普通文件与目录，并用目标 map 换算 id。

    返回 ``(canonical_path -> Node, stats)``。任何不支持的类型、不可映射 id、
    路径冲突都收集为 :class:`PlanAnalysisError`（一次报全，带位置）。
    """
    try:
        tf = tarfile.open(tar_path, "r:")
    except (tarfile.TarError, OSError) as e:
        raise TarFormatError(f"cannot open uncompressed tar {tar_path!r}: {e}") from None

    nodes: dict[str, Node] = {}
    errors: list[dict[str, Any]] = []
    n_files = n_dirs = 0

    with tf:
        for m in tf.getmembers():
            if m.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
                type_name = {
                    tarfile.SYMTYPE: "symlink", tarfile.LNKTYPE: "hardlink",
                    tarfile.CHRTYPE: "character-device", tarfile.BLKTYPE: "block-device",
                    tarfile.FIFOTYPE: "fifo", tarfile.CONTTYPE: "contiguous-file",
                }.get(m.type, f"typeflag-{m.type!r}")
                _analysis_err(
                    errors, path=m.name, kind="unsupported-entry-type", entry_type=type_name,
                    message="archive is limited to regular files and directories; "
                            f"unsupported entry {m.name!r} is a {type_name}",
                )
                continue

            try:
                key = canonical_path(m.name)
            except PlanSpecError as e:
                _analysis_err(errors, path=m.name, kind="invalid-path", message=str(e))
                continue

            new_uid, uid_reason = uid_map.host_to_container(m.uid), None
            new_gid, gid_reason = gid_map.host_to_container(m.gid), None
            if new_uid is None:
                _analysis_err(
                    errors, path=key or ".", kind="unmappable-uid", uid=m.uid, map="uid_map",
                    message=f"tar uid {m.uid} is not covered by the target uid_map",
                )
                new_uid = -1
            if new_gid is None:
                _analysis_err(
                    errors, path=key or ".", kind="unmappable-gid", gid=m.gid, map="gid_map",
                    message=f"tar gid {m.gid} is not covered by the target gid_map",
                )
                new_gid = -1

            node = Node(
                path=key, name=m.name, is_dir=m.isdir(),
                mode=m.mode & 0o7777, uid=new_uid, gid=new_gid,
            )
            if key in nodes:
                _analysis_err(
                    errors, path=key or ".", kind="duplicate-path",
                    message=f"path {key!r} appears more than once in the archive",
                )
                continue
            nodes[key] = node
            if node.is_dir:
                n_dirs += 1
            else:
                n_files += 1

    if errors:
        raise PlanAnalysisError(errors)
    stats = {"entries": len(nodes), "directories": n_dirs, "files": n_files,
             "root_entry_present": "" in nodes}
    return nodes, stats


# ---------------------------------------------------------------- 权限判定

@dataclass(frozen=True)
class Verdict:
    ok: bool
    cls: str            # owner / group / other
    bits: int           # 生效的三位权限（0..7）
    mode: str           # 如 "0640"
    entry_uid: int
    entry_gid: int
    message: str


@dataclass(frozen=True)
class AtomicCheck:
    check: str          # traverse / read / write / forbidden-write
    path: str           # 被检查的条目键（目录或目标文件）
    requirement_path: str
    requirement_kind: str
    verdict: Verdict


def permission_class(node: Node, uid: int, groups: frozenset[int]) -> str:
    """首匹配类：属主 > 匹配主组/补充组 > 其他。"""
    if uid == node.uid:
        return "owner"
    if node.gid in groups:
        return "group"
    return "other"


def class_bits(node: Node, cls: str) -> int:
    if cls == "owner":
        return (node.mode >> 6) & 0o7
    if cls == "group":
        return (node.mode >> 3) & 0o7
    return node.mode & 0o7


def _verdict_for(node: Node, cls: str, bits: int, ok: bool, message: str) -> Verdict:
    return Verdict(
        ok=ok, cls=cls, bits=bits, mode=f"{node.mode:04o}",
        entry_uid=node.uid, entry_gid=node.gid, message=message,
    )


def check_node(node: Node, check: str, uid: int, groups: frozenset[int]) -> Verdict:
    cls = permission_class(node, uid, groups)
    bits = class_bits(node, cls)
    if check == TRAVERSE:
        ok = bool(bits & 0o1)
        msg = "" if ok else (
            f"search(x) denied: {cls} permission bits are {bits:o} "
            f"(mode {node.mode:04o}, uid={node.uid}, gid={node.gid})"
        )
    elif check == READ:
        ok = bool(bits & 0o4)
        msg = "" if ok else (
            f"read(r) denied: {cls} permission bits are {bits:o} "
            f"(mode {node.mode:04o}, uid={node.uid}, gid={node.gid})"
        )
    elif check == WRITE:
        ok = bool(bits & 0o2)
        msg = "" if ok else (
            f"write(w) denied: {cls} permission bits are {bits:o} "
            f"(mode {node.mode:04o}, uid={node.uid}, gid={node.gid})"
        )
    elif check == FORBIDDEN_WRITE:
        granted = bool(bits & 0o2)
        ok = not granted
        msg = "" if ok else (
            f"write(w) IS granted via {cls} bits {bits:o} (mode {node.mode:04o}); "
            "this path is listed as forbidden-write"
        )
    else:  # pragma: no cover - 防御
        raise PlanSpecError(f"unknown check {check!r}")
    return _verdict_for(node, cls, bits, ok, msg)


@dataclass(frozen=True)
class Requirement:
    requested: str
    path: str
    kind: str


def build_requirements(spec: PlanSpec) -> list[Requirement]:
    reqs: list[Requirement] = []
    for kind, paths in (
        (READ, spec.must_read),
        (WRITE, spec.must_write),
        (FORBIDDEN_WRITE, spec.forbidden_write),
    ):
        for raw in paths:
            reqs.append(Requirement(requested=raw, path=canonical_path(raw), kind=kind))
    return reqs


def validate_requirements(reqs: list[Requirement], nodes: dict[str, Node]) -> None:
    """确认每个要求路径及其沿途目录都在归档中，且中间层级确实是目录。"""
    errors: list[dict[str, Any]] = []
    for req in reqs:
        if req.path not in nodes:
            _analysis_err(
                errors, path=req.path or ".", requested=req.requested,
                kind="missing-path", requirement=req.kind,
                message=f"requirement {req.kind} path {req.requested!r} is not an entry in the archive",
            )
        for anc in ancestor_chain(req.path):
            node = nodes.get(anc)
            if node is None:
                # 卷根（""）条目在部分导出里省略（如 tar 直接打顶层 vol/）；
                # 容器挂载点自身由运行时提供且可进入，故根条目缺失不报错，
                # 判定时也跳过根这一级。其余中间目录缺失必须报位置。
                if anc == "":
                    continue
                _analysis_err(
                    errors, path=anc or ".", requested=req.requested,
                    kind="missing-path", role="ancestor-directory", requirement=req.kind,
                    message=f"directory level {anc or '.'!r} (needed to reach {req.requested!r}) "
                            "is missing from the archive",
                )
            elif not node.is_dir:
                _analysis_err(
                    errors, path=anc or ".", requested=req.requested,
                    kind="not-a-directory", role="ancestor", requirement=req.kind,
                    message=f"path component {anc!r} is a regular file, not a directory",
                )
    if errors:
        raise PlanAnalysisError(errors)


def evaluate(reqs: list[Requirement], nodes: dict[str, Node], spec: PlanSpec,
             chosen: tuple[int, ...] | list[int] = ()) -> list[AtomicCheck]:
    """在给定新增组集合下计算全部原子检查（沿途 x + 目标 r/w/禁写）。"""
    groups = frozenset({spec.gid, *spec.existing_groups, *chosen})
    atomics: list[AtomicCheck] = []
    for req in reqs:
        target = nodes[req.path]
        if req.kind == FORBIDDEN_WRITE:
            # 负向约束只关心“生效写位是否关闭”，不要求路径可穿越/可读。
            atomics.append(AtomicCheck(
                check=FORBIDDEN_WRITE, path=req.path, requirement_path=req.path,
                requirement_kind=req.kind,
                verdict=check_node(target, FORBIDDEN_WRITE, spec.uid, groups),
            ))
            continue
        chain = ancestor_chain(req.path)
        # 若要求目标本身是目录，进入它也需要 x
        if target.is_dir and req.path:
            chain = [*chain, req.path]
        for dir_key in chain:
            dnode = nodes.get(dir_key)
            if dnode is None:
                # 省略的卷根条目：无权限位可判，按挂载点可穿越处理
                continue
            atomics.append(AtomicCheck(
                check=TRAVERSE, path=dir_key, requirement_path=req.path,
                requirement_kind=req.kind,
                verdict=check_node(dnode, TRAVERSE, spec.uid, groups),
            ))
        atomics.append(AtomicCheck(
            check=req.kind, path=req.path, requirement_path=req.path,
            requirement_kind=req.kind,
            verdict=check_node(target, req.kind, spec.uid, groups),
        ))
    return atomics


def all_satisfied(atomics: list[AtomicCheck]) -> bool:
    return all(a.verdict.ok for a in atomics)


# ---------------------------------------------------------------- 求解

@dataclass
class SolveOutcome:
    solvable: bool
    chosen: list[int]
    pool: list[int]                 # 去重且不与主组/已有补充组重复的候选
    redundant_candidates: list[int]  # 已在原身份里的候选（无需再 group_add）
    subsets_evaluated: int
    baseline_atomics: list[AtomicCheck]
    chosen_atomics: list[AtomicCheck] | None
    best_effort_chosen: list[int] | None = None
    best_effort_atomics: list[AtomicCheck] | None = None


def search_pool(spec: PlanSpec) -> tuple[list[int], list[int]]:
    base = spec.base_groups()
    pool: list[int] = []
    redundant: list[int] = []
    for g in spec.candidate_groups:
        if g in base:
            redundant.append(g)
        elif g not in pool:
            pool.append(g)
    return pool, redundant


def solve(reqs: list[Requirement], nodes: dict[str, Node], spec: PlanSpec) -> SolveOutcome:
    pool, redundant = search_pool(spec)

    baseline = evaluate(reqs, nodes, spec, ())
    tried = 0
    best_key: tuple[int, int, tuple[int, ...]] | None = None
    best_combo: tuple[int, ...] | None = None
    best_atomics: list[AtomicCheck] | None = None

    def score(atomics: list[AtomicCheck]) -> int:
        return sum(1 for a in atomics if a.verdict.ok)

    # 按子集基数升序枚举：第一个可行集合即基数最小；同基数按候选顺序确定性 tie-break。
    for k in range(0, len(pool) + 1):
        for combo in itertools.combinations(pool, k):
            tried += 1
            atomics = evaluate(reqs, nodes, spec, combo)
            if all_satisfied(atomics):
                return SolveOutcome(
                    solvable=True, chosen=list(combo), pool=pool,
                    redundant_candidates=redundant, subsets_evaluated=tried,
                    baseline_atomics=baseline, chosen_atomics=atomics,
                )
            sc = score(atomics)
            key = (sc, -k, combo)  # 分数高者优；同分基数小者优（-k 大）；再按字典序
            if best_key is None or key > best_key:
                best_key = key
                best_combo = combo
                best_atomics = atomics

    return SolveOutcome(
        solvable=False, chosen=[], pool=pool, redundant_candidates=redundant,
        subsets_evaluated=tried, baseline_atomics=baseline, chosen_atomics=None,
        best_effort_chosen=list(best_combo or ()), best_effort_atomics=best_atomics,
    )


# ---------------------------------------------------------------- 陷阱分析

def downgrade_risks(reqs: list[Requirement], nodes: dict[str, Node], spec: PlanSpec,
                     pool: list[int]) -> list[dict[str, Any]]:
    """找出“单加某个候选组就会把基线中已通过的检查打挂”的组（类切换陷阱）。"""
    baseline = evaluate(reqs, nodes, spec, ())
    base_ok = {_atomic_key(a): a.verdict for a in baseline}
    risks: list[dict[str, Any]] = []
    seen_risk: set[tuple[int, str, str]] = set()
    for g in pool:
        after = evaluate(reqs, nodes, spec, (g,))
        for a in after:
            key = _atomic_key(a)
            old = base_ok.get(key)
            if old is not None and old.ok and not a.verdict.ok:
                dedup_key = (g, a.path, a.check)
                if dedup_key in seen_risk:
                    continue
                seen_risk.add(dedup_key)
                risks.append({
                    "group": g,
                    "path": a.path or ".",
                    "check": a.check,
                    "requirement_path": a.requirement_path,
                    "from_class": old.cls,
                    "from_bits": old.bits,
                    "from_mode": old.mode,
                    "to_class": a.verdict.cls,
                    "to_bits": a.verdict.bits,
                    "to_mode": a.verdict.mode,
                    "message": (
                        f"adding group {g} matches entry {a.path or '.'!r} gid "
                        f"{a.verdict.entry_gid}: permission class switches "
                        f"{old.cls}({old.bits:o}) -> {a.verdict.cls}({a.verdict.bits:o}), "
                        f"which loses {a.check} permission"
                    ),
                })
    return risks


def _atomic_key(a: AtomicCheck) -> tuple[str, str, str]:
    return (a.check, a.path, a.requirement_path)


# ---------------------------------------------------------------- 阻塞原因

def derive_blockers(reqs: list[Requirement], nodes: dict[str, Node], spec: PlanSpec,
                     baseline: list[AtomicCheck], pool: list[int]) -> list[dict[str, Any]]:
    """对原配置下仍未满足的原子检查给出“为什么加组也未必/不能解决”的解释。"""
    blockers: list[dict[str, Any]] = []
    pool_set = set(pool)
    for a in baseline:
        if a.verdict.ok:
            continue
        v = a.verdict
        if a.check == FORBIDDEN_WRITE:
            code = "forbidden-write-already-granted"
            hint = "the original identity already has write on a forbidden-write path"
        elif v.cls == "owner":
            code = "owner-bit-missing"
            hint = ("process UID equals the entry owner; only owner bits apply and they "
                    f"lack {a.check} — group_add cannot change owner permissions")
        elif v.cls == "group":
            code = "group-bit-missing"
            hint = ("identity already matches the entry group via primary/existing group; "
                    f"group bits {v.bits:o} lack {a.check} — adding more groups does not change this class")
        else:
            if v.entry_gid in pool_set:
                code = "no-feasible-subset-with-matching-group"
                hint = (f"entry gid {v.entry_gid} is an approved candidate, but exhaustive subset "
                        "search found no joint configuration (often because matching it switches a "
                        "parent directory to stricter group bits and breaks traversal)")
            else:
                code = "no-approved-group-matches-entry-gid"
                hint = (f"entry gid {v.entry_gid} matches neither owner nor current groups and is "
                        "not among the approved candidate groups (<=12); the operator must get "
                        "that group approved or adjust modes/maps")
        blockers.append({
            "path": a.path or ".",
            "check": a.check,
            "requirement_path": a.requirement_path,
            "requirement_kind": a.requirement_kind,
            "reason_code": code,
            "class": v.cls,
            "bits": v.bits,
            "mode": v.mode,
            "entry_uid": v.entry_uid,
            "entry_gid": v.entry_gid,
            "message": v.message,
            "hint": hint,
        })
    return blockers


# ---------------------------------------------------------------- 响应组装

def _verdict_dict(v: Verdict) -> dict[str, Any]:
    return {
        "ok": v.ok, "class": v.cls, "bits": v.bits, "mode": v.mode,
        "entry_uid": v.entry_uid, "entry_gid": v.entry_gid, "message": v.message,
    }


def _atomic_dict(a: AtomicCheck) -> dict[str, Any]:
    return {
        "check": a.check, "path": a.path or ".",
        "requirement_path": a.requirement_path or ".",
        "requirement_kind": a.requirement_kind,
        "verdict": _verdict_dict(a.verdict),
    }


def _requirements_report(reqs: list[Requirement], atomics: list[AtomicCheck]) -> list[dict[str, Any]]:
    by_req: dict[str, list[AtomicCheck]] = {}
    for a in atomics:
        by_req.setdefault(a.requirement_path, []).append(a)
    report: list[dict[str, Any]] = []
    for req in reqs:
        checks = by_req.get(req.path, [])
        target = next((a for a in checks if a.check == req.kind), None)
        traversals = [a for a in checks if a.check == TRAVERSE]
        report.append({
            "requested": req.requested,
            "path": req.path or ".",
            "requirement": req.kind,
            "satisfied": all(a.verdict.ok for a in checks),
            "target": _atomic_dict(target) if target else None,
            "traversal": [_atomic_dict(a) for a in traversals],
        })
    return report


def _unmet_from(atomics: list[AtomicCheck]) -> list[dict[str, Any]]:
    return [_atomic_dict(a) for a in atomics if not a.verdict.ok]


def analyze_path(tar_path: str, uid_map: IdMap, gid_map: IdMap, spec: PlanSpec) -> dict[str, Any]:
    """完整分析入口：装载→映射→校验→枚举→组装可 JSON 序列化的响应。"""
    nodes, stats = load_nodes(tar_path, uid_map, gid_map)
    reqs = build_requirements(spec)
    validate_requirements(reqs, nodes)
    outcome = solve(reqs, nodes, spec)
    risks = downgrade_risks(reqs, nodes, spec, outcome.pool)

    baseline_report = _requirements_report(reqs, outcome.baseline_atomics)
    baseline_unmet = _unmet_from(outcome.baseline_atomics)

    result: dict[str, Any] = {
        "api": "group-plan",
        "permission_rule": "owner first; then primary/supplementary group match; then other (first matching class only)",
        "solvable": outcome.solvable,
        "status": "recommended" if outcome.solvable else "no-solution",
        "min_new_groups": len(outcome.chosen) if outcome.solvable else None,
        "minimum_new_groups": len(outcome.chosen) if outcome.solvable else None,
        "min_groups": len(outcome.chosen) if outcome.solvable else None,
        "group_add": list(outcome.chosen),
        "group_add_gids": list(outcome.chosen),
        "identity": {
            "uid": spec.uid,
            "gid": spec.gid,
            "existing_groups": list(spec.existing_groups),
            "candidate_groups": list(spec.candidate_groups),
            "effective_groups_before": sorted(spec.base_groups()),
        },
        "requirements": {
            "must_read": list(spec.must_read),
            "must_write": list(spec.must_write),
            "forbidden_write": list(spec.forbidden_write),
        },
        "archive": stats,
        "search": {
            "max_candidate_groups": MAX_CANDIDATE_GROUPS,
            "candidate_count": len(spec.candidate_groups),
            "searchable_pool": outcome.pool,
            "redundant_candidates_already_in_identity": outcome.redundant_candidates,
            "subsets_evaluated": outcome.subsets_evaluated,
            "subset_space": 2 ** len(outcome.pool),
        },
        "downgrade_risks": risks,
        "baseline": {
            "description": "process identity with no newly added groups (uid + primary gid + existing supplementary groups)",
            "satisfied": all_satisfied(outcome.baseline_atomics),
            "unmet_count": len(baseline_unmet),
            "unmet": baseline_unmet,
            "requirements": baseline_report,
        },
        "unmet_requirements": baseline_unmet,
        "unmet": baseline_unmet,
    }

    if outcome.solvable and outcome.chosen_atomics is not None:
        result["recommendation"] = {
            "group_add": list(outcome.chosen),
            "min_new_groups": len(outcome.chosen),
            "requirements": _requirements_report(reqs, outcome.chosen_atomics),
            "checks": [_atomic_dict(a) for a in outcome.chosen_atomics],
            "downgrade_risks_with_chosen": [
                r for r in risks if r["group"] in outcome.chosen
            ],
        }
    else:
        blockers = derive_blockers(reqs, nodes, spec, outcome.baseline_atomics, outcome.pool)
        best = None
        if outcome.best_effort_atomics is not None:
            best = {
                "group_add": outcome.best_effort_chosen or [],
                "satisfied_count": sum(1 for a in outcome.best_effort_atomics if a.verdict.ok),
                "total_checks": len(outcome.best_effort_atomics),
                "unmet": _unmet_from(outcome.best_effort_atomics),
                "requirements": _requirements_report(reqs, outcome.best_effort_atomics),
            }
        result["no_solution"] = {
            "reason": (
                "no subset of the approved candidate groups (at most 12) satisfies all read/write/"
                "forbidden-write and path-traversal requirements under the first-match permission rule"
            ),
            "original_config_unmet": baseline_unmet,
            "original_config_requirements": baseline_report,
            "blockers": blockers,
            "best_effort": best,
        }
        result["unsatisfied_requirements"] = baseline_unmet

    return result


# 便于外部以更直观的名字调用
def recommend_group_add(tar_path: str, uid_map: IdMap | list | dict,
                       gid_map: IdMap | list | dict, spec: PlanSpec | dict) -> dict[str, Any]:
    """:func:`analyze_path` 的别名；map/spec 可直接给原始结构。"""
    if not isinstance(uid_map, IdMap):
        uid_map = parse_map(uid_map)
    if not isinstance(gid_map, IdMap):
        gid_map = parse_map(gid_map)
    if isinstance(spec, dict):
        spec = spec_from_dict(spec)
    return analyze_path(tar_path, uid_map, gid_map, spec)
