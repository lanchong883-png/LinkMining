#!/usr/bin/env python
"""把交付的初始库快照装回 Wrangler 的本地 D1 状态目录。

为什么需要这个脚本：`wrangler dev` 的本地 D1 不是"一个 sqlite 文件放在固定路径"，
而是 `<persist-to>/v3/d1/miniflare-D1DatabaseObject/<hash>.sqlite`。这个 `<hash>` 由
绑定名和数据库名算出，对本项目是固定的，所以脚本能直接写到位；但它不是人能猜的东西，
不该让人手动拼路径。

用法：

    python delivery/restore.py                       # 装到 worker/.wrangler/state
    python delivery/restore.py --persist ../tmp/test-state
    python delivery/restore.py --dry-run             # 只校验哈希，不动文件

装之前会校验 SHA-256；对不上就退出，不写半截文件。
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SNAPSHOT = HERE / "linkmining-initial.sqlite.gz"
CHECKSUM = HERE / "linkmining-initial.sha256"

# 由 wrangler.jsonc 的 binding（linkmining）与 database_name（linkmining）算出。
# 换了绑定名或库名，这个值会变，脚本会自己按实际存在的文件走（见 find_target）。
CANONICAL = "9ba2b04bf514d9facfd57ed57d849e77241a7adc99d1c1545d06688b43d84248.sqlite"


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def expected() -> str:
    return CHECKSUM.read_text(encoding="utf-8").split()[0].strip()


def d1_dir(persist: Path) -> Path:
    return persist / "v3" / "d1" / "miniflare-D1DatabaseObject"


def find_target(persist: Path) -> Path:
    """优先沿用目录里已有的 .sqlite 文件名，没有就用算出来的那个。"""
    folder = d1_dir(persist)
    existing = sorted(folder.glob("*.sqlite"))
    if existing:
        return existing[0]
    return folder / CANONICAL


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--persist",
        default=str(HERE.parent / "worker" / ".wrangler" / "state"),
        help="wrangler 的 --persist-to 目录（默认 worker/.wrangler/state）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只校验哈希")
    args = parser.parse_args()

    if not SNAPSHOT.exists():
        print(f"找不到快照：{SNAPSHOT}", file=sys.stderr)
        return 1

    want = expected()
    got = digest(SNAPSHOT)
    if got != want:
        print("SHA-256 不匹配，拒绝写入。", file=sys.stderr)
        print(f"  期望 {want}", file=sys.stderr)
        print(f"  实际 {got}", file=sys.stderr)
        return 1
    print(f"哈希校验通过：{got}")

    persist = Path(args.persist).resolve()
    target = find_target(persist)
    if args.dry_run:
        print(f"将写入：{target}")
        return 0

    target.parent.mkdir(parents=True, exist_ok=True)
    # -wal / -shm 是上一个库的残留，留着会让 SQLite 把旧页混进新库。
    for suffix in ("-wal", "-shm"):
        stale = target.with_name(target.name + suffix)
        if stale.exists():
            stale.unlink()
            print(f"清掉残留 {stale.name}")

    if target.exists():
        backup = target.with_suffix(".sqlite.before-restore")
        shutil.copy2(target, backup)
        print(f"原库已备份到 {backup.name}")

    with gzip.open(SNAPSHOT, "rb") as src, target.open("wb") as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
    print(f"已写入 {target}")
    print(f"大小 {target.stat().st_size / 1e6:.1f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
