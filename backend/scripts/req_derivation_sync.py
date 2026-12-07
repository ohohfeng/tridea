"""派生库 → tridea 生产库回填（B-mini 批次 1 薄壳 CLI）。

核心逻辑已服务化为 `app/services/req_derivation.py`（与 job 调度共用同一实现，
零 LLM、只写 4 张派生表、幂等）。本脚本只做参数解析 + 引擎绑定 + 输出。

用法：
    cd X:/Workspace/tridea/backend
    ./.venv-p1/Scripts/python.exe scripts/req_derivation_sync.py            # 预览（dry-run）
    ./.venv-p1/Scripts/python.exe scripts/req_derivation_sync.py --apply    # 写入
    ./.venv-p1/Scripts/python.exe scripts/req_derivation_sync.py --verify   # 只核对

⚠️ `--db` 必须在 import app.database 之前转成 TRIDEA_DB_PATH：engine 在 import 期绑定路径。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import default_data_dir

DEFAULT_DB = Path(os.environ.get("TRIDEA_DB_PATH") or default_data_dir() / "tridea.db")
DEFAULT_STORE_DIR = Path(os.environ.get("TRIDEA_REQ_STORE_DIR") or default_data_dir() / "derived")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="派生库 → tridea 生产库回填（只写 4 张派生表）")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"生产库（默认 {DEFAULT_DB}）")
    ap.add_argument("--store-dir", type=Path, default=DEFAULT_STORE_DIR,
                    help=f"派生库目录（默认 {DEFAULT_STORE_DIR}）")
    ap.add_argument("--apply", action="store_true", help="真正写入（缺省只预览）")
    ap.add_argument("--verify", action="store_true", help="只核对，不写")
    args = ap.parse_args(argv)

    os.environ["TRIDEA_DB_PATH"] = str(args.db)

    # TRIDEA_DB_PATH 就位后再 import（engine 在 import 期绑定）
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import app.models  # noqa: F401  （create_all 侧模型登记；同步只读已存在的表）
    from app.database import async_session, init_db
    from app.services import req_derivation as svc

    async def run() -> dict:
        await init_db()  # 幂等：4 张派生表缺失时补建（脚本独立于后端进程时有用）
        store_data = svc.load_store(args.store_dir)
        async with async_session() as session:
            if args.verify:
                return await svc.verify_sync(session, store_data)
            return await svc.sync_from_store(session, store_data, apply=args.apply)

    try:
        out = asyncio.run(run())
    except svc.SyncError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())