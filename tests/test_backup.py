import gzip
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from lead_scraper import backup


def make_db(p, n=50):
    c = sqlite3.connect(p)
    c.execute("create table t(id integer primary key, v text)")
    c.executemany("insert into t(v) values (?)", [(f"row{i}",) for i in range(n)])
    c.commit(); c.close()


class FakeRclone:
    """Stubs backup._rclone; the 'remote' is a local directory."""
    def __init__(self, tmp, remotes=("heididrive:",), fail_copy=0):
        self.dir = tmp / "remote"; self.dir.mkdir()
        self.remotes = list(remotes); self.fail_copy = fail_copy; self.calls = []

    def __call__(self, args, timeout=0):
        self.calls.append(args)
        cp = lambda rc=0, out="", err="": subprocess.CompletedProcess(args, rc, out, err)
        cmd = args[0]
        if cmd == "listremotes":
            return cp(out="\n".join(self.remotes))
        if cmd == "copy":
            if self.fail_copy > 0:
                self.fail_copy -= 1
                return cp(1, err="boom")
            shutil.copy(args[1], self.dir); return cp()
        if cmd == "lsjson":
            return cp(out=json.dumps([{"Name": f.name, "Size": f.stat().st_size} for f in self.dir.iterdir()]))
        if cmd == "deletefile":
            (self.dir / args[1].split("/")[-1]).unlink(); return cp()
        if cmd == "copyto":
            shutil.copy(self.dir / args[1].split("/")[-1], args[2]); return cp()
        return cp(1, err="unknown")


@pytest.fixture
def fake(tmp_path, monkeypatch):
    f = FakeRclone(tmp_path)
    monkeypatch.setattr(backup, "_rclone", f)
    monkeypatch.setattr(backup, "_rclone_bin", lambda: "/x/rclone")
    return f


def test_snapshot_integrity(tmp_path):
    db = tmp_path / "a.sqlite"; make_db(db)
    out = backup.snapshot(db, "w1-b03", tmp_path / "bk")
    assert out.name.endswith("-w1-b03.sqlite.gz")
    assert [p.name for p in (tmp_path / "bk").iterdir()] == [out.name]  # temp file gone
    raw = tmp_path / "r.sqlite"
    raw.write_bytes(gzip.open(out).read())
    assert sqlite3.connect(raw).execute("select count(*) from t").fetchone()[0] == 50


def test_free_space_guard(tmp_path, monkeypatch):
    db = tmp_path / "a.sqlite"; make_db(db)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**9, 0, 100))
    with pytest.raises(backup.BackupError, match="free disk"):
        backup.snapshot(db, None, tmp_path / "bk")
    assert not list((tmp_path / "bk").iterdir())


def test_select_prune():
    names = [f"leads-202601{d:02d}T000000Z" + t + ".sqlite.gz"
             for d, t in [(1, "-w1"), (2, ""), (3, "-w2-b01"), (4, ""), (5, ""), (6, ""), (7, ""),
                          (8, ""), (9, ""), (10, ""), (11, "-w2-b05"), (12, "")]]
    doomed = backup.select_prune(names)
    kept = set(names) - set(doomed)
    assert names[0] in kept            # newest w1 kept although old
    assert names[2] not in kept        # older w2 dropped (w2-b05 is newer)
    assert names[10] in kept
    assert len(kept) == 8              # 7 newest (days 6-12 incl. w2-b05) + w1
    assert backup.select_prune(["junk.txt"]) == []


def test_run_upload_prune_and_keep_newest_local(tmp_path, fake):
    db = tmp_path / "a.sqlite"; make_db(db)
    bk = tmp_path / "bk"; bk.mkdir()
    old = bk / "leads-20200101T000000Z.sqlite.gz"; old.write_bytes(b"x")
    assert backup.run("w1", None, db, out_dir=bk) == 0
    assert not old.exists() and len(list(bk.glob("*.gz"))) == 1
    assert len(list(fake.dir.iterdir())) == 1


def test_upload_retries(tmp_path, fake, monkeypatch):
    monkeypatch.setattr(backup.time, "sleep", lambda s: None)
    db = tmp_path / "a.sqlite"; make_db(db)
    fake.fail_copy = 2
    p = backup.snapshot(db, None, tmp_path / "bk")
    backup.upload(p)
    fake.fail_copy = 5
    with pytest.raises(backup.BackupError, match="failed after"):
        backup.upload(p, retries=2)


def test_missing_remote_and_rclone(tmp_path, fake, monkeypatch, capsys):
    db = tmp_path / "a.sqlite"; make_db(db)
    fake.remotes = ["other:"]
    assert backup.run(None, None, db, out_dir=tmp_path / "bk") != 0
    assert "not configured" in capsys.readouterr().err
    assert not (tmp_path / "bk").exists()
    monkeypatch.setattr(backup, "_rclone_bin", lambda: None)
    assert backup.run(None, None, db, out_dir=tmp_path / "bk") != 0
    assert "not installed" in capsys.readouterr().err


def test_restore(tmp_path, fake):
    db = tmp_path / "a.sqlite"; make_db(db)
    assert backup.run("w1", None, db, out_dir=tmp_path / "bk") == 0
    name = next(fake.dir.iterdir()).name
    live = tmp_path / "live.sqlite"; live.write_bytes(b"live")
    with pytest.raises(backup.BackupError):
        backup.restore(name, live, live_db=live)
    out = backup.restore(name, tmp_path / "new.sqlite", live_db=live)
    assert sqlite3.connect(out).execute("select count(*) from t").fetchone()[0] == 50
    assert live.read_bytes() == b"live"
