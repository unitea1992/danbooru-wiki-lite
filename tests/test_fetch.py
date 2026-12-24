#!/usr/bin/env python3
"""fetch.py のテスト。Danbooru には接続せず、ループバックの擬似サーバーと
関数の差し替えだけで確かめる。

実行: python3 tests/test_fetch.py
"""
import contextlib, email.utils, http.server, io, os, socket, sys, tempfile, threading
import urllib.error
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import common, fetch  # noqa: E402


class Patch:
    """モジュール属性を一時的に差し替える。"""
    def __init__(self, obj, name, value):
        self.obj, self.name, self.value = obj, name, value

    def __enter__(self):
        self.old = getattr(self.obj, self.name)
        setattr(self.obj, self.name, self.value)
        return self.value

    def __exit__(self, *exc):
        setattr(self.obj, self.name, self.old)


def refetch_param(started):
    calls = []

    def fake_numbered(path, params, ua, max_pages=None):
        calls.append((path, dict(params)))
        return iter(())

    with Patch(fetch, "numbered", fake_numbered), \
            Patch(fetch, "now_iso", lambda: started):
        fetch.fetch_wiki("ua")
    assert len(calls) == 2, calls
    assert "search[updated_at]" not in calls[0][1], calls[0]
    return calls[1][1]["search[updated_at]"]


def check_refetch_window():
    """M-1: 取り直しの窓が、Danbooru の新旧どちらの日付解釈でも収集開始より前から始まる。"""
    assert refetch_param("2026-12-10T03:00:00+09:00") == ">=2026-12-09"

    # Danbooru は日付を米東部 0:00 として読む。`>=日付` は新旧とも「その日 0:00 以上」。
    # 東部標準時（UTC-5）の 0:00 は夏時間の 0:00 より遅いので、こちらで確かめれば両方を満たす。
    for day in ("2026-03-08", "2026-07-01", "2026-11-01", "2026-12-10"):
        for hour in range(24):
            started = f"{day}T{hour:02d}:00:00+09:00"
            param = refetch_param(started)
            assert param.startswith(">=") and not param.startswith(">=>"), param
            eastern_midnight = datetime.fromisoformat(param[2:] + "T00:00:00-05:00")
            assert eastern_midnight <= datetime.fromisoformat(started), (started, param)


def check_refetch_overrides_by_id():
    """M-1: 窓を広げたので本収集と取り直しは毎回重なる。同じ id は1行にまとまり、取り直し側が残る。"""
    def fake_numbered(path, params, ua, max_pages=None):
        if "search[updated_at]" in params:
            yield [{"id": 2, "title": "b", "rev": "new"}]
        else:
            yield [{"id": 2, "title": "b", "rev": "old"}, {"id": 1, "title": "a", "rev": "old"}]

    with Patch(fetch, "numbered", fake_numbered), \
            Patch(fetch, "now_iso", lambda: "2026-12-10T03:00:00+09:00"), \
            contextlib.redirect_stdout(io.StringIO()):
        rows, started = fetch.fetch_wiki("ua")
    assert started == "2026-12-10T03:00:00+09:00"
    assert rows == [{"id": 1, "title": "a", "rev": "old"},
                    {"id": 2, "title": "b", "rev": "new"}], rows


def check_retry_after_parsing():
    """L-2: Retry-After は秒数と HTTP 日付を読み、読めなければ既定の待ち時間にする。"""
    parse = fetch.retry_after_seconds
    assert parse(None, 2.0) == 2.0
    assert parse("", 2.0) == 2.0
    assert parse("120", 2.0) == 120.0
    assert parse("-5", 2.0) == 0.0
    assert parse("99999", 2.0) == fetch.MAX_RETRY_AFTER
    assert parse("nan", 2.0) == 2.0
    assert parse("inf", 2.0) == 2.0
    assert parse("soon", 2.0) == 2.0
    assert parse("Wed, 21 Oct 2015 07:28:00 GMT", 2.0) == 0.0
    assert parse("Wed, 21 Oct 2015 07:28:00 -0000", 2.0) == 0.0
    future = email.utils.format_datetime(
        datetime.now(timezone.utc) + timedelta(seconds=60), usegmt=True)
    assert 50 <= parse(future, 2.0) <= 60, parse(future, 2.0)
    far = email.utils.format_datetime(
        datetime.now(timezone.utc) + timedelta(days=1), usegmt=True)
    assert parse(far, 2.0) == fetch.MAX_RETRY_AFTER


class FlakyHandler(http.server.BaseHTTPRequestHandler):
    """パスごとに、最初の fail_times 回だけ壊れた応答を返し、その後は JSON を返す。"""
    hits = {}
    retry_after = {}
    lock = threading.Lock()

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        mode = self.path.split("?")[0].strip("/")
        with self.lock:
            n = self.hits[mode] = self.hits.get(mode, 0) + 1
        broken = mode.startswith("always_") or (mode != "notfound" and n == 1)
        if mode == "notfound":
            self.send_error(404)
        elif not broken:
            body = b'[{"id": 1}]'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif mode.startswith("retry_after_"):
            self.send_response(429)
            self.send_header("Retry-After", self.retry_after[mode])
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif mode.endswith("disconnect"):
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
        elif mode == "html":
            body = b"<html>challenge</html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif mode == "partial":
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b'[{"id": 1')
            self.wfile.flush()
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)


def check_retries():
    """L-2: 接続断・不完全な応答・HTML 応答・日付形式の Retry-After で落ちずに再試行する。"""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FlakyHandler)
    FlakyHandler.retry_after = {
        "retry_after_date_future": email.utils.format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=30), usegmt=True),
        "retry_after_date_past": "Wed, 21 Oct 2015 07:28:00 GMT",
        "retry_after_garbage": "soon",
    }
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    sleeps = []
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        with Patch(fetch, "BASE", base), Patch(fetch.time, "sleep", sleeps.append):
            for mode in ("disconnect", "partial", "html", "retry_after_date_future",
                         "retry_after_date_past", "retry_after_garbage"):
                sleeps.clear()
                assert fetch.fetch_json("/" + mode, {}, "ua", retries=2) == [{"id": 1}], mode
                assert FlakyHandler.hits[mode] == 2, (mode, FlakyHandler.hits[mode])
                assert len(sleeps) == 1, (mode, sleeps)
                if mode == "retry_after_date_future":
                    assert 20 <= sleeps[0] <= 30, sleeps
                elif mode == "retry_after_date_past":
                    assert sleeps[0] == 0.0, sleeps
                else:
                    assert sleeps[0] == 2.0, (mode, sleeps)

            sleeps.clear()
            try:
                fetch.fetch_json("/notfound", {}, "ua", retries=2)
            except urllib.error.HTTPError as e:
                assert e.code == 404
            else:
                raise AssertionError("404 は例外になるはず")
            assert FlakyHandler.hits["notfound"] == 1 and sleeps == [], sleeps

            sleeps.clear()
            try:
                fetch.fetch_json("/always_disconnect", {}, "ua", retries=2)
            except OSError:
                pass
            else:
                raise AssertionError("回復しない接続断は再試行の後に例外になるはず")
            assert FlakyHandler.hits["always_disconnect"] == 3, FlakyHandler.hits
            assert sleeps == [2.0, 4.0], sleeps
    finally:
        srv.shutdown()
        srv.server_close()


class Reached(Exception):
    pass


def check_fetch_lock():
    """L-3: build などがロックを持っている間、fetch.py はネットワークに出る前に終了する。"""
    tmp = tempfile.mkdtemp()

    def must_not_fetch(*args, **kwargs):
        raise Reached()

    with Patch(fetch, "fetch_wiki", must_not_fetch), \
            Patch(sys, "argv", ["fetch.py", "--data-dir", tmp]):
        held = common.acquire_lock(tmp)
        stderr = io.StringIO()
        try:
            with contextlib.redirect_stderr(stderr):
                fetch.main()
        except SystemExit as e:
            assert e.code == 1, e.code
        else:
            raise AssertionError("ロック中は終了するはず")
        finally:
            held.close()
        assert "別の fetch/build が実行中です" in stderr.getvalue(), stderr.getvalue()
        try:
            fetch.main()
        except Reached:
            pass
        else:
            raise AssertionError("ロック解放後は取得処理へ進むはず")
    assert not [f for f in os.listdir(tmp) if f.endswith(".building")]


def check_fetch_tags_filter():
    """tags 取得は正本仕様どおり search[post_count]=>1 と ID カーソルを使う。"""
    calls = []
    pages = [
        [{"id": 20, "name": "b", "post_count": 10}, {"id": 10, "name": "a", "post_count": 5}],
        [{"id": 5, "name": "a", "post_count": 6}],
        [],
    ]

    def fake_fetch_json(path, params, ua, retries=5):
        calls.append((path, dict(params)))
        return pages[len(calls) - 1]

    with Patch(fetch, "fetch_json", fake_fetch_json), \
            Patch(fetch.time, "sleep", lambda _s: None), \
            contextlib.redirect_stdout(io.StringIO()):
        rows = fetch.fetch_tags("ua")
    assert all(path == "/tags.json" for path, _ in calls), calls
    assert all(p["search[post_count]"] == ">1" for _, p in calls), calls
    assert "page" not in calls[0][1], calls[0]
    assert calls[1][1]["page"] == "b10", calls[1]
    assert calls[2][1]["page"] == "b5", calls[2]
    assert rows == [{"id": 5, "name": "a", "post_count": 6},
                    {"id": 20, "name": "b", "post_count": 10}], rows


def main():
    check_refetch_window()
    check_refetch_overrides_by_id()
    check_fetch_tags_filter()
    check_retry_after_parsing()
    check_retries()
    check_fetch_lock()
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
