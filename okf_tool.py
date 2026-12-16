"""OKF の小道具。

  python okf_tool.py validate [サブフォルダ]     # Context 格納フォルダ（またはその一部）の OKF v0.3 適合チェック
  python okf_tool.py set <file.md> <key> <value> # frontmatter の1項目を書き換える（description の書き直しなど）
  python okf_tool.py reindex [サブフォルダ]      # index.md を作り直す（raw/ には書かない）
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from ctxcommon import load_config, root_path  # noqa: E402
import okf  # noqa: E402


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    cfg = load_config()
    root = cfg["_root"]
    cmd = sys.argv[1]
    if cmd == "validate":
        under = root_path(cfg, sys.argv[2]) if len(sys.argv) > 2 else None
        res = okf.validate(root, under)
        res["conformant"] = not res["errors"]
        res["errors"] = res["errors"][:50]
        res["warnings"] = res["warnings"][:30]
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0 if res["conformant"] else 2
    if cmd == "set" and len(sys.argv) == 5:
        okf.set_field(Path(sys.argv[2]), sys.argv[3], sys.argv[4])
        print("ok")
        return 0
    if cmd == "reindex":
        top = root_path(cfg, sys.argv[2]) if len(sys.argv) > 2 else root / "md"
        dirs = [top] + [p for p in top.rglob("*") if p.is_dir() and not p.name.startswith(".")]
        okf.refresh_bundle(cfg, dirs)
        print(f"reindexed {len(dirs)} dirs")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
