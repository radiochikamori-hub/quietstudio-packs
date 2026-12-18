#!/usr/bin/env python3
"""`tools/notify/SOURCE` を作る（配信のリポジトリへ道具を写す時に PL が行う。SPEC_131 1.5 節）。

使い方: python3 tools/notify/make_source.py <アプリのリポジトリの commit の SHA>
道具のファイル（notify_io.TOOL_FILES）の sha256 を、元の commit の SHA と一緒に書く。写した後、道具は run の始めに
自分のファイルを SOURCE と照らし、合わなければ失敗で終わる。
"""

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from notify_io import make_source  # noqa: E402


def main() -> int:
    if len(sys.argv) != 2 or not re.fullmatch(r"[0-9a-f]{7,40}", sys.argv[1]):
        print("usage: make_source.py <commit SHA（16 進の 7〜40 桁）>", file=sys.stderr)
        return 2
    tool_dir = Path(__file__).resolve().parent
    (tool_dir / "SOURCE").write_text(json.dumps(make_source(tool_dir, sys.argv[1]), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {tool_dir / 'SOURCE'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
