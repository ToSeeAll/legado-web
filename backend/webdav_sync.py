"""WebDAV backup + progress sync with the mobile legado app.

Mirrors io.legado.app.help.AppWebDav / Backup / Restore so the web port and a
phone running legado can share the same WebDAV folder as peers:

- Full backup: a zip named ``backup{yyyy-MM-dd}-{deviceName}.zip`` at the
  WebDAV root, containing the same 20 JSON/XML files legado writes.
- Per-book progress: ``bookProgress/{name}_{author}.json``, synced on every
  ``saveBookProgress`` call (when enabled).
- Restore: download a named backup zip, unzip, decode the files we have
  schemas for, and store the rest verbatim in ``backup_raw_files`` so the next
  backup round-trips them unchanged.

The progress comparison algorithm matches AppWebDav.downloadAllBookProgress
exactly: pull only when ``remote.lastModify > book.syncTime`` AND the remote
position is ahead (``durChapterIndex`` greater, or equal with greater
``durChapterPos``); otherwise leave the local copy alone.
"""

import json
import os
import re
import shutil
import sys
import tempfile
import time
import zipfile
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import List, Optional

from models import (
    Book, BookProgress, BookSource, RssSource, ReplaceRule,
    Bookmark, BookGroup, ReadRecord, SearchKeyword, _asdict,
)
from database import (
    BookDao, BookSourceDao, RssSourceDao, ReplaceRuleDao,
    BookmarkDao, BookGroupDao, ReadRecordDao, SearchKeywordDao,
    RawFileDao, WebDavConfigDao,
)


# ---------------------------------------------------------------------------
# File-name conventions — match legado UrlUtil.replaceReservedChar + normalizeFileName.
# The sample backup "修仙界第一混乱_.json" (author empty → trailing _) confirms the
# format: f"{name}_{author}" with reserved chars replaced by "_", then ".json".
# ---------------------------------------------------------------------------

_RESERVED_RE = re.compile(r'[\\/:*?"<>|]')


def progress_file_name(name: str, author: str) -> str:
    base = _RESERVED_RE.sub("_", f"{name}_{author}")
    return base + ".json"


# Backup zip members that the web port does NOT schema-decode. These are stored
# verbatim in backup_raw_files and written back as-is on the next backup.
# (rssStar / sourceSub / txtTocRule / httpTTS / keyboardAssists / dictRule /
#  servers / readConfig / shareReadConfig / themeConfig / bookCover /
#  config.xml / directLinkUpload). readConfig.json here is legado's mobile
#  readConfig (array of config sets) — distinct from the web port's own
#  /getReadConfig (stored in read_config table under key='web').
RAW_BACKUP_FILES = [
    "rssStar.json", "sourceSub.json", "txtTocRule.json", "httpTTS.json",
    "keyboardAssists.json", "dictRule.json", "servers.json",
    "readConfig.json", "shareReadConfig.json", "themeConfig.json",
    "bookCover.json", "config.xml", "directLinkUpload.json",
]

# Files the web port schemas into tables. Order matters for restore (books
# before chapters etc. is handled by their own DAOs).
SCHEMA_BACKUP_FILES = {
    "bookshelf.json": "books",
    "bookmark.json": "bookmarks",
    "bookGroup.json": "book_groups",
    "bookSource.json": "book_sources",
    "rssSources.json": "rss_sources",
    "replaceRule.json": "replace_rules",
    "readRecord.json": "read_records",
    "searchHistory.json": "search_keywords",
}


class WebDavError(Exception):
    """Raised for WebDAV errors that should surface to the API caller."""


# ---------------------------------------------------------------------------
# Client wrapper
# ---------------------------------------------------------------------------

def _make_client(url: str, account: str, password: str):
    """Construct a webdav3.client.Client.

    webdavclient3 is imported lazily so the server still boots if the dep is
    absent (the WebDAV feature just becomes unavailable).
    """
    try:
        from webdav3.client import Client
    except ImportError as e:
        raise WebDavError(
            "webdavclient3 未安装，请检查 requirements.txt 是否执行了 pip install"
        ) from e
    # webdav3 wants hostname without trailing slash; root is the sub-path.
    url = url.rstrip("/")
    options = {
        "webdav_hostname": url,
        "webdav_login": account,
        "webdav_password": password,
        "disable_check": True,  # some servers don't support HEAD
    }
    return Client(options)


def _config_from_dict(cfg: dict) -> dict:
    """Normalize a config dict (from WebDavConfigDao.get_all or API body)."""
    return {
        "url": (cfg.get("url") or "").strip(),
        "account": (cfg.get("account") or "").strip(),
        "password": cfg.get("password") or "",
        "dir": (cfg.get("dir") or "").strip().strip("/"),
        "deviceName": (cfg.get("deviceName") or "legado-web").strip() or "legado-web",
        "syncBookProgress": str(cfg.get("syncBookProgress", "1")),
        "enabled": str(cfg.get("enabled", "0")),
        "lastBackupTime": str(cfg.get("lastBackupTime", "0")),
    }


def _root_path(cfg: dict) -> str:
    """WebDAV root path relative to hostname (e.g. 'dav/legado/' or 'legado/')."""
    parts = []
    if cfg["dir"]:
        parts.append(cfg["dir"])
    parts.append("")  # trailing slash
    return "/".join(parts)


class WebDavSync:
    """High-level WebDAV sync operations against a configured server."""

    def __init__(self, cfg: dict):
        self.cfg = _config_from_dict(cfg)
        if not self.cfg["url"] or not self.cfg["account"] or not self.cfg["password"]:
            raise WebDavError("WebDAV url/account/password 未配置")
        self._client = _make_client(
            self.cfg["url"], self.cfg["account"], self.cfg["password"],
        )

    # ---- path helpers ----

    def _abs(self, *parts: str) -> str:
        """Join parts under the configured root, returning a WebDAV path."""
        segs = []
        if self.cfg["dir"]:
            segs.append(self.cfg["dir"])
        segs.extend(p.strip("/") for p in parts if p)
        return "/".join(segs)

    @property
    def _root(self) -> str:
        return self._abs()

    @property
    def _book_progress_dir(self) -> str:
        return self._abs("bookProgress")

    # ---- connection ----

    def test(self) -> bool:
        """Return True if the WebDAV root is reachable and credentials work.

        Tries ``list(root)``; if the root doesn't exist yet (fresh config),
        creates it via ``mkdir`` and retries. Any other error (auth, network)
        surfaces as a WebDavError.
        """
        try:
            self._client.list(self._root)
            return True
        except Exception:
            # Root may not exist yet on a brand-new WebDAV folder. Try to
            # create it (mkdir is idempotent) and retry once.
            try:
                self._client.mkdir(self._root)
                self._client.list(self._root)
                return True
            except Exception as e:
                raise WebDavError(f"连接失败: {e}")

    def ensure_dirs(self) -> None:
        """Create root + bookProgress + books + background if missing.

        Mirrors AppWebDav.upConfig which mkdirs the four canonical directories
        on every config save. mkdir raises if the dir already exists; we swallow
        that since existence is the desired end state.
        """
        for sub in ["", "bookProgress", "books", "background"]:
            path = self._abs(sub) if sub else self._root
            try:
                self._client.mkdir(path)
            except Exception:
                pass

    # ---- full backup / restore ----

    def list_backups(self) -> List[dict]:
        """List remote ``backup*.zip`` files at root, newest first."""
        try:
            entries = self._client.list(self._root, get_info=True)
        except Exception as e:
            raise WebDavError(f"列出备份失败: {e}")
        out = []
        for entry in entries:
            # webdav3 list(get_info=True) returns dicts with keys:
            # created/name/size/modified/etag/content_type/isdir/path.
            if entry.get("isdir"):
                continue  # skip subdirectories
            name = entry.get("name") or entry.get("path", "").rstrip("/").split("/")[-1]
            if not name or not name.startswith("backup") or not name.endswith(".zip"):
                continue
            out.append({
                "name": name,
                "size": int(entry.get("size", 0) or 0),
                "modified": entry.get("modified", ""),
                "modified_ms": _parse_modified_ms(entry.get("modified", "")),
            })
        out.sort(key=lambda x: x.get("modified_ms", 0), reverse=True)
        return out

    def upload_backup(self, device_name: Optional[str] = None) -> str:
        """Build a backup zip locally and upload it. Returns the zip name."""
        device = (device_name or self.cfg["deviceName"] or "legado-web").strip()
        # Sanitize device name for filename (legado uses normalizeFileName).
        device = _RESERVED_RE.sub("_", device)
        date_str = datetime.now().strftime("%Y-%m-%d")
        zip_name = f"backup{date_str}-{device}.zip"

        tmp_dir = tempfile.mkdtemp(prefix="legado-backup-")
        try:
            self._write_backup_files(tmp_dir)
            zip_path = os.path.join(tmp_dir, zip_name)
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for fn in sorted(os.listdir(tmp_dir)):
                    if fn == zip_name:
                        continue
                    zf.write(os.path.join(tmp_dir, fn), fn)
            remote_path = self._abs(zip_name)
            self._client.upload_sync(
                remote_path=remote_path, local_path=zip_path,
            )
            WebDavConfigDao.set("lastBackupTime", str(int(time.time() * 1000)))
            return zip_name
        except Exception as e:
            raise WebDavError(f"上传备份失败: {e}")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def download_backup(self, name: str) -> str:
        """Download a named backup zip, extract, return the extracted dir path.

        Caller is responsible for ``shutil.rmtree`` of the returned path.
        """
        tmp_dir = tempfile.mkdtemp(prefix="legado-restore-")
        zip_path = os.path.join(tmp_dir, name + ".zip")
        try:
            self._client.download_sync(
                remote_path=self._abs(name), local_path=zip_path,
            )
        except Exception as e:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise WebDavError(f"下载备份失败: {e}")
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(tmp_dir)
        except Exception as e:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise WebDavError(f"解压备份失败: {e}")
        os.unlink(zip_path)
        return tmp_dir

    # ---- per-book progress ----

    def upload_progress(self, book: Book) -> None:
        """Upload a single book's progress as bookProgress/{name}_{author}.json."""
        progress = BookProgress(
            name=book.name, author=book.author,
            durChapterIndex=book.durChapterIndex,
            durChapterPos=book.durChapterPos,
            durChapterTime=book.durChapterTime,
            durChapterTitle=book.durChapterTitle,
        )
        payload = json.dumps(_asdict(progress), ensure_ascii=False).encode("utf-8")
        remote = self._abs("bookProgress", progress_file_name(book.name, book.author))
        try:
            self._client.upload_to(buff=payload, remote_path=remote)
        except Exception as e:
            # Match legado: log + swallow so the main save flow isn't broken.
            sys.stderr.write(f"[webdav] upload_progress failed: {e}\n")

    def download_all_progress(self) -> int:
        """Pull remote progress for every local book that's behind.

        Returns the number of books updated. Algorithm matches
        AppWebDav.downloadAllBookProgress: skip when remote.lastModify <=
        book.syncTime, and only overwrite when the remote position is ahead.
        """
        try:
            entries = self._client.list(self._book_progress_dir, get_info=True)
        except Exception as e:
            raise WebDavError(f"列出阅读进度失败: {e}")
        remote_map = {}
        for entry in entries:
            if entry.get("isdir"):
                continue
            name = entry.get("name") or entry.get("path", "").rstrip("/").split("/")[-1]
            if not name or not name.endswith(".json"):
                continue
            remote_map[name] = {
                "modified_ms": _parse_modified_ms(entry.get("modified", "")),
            }

        updated = 0
        now_ms = int(time.time() * 1000)
        for book in BookDao.all():
            fname = progress_file_name(book.name, book.author)
            info = remote_map.get(fname)
            if not info:
                continue
            if info["modified_ms"] and info["modified_ms"] <= book.syncTime:
                continue  # local is newer or equal
            remote_progress = self._fetch_progress(fname)
            if not remote_progress:
                continue
            if (remote_progress.durChapterIndex > book.durChapterIndex
                    or (remote_progress.durChapterIndex == book.durChapterIndex
                        and remote_progress.durChapterPos > book.durChapterPos)):
                book.durChapterIndex = remote_progress.durChapterIndex
                book.durChapterPos = remote_progress.durChapterPos
                book.durChapterTitle = remote_progress.durChapterTitle
                book.durChapterTime = remote_progress.durChapterTime
                book.syncTime = now_ms
                BookDao.update(book)
                updated += 1
        return updated

    def _fetch_progress(self, fname: str) -> Optional[BookProgress]:
        """Download a single bookProgress JSON file and parse it."""
        remote = self._abs("bookProgress", fname)
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        tmp.close()
        try:
            self._client.download_sync(remote_path=remote, local_path=tmp.name)
            with open(tmp.name, "r", encoding="utf-8") as f:
                data = json.load(f)
            return BookProgress(
                name=data.get("name", ""),
                author=data.get("author", ""),
                durChapterIndex=int(data.get("durChapterIndex", 0)),
                durChapterPos=int(data.get("durChapterPos", 0)),
                durChapterTime=int(data.get("durChapterTime", 0)),
                durChapterTitle=data.get("durChapterTitle"),
            )
        except Exception as e:
            sys.stderr.write(f"[webdav] fetch_progress {fname} failed: {e}\n")
            return None
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass

    # ---- backup file writers / restore parsers ----

    def _write_backup_files(self, dir_path: str) -> None:
        """Write all backup files into dir_path (schema-decoded + raw)."""
        # Schema-decoded files.
        _write_json_list(os.path.join(dir_path, "bookshelf.json"),
                         [asdict_public(b) for b in BookDao.all()])
        _write_json_list(os.path.join(dir_path, "bookmark.json"),
                         [asdict_public(b) for b in BookmarkDao.all()])
        _write_json_list(os.path.join(dir_path, "bookGroup.json"),
                         [asdict_public(b) for b in BookGroupDao.all()])
        _write_json_list(os.path.join(dir_path, "bookSource.json"),
                         [asdict_public(s) for s in BookSourceDao.all()])
        _write_json_list(os.path.join(dir_path, "rssSources.json"),
                         [asdict_public(r) for r in RssSourceDao.all()])
        _write_json_list(os.path.join(dir_path, "replaceRule.json"),
                         [asdict_public(r) for r in ReplaceRuleDao.all()])
        _write_json_list(os.path.join(dir_path, "readRecord.json"),
                         [asdict_public(r) for r in ReadRecordDao.all()])
        _write_json_list(os.path.join(dir_path, "searchHistory.json"),
                         [asdict_public(k) for k in SearchKeywordDao.all()])

        # Raw round-trip files: write what we have stored, skip missing.
        for name in RAW_BACKUP_FILES:
            content = RawFileDao.get(name)
            if content is None:
                continue
            with open(os.path.join(dir_path, name), "w", encoding="utf-8") as f:
                f.write(content)


def restore_from_dir(dir_path: str, this_device_id: str) -> dict:
    """Restore a backup directory into the DB. Returns a summary dict.

    Mirrors Restore.kt.restore(): decode files we have schemas for, store the
    rest verbatim in backup_raw_files. readRecord uses legado's per-device
    merge (non-local → insert; local → max(readTime)).
    """
    summary = {}

    # Schema-decoded entities.
    summary["books"] = _restore_books(dir_path)
    summary["bookmarks"] = _restore_list(
        dir_path, "bookmark.json", BookmarkDao, Bookmark,
    )
    summary["bookGroups"] = _restore_list(
        dir_path, "bookGroup.json", BookGroupDao, BookGroup,
    )
    summary["bookSources"] = _restore_list(
        dir_path, "bookSource.json", BookSourceDao, BookSource,
        _coerce=_source_from_dict,
    )
    summary["rssSources"] = _restore_list(
        dir_path, "rssSources.json", RssSourceDao, RssSource,
        _coerce=_rss_from_dict,
    )
    summary["replaceRules"] = _restore_list(
        dir_path, "replaceRule.json", ReplaceRuleDao, ReplaceRule,
    )
    summary["searchHistory"] = _restore_list(
        dir_path, "searchHistory.json", SearchKeywordDao, SearchKeyword,
    )
    summary["readRecords"] = _restore_read_records(dir_path, this_device_id)

    # Raw files: store verbatim for lossless round-trip.
    raw_count = 0
    for name in RAW_BACKUP_FILES:
        fp = os.path.join(dir_path, name)
        if os.path.isfile(fp):
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    RawFileDao.upsert(name, f.read())
                raw_count += 1
            except Exception as e:
                sys.stderr.write(f"[webdav] restore raw {name} failed: {e}\n")
    summary["rawFiles"] = raw_count
    return summary


# ---------------------------------------------------------------------------
# Restore helpers
# ---------------------------------------------------------------------------

def _restore_books(dir_path: str) -> int:
    fp = os.path.join(dir_path, "bookshelf.json")
    if not os.path.isfile(fp):
        return 0
    try:
        with open(fp, "r", encoding="utf-8") as f:
            arr = json.load(f)
    except Exception as e:
        sys.stderr.write(f"[webdav] restore bookshelf.json failed: {e}\n")
        return 0
    if not isinstance(arr, list):
        return 0
    valid = {fld for fld in Book.__dataclass_fields__}
    count = 0
    for d in arr:
        if not isinstance(d, dict):
            continue
        book = Book(**{k: v for k, v in d.items() if k in valid})
        BookDao.insert(book)
        count += 1
    return count


def _restore_list(dir_path: str, file_name: str, dao, cls, _coerce=None) -> int:
    fp = os.path.join(dir_path, file_name)
    if not os.path.isfile(fp):
        return 0
    try:
        with open(fp, "r", encoding="utf-8") as f:
            arr = json.load(f)
    except Exception as e:
        sys.stderr.write(f"[webdav] restore {file_name} failed: {e}\n")
        return 0
    if not isinstance(arr, list):
        return 0
    items = []
    for d in arr:
        if not isinstance(d, dict):
            continue
        if _coerce:
            items.append(_coerce(d))
        else:
            valid = {fld for fld in cls.__dataclass_fields__}
            items.append(cls(**{k: v for k, v in d.items() if k in valid}))
    dao.replace_all(items)
    return len(items)


def _restore_read_records(dir_path: str, this_device_id: str) -> int:
    """Merge readRecord.json with legado's per-device semantics.

    Non-local records are inserted as-is; local-device records take the max
    of existing and incoming readTime (so reading on multiple devices doesn't
    lose time).
    """
    fp = os.path.join(dir_path, "readRecord.json")
    if not os.path.isfile(fp):
        return 0
    try:
        with open(fp, "r", encoding="utf-8") as f:
            arr = json.load(f)
    except Exception as e:
        sys.stderr.write(f"[webdav] restore readRecord.json failed: {e}\n")
        return 0
    if not isinstance(arr, list):
        return 0
    count = 0
    for d in arr:
        if not isinstance(d, dict):
            continue
        rec = ReadRecord(
            bookName=d.get("bookName", ""),
            readTime=int(d.get("readTime", 0)),
            lastRead=int(d.get("lastRead", 0)),
            deviceId=d.get("deviceId", ""),
        )
        if not rec.bookName:
            continue
        if rec.deviceId != this_device_id:
            ReadRecordDao.insert(rec)
        else:
            existing = ReadRecordDao.get(rec.bookName, rec.deviceId)
            if existing is None or existing.readTime < rec.readTime:
                ReadRecordDao.insert(rec)
        count += 1
    return count


def _source_from_dict(d: dict) -> BookSource:
    valid = {f for f in BookSource.__dataclass_fields__}
    return BookSource(**{k: v for k, v in d.items() if k in valid})


def _rss_from_dict(d: dict) -> RssSource:
    valid = {f for f in RssSource.__dataclass_fields__}
    return RssSource(**{k: v for k, v in d.items() if k in valid})


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def asdict_public(obj) -> dict:
    """dataclasses.asdict but using models._asdict so nested dataclasses serialize."""
    return _asdict(obj)


def _write_json_list(path: str, items: list) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, default=str)


def _parse_modified_ms(s: str) -> int:
    """Parse an RFC2822 / ISO8601 modified timestamp to epoch ms."""
    if not s:
        return 0
    try:
        # webdav3 returns RFC2822 (e.g. "Mon, 28 Jul 2025 03:15:22 GMT")
        dt = parsedate_to_datetime(s)
        return int(dt.timestamp() * 1000)
    except Exception:
        pass
    try:
        # Fallback: ISO8601 with timezone
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0
