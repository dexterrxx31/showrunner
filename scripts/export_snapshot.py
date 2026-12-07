#!/usr/bin/env python3
"""Export channel(s) as snapshot(s) the Go origin can serve.

Builds the exact timeline the FastAPI app serves for a channel and writes its
snapshot, so the Go origin serves a byte-identical channel.

    python scripts/export_snapshot.py [output.json] [channel_id]   # one channel
    python scripts/export_snapshot.py --all <dir>                  # every channel
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config  # noqa: E402
from app.core.snapshot import export_snapshot  # noqa: E402
from app.core.timeline import utcnow  # noqa: E402
from app.db import init_db, session_scope  # noqa: E402
from app.playout import playout_document  # noqa: E402
from app.routers.channel import _build_timeline  # noqa: E402


def _snapshot(channel_id: str) -> dict:
    if config.CATALOG_SOURCE == "db":
        with session_scope() as session:
            return playout_document(session, channel_id, utcnow())
    return export_snapshot(_build_timeline(channel_id))


def _write(path: Path, channel_id: str) -> None:
    snapshot = _snapshot(channel_id)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as temporary:
        temp_path = Path(temporary.name)
        try:
            json.dump(snapshot, temporary, indent=2)
            temporary.write("\n")
            temporary.close()
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)
    print(f"wrote {path}", file=sys.stderr)


def main() -> None:
    args = sys.argv[1:]
    if config.CATALOG_SOURCE == "db":
        init_db()
    if args and args[0] == "--all":
        out_dir = Path(args[1])
        out_dir.mkdir(parents=True, exist_ok=True)
        from app.models import ChannelSettingsRow

        with session_scope() as s:
            ids = [r.id for r in s.query(ChannelSettingsRow).all()] or ["demo"]
        for channel_id in ids:
            _write(out_dir / f"{channel_id}.json", channel_id)
        return

    out = args[0] if args else "-"
    channel_id = args[1] if len(args) > 1 else "demo"
    if out == "-":
        print(json.dumps(_snapshot(channel_id), indent=2))
    else:
        _write(Path(out), channel_id)


if __name__ == "__main__":
    main()
