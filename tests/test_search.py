#!/usr/bin/env python3
"""ネットワークなしで動くテスト。架空のタグ/Wiki で小さな DB を作り、
検索の順序・JSON の形・エラーコードを確かめる（DESIGN 第5.2節）。

実行: python3 tests/test_search.py
"""
import contextlib, io, json, os, shutil, sqlite3, stat, subprocess, sys, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import build, common, search  # noqa: E402

WIKI = [
    {"id": 1, "title": "maid", "body": "A maid is a domestic worker.\n\nh4. See also\n\n* [[maid_uniform]]\n* [[apron]]\n\nh4. Posts\n\npost listing here",
     "other_names": ["メイド", "メイドさん"], "is_deleted": False, "updated_at": "2026-01-01T00:00:00Z"},
    {"id": 2, "title": "maid_uniform", "body": "The uniform worn by a maid.",
     "other_names": ["メイド服"], "is_deleted": False, "updated_at": "2026-01-01T00:00:00Z"},
    {"id": 3, "title": "silver_hair", "body": "Hair that is silver in color. See [[grey_hair]].",
     "other_names": ["銀髪"], "is_deleted": False, "updated_at": "2026-01-01T00:00:00Z"},
    {"id": 4, "title": "empty_page", "body": "", "other_names": [],
     "is_deleted": False, "updated_at": "2026-01-01T00:00:00Z"},
]
TAGS = [
    {"id": 1, "name": "maid", "category": 0, "post_count": 50000, "is_deprecated": False},
    {"id": 2, "name": "maid_uniform", "category": 0, "post_count": 30000, "is_deprecated": False},
    {"id": 3, "name": "silver_hair", "category": 0, "post_count": 20000, "is_deprecated": False},
    {"id": 4, "name": "grey_hair", "category": 0, "post_count": 25000, "is_deprecated": False},
    {"id": 5, "name": "old_tag", "category": 0, "post_count": 3, "is_deprecated": True},
]
ALIASES = [{"antecedent_name": "grey_hair", "consequent_name": "silver_hair", "status": "active"}]
IMPLICATIONS = [{"antecedent_name": "maid_uniform", "consequent_name": "maid", "status": "active"},
                {"antecedent_name": "maid", "consequent_name": "apron", "status": "active"}]


# 監査の回帰テスト用: 削除済みページは検索の各経路に単独で届くよう語を分けている。
#   deletedalias（別名の完全一致）/ deletedpre（別名の前方一致）/ deleted_pa（題名の前方一致）
#   zzdeletedword（本文 FTS）/ 済みペ（日本語の部分一致）
AUDIT_WIKI = WIKI + [
    {"id": 10, "title": "deleted_page", "body": "zzdeletedword appears only here.",
     "other_names": ["deletedalias", "deletedprefixname", "削除済みページ"],
     "is_deleted": True, "updated_at": "2026-01-01T00:00:00Z"},
    {"id": 11, "title": "many_links",
     "body": "Intro. " + " ".join(f"[[link_{i}]]" for i in range(3000)),
     "other_names": [], "is_deleted": False, "updated_at": "2026-01-01T00:00:00Z"},
]
AUDIT_IMPLICATIONS = IMPLICATIONS + [
    {"antecedent_name": "hub", "consequent_name": f"implied_tag_{i}", "status": "active"}
    for i in range(2500)] + [
    {"antecedent_name": f"specific_tag_{i}", "consequent_name": "hub", "status": "active"}
    for i in range(2500)]


def run(args, cwd, env_extra=None):
    env = {**os.environ, **(env_extra or {})}
    return subprocess.run([sys.executable] + args, cwd=cwd, env=env,
                          capture_output=True, text=True)


def raw_request(db, payload, cwd=ROOT):
    return run([os.path.join(ROOT, "search.py"), "--request-json", json.dumps(payload)],
               cwd=cwd, env_extra={"DANBOORU_DB": db})


def request(db, payload, cwd=ROOT):
    p = raw_request(db, payload, cwd)
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    return json.loads(p.stdout)


def bad_request(db, payload, cwd=ROOT):
    p = raw_request(db, payload, cwd)
    assert p.returncode == 2, (payload, p.returncode, p.stdout, p.stderr)
    env = json.loads(p.stdout)
    assert env["error"]["code"] == "bad-request", (payload, env)
    return env


def write_inputs(data, wiki, tags, aliases, implications):
    os.makedirs(data, exist_ok=True)
    for name, rows in (("wiki_pages", wiki), ("tags", tags),
                       ("tag_aliases", aliases), ("tag_implications", implications)):
        with open(os.path.join(data, name + ".jsonl"), "w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def build_db(tmp, name, wiki, tags, aliases, implications):
    data = os.path.join(tmp, name + "_data")
    write_inputs(data, wiki, tags, aliases, implications)
    db = os.path.join(tmp, name + ".db")
    p = run([os.path.join(ROOT, "build.py"), "--data-dir", data, "--db", db], cwd=ROOT)
    assert p.returncode == 0, (p.stdout, p.stderr)
    assert "BUILD_DONE" in p.stdout, p.stdout
    return db


def search_tags(db, query):
    return [r["tag"] for r in request(db, {"action": "search", "query": query})["results"]]


def check_deleted_pages_hidden(tmp, db):
    """L-4: 削除済みページはどの検索経路にも出ない。"""
    queries = ("deletedalias", "deletedpre", "deleted_pa", "zzdeletedword", "済みペ")
    for q in queries:
        assert "deleted_page" not in search_tags(db, q), q
    assert request(db, {"action": "get", "tag": "deleted_page"})["results"][0]["found"] is False
    con = sqlite3.connect(db)
    assert con.execute("SELECT rowid FROM wiki_fts WHERE wiki_fts MATCH 'zzdeletedword'"
                       ).fetchall() == [], "FTS 索引に削除済みページが入っている"
    con.close()

    # 修正前の build.py で作った DB は FTS に削除済みページを含む。検索側でも除外する。
    old = os.path.join(tmp, "old_fts.db")
    shutil.copy(db, old)
    con = sqlite3.connect(old)
    con.execute("INSERT INTO wiki_fts(rowid, title, body_clean)"
                " SELECT id, title, body_clean FROM wiki WHERE is_deleted=1")
    con.commit()
    con.close()
    for q in queries:
        assert "deleted_page" not in search_tags(old, q), q
    assert "maid" in search_tags(old, "メイド")


class RecordingConnection:
    def __init__(self, con):
        self.con, self.calls = con, []

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        return self.con.execute(sql, params)


def check_query_plans(db):
    """L-5: search / resolve / implications が実際に投げる SQL は全件走査しない。"""
    d = search.Dict(db)
    real = d.con
    d.con = RecordingConnection(real)
    d.search("ma")
    d.resolve("grey_hair")
    d.implications("maid_uniform", depth=2)
    details = []
    for sql, params in d.con.calls:
        details += [r[3] for r in real.execute("EXPLAIN QUERY PLAN " + sql, params)]
    scans = [x for x in details if x.startswith("SCAN") and "VIRTUAL TABLE" not in x]
    assert not scans, scans
    plan = "\n".join(details)
    for needle in ("USING INDEX idx_wiki_norm (normalized_title>? AND normalized_title<?)",
                   "USING INDEX idx_names_norm (normalized_name>? AND normalized_name<?)",
                   "idx_aliases_antecedent (antecedent_name=?)",
                   "idx_implications_antecedent (antecedent_name=?)",
                   "idx_implications_consequent (consequent_name=?)"):
        assert needle in plan, (needle, plan)
    real.close()


def check_type_errors(db):
    """L-6: 型の誤りは bad-request（終了コード2）で、封筒に action が入る。"""
    for payload in ({"action": "search", "query": "maid", "limit": "abc"},
                    {"action": "search", "query": 123},
                    {"action": "search", "query": "maid", "min_post_count": "5"},
                    {"action": "get", "tag": "maid", "offset": "10"},
                    {"action": "get", "tag": "maid", "offset": -1},
                    {"action": "get", "tag": "maid", "raw": "yes"},
                    {"action": "get"},
                    {"action": "lookup", "tags": "maid"},
                    {"action": "lookup", "tags": ["maid", 1]},
                    {"action": "implications", "tag": "maid", "depth": True},
                    {"action": "export-csv", "path": 5}):
        env = bad_request(db, payload)
        assert env["action"] == payload["action"], env
    assert bad_request(db, {"action": ["search"]})["action"] is None
    assert bad_request(db, {"action": "bogus"})["action"] is None
    env = request(db, {"action": "search", "query": "maid", "min_post_count": None})
    assert env["results"][0]["tag"] == "maid", env


def check_response_cap(db):
    """L-7: 結果1件でも 20,000 字を超えたら中のリストを削って truncated にする。"""
    for payload, key, first in (
            ({"action": "wiki-links", "tag": "many_links"}, "links", "link_0"),
            ({"action": "implications", "tag": "hub"}, "implies", "implied_tag_0"),
            ({"action": "implications", "tag": "hub"}, "implied_by", "specific_tag_0")):
        p = raw_request(db, payload)
        assert p.returncode == 0, p.stderr
        out = p.stdout.rstrip("\n")
        env = json.loads(out)
        assert len(out) <= search.MAX_RESPONSE, (payload, len(out))
        assert env["truncated"] is True, env["truncated"]
        assert env["results"][0][key] and env["results"][0][key][0] == first
    env = request(db, {"action": "get", "tag": "maid"})
    assert env["truncated"] is False


def check_uri_special_paths(tmp, db):
    """L-8: DB パスに # や ? があっても読み取り専用で正しいファイルを開く。"""
    d = os.path.join(tmp, "uri")
    os.makedirs(d)
    for name in ("dict#1.db", "dict?x=1.db", "dict%23.db"):
        odd = os.path.join(d, name)
        shutil.copy(db, odd)
        before = set(os.listdir(d))
        env = request(odd, {"action": "status"})
        assert env["results"][0]["counts"]["wiki"]["count"] == len(AUDIT_WIKI), env
        assert set(os.listdir(d)) == before, set(os.listdir(d)) - before


def check_export_csv_guard(tmp, db):
    """L-1: JSON 入口の書き出し先はカレント直下の .csv だけ。DB 自身は拒否し、原子的に書く。"""
    work = os.path.join(tmp, "export")
    os.makedirs(os.path.join(work, "sub"))
    outside = os.path.join(tmp, "escaped.csv")
    for path in ("../escaped.csv", outside, "sub/x.csv", "x.txt", "", ".csv",
                 "..\\escaped.csv", "audit.db"):
        bad_request(db, {"action": "export-csv", "path": path}, cwd=work)
    assert not os.path.exists(outside)
    assert os.listdir(os.path.join(work, "sub")) == []

    env = request(db, {"action": "export-csv", "path": "tags.csv"}, cwd=work)
    assert env["results"][0]["rows"] == len(TAGS), env
    assert sorted(os.listdir(work)) == ["sub", "tags.csv"], os.listdir(work)
    if os.name == "posix":
        umask = os.umask(0)
        os.umask(umask)
        mode = stat.S_IMODE(os.stat(os.path.join(work, "tags.csv")).st_mode)
        assert mode == 0o666 & ~umask, oct(mode)

    # DB 自身（.csv という名前の DB、DB への symlink、人間用 CLI の DB パス）は拒否する
    db_as_csv = os.path.join(work, "dict.csv")
    shutil.copy(db, db_as_csv)
    os.symlink(db_as_csv, os.path.join(work, "link.csv"))
    for path in ("dict.csv", "link.csv"):
        bad_request(db_as_csv, {"action": "export-csv", "path": path}, cwd=work)
    p = run([os.path.join(ROOT, "search.py"), "export-csv", db_as_csv], cwd=work,
            env_extra={"DANBOORU_DB": db_as_csv})
    assert p.returncode == 2, (p.returncode, p.stdout, p.stderr)
    assert request(db_as_csv, {"action": "status"})["ok"]

    # 人間用 CLI はサブディレクトリへの書き出しを従来どおり許す
    p = run([os.path.join(ROOT, "search.py"), "export-csv", "sub/cli.csv"], cwd=work,
            env_extra={"DANBOORU_DB": db})
    assert p.returncode == 0, p.stderr
    assert os.path.exists(os.path.join(work, "sub", "cli.csv"))

    # 書き出し中に失敗したら既存ファイルを残し、一時ファイルも消す
    target = os.path.join(work, "keep.csv")
    with open(target, "w", encoding="utf-8") as fh:
        fh.write("old\n")
    before = set(os.listdir(work))

    class FailingWriter:
        def __init__(self, fh):
            self.rows = 0

        def writerow(self, row):
            self.rows += 1
            if self.rows > 1:
                raise RuntimeError("disk full")

    real_writer = search.csv.writer
    search.csv.writer = FailingWriter
    try:
        dic = search.Dict(db)
        try:
            dic.export_csv(target)
        except RuntimeError:
            pass
        else:
            raise AssertionError("export_csv は失敗するはず")
    finally:
        search.csv.writer = real_writer
    with open(target, encoding="utf-8") as fh:
        assert fh.read() == "old\n"
    assert set(os.listdir(work)) == before, set(os.listdir(work)) - before


def check_japanese_like_escape(tmp):
    """日本語部分一致の LIKE で % / _ / \\ がワイルドカードとして扱われない。"""
    wiki = [
        {"id": 1, "title": "plain_maid", "body": "", "other_names": ["メイド服"],
         "is_deleted": False, "updated_at": "2026-01-01T00:00:00Z"},
        {"id": 2, "title": "percent_maid", "body": "", "other_names": ["メイド100%"],
         "is_deleted": False, "updated_at": "2026-01-01T00:00:00Z"},
        {"id": 3, "title": "under_maid", "body": "", "other_names": ["メイド_特注"],
         "is_deleted": False, "updated_at": "2026-01-01T00:00:00Z"},
        {"id": 4, "title": "slash_maid", "body": "", "other_names": ["メイド\\別"],
         "is_deleted": False, "updated_at": "2026-01-01T00:00:00Z"},
    ]
    db = build_db(tmp, "like_escape", wiki, [], [], [])
    assert search_tags(db, "メイド%") == []
    assert search_tags(db, "100%メイド") == []
    assert search_tags(db, "メイド100%") == ["percent_maid"]
    assert search_tags(db, "メイド_") == ["under_maid"]
    assert search_tags(db, "メイド\\") == ["slash_maid"]


def check_build_cleans_up_building(tmp):
    """build.py の失敗時に .building DB を消し、既存 DB を残す。"""
    db = build_db(tmp, "cleanup", WIKI, TAGS, ALIASES, IMPLICATIONS)
    building = db + ".building"

    # 1) wiki_pages が欠けている場合
    empty_data = os.path.join(tmp, "cleanup_empty_data")
    os.makedirs(empty_data)
    p = run([os.path.join(ROOT, "build.py"), "--data-dir", empty_data, "--db", db], cwd=ROOT)
    assert p.returncode == 1, (p.returncode, p.stdout, p.stderr)
    assert not os.path.exists(building)
    assert request(db, {"action": "status"})["results"][0]["counts"]["wiki"]["count"] == 4

    # 2) 件数検査に失敗した場合
    small_data = os.path.join(tmp, "cleanup_small_data")
    write_inputs(small_data, WIKI[:1], TAGS, ALIASES, IMPLICATIONS)
    p = run([os.path.join(ROOT, "build.py"), "--data-dir", small_data, "--db", db], cwd=ROOT)
    assert p.returncode == 1 and "件数検査に失敗" in p.stderr, (p.returncode, p.stdout, p.stderr)
    assert not os.path.exists(building)
    assert request(db, {"action": "status"})["results"][0]["counts"]["wiki"]["count"] == 4

    # 3) quick_check に失敗した場合
    full_data = os.path.join(tmp, "cleanup_qc_data")
    write_inputs(full_data, WIKI, TAGS, ALIASES, IMPLICATIONS)

    class BadQuickCheckCon:
        def __init__(self, real):
            self.real = real

        def execute(self, sql, params=()):
            if sql == "PRAGMA quick_check":
                class _Cursor:
                    def fetchone(self):
                        return ("corrupted",)
                return _Cursor()
            return self.real.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self.real, name)

    real_connect = build.sqlite3.connect
    old_argv = sys.argv
    stderr = io.StringIO()
    try:
        build.sqlite3.connect = lambda path, *a, **kw: (
            real_connect(path, *a, **kw) if kw.get("uri")
            else BadQuickCheckCon(real_connect(path, *a, **kw)))
        sys.argv = ["build.py", "--data-dir", full_data, "--db", db]
        try:
            with contextlib.redirect_stderr(stderr):
                build.main()
        except SystemExit as e:
            assert e.code == 1, e.code
        else:
            raise AssertionError("quick_check 失敗で終了するはず")
    finally:
        build.sqlite3.connect = real_connect
        sys.argv = old_argv
    assert "quick_check 失敗" in stderr.getvalue(), stderr.getvalue()
    assert not os.path.exists(building)
    assert request(db, {"action": "status"})["results"][0]["counts"]["wiki"]["count"] == 4


def check_build_lock(tmp):
    """L-3: 別プロセスがロックを持っている間、build.py は差し替えずに終了する。"""
    data = os.path.join(tmp, "locked_data")
    write_inputs(data, WIKI, TAGS, ALIASES, IMPLICATIONS)
    db = os.path.join(tmp, "locked.db")
    held = common.acquire_lock(data)
    try:
        p = run([os.path.join(ROOT, "build.py"), "--data-dir", data, "--db", db], cwd=ROOT)
    finally:
        held.close()
    assert p.returncode == 1, (p.returncode, p.stdout, p.stderr)
    assert "別の fetch/build が実行中です" in p.stderr, p.stderr
    assert not os.path.exists(db)


def main():
    tmp = tempfile.mkdtemp()
    db = build_db(tmp, "danbooru", WIKI, TAGS, ALIASES, IMPLICATIONS)

    # status
    env = request(db, {"action": "status"})
    assert env["ok"] and env["results"][0]["counts"]["wiki"]["count"] == 4, env

    # search: exact が先、本文 FTS が後
    env = request(db, {"action": "search", "query": "maid"})
    tags = [r["tag"] for r in env["results"]]
    assert tags[0] == "maid" and env["results"][0]["match"] == "exact", env

    # 日本語名（other_names）で引ける
    env = request(db, {"action": "search", "query": "メイド"})
    assert any(r["tag"] == "maid" for r in env["results"]), env

    # alias 解決が先頭に出る
    env = request(db, {"action": "search", "query": "grey hair"})
    assert env["results"][0]["tag"] == "silver_hair", env
    assert env["results"][0]["match"] == "alias", env

    # resolve
    env = request(db, {"action": "resolve", "tag": "grey_hair"})
    assert env["results"][0]["canonical"] == "silver_hair", env

    # get: Posts 節が切れていること、see_also が取れること
    env = request(db, {"action": "get", "tag": "maid"})
    body = env["results"][0]["body"]
    assert "post listing" not in body and "domestic worker" in body, body
    env = request(db, {"action": "wiki-links", "tag": "maid"})
    assert env["results"][0]["see_also"] == ["maid_uniform", "apron"], env

    # implications: depth=2 で推移的に辿れる＋逆方向
    env = request(db, {"action": "implications", "tag": "maid_uniform", "depth": 2})
    r = env["results"][0]
    assert "maid" in r["implies"] and "apron" in r["implies"], r
    env = request(db, {"action": "implications", "tag": "maid"})
    assert "maid_uniform" in env["results"][0]["implied_by"], env

    # lookup: 見つからないものは found=false（エラーにしない）
    env = request(db, {"action": "lookup", "tags": ["maid", "no_such_tag"]})
    assert env["results"][0]["found"] and not env["results"][1]["found"], env

    # export-csv（JSON 入口はカレントディレクトリ直下のファイル名で指定する）
    csv_path = os.path.join(tmp, "out.csv")
    env = request(db, {"action": "export-csv", "path": "out.csv", "min_post_count": 100},
                  cwd=tmp)
    assert env["results"][0]["rows"] == 4, env
    with open(csv_path, encoding="utf-8") as fh:
        assert "silver_hair,0,20000,grey_hair" in fh.read(), "alias 列"

    # 不明なキーは bad-request（終了コード2）
    p = run([os.path.join(ROOT, "search.py"), "--request-json",
             json.dumps({"action": "search", "query": "x", "bogus": 1})],
            cwd=ROOT, env_extra={"DANBOORU_DB": db})
    assert p.returncode == 2, (p.returncode, p.stdout)
    assert json.loads(p.stdout)["error"]["code"] == "bad-request"

    # DB が無い場合は db-missing（終了コード3）
    p = run([os.path.join(ROOT, "search.py"), "--request-json",
             json.dumps({"action": "status"})],
            cwd=ROOT, env_extra={"DANBOORU_DB": os.path.join(tmp, "none.db")})
    assert p.returncode == 3, (p.returncode, p.stdout)
    env = json.loads(p.stdout)
    assert env["error"]["code"] == "db-missing" and env["action"] == "status", env

    audit_db = build_db(tmp, "audit", AUDIT_WIKI, TAGS, ALIASES, AUDIT_IMPLICATIONS)
    check_deleted_pages_hidden(tmp, audit_db)
    check_query_plans(audit_db)
    check_type_errors(audit_db)
    check_response_cap(audit_db)
    check_uri_special_paths(tmp, audit_db)
    check_export_csv_guard(tmp, audit_db)
    check_japanese_like_escape(tmp)
    check_build_cleans_up_building(tmp)
    check_build_lock(tmp)

    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
