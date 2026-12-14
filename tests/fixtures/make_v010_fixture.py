"""Build a synthetic archive and snapshot with the v0.1.0 code (fictional data only).

Regenerate tests/fixtures/v0.1.0 with:
    git worktree add /tmp/v010 v0.1.0
    PYTHONPATH= uv run --no-project --python 3.13 python tests/fixtures/make_v010_fixture.py /tmp/out /tmp/v010
then copy /tmp/out/archive and /tmp/out/snapshots/<name> to tests/fixtures/v0.1.0/{archive,snapshot}.
"""
import random
import sys
from pathlib import Path

out = Path(sys.argv[1])
sys.path[:0] = [sys.argv[2] + "/src", sys.argv[2] + "/tests"]
import synthetic as syn  # noqa: E402
from fakes import FakePortal, factory  # noqa: E402

import bcbsma_archive  # noqa: E402

# __version__ comes from installed package metadata, which here belongs to the development checkout. Pin it to the
# version declared in the v0.1.0 tag's pyproject.toml so the fixture's generator string is truthful.
bcbsma_archive.__version__ = "0.1.0"
from bcbsma_archive.archive import ArchiveFS  # noqa: E402
from bcbsma_archive.collector import Collector  # noqa: E402
from bcbsma_archive.config import load_settings  # noqa: E402
from bcbsma_archive.db import connect  # noqa: E402
from bcbsma_archive.snapshot import write_snapshot  # noqa: E402

assert "bcbsma-claim-downloader" not in bcbsma_archive.__file__ or "v010" in bcbsma_archive.__file__, bcbsma_archive.__file__
root = out / "archive"
s = load_settings(root, {"request_interval_seconds": 1.0, "request_jitter_seconds": 0.0})
conn = connect(s.db_path)
fs = ArchiveFS(root)
fs.ensure_layout()
claims = {"100260701234500": syn.detail("100260701234500", status="DENIED"),
          "200260805432100": syn.detail("200260805432100")}
p = FakePortal(syn.dumps(syn.index_doc([syn.index_entry(c) for c in claims])),
               {c: syn.dumps(d) for c, d in claims.items()})
res = Collector(conn, fs, s, factory(p), rng=random.Random(1)).capture()
print("v0.1.0 run:", res.status, "schema", conn.execute("PRAGMA user_version").fetchone()[0], bcbsma_archive.__file__)
snap = write_snapshot(conn, fs, out / "snapshots", res.run_id)
print("snapshot:", snap.name)
conn.close()
