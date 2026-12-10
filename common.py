"""danbooru-wiki-lite 共通部品。正規化は構築・検索・resolve で必ずここを通す。"""
import os, re, sys, urllib.parse

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

SCHEMA_VERSION = 1


def normalize(name):
    """タグ名の正規化: 小文字化し、空白の並びを _ に寄せる。"""
    if name is None:
        return ""
    return re.sub(r"\s+", "_", str(name).strip().lower())


def now_iso():
    from datetime import datetime, timedelta, timezone
    jst = timezone(timedelta(hours=9))
    return datetime.now(jst).isoformat(timespec="seconds")


def ro_uri(path):
    """SQLite の読み取り専用 URI。# や ? を含むパスでも mode=ro が外れないよう符号化する。"""
    return "file:" + urllib.parse.quote(os.path.abspath(path)) + "?mode=ro"


def acquire_lock(data_dir):
    """fetch/build の多重起動を防ぐ排他ロック。戻り値を保持している間だけ有効。"""
    fh = open(os.path.join(data_dir, "danbooru.lock"), "w")
    try:
        if sys.platform == "win32":
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        print("別の fetch/build が実行中です（ロック取得失敗）", file=sys.stderr)
        sys.exit(1)
    return fh
