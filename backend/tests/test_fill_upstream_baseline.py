"""E22/E24（task-39 / task-41）：人工基线填充脚本的单测。

脚本本体：`backend/scripts/fill_upstream_baseline.py`
（容器内跑法：`python -m scripts.fill_upstream_baseline --dry-run|--apply [--normalize-url]`）

覆盖卡面两条卡的验收：
  ① 参数互斥/必填与用法闸（无模式 / 非法 `--by` / `--only-project` 不存在 ⇒ 退出码 2、零写入）
  ② **exact** 逐字命中正/负样例（`4.2.6-rc.2` vs `demo-v4.2.6-rc.2` 前缀陷阱 ⇒ 留 NULL 且写明原因）
  ③ **nearest-tag**（E24 新口径）：`git describe` 最近 tag 逐字命中 ⇒ 填，且**证据齐全**
     （method/describe 原串/nearest_tag/local_version/source/URL）；describe 是裸 SHA ⇒ 无候选 ⇒ 不填
  ④ 命中方式列（exact / nearest-tag / -）与 describe 原串列出现在表格里
  ⑤ `--normalize-url` 独立开关：dry-run 只列；apply 只动 `upstream_url` 一列且**单独一条 activity**；
     **非法形态一律不动**（`/tree/<branch>/<子路径>`、`.git` 尾巴、非 github）；幂等
  ⑥ dry-run 零写入（脚本自证 + 测试侧独立全量快照双证）
  ⑦ apply **单列写入自证**：除本次允许写的列外逐列不变（**含 `updated_at`**）
  ⑧ 幂等（第二轮 `applied=0`、activity 不增、不再抓任何 tags）
  ⑨ 限流夹具（配额 0）⇒ `deferred`、**一个请求都不发**、零写入、退出码 3
  ⑩ 可证伪性自证：把"逐字命中"改成**前缀**或**包含**匹配 ⇒ 负样例必红（纯函数级 + DB 级）

harness：子进程 + `TRIDEA_DB_PATH` 临时库（database.py 在 import 时绑定进程级 engine，
同进程复用会撞库锁）+ 进程内 monkeypatch 假采集函数（**不打真网、不碰真实仓库**）。
`_git_describe` 也打成假的 —— 测试不许依赖宿主机上真实存在的 git 仓库。**绝不碰真实库**。
"""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))

import scripts.backfill_upstream_evidence as shared  # noqa: E402
import scripts.fill_upstream_baseline as F  # noqa: E402
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402


def test_maintenance_actor_default_is_generic_and_explicit_by_wins():
    assert F.build_parser().parse_args(["--dry-run"]).by == "agent:maintenance"
    assert F.build_parser().parse_args(["--apply", "--by", "agent:demo-maintainer"]).by == "agent:demo-maintainer"


# ---------------------------------------------------------------------------
# 纯函数：判据与解析（正/负样例 + 可证伪）
# ---------------------------------------------------------------------------

def test_version_is_tag_requires_verbatim_match():
    """② 纯函数级：**逐字**相等才算命中；前缀/后缀/包含都不算（禁前缀推断）。"""
    tags = {"demo-v4.2.6-rc.2", "v2.5", "0.1.0"}
    assert F.version_is_tag("0.1.0", tags) is True
    assert F.version_is_tag("v2.5", tags) is True
    # A synthetic package version lacks the tag prefix; exact matching must reject it.
    assert F.version_is_tag("4.2.6-rc.2", tags) is False
    assert F.version_is_tag("v2", tags) is False
    assert F.version_is_tag("2.5", tags) is False
    assert F.version_is_tag("", tags) is False
    assert F.version_is_tag("0.1.0", set()) is False


def test_nearest_tag_of_parses_describe_forms():
    """③ describe 原串 → 最近 tag 的三条规则（带尾巴 / 无尾巴 / 裸 SHA）。"""
    # Synthetic describe tails preserve commit count, hash and namespaced tag syntax.
    assert F.nearest_tag_of("demo-v4.2.6-rc.2-4-gabcdef2") == "demo-v4.2.6-rc.2"
    assert F.nearest_tag_of("v1.0.0-6-gabcdef4") == "v1.0.0"
    assert F.nearest_tag_of("demo-tools/v0.1.1-5-gabcdef3") == "demo-tools/v0.1.1"
    assert F.nearest_tag_of("v1.0.0-7-gabcdef5-dirty") == "v1.0.0"      # -dirty 尾巴也算
    # 没尾巴 ⇒ 整串就是 tag 名（git 只有在能描述到 tag 时才这么输出）
    assert F.nearest_tag_of("v2.5") == "v2.5"
    assert F.nearest_tag_of("demo-v4.2.6-rc.2") == "demo-v4.2.6-rc.2"
    # 裸 SHA（`--always` 兜底：一个可达 tag 都没有）⇒ **无候选**
    assert F.nearest_tag_of("334ccc0") is None
    assert F.nearest_tag_of("ebc5043") is None
    assert F.nearest_tag_of("e5866a2355d6d4264eb468921d12c71bdcee3f4d") is None
    assert F.nearest_tag_of("") is None
    assert F.nearest_tag_of(None) is None


def test_decide_branches_are_explicit():
    """判据优先级：已有值 → 证据（本机版本 / 最近 tag）→ 上游地址 → tags → exact → nearest-tag。"""
    # 待填（exact）
    ok = F.decide(None, "0.1.0", "package.json:version", {"0.1.0"}, "https://github.com/o/r")
    assert ok["will_write"] == "0.1.0" and ok["tag_hit"] == "是", ok
    assert ok["method"] == F.METHOD_EXACT, ok
    # 待填（nearest-tag）：本机版本不命中，但 describe 的最近 tag 命中 —— **E24 的新口径**
    near = F.decide(None, "4.2.6-rc.2", "package.json:version", {"demo-v4.2.6-rc.2"},
                    "https://github.com/o/r", "demo-v4.2.6-rc.2-4-gabcdef2")
    assert near["will_write"] == "demo-v4.2.6-rc.2", near
    assert near["method"] == F.METHOD_NEAREST and near["nearest_tag"] == "demo-v4.2.6-rc.2", near
    # 待填（nearest-tag）：连本机版本都没有（只有 describe 可引）
    only = F.decide(None, None, "未采集（无可读版本文件）", {"v1.0.0"},
                    "https://github.com/o/r", "v1.0.0-6-gabcdef4")
    assert only["will_write"] == "v1.0.0" and only["method"] == F.METHOD_NEAREST, only
    # 负样例：两个候选都逐字不中 ⇒ 留 NULL
    miss = F.decide(None, "4.2.6-rc.2", "package.json:version", {"v8.8.8"},
                    "https://github.com/o/r", "demo-v4.2.6-rc.2-4-gabcdef2")
    assert miss["will_write"] is None and miss["tag_hit"] == "否", miss
    assert miss["method"] == F.METHOD_NONE, miss
    assert miss["reason"].startswith("留 NULL（禁前缀推断/包含匹配）"), miss
    assert "未命中" in miss["reason"], miss
    # 裸 SHA 的 describe ⇒ 无候选（不能把 sha 当 tag）
    sha = F.decide(None, "334ccc0", "git describe", {"v1.0.0"},
                   "https://github.com/o/r", "334ccc0")
    assert sha["will_write"] is None and sha["nearest_tag"] is None, sha
    assert "取不到 tag" in sha["reason"], sha
    # tags 未知（限流/未联网）⇒ deferred，不写
    unknown = F.decide(None, "0.1.0", "package.json:version", None, "https://github.com/o/r")
    assert unknown["will_write"] is None and unknown["outcome"] == F.OUTCOME_DEFERRED, unknown
    # 上游一个 tag 也没有 ⇒ 跳过（不是 failed）
    tagless = F.decide(None, "0.1.0", "package.json:version", set(), "https://github.com/o/r")
    assert tagless["will_write"] is None and "一个 tag 也没有" in tagless["reason"], tagless
    # 没有本机版本证据（连 describe 都没有）
    nolocal = F.decide(None, None, "未采集（路径不存在：/host-ai/x）", {"0.1.0"},
                       "https://github.com/o/r", None)
    assert nolocal["will_write"] is None and "没有本机版本证据" in nolocal["reason"], nolocal
    # 没有上游地址
    nourl = F.decide(None, "0.1.0", "package.json:version", None, "")
    assert nourl["will_write"] is None and "没有 upstream_url" in nourl["reason"], nourl
    # 已有值（不同）⇒ 不覆盖；同值 ⇒ 幂等
    keep = F.decide("v9.9.9", "0.1.0", "package.json:version", {"0.1.0"}, "https://github.com/o/r")
    assert keep["will_write"] is None and "不覆盖" in keep["reason"], keep
    same = F.decide("0.1.0", "0.1.0", "package.json:version", {"0.1.0"}, "https://github.com/o/r")
    assert same["will_write"] is None and "幂等跳过" in same["reason"], same


def test_normalize_upstream_url_only_one_documented_form():
    """⑤ 规则表：**只**去尾部 `/tree/<branch>`；其它一切形态返回 `(None, None)`（不动）。"""
    got, note = F.normalize_upstream_url("https://github.com/demo-org/demo-toolkit/tree/master")
    assert got == "https://github.com/demo-org/demo-toolkit", (got, note)
    assert "tree" in (note or "") and "demo-toolkit" in (note or ""), note
    assert F.normalize_upstream_url("https://github.com/a/b/tree/main/")[0] == "https://github.com/a/b"
    assert F.normalize_upstream_url("http://github.com/a/b/tree/dev")[0] == "http://github.com/a/b"
    # 以下**一律不动**（别泛化）
    for untouched in ("https://github.com/a/b",                 # 本来就是干净的
                      "https://github.com/a/b/tree/main/docs",  # 不是"尾部"
                      "https://github.com/a/b/tree/main/docs/x",
                      "https://github.com/a/b.git",             # 不去 .git 尾巴
                      "https://github.com/a/b/blob/main/README.md",
                      "https://gitlab.com/a/b/tree/main",       # 非 github
                      "maintainer@example.test:a/b.git",
                      "", None):
        assert F.normalize_upstream_url(untouched) == (None, None), untouched


def test_shared_probe_is_the_same_function_as_backfill_script():
    """E17-补 的"同桶"规矩只写一份：本脚本用的探针/文案就是回填脚本那两个函数对象。"""
    assert F.probe_github_quota is shared.probe_github_quota
    assert F.probe_bucket_label is shared.probe_bucket_label
    assert F.fmt_reset is shared.fmt_reset
    assert (F.EXIT_OK, F.EXIT_FAILED, F.EXIT_USAGE, F.EXIT_DEFERRED) == (0, 1, 2, 3)


def test_falsifiability_prefix_and_containment_matching_fill_a_fake_baseline():
    """⑩ 可证伪性自证（纯函数级）：把"逐字命中"换成**前缀**或**包含**匹配 ⇒ 负样例立刻"通过"。

    拿**同一个断言**去查两个坏实现 —— 它们没红就说明 ②③ 是空转的。
    """
    tags = {"demo-v4.2.6-rc.2", "v2.5"}

    def prefix_is_tag(version, tag_names):            # 坏实现①：猜 tag 前缀（C 方案）
        return any(t == version or t.endswith(version) or t.lstrip("v") == version
                   for t in tag_names)

    def contains_is_tag(version, tag_names):          # 坏实现②：包含匹配
        return any(t == version or (version and version in t) for t in tag_names)

    # 好实现：负样例必须不通过
    assert F.version_is_tag("4.2.6-rc.2", tags) is False
    assert F.version_is_tag("v2", tags) is False
    # 坏实现：它们会"通过" —— 于是"必须留 NULL"的断言必然变红
    assert prefix_is_tag("4.2.6-rc.2", tags) is True
    assert contains_is_tag("4.2.6-rc.2", tags) is True
    assert contains_is_tag("2.5", tags) is True
    try:
        assert F.version_is_tag("4.2.6-rc.2", tags) is False or prefix_is_tag("4.2.6-rc.2", tags)
        assert F.version_is_tag("4.2.6-rc.2", tags) is True, "坏实现会填出假基线"
    except AssertionError:
        pass
    else:  # pragma: no cover
        raise AssertionError("前缀匹配竟然通过了「逐字命中」断言 —— 测试是空转的")


# ---------------------------------------------------------------------------
# 子进程 harness（临时库 + 假采集 + 假 describe）
# ---------------------------------------------------------------------------

FAKES = '''
        REAL_READ = U._read_local_version

        LOCAL = {
            "/repo-hit": ("0.1.0", "package.json:version"),
            "/repo-git": ("v2.5", "git describe"),
            "/repo-nearest": (None, "未采集（无可读版本文件；describe 是 describe 串，已跳过）"),
            "/repo-demo": ("4.2.6-rc.2", "package.json:version"),
            "/repo-miss": ("4.2.6-rc.2", "package.json:version"),
            "/repo-sha": ("334ccc0", "git describe"),
            "/repo-nourl": ("1.0.0", "pyproject.toml:version"),
            "/repo-same": ("3.3.3", "package.json:version"),
            None: (None, "未采集（项目档案未填 repo_path）"),
        }
        # `git describe --tags --always` 原串（**假 git**：测试不许依赖宿主机真实仓库）
        DESCRIBE = {
            "/repo-hit": "0.1.0",
            "/repo-git": "v2.5",
            "/repo-nearest": "v1.0.0-6-gabcdef4",       # 最近 tag = v1.0.0（上游有）
            "/repo-demo": "demo-v4.2.6-rc.2-4-gabcdef2", # 最近 tag = demo-v4.2.6-rc.2（上游有）
            "/repo-miss": "ebc5043",                      # 裸 SHA：无 tag 可引
            "/repo-sha": "334ccc0",                       # 裸 SHA：无 tag 可引
            "/repo-nourl": "1.0.0",
            "/repo-same": "3.3.3",
        }
        TAGS = {
            "https://github.com/o/hit": [{"name": "0.1.0"}, {"name": "4.1.10"}],
            "https://github.com/o/git": [{"name": "v2.5"}, {"name": "v2.4"}],
            "https://github.com/o/nearest": [{"name": "v1.0.0"}],
            "https://github.com/o/demo": [{"name": "demo-v4.2.6-rc.2"}, {"name": "demo-v4.2.5"}],
            "https://github.com/o/miss": [{"name": "demo-v4.2.6-rc.2"}],   # 前缀陷阱（负样例）
            "https://github.com/o/sha": [{"name": "v9.9.9"}],
            "https://github.com/o/same": [{"name": "3.3.3"}],
        }
        QUOTA_SEQ = [{"remaining": 4999, "reset_epoch": 1800003600,
                      "note": "HTTP 200 (fake)", "bucket": "token 桶"}]
        PROBES = {"n": 0}

        def fake_read(repo_path):
            if repo_path in LOCAL:
                return LOCAL[repo_path]
            return REAL_READ(repo_path)

        def fake_describe(root):
            key = str(root).replace("\\\\", "/")
            return DESCRIBE.get(key)

        async def fake_resolve(url):
            CALLS.append(("resolve", url))
            if url not in TAGS:
                return None            # 模拟"没有响应"：**不写** _LAST_FETCH_RAW（404/网络异常）
            U._remember_fetch_raw(url, None, TAGS[url], None)
            return None

        async def fake_quota():
            PROBES["n"] += 1
            return dict(QUOTA_SEQ[min(PROBES["n"] - 1, len(QUOTA_SEQ) - 1)])

        def install_fakes(quota_seq=None, tags=None, local=None, describe=None):
            U._read_local_version = fake_read
            U._git_describe = fake_describe
            U._resolve_latest_version = fake_resolve
            if tags is not None:
                TAGS.clear(); TAGS.update(tags)
            if local is not None:
                LOCAL.clear(); LOCAL.update(local)
            if describe is not None:
                DESCRIBE.clear(); DESCRIBE.update(describe)
            if quota_seq is not None:
                QUOTA_SEQ[:] = quota_seq
            # 本脚本用 `from ... import` 绑了名字 ⇒ 两个模块属性都要打（诚实：绑的是本地名）
            B.probe_github_quota = fake_quota
            F.probe_github_quota = fake_quota
'''

# 12 个项目的夹具：
#   待填 exact ×3（hit / hit2 / git）+ 待填 nearest-tag ×2（nearest / dsh）+ 待填且顺手规整 URL ×1（dirty）
#   负样例：miss（前缀陷阱）、sha（裸 SHA）；无本机版本；无上游；已有值；已有同值
SEED = '''
        db = async_session()
        rows = [
            ("proj-hit", "/repo-hit", "https://github.com/o/hit", None),
            ("proj-hit2", "/repo-hit", "https://github.com/o/hit", None),
            ("proj-git", "/repo-git", "https://github.com/o/git", None),
            ("proj-nearest", "/repo-nearest", "https://github.com/o/nearest", None),
            ("proj-demo", "/repo-demo", "https://github.com/o/demo", None),
            ("proj-miss", "/repo-miss", "https://github.com/o/miss", None),
            ("proj-sha", "/repo-sha", "https://github.com/o/sha", None),
            ("proj-dirty", "/repo-hit", "https://github.com/o/hit/tree/master", None),
            ("proj-nolocal", None, "https://github.com/o/hit", None),
            ("proj-nourl", "/repo-nourl", None, None),
            ("proj-existing", "/repo-hit", "https://github.com/o/hit", "v9.9.9"),
            ("proj-same", "/repo-same", "https://github.com/o/same", "3.3.3"),
        ]
        for slug, repo, url, known in rows:
            db.add(Project(name=slug, slug=slug, repo_path=repo, upstream_url=url,
                           upstream_known_version=known))
        await db.commit()
        BEFORE = snap()
'''

HARNESS_BODY_END = '''
        def project_row(slug):
            with sqlite3.connect(DB_PATH) as conn:
                cur = conn.execute(
                    "SELECT name, slug, repo_path, upstream_url, upstream_known_version, "
                    "updated_at, created_at, status, completion, is_locked, upstream_latest_version "
                    "FROM projects WHERE slug=?", (slug,))
                cols = [d[0] for d in cur.description]
                row = cur.fetchone()
            return dict(zip(cols, row)) if row else None

        def all_projects():
            with sqlite3.connect(DB_PATH) as conn:
                cur = conn.execute("SELECT * FROM projects ORDER BY slug")
                cols = [d[0] for d in cur.description]
                return [dict(zip(cols, r)) for r in cur.fetchall()]

        def activity_rows(action=None):
            sql = "SELECT actor, action, detail FROM activity_log"
            args = ()
            if action:
                sql += " WHERE action=?"
                args = (action,)
            with sqlite3.connect(DB_PATH) as conn:
                return conn.execute(sql + " ORDER BY rowid", args).fetchall()
'''


def run_fill_script(body: str, *, token: str | None = None) -> subprocess.CompletedProcess[str]:
    """子进程内：临时库 → init_db → SEED → 执行 body（已绑好 F/B/U/async_session/snap 等）。"""
    script = (
        "import asyncio, os, sys, json, sqlite3, hashlib, io, contextlib\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
        "from app.database import init_db, DB_PATH, async_session\n"
        "from app.models.project import Project\n"
        "from app.services import upstream_jobs as U\n"
        "import scripts.backfill_upstream_evidence as B\n"
        "import scripts.fill_upstream_baseline as F\n"
        "\n"
        "def snap():\n"
        "    with sqlite3.connect(DB_PATH) as conn:\n"
        "        names = sorted(r[0] for r in conn.execute(\n"
        "            \"SELECT name FROM sqlite_master WHERE type='table'\"))\n"
        "        counts = {n: conn.execute(f'SELECT COUNT(*) FROM \"{n}\"').fetchone()[0] for n in names}\n"
        "        cols = ', '.join(F.PROJECT_COLUMNS)\n"
        "        rows = conn.execute(f'SELECT {cols} FROM projects ORDER BY id').fetchall()\n"
        "        schema = conn.execute('SELECT name, sql FROM sqlite_master ORDER BY name').fetchall()\n"
        "    return {'counts': counts, 'projects': rows, 'schema': schema,\n"
        "            'fp': hashlib.sha256(json.dumps(rows, ensure_ascii=False, default=str).encode()).hexdigest()}\n"
        "\n"
        "OUT_TAIL = ''\n"
        "CALLS = []\n"
        "\n"
        "async def run_script(*argv):\n"
        "    global OUT_TAIL\n"
        "    buf = io.StringIO()\n"
        "    with contextlib.redirect_stdout(buf):\n"
        "        rc = await F.run(F.build_parser().parse_args(list(argv)))\n"
        "    OUT_TAIL = buf.getvalue()\n"
        "    print(OUT_TAIL, end='')\n"
        "    sys.stdout.flush()\n"
        "    return rc\n"
        "\n"
        "def resolve_calls():\n"
        "    return [c[1] for c in CALLS if c[0] == 'resolve']\n"
        "\n"
        "async def main():\n"
        "    await init_db()\n"
        + textwrap.indent(bodyscript(SEED), "    ")
        + "\n"
        + textwrap.indent(bodyscript(HARNESS_BODY_END), "    ")
        + "\n"
        + textwrap.indent(bodyscript(body), "    ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "baseline.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        env.pop("TRIDEA_HOST_MOUNTS", None)
        if token is not None:
            env["GITHUB_TOKEN"] = token
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
            text=True, capture_output=True, check=False,
        )


def run_body(body: str) -> subprocess.CompletedProcess[str]:
    """FAKES + 夹具 + body（SEED 已由 harness 注入，FAKES 也在此处前置）。"""
    return run_fill_script(FAKES + body)


def expect_ok(proc: subprocess.CompletedProcess[str], marker: str) -> None:
    assert_ok(proc)
    assert marker in proc.stdout, f"missing {marker} in stdout:\n{proc.stdout}"


# ---------------------------------------------------------------------------
# 子进程用例
# ---------------------------------------------------------------------------

def test_dry_run_table_verdicts_and_method_column():
    """②③④⑥：dry-run 逐项目表格（含**命中方式**与 **describe 原串**两列）+ 零写入自证。"""
    proc = run_body('''
        install_fakes()
        rc = await run_script("--dry-run")
        assert rc == 0, rc
        assert "零写入复核：PASS" in OUT_TAIL, OUT_TAIL
        assert snap() == BEFORE, "dry-run 写库了！"
        # 两个新列在表头里
        assert "命中方式" in OUT_TAIL and "describe 原串" in OUT_TAIL, OUT_TAIL
        # exact 命中 3 个
        assert "exact" in OUT_TAIL, OUT_TAIL
        assert "0.1.0" in OUT_TAIL and "v2.5" in OUT_TAIL, OUT_TAIL
        # nearest-tag 命中 2 个（**E24 的核心**）：describe 原串 + 最近 tag 都要看得见
        assert "nearest-tag" in OUT_TAIL, OUT_TAIL
        assert "demo-v4.2.6-rc.2-4-gabcdef2" in OUT_TAIL, OUT_TAIL
        assert "v1.0.0-6-gabcdef4" in OUT_TAIL, OUT_TAIL
        # 负样例与其它不填原因
        assert "留 NULL（禁前缀推断/包含匹配）" in OUT_TAIL, OUT_TAIL
        assert "本机版本 '4.2.6-rc.2' 未命中" in OUT_TAIL, OUT_TAIL
        assert "取不到 tag" in OUT_TAIL, OUT_TAIL
        assert "没有本机版本证据" in OUT_TAIL, OUT_TAIL
        assert "没有 upstream_url" in OUT_TAIL, OUT_TAIL
        assert "不覆盖" in OUT_TAIL and "幂等跳过" in OUT_TAIL, OUT_TAIL
        assert "汇总（dry-run）：项目=12 applied=6 skipped=6 failed=0 deferred=0" in OUT_TAIL, OUT_TAIL

        # 只给"还没有基线"的项目抓 tags（已有基线的不浪费配额），且按**规范形态** URL 去重
        assert sorted(resolve_calls()) == ["https://github.com/o/demo",
                                           "https://github.com/o/git",
                                           "https://github.com/o/hit",
                                           "https://github.com/o/miss",
                                           "https://github.com/o/nearest",
                                           "https://github.com/o/sha"], resolve_calls()
        assert "https://github.com/o/hit/tree/master" not in resolve_calls(), \
            "抓取用的是规范形态 URL（同一仓库不该抓两次）"
        assert "抓取 6 次（按 upstream_url 去重）" in OUT_TAIL, OUT_TAIL
        assert "复用 2 个项目" in OUT_TAIL, OUT_TAIL      # o/hit 被 hit2 / dirty 共用
        print("E24-DRY-RUN-OK")
        '''
    )
    expect_ok(proc, "E24-DRY-RUN-OK")


def test_apply_writes_baseline_column_and_records_evidence():
    """③⑦⑧：apply 只动 `upstream_known_version`（含 updated_at 不动）+ 证据齐全 + 幂等。"""
    proc = run_body('''
        install_fakes()
        hit_before, miss_before = project_row("proj-hit"), project_row("proj-miss")

        rc = await run_script("--apply", "--by", "agent:demo-peer")
        assert rc == 0, rc
        assert "汇总（apply）：项目=12 applied=6 skipped=6 failed=0 deferred=0" in OUT_TAIL, OUT_TAIL
        assert "单列写入复核：PASS" in OUT_TAIL, OUT_TAIL

        assert project_row("proj-hit")["upstream_known_version"] == "0.1.0"
        assert project_row("proj-hit2")["upstream_known_version"] == "0.1.0"
        assert project_row("proj-git")["upstream_known_version"] == "v2.5"
        assert project_row("proj-nearest")["upstream_known_version"] == "v1.0.0"
        assert project_row("proj-demo")["upstream_known_version"] == "demo-v4.2.6-rc.2"
        # 负样例必须保持 NULL；已有值不许被覆盖
        assert project_row("proj-miss")["upstream_known_version"] is None
        assert project_row("proj-sha")["upstream_known_version"] is None
        assert project_row("proj-existing")["upstream_known_version"] == "v9.9.9"
        assert project_row("proj-nolocal")["upstream_known_version"] is None
        assert project_row("proj-nourl")["upstream_known_version"] is None

        # 除目标列外**逐列不变**（含 updated_at：ORM 的 onupdate 都没被带上）
        a, b = project_row("proj-hit"), hit_before
        for col in b:
            if col == "upstream_known_version":
                continue
            assert a[col] == b[col], (col, b[col], a[col])
        assert project_row("proj-miss") == miss_before, "负样例那一行被动了！"
        # 没开 --normalize-url ⇒ upstream_url 一个都不许动
        assert project_row("proj-dirty")["upstream_url"] == "https://github.com/o/hit/tree/master"

        # 留痕：6 条基线 activity，证据齐全（怎么来的要查得到）
        acts = activity_rows(F.ACTION)
        assert len(acts) == 6, acts
        assert {x[0] for x in acts} == {"agent:demo-peer"}, acts
        by_new = {json.loads(x[2])["new"]: json.loads(x[2]) for x in acts}
        assert set(by_new) == {"0.1.0", "v2.5", "v1.0.0", "demo-v4.2.6-rc.2"}, sorted(by_new)
        near = by_new["demo-v4.2.6-rc.2"]
        assert near["changed_keys"] == ["upstream_known_version"], near
        assert near["old"] is None and near["evidence"]["method"] == "nearest-tag", near
        assert near["evidence"]["describe"] == "demo-v4.2.6-rc.2-4-gabcdef2", near
        assert near["evidence"]["nearest_tag"] == "demo-v4.2.6-rc.2", near
        assert near["evidence"]["local_version"] == "4.2.6-rc.2", near      # 本机版本证据也留着
        assert near["evidence"]["local_version_source"] == "package.json:version", near
        assert near["evidence"]["tag_source_url"] == "https://github.com/o/demo", near
        assert by_new["v1.0.0"]["evidence"]["method"] == "nearest-tag", by_new["v1.0.0"]
        assert by_new["0.1.0"]["evidence"]["method"] == "exact", by_new["0.1.0"]

        # 幂等：第二次 apply 什么都不写
        after1 = snap()
        rc2 = await run_script("--apply", "--by", "agent:demo-peer")
        assert rc2 == 0, rc2
        assert snap() == after1, "第二次 apply 改动了库！"
        assert "applied=0 skipped=12" in OUT_TAIL, OUT_TAIL
        assert len(activity_rows(F.ACTION)) == 6, "第二次 apply 又写了 activity"
        assert resolve_calls() == ["https://github.com/o/hit", "https://github.com/o/git",
                                   "https://github.com/o/nearest", "https://github.com/o/demo",
                                   "https://github.com/o/miss", "https://github.com/o/sha",
                                   "https://github.com/o/miss", "https://github.com/o/sha"], \\
            ("第二轮只该重抓两个仍未定的负样例（已有基线的项目根本不进抓取）", resolve_calls())
        print("E24-APPLY-OK")
        '''
    )
    expect_ok(proc, "E24-APPLY-OK")


def test_quota_exhausted_defers_without_requests_or_writes():
    """⑨ 限流夹具（配额 0）⇒ deferred、**一个请求都不发**、零写入、退出码 3。"""
    proc = run_body('''
        install_fakes(quota_seq=[{"remaining": 0, "reset_epoch": 1800003600,
                                  "note": "HTTP 200", "bucket": "token 桶"}])
        rc = await run_script("--apply")
        assert rc == 3, f"deferred-only 应给 3，实际 {rc}"
        assert resolve_calls() == [], ("配额为 0 时不该再发注定 403 的请求", resolve_calls())
        assert "applied=0" in OUT_TAIL and "deferred=8" in OUT_TAIL, OUT_TAIL
        assert "配额耗尽" in OUT_TAIL and "1800003600" in OUT_TAIL, OUT_TAIL
        assert snap() == BEFORE, "deferred 轮写库了！"
        assert activity_rows() == [], activity_rows()
        print("E24-QUOTA-DEFER-OK")
        '''
    )
    expect_ok(proc, "E24-QUOTA-DEFER-OK")


def test_no_network_and_unknown_quota_do_not_write():
    """`--no-network`（省配额预演）与"探针不可知"都不写库；后者仍允许尝试抓取。"""
    proc = run_body('''
        install_fakes()
        rc = await run_script("--dry-run", "--no-network")
        assert rc == 3, rc
        assert resolve_calls() == [], resolve_calls()
        assert "deferred=8" in OUT_TAIL and "零写入复核：PASS" in OUT_TAIL, OUT_TAIL
        assert snap() == BEFORE, "no-network 轮写库了！"

        # 探针不可知（None）⇒ 不判 deferred，照常抓
        install_fakes(quota_seq=[{"remaining": None, "reset_epoch": None,
                                  "note": "探针失败：网络不通", "bucket": "未知"}])
        rc2 = await run_script("--apply")
        assert rc2 == 0, f"探针不可知不该阻断，实际 {rc2}"
        assert resolve_calls(), "探针 None 时仍必须真去抓"
        assert project_row("proj-demo")["upstream_known_version"] == "demo-v4.2.6-rc.2"
        print("E24-NO-NETWORK-AND-UNKNOWN-OK")
        '''
    )
    expect_ok(proc, "E24-NO-NETWORK-AND-UNKNOWN-OK")


def test_only_project_filter():
    """`--only-project`（id/slug/name）只处理一个项目。"""
    proc = run_body('''
        install_fakes()
        rc = await run_script("--dry-run", "--only-project", "proj-demo")
        assert rc == 0, rc
        assert "项目=1 applied=1 skipped=0 failed=0 deferred=0" in OUT_TAIL, OUT_TAIL
        assert resolve_calls() == ["https://github.com/o/demo"], resolve_calls()
        assert snap() == BEFORE, "dry-run 写库了"
        print("E24-ONLY-PROJECT-OK")
        '''
    )
    expect_ok(proc, "E24-ONLY-PROJECT-OK")


def test_usage_guards():
    """① 用法闸：不给模式 / 非法 `--by` / `--only-project` 不存在 ⇒ 退出码 2 且零写入。"""
    proc = run_body('''
        install_fakes()
        try:
            await run_script()
        except SystemExit as exc:
            assert exc.code == 2, exc.code
        else:
            raise AssertionError("没给模式竟然没报错")
        assert await run_script("--dry-run", "--by", "robot") == 2
        assert await run_script("--dry-run", "--only-project", "no-such-project") == 2
        assert snap() == BEFORE, "用法闸路径写库了"
        print("E24-USAGE-GUARD-OK")
        '''
    )
    expect_ok(proc, "E24-USAGE-GUARD-OK")


def test_tagless_upstream_is_skipped_not_failed():
    """上游 `/tags` 返回 200 + `[]`（实测形态）⇒ **跳过**并写明原因，不许报成 failed；
    真·没有响应（url 对不上 `_LAST_FETCH_RAW`）才记 failed。"""
    proc = run_body('''
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("UPDATE projects SET upstream_url='https://github.com/o/none' "
                         "WHERE slug='proj-hit'")
        install_fakes(tags={"https://github.com/o/none": []})
        S0 = snap()          # 夹具自己改过 upstream_url ⇒ 零写入基线要在改动之后取
        rc = await run_script("--dry-run", "--only-project", "proj-hit")
        assert rc == 0, f"没有 tag 不是错误，实际 rc={rc}"
        assert "一个 tag 也没有" in OUT_TAIL, OUT_TAIL
        assert "failed=0" in OUT_TAIL, OUT_TAIL
        assert snap() == S0, "dry-run 写库了"

        # 反向对照：**真·没有响应**（该 URL 不在夹具里 ⇒ fake 不写 raw）⇒ 才记 failed
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("UPDATE projects SET upstream_url='https://github.com/o/none2' "
                         "WHERE slug='proj-hit'")
        install_fakes(tags={"https://github.com/o/none": []})
        S1 = snap()
        rc2 = await run_script("--dry-run", "--only-project", "proj-hit")
        assert rc2 == 1, f"没有响应应记 failed，实际 {rc2}"
        assert "上游无任何响应" in OUT_TAIL, OUT_TAIL
        assert snap() == S1, "dry-run 写库了"
        print("E24-TAGLESS-SKIP-OK")
        '''
    )
    expect_ok(proc, "E24-TAGLESS-SKIP-OK")


def test_normalize_url_dry_run_lists_but_never_writes():
    """⑤ dry-run：**不带**开关 ⇒ 只列出待规整项；**带**开关也只是列出，库一个字节都不动。"""
    proc = run_body('''
        install_fakes()
        rc = await run_script("--dry-run")
        assert rc == 0, rc
        assert "未开启 --normalize-url ⇒ 不动" in OUT_TAIL, OUT_TAIL
        assert "https://github.com/o/hit/tree/master" in OUT_TAIL, OUT_TAIL
        assert "url规整=1（仅列出）" in OUT_TAIL, OUT_TAIL
        assert snap() == BEFORE, "dry-run 写库了"

        rc2 = await run_script("--dry-run", "--normalize-url")
        assert rc2 == 0, rc2
        assert "待规整" in OUT_TAIL and "url规整=1（仅列出）" in OUT_TAIL, OUT_TAIL
        assert "零写入复核：PASS" in OUT_TAIL, OUT_TAIL
        assert snap() == BEFORE, "带 --normalize-url 的 dry-run 写库了"
        print("E24-NORMALIZE-DRY-RUN-OK")
        '''
    )
    expect_ok(proc, "E24-NORMALIZE-DRY-RUN-OK")


def test_normalize_url_apply_writes_only_that_column_with_own_activity():
    """⑤⑦⑧：`--apply --normalize-url` ⇒ 只动 `upstream_url` 一列、**单独一条 activity**
    （`changed_keys=["upstream_url"]`，action 与基线那条不同），且与基线**各记各的**；幂等。"""
    proc = run_body('''
        install_fakes()
        dirty_before = project_row("proj-dirty")
        rc = await run_script("--apply", "--normalize-url", "--by", "agent:demo-peer")
        assert rc == 0, rc
        assert "汇总（apply）：项目=12 applied=6 skipped=6 failed=0 deferred=0 url规整=1（已写）" in OUT_TAIL, OUT_TAIL
        assert "单列写入复核：PASS" in OUT_TAIL, OUT_TAIL

        row = project_row("proj-dirty")
        assert row["upstream_url"] == "https://github.com/o/hit", row["upstream_url"]
        assert row["upstream_known_version"] == "0.1.0", row
        # 除这两列外逐列不变（含 updated_at）
        for col, value in dirty_before.items():
            if col in ("upstream_url", "upstream_known_version"):
                continue
            assert row[col] == value, (col, value, row[col])

        # **两条独立的 activity**：URL 一条、基线一条，changed_keys 各自只记自己那列
        url_acts = activity_rows(F.ACTION_NORMALIZE)
        base_acts = activity_rows(F.ACTION)
        assert len(url_acts) == 1, url_acts
        assert len(base_acts) == 6, base_acts
        det = json.loads(url_acts[0][2])
        assert det["changed_keys"] == ["upstream_url"], det
        assert det["old"] == "https://github.com/o/hit/tree/master" and det["new"] == "https://github.com/o/hit", det
        assert det["rule"].startswith("尾部 /tree/<branch>"), det
        assert all(json.loads(x[2])["changed_keys"] == ["upstream_known_version"] for x in base_acts)

        # 幂等：第二遍都不动
        after1 = snap()
        rc2 = await run_script("--apply", "--normalize-url", "--by", "agent:demo-peer")
        assert rc2 == 0, rc2
        assert snap() == after1, "第二遍 apply 改动了库！"
        assert "applied=0 skipped=12" in OUT_TAIL and "url规整=0" in OUT_TAIL, OUT_TAIL
        assert len(activity_rows()) == 7, activity_rows()
        print("E24-NORMALIZE-APPLY-OK")
        '''
    )
    expect_ok(proc, "E24-NORMALIZE-APPLY-OK")


def test_normalize_url_leaves_illegal_forms_alone():
    """⑤ 只清**合法形态**：`/tree/<branch>/<子路径>`、`.git` 尾巴、非 github 一律不动（连列都不列）。"""
    proc = run_body('''
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("UPDATE projects SET upstream_url='https://github.com/o/hit/tree/main/docs' "
                         "WHERE slug='proj-dirty'")
        install_fakes(tags={"https://github.com/o/hit/tree/main/docs": [{"name": "0.1.0"}]})
        rc = await run_script("--dry-run", "--normalize-url", "--only-project", "proj-dirty")
        assert rc == 0, rc
        assert "没有需要规整的项目" in OUT_TAIL, OUT_TAIL
        assert "url规整=0" in OUT_TAIL, OUT_TAIL
        row = project_row("proj-dirty")
        assert row["upstream_url"] == "https://github.com/o/hit/tree/main/docs", row
        print("E24-NORMALIZE-ILLEGAL-OK")
        '''
    )
    expect_ok(proc, "E24-NORMALIZE-ILLEGAL-OK")


def test_falsifiability_prefix_matching_fills_fake_baseline_in_db():
    """⑩ 可证伪性（DB 级）：把"逐字命中"换成**前缀/包含**匹配 ⇒ 负样例真的被填了假基线。

    即 `test_apply_writes_baseline_column_and_records_evidence` 里
    "proj-miss 必须保持 NULL"那条断言必然变红 —— 证明它不是空转的。
    """
    proc = run_body('''
        install_fakes()
        def bad_match(version, tag_names):
            return any(t == version or (version and version in t) for t in tag_names)
        F.version_is_tag = bad_match                       # 注入坏实现（包含匹配）
        rc = await run_script("--apply", "--only-project", "proj-miss")
        assert rc == 0, rc
        got = project_row("proj-miss")["upstream_known_version"]
        # 坏实现下 exact 那一支就先"命中"了 ⇒ 写进去的是本机版本（= demo 那个前缀陷阱的形态）
        assert got == "4.2.6-rc.2", ("坏实现下假基线被写进去了（这正是「必红」的样子）", got)
        det = json.loads(activity_rows(F.ACTION)[0][2])
        assert det["new"] == "4.2.6-rc.2" and det["changed_keys"] == ["upstream_known_version"], det
        print("E24-FALSIFIABILITY-CONTAINMENT-OK")
        '''
    )
    expect_ok(proc, "E24-FALSIFIABILITY-CONTAINMENT-OK")
