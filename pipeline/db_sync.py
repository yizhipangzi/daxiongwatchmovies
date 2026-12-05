"""eiga.db ↔ 微信云存储 文件级同步（同步中枢）.

把整个本地 sqlite (data/eiga.db) 当成一个文件放进云开发云存储，作为
VM / 本地 / step4 之间的同步中枢：

  VM(cron):  pull_db → step1/2/3（跳过今天已成功的）→ push_db
  本地:      pull_db → run_step2(resume，补浏览器匹配) → push_db
  step4:     pull_db → 导出 9 区 JSON → 上传 JSON（小程序读 JSON）

不碰云数据库 / 不映射 schema / 不吃数据库读写配额：一个文件上下传而已。
小程序消费的是 step4 导出的 JSON，不直接读 eiga.db。

复用 step4_export 里的云存储基建（access_token / 上传），这里补「下载」。

跨境带宽有限时整文件一次抖动就可能重试耗尽、整个同步失败——所以传输时按
_CHUNK_SIZE 拆成小块分别传（各自独立重试 + sha256 校验），拼回后仍是同一个
sqlite 文件；见 push_db / pull_db 顶部注释。

⚠️ 整文件同步是「最后写的赢」。VM cron 与本地尽量错峰，避免并发互相覆盖。
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import re
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

from pipeline import wxcloud

logger = logging.getLogger(__name__)

DB_PATH = Path("data/eiga.db")

# DB 里记录「cloud VM 当天成功跑完」的日期戳（run_state 表）。本地据此门控。
_STAMP_KEY = "cloud_last_success_date"
# DB 里记录「本次推送版本戳」（run_state）。push 时写入并随库上传，同时单独存进
# 云端 meta 文件；pull 先读 meta 对比本地此值，一致说明云端没更新 → 跳过下载整库。
_PUSHED_KEY = "db_pushed_at"

# 海外 VM ↔ 腾讯云存储带宽有限：整库当一个文件传，一次抖动就可能把 wxcloud
# 里的 3 次重试全部耗光，导致"数据库同步"整体失败。拆成小块后，每块仍各自享有
# wxcloud.upload/download 自己的 3 次重试，一块失败不牵连其它已传成功的块，
# 大幅降低"整库同步彻底失败"的概率。块 0 沿用主文件路径（不加 .partN 后缀），
# 保证已部署 config.yaml 里的 db_fileid 不用迁移；没有 manifest（老格式/云端
# 还是旧版本传的单文件）时退化为按 1 块处理，兼容旧数据。
_CHUNK_SIZE = 1_500_000  # 每块约 1.5MB（gzip 后）


def _part_path(cloud_path: str, i: int) -> str:
    return cloud_path if i == 0 else f"{cloud_path}.part{i}"


def _part_fileid(base_fileid: str, i: int) -> str:
    return base_fileid if i == 0 else f"{base_fileid}.part{i}"


def _upload_chunked(env: str, token: str, cloud_path: str, gz: bytes,
                    extra_manifest: Optional[dict] = None) -> tuple[str, dict]:
    """把已经 gzip 过的字节按 _CHUNK_SIZE 拆块上传 + 写 manifest，push_db 和
    backup_db 共用（之前 backup_db 整块传一个几 MB 的文件，跨境带宽一抖就超时
    ——见模块顶部注释，拆块是本模块已验证过的抗抖动方案，这里抽出来复用）。

    extra_manifest 会先并进 manifest 再写（push_db 用它多存一个版本戳
    pushed_at；backup_db 不传，manifest 就只有 parts/sha256）。

    返回 (file_id, manifest)：file_id 是块 0（沿用主路径）的 cloud file_id。
    """
    parts = [gz[i:i + _CHUNK_SIZE] for i in range(0, len(gz), _CHUNK_SIZE)] or [b""]
    part_hashes = []
    fid = ""
    for i, part in enumerate(parts):
        pf = wxcloud.upload(env, token, _part_path(cloud_path, i), part)
        part_hashes.append(hashlib.sha256(part).hexdigest())
        if i == 0:
            fid = pf
    manifest = {**(extra_manifest or {}), "parts": len(parts), "sha256": part_hashes}
    try:
        wxcloud.upload(env, token, cloud_path + ".meta.json",
                       json.dumps(manifest).encode("utf-8"))
    except Exception as exc:
        logger.warning("_upload_chunked: meta 上传失败 (%s，不影响已传的块): %s", cloud_path, exc)
    return fid, manifest


# 删旧文件（备份轮转 / push 时清理多余尾块）时最多猜这么多块——真实块数早已
# 未知（旧文件没留着 manifest，也不值得为删除专门去读），删不存在的 fileid
# 不算错（见 wxcloud.delete），所以宁可多猜几个也不漏删。
_MAX_GUESS_PARTS = 20


def _delete_chunked(env: str, token: str, prefix: str, cloud_paths: list[str]) -> None:
    """删除一批 cloud_path 各自对应的所有块 + manifest（每个最多猜
    _MAX_GUESS_PARTS 块），一次批量 delete 调用——而不是每个 path 单独调一次。
    """
    ids: list[str] = []
    for cloud_path in cloud_paths:
        ids.extend(prefix + _part_path(cloud_path, i) for i in range(_MAX_GUESS_PARTS))
        ids.append(prefix + cloud_path + ".meta.json")
    try:
        wxcloud.delete(env, token, ids)
    except Exception as exc:
        logger.debug("_delete_chunked: 删除失败（忽略）: %s", exc)


def today_jst() -> str:
    """东京日期 (YYYY-MM-DD)，与 step1 的 last_run_date / 快照保持一致。"""
    return datetime.now(timezone(timedelta(hours=9))).date().isoformat()


# ── 配置辅助 ──────────────────────────────────────────────────────────────────

def _cloud_db_path(config: dict) -> str:
    return (wxcloud.mp_cfg(config).get("db_path") or "db/eiga.db").strip("/")


def _db_fileid(config: dict) -> str:
    return wxcloud.mp_cfg(config).get("db_fileid") or ""


def _save_db_fileid_to_config(fileid: str, config_path: str = "config.yaml") -> bool:
    """把初始化得到的 file_id 写回 config.yaml 的 miniprogram.db_fileid。"""
    p = Path(config_path)
    if not p.exists():
        return False
    text = p.read_text(encoding="utf-8")
    new = re.sub(r'(\n\s*db_fileid:\s*).*', rf'\g<1>"{fileid}"', text, count=1)
    if new != text:
        p.write_text(new, encoding="utf-8")
        return True
    return False


# ── 上传 / 下载 ───────────────────────────────────────────────────────────────

def _checkpoint_wal(db_path: Path) -> None:
    """把 WAL 里的已提交数据合并进主 .db 文件。

    step1/2/3 用 WAL 模式，最近的提交可能还在 eiga.db-wal 里。只上传主 .db 会丢这部分，
    所以读字节上传前必须 checkpoint(TRUNCATE)。
    """
    if not Path(db_path).exists():
        return
    try:
        c = sqlite3.connect(str(db_path))
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.close()
    except Exception as exc:
        logger.debug("wal_checkpoint 跳过: %s", exc)


def _clear_wal_siblings(db_path: Path) -> None:
    """删除 -wal / -shm，避免覆盖主库后残留旧 WAL 造成不一致。"""
    for ext in ("-wal", "-shm"):
        sib = Path(str(db_path) + ext)
        if sib.exists():
            try:
                sib.unlink()
            except Exception:
                pass


def backup_db(config: dict, keep_days: int = 7, db_path: Path = DB_PATH) -> Optional[str]:
    """上传一份 db/backup/eiga-YYYYMMDD.db（gzip，按 _CHUNK_SIZE 拆块）作为当天备份，
    并删除超过 keep_days 天的旧备份。供 cloud 每轮开始时（pull 之后）调用，保留
    最近 keep_days 天的滚动备份。

    之前这里是整块传一个几 MB 的 gzip 文件：库长到几十 MB 后，gzip 后也有
    小十 MB，跨境带宽一抖就整条连接超时失败（而 push_db 传主库早就拆块传，
    没这个问题）。现在改用 _upload_chunked 复用同一套拆块逻辑——块 0 仍沿用
    不带 .partN 的旧路径，和之前上传的单文件备份 file_id 兼容。

    云存储没有「列目录」接口，所以删除用确定性路径：按日期构造 keep_days..+30
    天前的备份路径，连同它们可能有的所有块 + manifest 批量删（不存在的会被
    忽略，见 _delete_chunked）。返回当天备份 file_id（失败/无 DB 返回 None）。
    """
    mp = wxcloud.mp_cfg(config)
    env = mp.get("cloud_env", "")
    if not env:
        raise RuntimeError("miniprogram.cloud_env 未配置")
    if not Path(db_path).exists():
        logger.warning("backup_db: 本地 DB 不存在，跳过备份")
        return None
    token = wxcloud.get_access_token(config)
    _checkpoint_wal(db_path)
    gz = gzip.compress(Path(db_path).read_bytes(), compresslevel=9)
    base = datetime.now(timezone(timedelta(hours=9))).date()  # JST
    backup_path = f"db/backup/eiga-{base.strftime('%Y%m%d')}.db"
    fid, manifest = _upload_chunked(env, token, backup_path, gz)
    logger.info("backup_db: 已上传当天备份 %s (%d bytes, gzip, %d 块)",
                backup_path, len(gz), manifest["parts"])

    # 删旧备份：用 db_fileid 推出云存储前缀，按天构造 keep_days..+30 天前的
    # 备份路径，每天都连它所有块一起删（旧备份块数未知，_delete_chunked 里
    # 猜够 _MAX_GUESS_PARTS 个足够覆盖）。
    db_fid = _db_fileid(config)
    cloud_path = _cloud_db_path(config)
    if db_fid and db_fid.endswith(cloud_path):
        prefix = db_fid[: -len(cloud_path)]  # cloud://{env}.{bucket}/
        old_paths = [
            f"db/backup/eiga-{(base - timedelta(days=ago)).strftime('%Y%m%d')}.db"
            for ago in range(keep_days, keep_days + 31)
        ]
        _delete_chunked(env, token, prefix, old_paths)
        logger.info("backup_db: 已清理 >%d 天的旧备份（候选 %d 天）", keep_days, len(old_paths))
    return fid


def push_db(config: dict, db_path: Path = DB_PATH) -> str:
    """上传本地 eiga.db 到云存储，返回 file_id。

    大文件按 _CHUNK_SIZE 拆块分别上传，每块独立重试（见模块顶部注释），跨境
    带宽有限时比整块传输更抗抖动。manifest(.meta.json) 记录版本戳 + 块数 +
    每块 sha256，供 pull 端跳过未更新的库、按块校验并拼回原文件。
    """
    mp = wxcloud.mp_cfg(config)
    env = mp.get("cloud_env", "")
    if not env:
        raise RuntimeError("miniprogram.cloud_env 未配置")
    if not Path(db_path).exists():
        raise RuntimeError(f"本地 DB 不存在: {db_path}")
    token = wxcloud.get_access_token(config)
    cloud_path = _cloud_db_path(config)
    # 写入本次推送版本戳（随库上传 + 单独 meta 文件，供 pull 端先对比再决定是否下整库）
    pushed_at = repr(time.time())
    _set_run_state(db_path, _PUSHED_KEY, pushed_at)
    _checkpoint_wal(db_path)  # 把 WAL 合并进主库，避免漏掉最近提交
    # gzip 压缩再传：SQLite 压缩率高，几 MB 能压到几百 KB，避免 COS 因传太慢
    # 报 UserNetworkTooSlow（文件越小越快传完）。pull 端按 gzip 魔数自动解压。
    # compresslevel=9（原 6）：同样的一次性 CPU 换更小的传输体积，对偶尔跑一次
    # 的同步来说很划算。
    raw = Path(db_path).read_bytes()
    gz = gzip.compress(raw, compresslevel=9)

    # manifest 多存一个版本戳 pushed_at：pull 端先读它对比本地版本，没更新
    # 就不下载；下载完按 sha256 逐块校验，任何一块传输损坏都能立刻发现。
    fid, manifest = _upload_chunked(env, token, cloud_path, gz,
                                    extra_manifest={"pushed_at": pushed_at})
    n_parts = manifest["parts"]

    # 清理云端多余的旧尾块（比如库变小了、这次块数比上次少）。找不到 prefix
    # 或删除失败都不致命——顶多云存储里留几个没人再引用的孤儿块。
    if fid and fid.endswith(cloud_path):
        prefix = fid[: -len(cloud_path)]
        stale = [prefix + _part_path(cloud_path, i) for i in range(n_parts, n_parts + 20)]
        try:
            wxcloud.delete(env, token, stale)
        except Exception as exc:
            logger.debug("push_db: 清理旧尾块失败（忽略）: %s", exc)

    # 同一路径上传 file_id 稳定；首次拿到就回写 config 方便以后 pull。
    if fid and fid != _db_fileid(config):
        _save_db_fileid_to_config(fid)
    logger.info("push_db: %s → %s (%d → %d bytes, gzip, %d 块, v=%s)",
                db_path, cloud_path, len(raw), len(gz), n_parts, pushed_at)
    return fid


def _snapshot_manual_data(db_path: Path) -> dict:
    """覆盖本地库前，抓下本地「人工干预数据」：
      - douban_matches.manual=1（手动匹配）及其 douban_details
      - douban_skip_list（手动标「无豆瓣条目」的跳过名单）

    整库 pull 是文件级覆盖，会连本地刚做、还没 push 到云端的这些操作一起冲掉。
    这里先快照，pull 完再回灌（见 _restore_manual_data），让人工干预在任何
    同步时序下都不丢——你的流程「manual-set/skip-add 后直接跑 run_scraper」
    全靠这一步：run_scraper 开头的 pull 不会再把它们冲掉。
    本地库不存在 / 表还没建 → 返回空，照常覆盖。
    """
    snap = {"matches": [], "details": [], "skips": []}
    if not Path(db_path).exists():
        return snap
    try:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row

        def _safe(sql, params=()):
            try:
                return [dict(r) for r in conn.execute(sql, params).fetchall()]
            except Exception:
                return []  # 表还没建（旧库/首次）→ 当作空

        try:
            snap["matches"] = _safe(
                "SELECT * FROM douban_matches WHERE COALESCE(manual, 0) = 1")
            mids = [m["movie_id"] for m in snap["matches"]]
            if mids:
                ph = ",".join("?" for _ in mids)
                snap["details"] = _safe(
                    f"SELECT * FROM douban_details WHERE movie_id IN ({ph})", mids)
            snap["skips"] = _safe("SELECT * FROM douban_skip_list")
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("pull_db: 快照人工干预数据失败（忽略，照常覆盖）: %s", exc)
    return snap


def _restore_manual_data(db_path: Path, snap: dict) -> int:
    """pull 覆盖后，把本地人工干预数据回灌进新库（本地优先：无条件 INSERT OR REPLACE）。

    返回回灌的手动匹配条数（用于日志）。
    """
    matches = snap.get("matches") or []
    details = snap.get("details") or []
    skips = snap.get("skips") or []
    if not (matches or skips):
        return 0
    restored = 0
    skips_n = 0
    try:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row

        def _cols(table: str) -> set:
            return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}

        def _upsert(table: str, rows: list) -> int:
            if not rows:
                return 0
            try:
                valid = _cols(table)
            except Exception:
                return 0  # 目标库没这张表 → 跳过（不致命）
            if not valid:
                return 0
            n = 0
            for row in rows:
                keys = [k for k in row.keys() if k in valid]
                if not keys:
                    continue
                ph = ",".join("?" for _ in keys)
                conn.execute(
                    f"INSERT OR REPLACE INTO {table} ({','.join(keys)}) VALUES ({ph})",
                    [row[k] for k in keys],
                )
                n += 1
            return n

        try:
            restored = _upsert("douban_matches", matches)
            _upsert("douban_details", details)
            skips_n = _upsert("douban_skip_list", skips)
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        # 回灌失败不致命，但要醒目报警（人工数据仍在云端/下次 pull 还能重试）。
        logger.error("pull_db: 回灌人工干预数据失败！请检查: %s", exc)
        return 0
    if restored or skips_n:
        logger.info("pull_db: 已保留本地人工干预（手动匹配 %d 条、跳过名单 %d 条，本地优先）",
                    restored, skips_n)
    return restored


# 只在本地维护、云端 VM 不碰的表（TIFF 板块，见 pipeline/tiff.py）。整库 pull 会用云端
# （可能还没有这些表 / 是旧的）把它们冲掉——pull 前快照、pull 后整表回灌（本地优先）。
# 本地这几张表为空时不回灌，沿用云端版本。
_LOCAL_TABLES = ("tiff_films", "tiff_screenings")
# TIFF 作品外链的主库行（eiga 信息在 movies，豆瓣在 douban_*，与 step1/step2 共用）。
# 还没 push 到云端时 pull 也会冲掉——一并快照，pull 后 INSERT OR IGNORE 补回：
# 云端已有的行（VM 更新过的）优先，不覆盖。
_LINKED_TABLES = ("movies", "douban_matches", "douban_details", "douban_matches_history")


def _snapshot_local_tables(db_path: Path) -> dict:
    snap: dict = {}
    if not Path(db_path).exists():
        return snap
    try:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            for t in _LOCAL_TABLES:
                try:
                    ddl = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                                       (t,)).fetchone()
                    rows = [dict(r) for r in conn.execute(f"SELECT * FROM {t}")]
                except Exception:
                    continue  # 表不存在
                if ddl and rows:
                    snap[t] = {"ddl": ddl[0], "rows": rows}
            ids = []
            if "tiff_films" in snap:
                ids = sorted({r.get("movie_id") or r.get("eiga_movie_id")
                              for r in snap["tiff_films"]["rows"]} - {None, ""})
            for t in _LINKED_TABLES if ids else ():
                try:
                    ph = ",".join("?" * len(ids))
                    rows = [dict(r) for r in conn.execute(
                        f"SELECT * FROM {t} WHERE movie_id IN ({ph})", ids)]
                except Exception:
                    continue
                if rows:
                    snap[f"linked:{t}"] = {"rows": rows}
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("pull_db: 快照本地表失败（忽略）: %s", exc)
    return snap


def _restore_local_tables(db_path: Path, snap: dict) -> int:
    if not snap:
        return 0
    n = 0
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            for t, v in snap.items():
                if t.startswith("linked:"):
                    t = t[len("linked:"):]
                    try:
                        have = {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}
                    except Exception:
                        continue
                    cols = [c for c in v["rows"][0] if c in have]
                    if not cols:
                        continue
                    cur = conn.executemany(
                        f"INSERT OR IGNORE INTO {t} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                        [[r[c] for c in cols] for r in v["rows"]])
                    n += max(cur.rowcount, 0)
                    continue
                conn.execute(v["ddl"].replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1))
                conn.execute(f"DELETE FROM {t}")
                cols = list(v["rows"][0])
                conn.executemany(
                    f"INSERT OR REPLACE INTO {t} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                    [[r[c] for c in cols] for r in v["rows"]])
                n += len(v["rows"])
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.error("pull_db: 回灌本地表 %s 失败！请检查: %s", list(snap), exc)
        return 0
    logger.info("pull_db: 已保留本地 %s（%d 行）", "/".join(snap), n)
    return n


def pull_db(config: dict, db_path: Path = DB_PATH) -> bool:
    """从云存储下载 eiga.db 覆盖本地。云上还没有则返回 False（首次需先 init/push）。

    大文件按块下载（见 push_db / 模块顶部注释），单块失败只重试自己，跨境带宽
    有限时更抗抖动；拼回后按 manifest 的 sha256 逐块校验，任何一块对不上就整体
    判失败——返回 False、不覆盖本地（保留旧库，等下次重试），绝不用half传完
    的坏数据覆盖能用的本地库。manifest 读不到（旧库/云端还是没分块前传的）时
    退化为按 1 块处理，兼容旧数据，无需手动迁移。

    覆盖前会快照本地手动匹配 (manual=1)，覆盖后回灌，避免整库同步把本地刚做、
    尚未 push 的手动匹配冲掉（本地优先）。
    """
    mp = wxcloud.mp_cfg(config)
    env = mp.get("cloud_env", "")
    if not env:
        raise RuntimeError("miniprogram.cloud_env 未配置")
    fileid = _db_fileid(config)
    if not fileid:
        logger.warning("pull_db: 尚无 db_fileid（先在本地跑一次 push_db 播种云端），跳过下载")
        return False
    token = wxcloud.get_access_token(config)

    # 下载前先对比版本：读云端极小 meta（秒下），版本和本地一致说明云端没更新，
    # 跳过整库下载（省跨境流量/时间）。meta 读不到（旧库/首次）就回退按 1 块下载。
    manifest = None
    try:
        meta_bytes = wxcloud.download(env, token, fileid + ".meta.json")
        manifest = json.loads(meta_bytes)
        cloud_v = manifest.get("pushed_at")
        local_v = _get_run_state(db_path, _PUSHED_KEY)
        if cloud_v and local_v and str(cloud_v) == str(local_v):
            logger.info("pull_db: 云端未更新（版本一致 v=%s），跳过下载", cloud_v)
            return True
    except Exception as exc:
        logger.debug("pull_db: 读 meta 失败，按旧的单文件格式下载: %s", exc)

    n_parts = (manifest or {}).get("parts") or 1
    part_hashes = (manifest or {}).get("sha256") or []
    try:
        chunks = []
        for i in range(n_parts):
            part = wxcloud.download(env, token, _part_fileid(fileid, i))
            if i < len(part_hashes) and hashlib.sha256(part).hexdigest() != part_hashes[i]:
                raise RuntimeError(f"第 {i+1}/{n_parts} 块 sha256 校验不符（传输损坏）")
            chunks.append(part)
        content = b"".join(chunks)
    except Exception as exc:
        logger.warning("pull_db: 下载失败（可能云上还没有，或跨境网络抖动），跳过: %s", exc)
        return False
    # 按 gzip 魔数（1f 8b）自动解压；旧的未压缩文件（裸 sqlite）原样用，兼容过渡。
    if content[:2] == b"\x1f\x8b":
        content = gzip.decompress(content)
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    # 覆盖前快照本地人工干预数据，覆盖后回灌（见 _snapshot/_restore_manual_data）。
    manual_snap = _snapshot_manual_data(db_path)
    local_snap = _snapshot_local_tables(db_path)
    # 先写临时文件再原子替换，避免写一半损坏。
    with tempfile.NamedTemporaryFile(dir=str(Path(db_path).parent), delete=False) as tf:
        tmp = Path(tf.name)
        tf.write(content)
    shutil.move(str(tmp), str(db_path))
    _clear_wal_siblings(db_path)  # 清掉旧 -wal/-shm，防止覆盖后不一致
    logger.info("pull_db: 云存储 → %s (%d bytes)", db_path, len(content))
    _restore_manual_data(db_path, manual_snap)
    _restore_local_tables(db_path, local_snap)
    return True


# ── 日期戳 / 变化检测 ─────────────────────────────────────────────────────────

def _run_state_conn(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE IF NOT EXISTS run_state (key TEXT PRIMARY KEY, value TEXT)")
    return conn


def _set_run_state(db_path: Path, key: str, value: str) -> None:
    conn = _run_state_conn(db_path)
    conn.execute("INSERT OR REPLACE INTO run_state (key, value) VALUES (?, ?)", (key, value))
    conn.commit()
    conn.close()


def _get_run_state(db_path: Path, key: str) -> Optional[str]:
    if not Path(db_path).exists():
        return None
    conn = _run_state_conn(db_path)
    row = conn.execute("SELECT value FROM run_state WHERE key=?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else None


def set_cloud_stamp(date_str: str, db_path: Path = DB_PATH) -> None:
    """记录 cloud VM 当天成功跑完的日期戳（写进 DB 的 run_state，会随 push 同步）。"""
    _set_run_state(db_path, _STAMP_KEY, date_str)


def get_cloud_stamp(db_path: Path = DB_PATH) -> Optional[str]:
    """读取 cloud 成功日期戳；没有返回 None。"""
    if not Path(db_path).exists():
        return None
    conn = _run_state_conn(db_path)
    row = conn.execute("SELECT value FROM run_state WHERE key=?", (_STAMP_KEY,)).fetchone()
    conn.close()
    return row["value"] if row else None


def db_fingerprint(db_path: Path = DB_PATH) -> str:
    """主库文件内容的 sha256（先 checkpoint 把 WAL 合并进主库）。用于判断是否有变化。"""
    if not Path(db_path).exists():
        return ""
    _checkpoint_wal(db_path)
    h = hashlib.sha256()
    with open(db_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()
