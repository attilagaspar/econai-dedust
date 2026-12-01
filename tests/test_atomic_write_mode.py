"""The atomic JSON writers leave world-readable files. mkstemp creates the
temp file 0600; inside the Docker container that is root-only, and the
host's nightly backup (another user) skipped every file Dedust had written
for months. The writers now set 0644 before the rename."""
import os
import stat
import sys

import pytest

from app import rerender
from app import server as srv


@pytest.mark.parametrize("writer", [srv._write_json, rerender._write_json])
def test_atomic_writers_leave_readable_files(tmp_path, writer):
    p = tmp_path / "page.json"
    writer(p, {"a": 1})
    assert p.read_text(encoding="utf-8").startswith("{")
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(p).st_mode) & 0o044 == 0o044
    writer(p, {"a": 2})                     # a rewrite keeps it readable too
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(p).st_mode) & 0o044 == 0o044
