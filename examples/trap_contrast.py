#!/usr/bin/env python3
"""“加组后目录反而不可走”陷阱的对照演示（纯库计算，不需要启动服务）。

对 examples/make_demo_scenarios.py 生成的 trap 场景，分别用
  A. 原配置（不新增组）
  B. 只加陷阱组 3200（它正是 data 目录的属组，也是 legacy.cfg 的属组）
  C. 推荐的安全组 3201（app.conf 的属组）
计算全部原子检查，打印首匹配权限类与生效位。

用法:
    python3 examples/trap_contrast.py [/tmp/group-plan-demo/trap]
"""

from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "app")))

from app.groupplan import (  # noqa: E402
    build_requirements,
    evaluate,
    load_nodes,
    spec_from_dict,
)
from app.mapping import parse_map  # noqa: E402


def main() -> int:
    d = sys.argv[1] if len(sys.argv) > 1 else "/tmp/group-plan-demo/trap"
    spec = spec_from_dict(json.load(open(os.path.join(d, "spec.json"), encoding="utf-8")))
    uid_map = parse_map(json.load(open(os.path.join(d, "uid_map.json"), encoding="utf-8")))
    gid_map = parse_map(json.load(open(os.path.join(d, "gid_map.json"), encoding="utf-8")))
    nodes, _ = load_nodes(os.path.join(d, "trap.tar"), uid_map, gid_map)
    reqs = build_requirements(spec)

    identities = [
        ("A 原配置 group_add=[]", ()),
        ("B 贪心加陷阱组 group_add=[3200]", (3200,)),
        ("C 推荐 group_add=[3201]", (3201,)),
    ]
    for title, chosen in identities:
        print(f"\n### {title}")
        atomics = evaluate(reqs, nodes, spec, chosen)
        for a in atomics:
            v = a.verdict
            mark = "OK " if v.ok else "DENY"
            print(
                f"  [{mark}] {a.check:<16} {a.path:<18} class={v.cls:<5} "
                f"bits={v.bits:o} mode={v.mode} uid={v.entry_uid} gid={v.entry_gid}"
            )
        print("  => 全部满足:", all(a.verdict.ok for a in atomics))

    print(
        "\n结论: B 中加入 3200 后，data 目录的判定类由 other(r-x=5) 切到 "
        "group(---=0)，搜索权限丢失——这就是“加组后目录反而不可走”。"
        "求解器枚举全部子集后返回 C 的 [3201]：app.conf 经 group 位可读，"
        "data 仍走 other 的 r-x，legacy.cfg 经 other 的 r 可读。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
