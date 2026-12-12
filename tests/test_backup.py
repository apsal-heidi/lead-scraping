import gzip
import json
import shutil
import sqlite3
import os
import subprocess
import time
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


@pytest.fixture(autouse=True)
def _disk_by_default(monkeypatch, tmp_path):
    """Old tests exercise the on-disk path; RAM tests override. Never touch the real /dev/shm."""
    monkeypatch.setenv("LS_BACKUP_TMP", "disk")
    shm = tmp_path / "shm"; shm.mkdir()
    monkeypatch.setattr(backup, "SHM_BASE", shm)
    return shm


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


# ---------------------------------------------------------------- RAM work dir

@pytest.fixture
def ram(monkeypatch, _disk_by_default):
    monkeypatch.delenv("LS_BACKUP_TMP")
    monkeypatch.setattr(backup, "_mem_available", lambda: 10 * 2**30)
    return _disk_by_default


def test_workdir_choice(tmp_path, monkeypatch, ram):
    db = tmp_path / "a.sqlite"; make_db(db)
    w, label = backup._make_workdir(db)
    assert label == "ram" and w.parent == ram and w.name.startswith(backup.SHM_PREFIX)
    assert (w.stat().st_mode & 0o777) == 0o700
    monkeypatch.setattr(backup, "_mem_available", lambda: 1000)
    w, label = backup._make_workdir(db)
    assert w is None and label.startswith("disk, MemAvailable ") and "GB needed" in label
    monkeypatch.setattr(backup, "_mem_available", lambda: None)
    assert backup._make_workdir(db) == (None, "disk, MemAvailable unknown")
    monkeypatch.setattr(backup, "_mem_available", lambda: 10 * 2**30)
    monkeypatch.setenv("LS_BACKUP_TMP", "disk")
    assert backup._make_workdir(db) == (None, "disk")
    monkeypatch.delenv("LS_BACKUP_TMP")
    monkeypatch.setattr(backup, "SHM_BASE", tmp_path / "nonexistent")
    assert backup._make_workdir(db) == (None, "disk")


def test_workdir_threshold_boundary(tmp_path, monkeypatch, ram):
    db = tmp_path / "a.sqlite"; make_db(db)
    need = int(backup.SHM_RAM_FACTOR * db.stat().st_size + backup.SHM_RAM_MARGIN)
    monkeypatch.setattr(backup, "_mem_available", lambda: need - 1)
    w, label = backup._make_workdir(db)
    assert w is None and label.startswith("disk")
    monkeypatch.setattr(backup, "_mem_available", lambda: need)
    w, label = backup._make_workdir(db)
    assert label == "ram" and w is not None


def test_workdir_env_dir(tmp_path, monkeypatch, ram):
    db = tmp_path / "a.sqlite"; make_db(db)
    monkeypatch.setenv("LS_BACKUP_TMP", str(tmp_path / "custom"))
    w, label = backup._make_workdir(db)
    assert w.parent == tmp_path / "custom" and label.startswith("tmp:")


def test_ram_run_leaves_nothing(tmp_path, fake, ram, capsys):
    db = tmp_path / "a.sqlite"; make_db(db)
    bk = tmp_path / "bk"; bk.mkdir()
    old = bk / "leads-20200101T000000Z.sqlite.gz"; old.write_bytes(b"x")
    assert backup.run("w1", None, db, out_dir=bk) == 0
    assert "work dir: ram" in capsys.readouterr().out
    assert list(ram.iterdir()) == []
    assert list(bk.iterdir()) == []          # no .gz locally, old one removed
    names = [f.name for f in fake.dir.iterdir()]
    assert len(names) == 1
    raw = tmp_path / "r.sqlite"
    raw.write_bytes(gzip.open(fake.dir / names[0]).read())
    assert sqlite3.connect(raw).execute("select count(*) from t").fetchone()[0] == 50


def test_disk_fallback_and_forced_disk(tmp_path, fake, ram, monkeypatch, capsys):
    db = tmp_path / "a.sqlite"; make_db(db)
    bk = tmp_path / "bk"
    monkeypatch.setattr(backup, "_mem_available", lambda: 10)
    assert backup.run("w1", None, db, out_dir=bk) == 0
    assert "work dir: disk" in capsys.readouterr().out
    assert len(list(bk.glob("*.gz"))) == 1
    monkeypatch.setattr(backup, "_mem_available", lambda: 10 * 2**30)
    monkeypatch.setenv("LS_BACKUP_TMP", "disk")
    assert backup.run("w2", None, db, out_dir=bk) == 0
    assert "work dir: disk" in capsys.readouterr().out


def test_ram_failed_upload_moves_gz_to_backups(tmp_path, fake, ram, monkeypatch, capsys):
    monkeypatch.setattr(backup.time, "sleep", lambda s: None)
    db = tmp_path / "a.sqlite"; make_db(db)
    bk = tmp_path / "bk"
    fake.fail_copy = 99
    assert backup.run("w1", None, db, out_dir=bk) != 0
    assert "kept locally" in capsys.readouterr().err
    assert list(ram.iterdir()) == []
    gz = list(bk.glob("*.sqlite.gz"))
    assert len(gz) == 1
    assert gzip.open(gz[0]).read(15) == b"SQLite format 3"


def test_ram_failed_upload_no_disk_room_deletes(tmp_path, fake, ram, monkeypatch, capsys):
    monkeypatch.setattr(backup.time, "sleep", lambda s: None)
    db = tmp_path / "a.sqlite"; make_db(db)
    bk = tmp_path / "bk"
    fake.fail_copy = 99
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**9, 10**9, 0))
    assert backup.run("w1", None, db, out_dir=bk) != 0
    assert "deleted" in capsys.readouterr().err
    assert list(ram.iterdir()) == [] and list(bk.glob("*.gz")) == []


def test_ram_exception_midway_cleans_workdir(tmp_path, fake, ram, monkeypatch):
    db = tmp_path / "a.sqlite"; make_db(db)
    def boom(*a, **k): raise RuntimeError("x")
    monkeypatch.setattr(backup, "upload", boom)
    assert backup.run("w1", None, db, out_dir=tmp_path / "bk") == 3
    assert list(ram.iterdir()) == []
    monkeypatch.setattr(backup, "upload", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        backup.run("w1", None, db, out_dir=tmp_path / "bk")
    assert list(ram.iterdir()) == []


def test_stale_cleanup(tmp_path, fake, ram):
    db = tmp_path / "a.sqlite"; make_db(db)
    bk = tmp_path / "bk"; bk.mkdir()
    old = time.time() - 7 * 3600
    stale_dir = ram / (backup.SHM_PREFIX + "old"); stale_dir.mkdir(); (stale_dir / "f").write_text("x")
    fresh_dir = ram / (backup.SHM_PREFIX + "new"); fresh_dir.mkdir()
    other = ram / "unrelated"; other.mkdir()
    s1 = bk / ".snap-abc.sqlite"; s1.write_text("x")
    s2 = bk / "leads-1.sqlite.gz.part"; s2.write_text("x")
    s3 = bk / ".snap-fresh.sqlite"; s3.write_text("x")
    for p in (stale_dir, other, s1, s2):
        os.utime(p, (old, old))
    backup._clean_stale(bk)
    assert not stale_dir.exists() and fresh_dir.exists() and other.exists()
    assert not s1.exists() and not s2.exists() and s3.exists()
