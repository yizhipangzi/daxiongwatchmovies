import os
import sqlite3
from datetime import date, timedelta

import pytest

from pipeline import db_sync, wxcloud

PREFIX = "cloud://env.bkt/"


class FakeCloud:
    def __init__(self):
        self.store = {}
        self.uploads = []
        self.downloads = []

    def upload(self, env, token, path, content):
        self.store[path] = content
        self.uploads.append(path)
        return PREFIX + path

    def download(self, env, token, fileid, timeout=0):
        path = fileid[len(PREFIX):]
        self.downloads.append(path)
        if path not in self.store:
            raise wxcloud.CloudFileNotFound(path)
        return self.store[path]

    def delete(self, env, token, ids):
        for i in ids:
            self.store.pop(i[len(PREFIX):], None)
        return {}


@pytest.fixture
def cloud(monkeypatch):
    c = FakeCloud()
    monkeypatch.setattr(wxcloud, "upload", c.upload)
    monkeypatch.setattr(wxcloud, "download", c.download)
    monkeypatch.setattr(wxcloud, "delete", c.delete)
    monkeypatch.setattr(wxcloud, "get_access_token", lambda cfg: "t")
    monkeypatch.setattr(db_sync, "_save_db_fileid_to_config", lambda fid, *a, **k: True)
    return c


def _block_uploads(c):
    return [p for p in c.uploads if "/blocks/" in p]


def _make_db(path, rows=200000):
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE showtimes (id INTEGER PRIMARY KEY, payload TEXT)")
    conn.executemany("INSERT INTO showtimes (payload) VALUES (?)",
                     [(os.urandom(40).hex(),) for _ in range(rows)])
    conn.commit()
    conn.close()


def _append(path, n=200):
    conn = sqlite3.connect(str(path))
    conn.executemany("INSERT INTO showtimes (payload) VALUES (?)",
                     [(os.urandom(40).hex(),) for _ in range(n)])
    conn.commit()
    conn.close()


def _cfg(fid=""):
    return {"miniprogram": {"cloud_env": "env", "db_path": "db/eiga.db", "db_fileid": fid}}


def test_push_only_uploads_changed_blocks_and_pull_roundtrips(cloud, tmp_path):
    db = tmp_path / "eiga.db"
    _make_db(db)
    fid = db_sync.push_db(_cfg(), db)
    assert fid == PREFIX + "db/eiga.db"
    first = len(_block_uploads(cloud))
    assert first >= 3

    cloud.uploads.clear()
    _append(db)
    db_sync.push_db(_cfg(fid), db)
    second = len(_block_uploads(cloud))
    assert 0 < second < first

    fresh = tmp_path / "fresh" / "eiga.db"
    assert db_sync.pull_db(_cfg(fid), fresh)
    assert fresh.read_bytes() == db.read_bytes()


def test_pull_reuses_local_blocks(cloud, tmp_path):
    db = tmp_path / "eiga.db"
    _make_db(db)
    fid = db_sync.push_db(_cfg(), db)
    local = tmp_path / "local.db"
    local.write_bytes(db.read_bytes())
    _append(db)
    db_sync.push_db(_cfg(fid), db)

    cloud.downloads.clear()
    assert db_sync.pull_db(_cfg(fid), local)
    n_blocks = len([p for p in cloud.downloads if "/blocks/" in p])
    total = len(_block_uploads(cloud)) and len(db_sync._split_blocks(db.read_bytes()))
    assert 0 < n_blocks < total
    assert local.read_bytes() == db.read_bytes()


def test_gc_drops_stale_blocks_but_backup_protects(cloud, tmp_path):
    db = tmp_path / "eiga.db"
    _make_db(db)
    fid = db_sync.push_db(_cfg(), db)
    cfg = _cfg(fid)
    assert db_sync.backup_db(cfg, db_path=db)

    # 重写几乎全部块：旧块全部被新版本弃用，但被备份引用，必须保留
    old_blocks = set(db_sync._read_manifest("env", "t", fid + ".meta.json")["blocks"])
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE showtimes SET payload = payload || 'x'")
    conn.commit()
    conn.close()
    db_sync.push_db(cfg, db)
    new_blocks = set(db_sync._read_manifest("env", "t", fid + ".meta.json")["blocks"])
    stale = old_blocks - new_blocks
    assert stale
    for h in stale:
        assert db_sync._block_path("db/eiga.db", h) in cloud.store

    # 备份过期后，独占的旧块被回收
    idx = db_sync._read_backup_index("env", "t", PREFIX)
    day = next(iter(idx))
    old_day = (date.today() - timedelta(days=30)).strftime("%Y%m%d")
    idx[old_day] = idx.pop(day)
    cloud.store[db_sync._BACKUP_INDEX] = __import__("json").dumps(idx).encode()
    db_sync.backup_db(cfg, db_path=db)
    for h in stale:
        assert db_sync._block_path("db/eiga.db", h) not in cloud.store


def test_prune_db(tmp_path):
    db = tmp_path / "eiga.db"
    conn = sqlite3.connect(str(db))
    conn.executescript("""
        CREATE TABLE theater_scan_log (scan_date TEXT, theater_id TEXT, PRIMARY KEY (scan_date, theater_id));
        CREATE TABLE douban_matches_history (movie_id TEXT, douban_id TEXT, douban_score REAL,
            douban_votes INTEGER, snapshot_at TEXT, PRIMARY KEY (movie_id, snapshot_at));
    """)
    today = date.today()
    conn.execute("INSERT INTO theater_scan_log VALUES (?, 't')", ((today - timedelta(days=40)).isoformat(),))
    conn.execute("INSERT INTO theater_scan_log VALUES (?, 't')", (today.isoformat(),))
    for d, s in [(1, 7.0), (2, 7.0), (3, 0), (4, 7.0), (5, 8.0), (6, 8.0)]:
        conn.execute("INSERT INTO douban_matches_history VALUES ('m','d',?,1,?)", (s, f"2026-01-0{d}"))
    conn.commit()
    conn.close()

    deleted = db_sync.prune_db(db)
    assert deleted["theater_scan_log"] == 1
    conn = sqlite3.connect(str(db))
    rows = conn.execute("SELECT snapshot_at, douban_score FROM douban_matches_history ORDER BY 1").fetchall()
    assert rows == [("2026-01-01", 7.0), ("2026-01-05", 8.0)]
    assert db_sync.prune_db(db) == {}
