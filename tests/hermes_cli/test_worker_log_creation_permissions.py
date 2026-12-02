"""Native worker logs must be safe to audit under a permissive launcher umask."""
import os
import stat
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_dispatch import _open_worker_log


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("mask", [0o000, 0o002, 0o022, 0o077])
def test_new_worker_log_is_private_independent_of_launcher_umask(tmp_path, monkeypatch, mask):
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "kanban-home"))
    task = SimpleNamespace(id="t_log_permissions")
    path = kb.worker_logs_dir(board="log-fixture") / (task.id + ".log")
    assert path.is_relative_to(tmp_path)
    previous = os.umask(mask)
    try:
        with _open_worker_log(task, "log-fixture") as stream:
            stream.write(b"first\n")
            stream.flush()
            assert stat.S_IMODE(os.fstat(stream.fileno()).st_mode) == 0o600
    finally:
        os.umask(previous)
    assert path.read_bytes() == b"first\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.platforms("posix")
def test_existing_worker_log_is_appended_without_permission_or_content_rewrite(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "kanban-home"))
    task = SimpleNamespace(id="t_existing_log")
    path = kb.worker_logs_dir(board="log-fixture") / (task.id + ".log")
    assert path.is_relative_to(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"preserved\n")
    path.chmod(0o664)
    before = path.stat()
    with _open_worker_log(task, "log-fixture") as stream:
        stream.write(b"appended\n")
    after = path.stat()
    assert path.read_bytes() == b"preserved\nappended\n"
    assert (after.st_dev, after.st_ino, after.st_uid, after.st_gid, stat.S_IMODE(after.st_mode)) == (
        before.st_dev, before.st_ino, before.st_uid, before.st_gid, stat.S_IMODE(before.st_mode)
    )
