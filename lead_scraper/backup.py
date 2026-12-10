"""Private DB backup: compressed SQLite snapshot -> rclone -> company Google Drive (private, unshared folder).

The DB holds contact names and direct phones, so it never goes anywhere but the private remote.

    python -m lead_scraper.backup run [--tag w1-b03] [--wave 1]   # snapshot + upload + prune
    python -m lead_scraper.backup list
    python -m lead_scraper.backup restore <name> --to <path> [--force]

Snapshots use the SQLite online backup API (safe while the pipeline writes). Names:
leads-<UTC ts>[-<tag>].sqlite.gz. Retention: last 7 plus the newest per wave (tag 'w1', 'w1-b03' -> wave 1).
`run_safe` never raises (for the pipeline/runplan hook): problems are printed and returned as non-zero.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("LEAD_DB", ROOT / "data" / "leads.sqlite"))
BACKUP_DIR = ROOT / "data" / "backups"
REMOTE = "heididrive:lead-scraper-backups"
KEEP_LAST = 7
NAME_RE = re.compile(r"^leads-(\d{8}T\d{6}Z)(?:-(.+))?\.sqlite\.gz$")


class BackupError(RuntimeError):
    pass


def _rclone_bin() -> str | None:
    p = shutil.which("rclone")
    if p:
        return p
    cand = Path.home() / ".local" / "bin" / "rclone"
    return str(cand) if cand.exists() else None


# IPv4 only + I/O timeout: under WSL2 the IPv6 path to Google stalls at 100% of an upload and rclone re-sends the
# file again and again (10 Dec 2026). LS_RCLONE_FLAGS replaces these flags (empty = none).
RCLONE_NET = os.environ.get("LS_RCLONE_FLAGS", "--bind 0.0.0.0 --timeout 60s --contimeout 15s").split()


def _rclone(args: list[str], timeout: int = 1800) -> subprocess.CompletedProcess:
    exe = _rclone_bin()
    if not exe:
        raise BackupError("rclone is not installed (expected in PATH or ~/.local/bin)")
    try:
        return subprocess.run([exe, *args, *RCLONE_NET], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise BackupError(f"rclone could not run: {e}") from e


def _remote_name(remote: str) -> str:
    return remote.split(":", 1)[0]


def check_remote(remote: str = REMOTE) -> None:
    """Raise BackupError with a clear message when rclone or the remote is missing."""
    if not _rclone_bin():
        raise BackupError("rclone is not installed. Install it to ~/.local/bin (see backup instructions).")
    r = _rclone(["listremotes"], timeout=60)
    names = r.stdout.split()
    if f"{_remote_name(remote)}:" not in names:
        raise BackupError(f"rclone remote '{_remote_name(remote)}' is not configured. "
                          f"Run `rclone config` once (type drive, scope drive.file) to sign in.")


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-")


def snapshot(db_path: str | Path = DB_PATH, tag: str | None = None, out_dir: str | Path | None = None,
             now: datetime | None = None) -> Path:
    """Online-backup the DB into a temp file, gzip it, delete the temp file, return the .gz path."""
    db_path = Path(db_path)
    out_dir = Path(out_dir) if out_dir else BACKUP_DIR
    if not db_path.exists():
        raise BackupError(f"database not found: {db_path}")
    out_dir.mkdir(parents=True, exist_ok=True)
    size = db_path.stat().st_size
    free = shutil.disk_usage(out_dir).free
    if free < 2 * size:
        raise BackupError(f"not enough free disk space: {free / 1e6:.0f} MB free, need {2 * size / 1e6:.0f} MB")
    ts = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    name = f"leads-{ts}" + (f"-{safe_name(tag)}" if tag and safe_name(tag) else "") + ".sqlite.gz"
    final = out_dir / name
    fd, tmp = tempfile.mkstemp(prefix=".snap-", suffix=".sqlite", dir=out_dir)
    os.close(fd)
    part = out_dir / (name + ".part")
    try:
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=60)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        with open(tmp, "rb") as f_in, gzip.open(part, "wb", compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out, 1 << 20)
        os.replace(part, final)
    finally:
        for p in (tmp, part):
            try:
                os.unlink(p)
            except OSError:
                pass
    return final


def remote_files(remote: str = REMOTE) -> list[dict]:
    r = _rclone(["lsjson", remote, "--files-only"], timeout=300)
    if r.returncode != 0:
        raise BackupError(f"cannot list {remote}: {r.stderr.strip()[:300]}")
    try:
        return json.loads(r.stdout or "[]")
    except ValueError as e:
        raise BackupError(f"unreadable rclone listing: {e}") from e


def upload(path: str | Path, remote: str = REMOTE, retries: int = 3, wait: float = 5.0) -> None:
    """rclone copy with retries, verify remote size, then keep only the newest local .gz."""
    path = Path(path)
    check_remote(remote)
    last = ""
    for attempt in range(1, retries + 1):
        r = _rclone(["copy", str(path), remote])
        if r.returncode == 0:
            match = [f for f in remote_files(remote) if f.get("Name") == path.name]
            if match and match[0].get("Size") == path.stat().st_size:
                _keep_newest_local(path)
                return
            last = "remote size mismatch or file missing after copy"
        else:
            last = r.stderr.strip()[:300]
        if attempt < retries:
            time.sleep(wait)
    raise BackupError(f"upload failed after {retries} attempts: {last}")


def _keep_newest_local(path: Path) -> None:
    """Remove older local snapshots; keep the newest one (the one just uploaded)."""
    for p in path.parent.glob("leads-*.sqlite.gz"):
        if p != path and p.name < path.name:
            p.unlink(missing_ok=True)


def wave_of(tag: str | None) -> str | None:
    m = re.match(r"^(w\d+)", tag or "")
    return m.group(1) if m else None


def select_prune(names: list[str], keep_last: int = KEEP_LAST) -> list[str]:
    """Names to delete: everything except the newest `keep_last` and the newest per wave tag."""
    parsed = []
    for n in names:
        m = NAME_RE.match(n)
        if m:
            parsed.append((m.group(1), n, wave_of(m.group(2))))
    parsed.sort(reverse=True)
    keep = {n for _, n, _ in parsed[:keep_last]}
    seen: set[str] = set()
    for _, n, w in parsed:
        if w and w not in seen:
            seen.add(w)
            keep.add(n)
    return [n for _, n, _ in parsed if n not in keep]


def prune(remote: str = REMOTE, keep_last: int = KEEP_LAST) -> list[str]:
    check_remote(remote)
    doomed = select_prune([f["Name"] for f in remote_files(remote)], keep_last)
    for n in doomed:
        r = _rclone(["deletefile", f"{remote.rstrip('/')}/{n}"], timeout=300)
        if r.returncode != 0:
            raise BackupError(f"could not delete {n}: {r.stderr.strip()[:200]}")
    return doomed


def restore(name: str, to: str | Path, remote: str = REMOTE, force: bool = False,
            live_db: str | Path = DB_PATH) -> Path:
    to = Path(to)
    if not NAME_RE.match(name):
        raise BackupError(f"not a backup name: {name}")
    if to.exists() and (not force):
        raise BackupError(f"{to} exists; pass --force to overwrite")
    if to.resolve() == Path(live_db).resolve() and not force:
        raise BackupError("refusing to overwrite the live database without --force")
    check_remote(remote)
    to.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="restore-", dir=to.parent) as td:
        r = _rclone(["copyto", f"{remote.rstrip('/')}/{name}", str(Path(td) / name)])
        if r.returncode != 0:
            raise BackupError(f"download failed: {r.stderr.strip()[:300]}")
        part = Path(td) / "out.sqlite"
        with gzip.open(Path(td) / name, "rb") as f_in, open(part, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out, 1 << 20)
        os.replace(part, to)
    return to


def run(tag: str | None = None, wave: int | None = None, db_path: str | Path = DB_PATH,
        remote: str = REMOTE, out_dir: str | Path | None = None) -> int:
    """snapshot + upload + prune. Returns 0 on success, non-zero otherwise. Never raises."""
    try:
        check_remote(remote)  # fail fast, before spending disk/time
        full_tag = tag or (f"w{wave}" if wave else None)
        if tag and wave and not wave_of(tag):
            full_tag = f"w{wave}-{tag}"
        path = snapshot(db_path, full_tag, out_dir)
        upload(path, remote)
        prune(remote)
        print(f"backup ok: {path.name}")
        return 0
    except BackupError as e:
        print(f"backup FAILED: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # never break the pipeline
        print(f"backup FAILED (unexpected): {type(e).__name__}: {e}", file=sys.stderr)
        return 3


run_safe = run


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lead_scraper.backup")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run"); p.add_argument("--tag"); p.add_argument("--wave", type=int)
    p.add_argument("--remote", default=REMOTE)
    p = sub.add_parser("list"); p.add_argument("--remote", default=REMOTE)
    p = sub.add_parser("restore"); p.add_argument("name"); p.add_argument("--to", required=True)
    p.add_argument("--force", action="store_true"); p.add_argument("--remote", default=REMOTE)
    a = ap.parse_args(argv)
    if a.cmd == "run":
        return run(a.tag, a.wave, remote=a.remote)
    try:
        if a.cmd == "list":
            check_remote(a.remote)
            for f in sorted(remote_files(a.remote), key=lambda f: f["Name"]):
                print(f"{f['Name']}  {f.get('Size', 0) / 1e6:.1f} MB")
        else:
            print(f"restored to {restore(a.name, a.to, a.remote, a.force)}")
        return 0
    except BackupError as e:
        print(f"backup FAILED: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
