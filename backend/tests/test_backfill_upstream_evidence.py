"""E15（task-30）：存量上游卡 evidence 回填脚本的单测。

脚本本体：`backend/scripts/backfill_upstream_evidence.py`
（容器内跑法：`python -m scripts.backfill_upstream_evidence --dry-run|--apply`）

覆盖卡面 §单测 七条 + 可证伪性自证：
  ① 只动目标元素的键；同卡其它元素与其它字段**逐字节不变**
  ② `state` / `decision_note` / `revision` / `insight_revisions` 不变
  ③ 非 upstream 卡**零触碰**（候选计数里也不出现）
  ④ 幂等：第二次 apply → `applied=0`
  ⑤ dry-run **实测零写入**（脚本自证 + 测试侧独立快照双证）
  ⑥ 采集抛错 ⇒ 该卡 `failed` 且不写；同批其它卡照常 applied（fail-closed 不中断全批）
  ⑦ constraint 元素已存在 → 不重复补（文本漂移时只告警、不改内容）
另加：采集函数**复用与调用顺序**（`_read_local_version` → `_compare_baseline` → `_resolve_latest_version`
→ `_latest_detail`）、E10-补4 基线判据（人工基线 → `baseline_must_match_tag=False`；机器基线 → True）、
`latest_body` 截断与 `latest_body_truncated` 的同源耦合、以及**可证伪性**（把「只增键」换成
「整体覆盖」⇒ 同一套断言必红）。

harness：子进程 + `TRIDEA_DB_PATH` 临时库（database.py 在 import 时绑定进程级 engine，
同进程复用会撞库锁）+ 进程内 monkeypatch 假采集函数（**不打真网、不依赖 /host-ai**）。
**绝不碰真实库**。
"""

import asyncio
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

import scripts.backfill_upstream_evidence as B  # noqa: E402
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402


def test_maintenance_actor_default_is_generic_and_explicit_by_wins():
    assert B.build_parser().parse_args(["--dry-run"]).by == "agent:maintenance"
    assert B.build_parser().parse_args(["--apply", "--by", "agent:demo-maintainer"]).by == "agent:demo-maintainer"

# ---------------------------------------------------------------------------
# 纯函数契约：只增键 / 空值不覆盖 / truncated 与 body 同源
# ---------------------------------------------------------------------------

EXISTING = {
    "type": "upstream",
    "source": "github_releases_api",
    "url": "https://github.com/o/r",
    "latest_version": "v9.9.9",
    "known_version": "v9.0.0",
    "checked_at": "2026-09-20T00:00:00",
    "project_id": "pid-1",
    "project_slug": "p-1",
}


def _assert_add_only_contract(merged: dict, original: dict, *,
                              expect_refreshed: dict | None = None) -> None:
    """① 的核心断言（正例与可证伪性反例共用同一个函数 —— 反例必须在这里变红）。

    **既有键白名单的例外条款（E24-补 / task-44）**：`B.REFRESHABLE_KEYS` 里的既有键**允许被刷新**，
    但调用方必须用 `expect_refreshed` **逐键显式声明**它这次的新值（没声明 = 必须原样）。
    **白名单之外**的既有键仍然**逐键深等** —— 这正是 E16 独立复核"回填不越界"的判据，
    本函数是它的机器化表达：往白名单里加键就会在这里露出来。
    """
    expect_refreshed = dict(expect_refreshed or {})
    outside = set(expect_refreshed) - set(B.REFRESHABLE_KEYS)
    assert not outside, f"声明了白名单外的键要被刷新：{sorted(outside)}（白名单={B.REFRESHABLE_KEYS}）"
    for key, value in original.items():
        assert key in merged, f"既有键 {key} 丢了"
        if key in B.REFRESHABLE_KEYS:
            want = expect_refreshed.get(key, value)
            assert merged[key] == want, f"可刷新键 {key} 值不符：{want!r} -> {merged[key]!r}"
            continue
        assert merged[key] == value, f"既有键 {key} 被改了：{value!r} -> {merged[key]!r}"
    for key in B.NEW_KEYS:
        assert key in merged, f"7 键缺 {key}（老卡键不齐 UI 就渲染不出原因）"


def test_refreshable_keys_whitelist_is_frozen():
    """**白名单必须一眼可见且不许顺手扩大**（E24-补 / task-44 的核心要求）。

    这条是"契约闸"：加键 = 改 E16 复核判据 ⇒ 得先过独立复核并同步改这条测试，
    而不是悄悄 append 一行。`known_version` 在里面的理由写在常量注释里（与 compare 链接同源）。
    """
    assert B.REFRESHABLE_KEYS == ("known_version",), B.REFRESHABLE_KEYS
    # 白名单与"只增键"集合**必须分离**：known_version 是既有键，绝不能混进 NEW_KEYS
    assert "known_version" not in B.NEW_KEYS, B.NEW_KEYS


def test_merge_refreshes_whitelisted_existing_key():
    """① 正例（纯函数级）：元素里 `known_version=null`（生产实测形态）+ 项目有基线 ⇒ **被刷新**；
    同时白名单外的既有键逐键深等。"""
    element = {**EXISTING, "known_version": None}
    collected = {k: "x" for k in B.NEW_KEYS} | {"known_version": "demo-v4.2.6-rc.2"}
    merged, changed = B.merge_upstream_element(element, collected)
    assert merged["known_version"] == "demo-v4.2.6-rc.2", merged
    assert "known_version" in changed, changed
    _assert_add_only_contract(merged, element, expect_refreshed={"known_version": "demo-v4.2.6-rc.2"})
    # 值再变一次也跟得上（基线被人工改过：卡面必须跟着走，别留旧值）
    merged2, changed2 = B.merge_upstream_element(
        merged, {"known_version": "demo-v4.3.1"})
    assert changed2 == ["known_version"] and merged2["known_version"] == "demo-v4.3.1", (changed2, merged2)


def test_merge_never_clears_known_version_with_empty():
    """① 反例：项目基线被清空（`None`/空串/纯空白）时**不许**把卡面既有值抹掉 ——
    与 NEW_KEYS 的"空值不覆盖"同一条纪律。"""
    for empty in (None, "", "   "):
        element = {**EXISTING, "known_version": "demo-v4.2.6-rc.2"}
        merged, changed = B.merge_upstream_element(element, {"known_version": empty})
        assert merged["known_version"] == "demo-v4.2.6-rc.2", (empty, merged)
        assert changed == [], (empty, changed)
    # 同值 ⇒ 不写（幂等的前提）
    element = {**EXISTING, "known_version": "v1.0.0"}
    merged, changed = B.merge_upstream_element(element, {"known_version": "v1.0.0"})
    assert changed == [], changed
    # 键在 collected 里**缺席** ⇒ 一个字不改（连"没解析到项目"的情形也覆盖）
    merged2, changed2 = B.merge_upstream_element({**EXISTING, "known_version": None}, {})
    assert merged2["known_version"] is None and changed2 == [], (merged2, changed2)


def test_merge_leaves_non_whitelisted_existing_keys_alone():
    """② 负例（关键）：白名单**外**的既有键即便"看起来该更新"也**逐键深等**。

    夹具故意把既有键写成"过时值"（`latest_version` 是老版本、手写键没人认识），
    再喂一个**包含同名键**的 collected —— 它们都必须原样不动；`known_version` 是唯一被允许变的。
    """
    element = {**EXISTING, "latest_version": "v0.0.1",
               "known_version": "v9.0.0", "hand_written": "老板手写，别动"}
    collected = {k: "x" for k in B.NEW_KEYS} | {
        "known_version": "v9.1.0",
        "latest_version": "v9.9.9",       # 企图刷新既有键：**必须被挡住**
        "hand_written": "被改掉了",         # 契约外键：**必须被挡住**
        "url": "https://evil.example.com",  # 连 url 也不许动
    }
    merged, changed = B.merge_upstream_element(element, collected)
    assert merged["latest_version"] == "v0.0.1", merged
    assert merged["hand_written"] == "老板手写，别动", merged
    assert merged["url"] == "https://github.com/o/r", merged
    assert changed == ["known_version"] + list(B.NEW_KEYS), changed
    _assert_add_only_contract(merged, element, expect_refreshed={"known_version": "v9.1.0"})


def test_falsifiability_widened_whitelist_is_caught():
    """⑥ 可证伪性：把白名单**扩大一片**（顺手把 `latest_version` 也放进去）⇒ ② 的断言必红。

    拿**同一个断言函数**去查坏实现 —— 它没红才说明"集合外逐键深等"是空转的。
    """
    element = {**EXISTING, "latest_version": "v0.0.1", "known_version": "v9.0.0"}
    collected = {k: "x" for k in B.NEW_KEYS} | {"known_version": "v9.1.0",
                                                "latest_version": "v9.9.9"}
    good, _ = B.merge_upstream_element(element, collected)
    _assert_add_only_contract(good, element, expect_refreshed={"known_version": "v9.1.0"})

    real = B.REFRESHABLE_KEYS
    try:
        B.REFRESHABLE_KEYS = ("known_version", "latest_version")   # 坏实现：放开一片

        def widened_merge(el, col):                                 # 按扩大后的白名单合并
            merged = dict(el)
            changed = []
            for key in list(B.NEW_KEYS) + list(B.REFRESHABLE_KEYS):
                if key in col and merged.get(key) != col[key]:
                    merged[key] = col[key]
                    changed.append(key)
            return merged, changed

        bad, _ = widened_merge(element, collected)
        try:
            _assert_add_only_contract(bad, element, expect_refreshed={"known_version": "v9.1.0"})
        except AssertionError:
            pass
        else:  # pragma: no cover
            raise AssertionError("扩大白名单竟然通过了「集合外逐键深等」断言 —— 测试是空转的")
    finally:
        B.REFRESHABLE_KEYS = real


def test_merge_add_only_keeps_existing_keys():
    """① 纯函数级：7 键补齐，既有键逐字不变，且写进 changed_keys 的只是真正变化的键。"""
    collected = {
        "local_version": "4.2.6-rc.2",
        "local_version_source": "package.json:version",
        "local_tag": "demo-v4.2.6-rc.2",   # E25/task-47：本机最近 tag（与 known 同一把尺子）
        "latest_published_at": "2026-09-20T01:00:00Z",
        "latest_body": "说明正文",
        "latest_body_truncated": False,
        "latest_html_url": "https://github.com/o/r/releases/tag/v9.9.9",
        "latest_compare_url": "https://github.com/o/r/compare/v9.0.0...v9.9.9",
    }
    merged, changed = B.merge_upstream_element(EXISTING, collected)
    _assert_add_only_contract(merged, EXISTING)
    assert changed == list(B.NEW_KEYS), changed
    assert list(merged)[: len(EXISTING)] == list(EXISTING), "既有键顺序也被改动（应原样保留）"


def test_merge_never_overwrites_existing_with_empty():
    """空值/无采集**绝不覆盖**既有值（fail-closed 的数据侧一半）。"""
    element = {**EXISTING, "local_version": "1.2.3", "local_version_source": "package.json:version",
               "latest_published_at": "2026-01-01T00:00:00Z", "latest_body": "旧正文",
               "latest_body_truncated": True, "latest_html_url": "https://old",
               "latest_compare_url": "https://old-compare"}
    collected = {k: None for k in B.NEW_KEYS} | {"latest_body_truncated": False}
    merged, changed = B.merge_upstream_element(element, collected)
    assert merged["local_version"] == "1.2.3", merged
    assert merged["latest_body"] == "旧正文", merged
    assert merged["latest_html_url"] == "https://old", merged
    assert merged["latest_body_truncated"] is True, "body 没更新时截断标记不许掉回 False"
    # 唯一"改动"是**补键**：老卡里没有 `local_tag`（E25/task-47 新增键），按契约补上并置 None
    # —— 这不是"空值覆盖既有值"，既有值一个都没变（上面几条就是证据）
    assert changed == ["local_tag"], changed

    # 另一支（有意为之，不是漏洞）：老卡**缺键**时补键，值可以是 None/False ——
    # 键齐备 UI 才渲染得出「未采集（原因）」；缺键只会显示成"没有这项"。
    merged2, changed2 = B.merge_upstream_element(EXISTING, collected)
    assert changed2 == list(B.NEW_KEYS), changed2
    assert merged2["local_version"] is None and merged2["latest_body_truncated"] is False, merged2


def test_merge_updates_only_when_value_differs():
    element = {**EXISTING, **{k: "same" for k in B.NEW_KEYS},
               "latest_body_truncated": False}
    collected = {**{k: "same" for k in B.NEW_KEYS}, "latest_body_truncated": False}
    merged, changed = B.merge_upstream_element(element, collected)
    assert changed == [], changed  # 值相同 → 不写库（幂等的判据）
    collected2 = {**collected, "local_version": "1.2.4"}
    merged2, changed2 = B.merge_upstream_element(element, collected2)
    assert changed2 == ["local_version"] and merged2["local_version"] == "1.2.4", (changed2, merged2)


def test_plan_appends_constraint_element_only_once():
    """⑦ 纯函数级：已有 constraint 元素 → 不补；文本漂移 → 不补且告警。"""
    with_con = [EXISTING, dict(B.CONSTRAINT_ELEMENT, text="旧文本")]
    plan = B.plan_backfill(with_con, {})
    assert plan["add_constraint"] is False, plan
    assert len(plan["evidence"]) == 2, plan
    assert plan["warnings"] and "不一致" in plan["warnings"][0], plan

    ok = [EXISTING, dict(B.CONSTRAINT_ELEMENT)]
    plan2 = B.plan_backfill(ok, {})
    assert plan2["add_constraint"] is False and plan2["warnings"] == [], plan2

    plan3 = B.plan_backfill([EXISTING], {})
    assert plan3["add_constraint"] is True and len(plan3["evidence"]) == 2, plan3
    assert plan3["evidence"][1] == B.CONSTRAINT_ELEMENT, plan3


def test_falsifiability_overwrite_implementation_is_caught():
    """可证伪性自证：把「只增键」换成「整体覆盖」⇒ 上面那套断言**必然变红**。

    这不是文档声称，而是拿**同一个断言函数**去查一个坏实现 —— 它没红才说明测试是空转的。
    """
    collected = {k: "x" for k in B.NEW_KEYS}

    def overwriting_merge(element, collected):  # 坏实现：整体替换，既有键全丢
        return dict(collected), list(collected)

    good, _ = B.merge_upstream_element(EXISTING, collected)
    _assert_add_only_contract(good, EXISTING)  # 好实现：必须过

    bad, _ = overwriting_merge(EXISTING, collected)
    try:
        _assert_add_only_contract(bad, EXISTING)
    except AssertionError:
        pass
    else:  # pragma: no cover
        raise AssertionError("覆盖式实现竟然通过了「只增键」断言 —— 测试是空转的")


def test_plan_ignores_non_upstream_cards():
    plan = B.plan_backfill([{"type": "note", "id": "n1"}], {})
    assert plan["index"] is None and plan["evidence"] is None, plan
    assert plan["changed_keys"] == [] and plan["add_constraint"] is False, plan


def test_plan_warns_on_multiple_upstream_elements():
    """多 upstream 元素（异常数据）：只处理第一个且**告警**，不静默漏掉第二个。"""
    plan = B.plan_backfill([EXISTING, {**EXISTING, "latest_version": "v10"}], {})
    assert plan["index"] == 0, plan
    assert any("只处理第一个" in w for w in plan["warnings"]), plan
    assert plan["evidence"][1]["latest_version"] == "v10", plan["evidence"][1]


# ---------------------------------------------------------------------------
# 子进程 harness（临时库 + 假采集）
# ---------------------------------------------------------------------------

FAKE_UPSTREAM = '''
        REAL_READ = U._read_local_version
        REAL_DETAIL = U._latest_detail

        CALLS = []
        BODY = "B" * (U.UPSTREAM_BODY_MAX + 137)   # 超长 body → 验证截断与 truncated 标记

        def fake_read(repo_path):
            CALLS.append(("read", repo_path))
            return REAL_READ(repo_path)

        # E25/task-47：本机最近 tag 也必须假（否则会真去跑 `git describe` 打真仓库）。
        # ⚠️ 这里**故意不回落**成 local_version —— 与生产契约同口径：取不到就是 None。
        LOCAL_TAGS = {"/host-ai/__e15_fixture_missing__": None, None: None}

        def fake_local_tag(repo_path):
            CALLS.append(("tag", repo_path))
            return LOCAL_TAGS.get(repo_path, None)

        # 每 URL 的假响应：URL → release dict 或 None（None = 模拟 403/404/空响应）
        REMOTE = {}

        def fake_resolve_factory(urls):
            async def fake_resolve(url):
                CALLS.append(("resolve", url))
                raw = urls.get(url, {})
                if raw is None:
                    U._remember_fetch_raw(url, None, None, None)   # 模拟限流的空响应
                    return None
                U._remember_fetch_raw(url, raw, [{"name": raw.get("tag_name")}], None)
                return raw.get("tag_name")
            return fake_resolve

        def fake_detail(url, baseline, **kw):
            CALLS.append(("detail", url, baseline, kw.get("baseline_must_match_tag")))
            return REAL_DETAIL(url, baseline, **kw)

        RAW = {
            "tag_name": "demo-v4.2.6-rc.2",
            "body": BODY,
            "html_url": "https://github.com/o/r/releases/tag/demo-v4.2.6-rc.2",
            "published_at": "2026-09-20T01:02:03Z",
        }
        RAW2 = {
            "tag_name": "v2.0.0",
            "body": "别的仓库的说明",
            "html_url": "https://github.com/o/r2/releases/tag/v2.0.0",
            "published_at": "2026-09-21T00:00:00Z",
        }

        # 配额探针假实现：序列用尽后重复最后一个值（remaining=None 表示探测不出）
        QUOTA_SEQ = [{"remaining": 57, "reset_epoch": 1800000000, "note": "HTTP 200 (fake)"}]
        PROBES = {"n": 0}

        async def fake_quota():
            PROBES["n"] += 1
            q = QUOTA_SEQ[min(PROBES["n"] - 1, len(QUOTA_SEQ) - 1)]
            return dict(q)

        REAL_QUOTA = B.probe_github_quota          # 真探针（two_bucket 模式要用它）

        def install_two_bucket_probe(reset_epoch=1800003600, anon=0, token=5000):
            """两桶夹具：**匿名桶 anon / token 桶 token**，按请求有没有 Authorization 分桶。

            装的是**假 HTTP 客户端**（不是假探针）—— 这样跑的是**真** `probe_github_quota()`，
            连"探针带没带 header"这件事一起被测到。返回 SEEN 供断言。
            """
            import app.ai.llm as llm
            SEEN = []

            class Resp:
                def __init__(self, remaining):
                    self.status_code = 200
                    self.headers = {"x-ratelimit-remaining": str(remaining),
                                    "x-ratelimit-reset": str(reset_epoch)}
                    self._remaining = remaining

                def json(self):
                    return {"resources": {"core": {"remaining": self._remaining,
                                                   "reset": reset_epoch}}}

            class BucketClient:
                async def get(self, url, **kwargs):
                    tokened = bool((kwargs.get("headers") or {}).get("Authorization"))
                    SEEN.append({"url": url, "kwargs": kwargs, "tokened": tokened})
                    return Resp(token if tokened else anon)

            llm.get_shared_http_client = lambda: BucketClient()
            B.probe_github_quota = REAL_QUOTA       # 两桶模式必须跑真探针
            return SEEN

        def install_fakes(urls=None, quota_seq=None, two_bucket=False, local_tags=None):
            U._read_local_version = fake_read
            U._local_tag = fake_local_tag
            if local_tags is not None:
                LOCAL_TAGS.clear(); LOCAL_TAGS.update(local_tags)
            U._resolve_latest_version = fake_resolve_factory(
                urls if urls is not None else {"https://github.com/o/r": RAW,
                                               "https://github.com/o/r2": RAW2})
            U._latest_detail = fake_detail
            if two_bucket:
                return install_two_bucket_probe()
            if quota_seq is not None:
                QUOTA_SEQ[:] = quota_seq
            B.probe_github_quota = fake_quota      # **绝不打真网**：配额探针也必须假
            return None
'''


def run_backfill_script(body: str, *, by: str = "agent:test",
                        token: str | None = None) -> subprocess.CompletedProcess[str]:
    """子进程内：临时库 → init_db → 执行 body（已绑好 B/U/async_session/Insight/Project）。

    `token=None` ⇒ **显式清掉** `GITHUB_TOKEN`（保证"匿名路径"这条夹具不受父进程环境影响）。
    """
    script = (
        "import asyncio, os, sys, json, sqlite3, hashlib, io, contextlib\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
        "from app.database import init_db, DB_PATH, async_session\n"
        "from app.models.insight import Insight\n"
        "from app.models.project import Project\n"
        "from app.services import upstream_jobs as U\n"
        "import scripts.backfill_upstream_evidence as B\n"
        "\n"
        "def snap():\n"
        "    with sqlite3.connect(DB_PATH) as conn:\n"
        "        names = sorted(r[0] for r in conn.execute(\n"
        "            \"SELECT name FROM sqlite_master WHERE type='table'\"))\n"
        "        counts = {n: conn.execute(f'SELECT COUNT(*) FROM \"{n}\"').fetchone()[0] for n in names}\n"
        "        rows = conn.execute(\n"
        "            'SELECT id, evidence, state, decision_note, revision, title, rationale FROM insights ORDER BY id'\n"
        "        ).fetchall()\n"
        "        tables = conn.execute('SELECT name FROM sqlite_master ORDER BY name').fetchall()\n"
        "    return {'counts': counts, 'insights': rows, 'schema': tables,\n"
        "            'fp': hashlib.sha256(json.dumps(rows, ensure_ascii=False, default=str).encode()).hexdigest()}\n"
        "\n"
        "OUT_TAIL = ''\n"
        "SENT = os.environ.get('GITHUB_TOKEN') or 'ghp_E17_SENTINEL_do_not_leak_0001'\n"
        "\n"
        "async def run_script(*argv):\n"
        "    global OUT_TAIL\n"
        "    buf = io.StringIO()\n"
        "    with contextlib.redirect_stdout(buf):\n"
        "        rc = await B.run(B.build_parser().parse_args(list(argv)))\n"
        "    OUT_TAIL = buf.getvalue()\n"
        "    print(OUT_TAIL, end='')     # 回显：让父进程也能对这些真实输出做断言\n"
        "    return rc\n"
        "\n"
        "def evidence_of(iid):\n"
        "    with sqlite3.connect(DB_PATH) as conn:\n"
        "        return json.loads(conn.execute('SELECT evidence FROM insights WHERE id=?', (iid,)).fetchone()[0])\n"
        "\n"
        "def row_of(iid):\n"
        "    with sqlite3.connect(DB_PATH) as conn:\n"
        "        cur = conn.execute(\n"
        "            'SELECT state, decision_note, revision, title, rationale FROM insights WHERE id=?', (iid,))\n"
        "        return cur.fetchone()\n"
        "\n"
        "def set_evidence(iid, evidence):\n"
        "    # 夹具改数据一律走原生 SQL：ORM 的 identity map 拿旧值比对，改回与已加载值\n"
        "    # 相同的内容时**判不出变化**（实测踩过：重置没落库 → refetch 选中=0）\n"
        "    with sqlite3.connect(DB_PATH) as conn:\n"
        "        conn.execute('UPDATE insights SET evidence=? WHERE id=?',\n"
        "                     (json.dumps(evidence), iid))\n"
        "\n"
        "def activity_count():\n"
        "    with sqlite3.connect(DB_PATH) as conn:\n"
        "        return conn.execute('SELECT COUNT(*) FROM activity_log').fetchone()[0]\n"
        "\n"
        "async def main():\n"
        "    await init_db()\n"
        + textwrap.indent(bodyscript(body), "    ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "backfill.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        if token is not None:
            env["GITHUB_TOKEN"] = token
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str], marker: str) -> None:
    assert_ok(proc)
    assert marker in proc.stdout, f"missing {marker} in stdout:\n{proc.stdout}"


# 公共夹具：一个项目 + 一张老上游卡（缺 7 键）+ 一张非 upstream 卡
SEED = '''
        from datetime import datetime
        proj = Project(name="demo-peer", slug="proj-demo-peer",
                       upstream_url="https://github.com/o/r",
                       upstream_known_version="demo-v4.1.10",
                       repo_path="/host-ai/__e15_fixture_missing__",
                       upstream_checked_at=datetime(2026, 9, 20, 0, 0, 0))
        proj2 = Project(name="plain-proj", slug="proj-plain")
        db = async_session()
        db.add_all([proj, proj2])
        await db.flush()

        OLD_EVIDENCE = [
            {"type": "note", "id": "note-1", "text": "别动我"},
            {"type": "upstream", "source": "github_releases_api", "url": "https://github.com/o/r",
             "latest_version": "demo-v4.2.6-rc.2", "known_version": "demo-v4.1.10",
             "checked_at": "2026-09-20T00:00:00", "project_id": proj.id, "project_slug": "proj-demo-peer"},
        ]
        old_card = Insight(kind="optimize", title="「demo-peer」上游有新版本 v9（升级需老板授权）",
                           target_project_id=proj.id, evidence=OLD_EVIDENCE, rationale="正文…\\n\\n旧约束文案",
                           writer="agent:upstream-check", model="github-releases-api",
                           confidence=1.0, state="snoozed", decision_note="历史决策理由", revision=3)
        plain_card = Insight(kind="optimize", title="非上游卡",
                             target_project_id=proj2.id, evidence=[{"type": "note", "id": "note-9"}],
                             rationale="无关", writer="agent:x", model="m", confidence=0.5)
        db.add_all([old_card, plain_card])
        await db.commit()
        old_id, plain_id = old_card.id, plain_card.id
        BEFORE_PLAIN = evidence_of(plain_id)
        BEFORE_ROW = row_of(old_id)
        BEFORE_ACTIVITY = activity_count()
'''


def test_apply_backfills_only_target_element_and_leaves_rest_byte_identical():
    """① ② ③：apply 后 —— 目标元素补 7 键、既有键与其它元素不动、卡其它字段不动、非上游卡零触碰。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED + '''
        install_fakes()

        SNAP_BEFORE = snap()
        rc = await run_script("--apply", "--by", "agent:demo-peer")
        assert rc == 0, rc
        SNAP_AFTER = snap()

        ev = evidence_of(old_id)
        assert len(ev) == 3, ev                      # 原 2 元素 + 补 1 constraint
        assert ev[0] == {"type": "note", "id": "note-1", "text": "别动我"}, ev[0]
        up = ev[1]
        assert up["latest_version"] == "demo-v4.2.6-rc.2", up          # 既有键一字不改
        assert up["known_version"] == "demo-v4.1.10", up
        assert up["checked_at"] == "2026-09-20T00:00:00", up
        assert up["project_slug"] == "proj-demo-peer", up
        assert up["source"] == "github_releases_api", up
        for key in B.NEW_KEYS:
            assert key in up, (key, up)
        assert up["local_version"] is None and "路径不存在" in up["local_version_source"], up
        assert len(up["latest_body"]) == U.UPSTREAM_BODY_MAX, len(up["latest_body"])
        assert up["latest_body_truncated"] is True, up               # body 超长 → 标记同源
        assert up["latest_published_at"] == "2026-09-20T01:02:03Z", up
        assert up["latest_html_url"].endswith("/releases/tag/demo-v4.2.6-rc.2"), up
        assert up["latest_compare_url"] == "https://github.com/o/r/compare/demo-v4.1.10...demo-v4.2.6-rc.2", up
        assert ev[2] == B.CONSTRAINT_ELEMENT, ev[2]

        # ② state / decision_note / revision / rationale 一字不动
        assert row_of(old_id) == BEFORE_ROW, (row_of(old_id), BEFORE_ROW)
        assert SNAP_AFTER["counts"]["insight_revisions"] == SNAP_BEFORE["counts"]["insight_revisions"] == 0

        # ③ 非 upstream 卡零触碰（evidence 与 activity 计数都只有目标卡那一行新增）
        assert evidence_of(plain_id) == BEFORE_PLAIN, evidence_of(plain_id)
        assert activity_count() == BEFORE_ACTIVITY + 1, activity_count()

        # 采集函数复用与调用顺序 + E10-补4 基线判据（人工基线优先 → must_match=False）
        # 本机版本与本机 tag 各采一次（E25/task-47 起 `tag` 也在其中），随后才是远端抓取
        assert [c[0] for c in CALLS] == ["read", "tag", "resolve", "detail"], CALLS
        detail_calls = [c for c in CALLS if c[0] == "detail"]
        assert detail_calls[0][2] == "demo-v4.1.10" and detail_calls[0][3] is False, CALLS

        # activity 留痕：action 机读 + changed_keys 可读（T-59 词边界已修）
        with sqlite3.connect(DB_PATH) as conn:
            act = json.loads(conn.execute(
                "SELECT detail FROM activity_log WHERE action='backfill_upstream_evidence'").fetchone()[0])
        assert act["insight_id"] == old_id and act["changed_keys"] == list(B.NEW_KEYS), act
        assert act["constraint_added"] is True and act["project_slug"] == "proj-demo-peer", act
        assert "[REDACTED]" not in json.dumps(act, ensure_ascii=False), act
        print("E15-APPLY-MINIMAL-TOUCH-OK")
        '''
    )
    expect_ok(proc, "E15-APPLY-MINIMAL-TOUCH-OK")


def test_idempotent_second_apply_writes_nothing():
    """④ 幂等：第二次 apply → applied=0 / skipped=1，且 activity 不再新增。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED + '''
        install_fakes()

        rc1 = await run_script("--apply")
        assert rc1 == 0, rc1
        after_first = snap()
        act1 = activity_count()
        rc2 = await run_script("--apply")
        assert rc2 == 0, rc2
        after_second = snap()
        assert after_second == after_first, "第二次运行改动了库！"
        assert activity_count() == act1, "第二次运行又写了一条 activity"
        assert "applied=0" in OUT_TAIL, OUT_TAIL
        assert "skipped=1" in OUT_TAIL, OUT_TAIL
        print("E15-IDEMPOTENT-OK")
        '''
    )
    expect_ok(proc, "E15-IDEMPOTENT-OK")


def test_dry_run_writes_nothing_and_self_verifies():
    """⑤ dry-run 零写入：测试侧独立快照一致 + 脚本自证的「零写入复核：PASS」。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED + '''
        install_fakes()

        before = snap()
        rc = await run_script("--dry-run")
        assert rc == 0, rc
        after = snap()
        assert after == before, "dry-run 写库了！"
        assert evidence_of(old_id) == OLD_EVIDENCE, evidence_of(old_id)
        assert activity_count() == BEFORE_ACTIVITY, activity_count()
        assert "零写入复核：PASS" in OUT_TAIL, OUT_TAIL
        assert "待回填" in OUT_TAIL and "补" in OUT_TAIL, OUT_TAIL
        print("E15-DRYRUN-ZERO-WRITE-OK")
        '''
    )
    expect_ok(proc, "E15-DRYRUN-ZERO-WRITE-OK")


def test_collect_error_marks_failed_and_does_not_write_that_card():
    """⑥ 采集抛错 ⇒ 该卡 failed 且不写；同批另一张卡照常 applied（fail-closed 不中断全批）。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED + '''
        install_fakes()
        # 再塞一张可正常回填的上游卡（不同项目、无人工基线 → 走机器基线分支）
        proj3 = Project(name="demo-owner", slug="proj-demo-owner", upstream_url="https://github.com/o/r2",
                        repo_path=None)
        db = async_session()
        db.add(proj3)
        await db.flush()
        ok_card = Insight(kind="optimize", title="ok 卡", target_project_id=proj3.id,
                          evidence=[{"type": "upstream", "latest_version": "v2", "url": "https://github.com/o/r2",
                                     "project_slug": "proj-demo-owner"}],
                          rationale="x", writer="agent:upstream-check", model="m", confidence=1.0)
        db.add(ok_card)
        await db.commit()
        ok_id = ok_card.id

        # 让「第一张卡」的采集在本地版本读取处抛错（repo_path 命中即炸）
        def boom(repo_path):
            raise RuntimeError("模拟磁盘爆炸")
        real_read = U._read_local_version
        def selective(repo_path):
            if repo_path:
                return boom(repo_path)
            return real_read(repo_path)
        U._read_local_version = selective

        before_bad = evidence_of(old_id)
        before_ok = evidence_of(ok_id)
        rc = await run_script("--apply")
        assert rc == 1, f"有 failed 必须非 0，实际 {rc}"
        assert evidence_of(old_id) == before_bad, "失败的卡被写了！"
        assert evidence_of(ok_id) != before_ok, "同一批里正常的卡也该被回填"
        assert "failed=1" in OUT_TAIL, OUT_TAIL
        assert "applied=1" in OUT_TAIL, OUT_TAIL
        assert "模拟磁盘爆炸" in OUT_TAIL, OUT_TAIL
        with sqlite3.connect(DB_PATH) as conn:
            n = conn.execute("SELECT COUNT(*) FROM activity_log WHERE action='backfill_upstream_evidence'").fetchone()[0]
        assert n == 1, n   # 只给成功那张卡留痕
        print("E15-FAIL-CLOSED-OK")
        '''
    )
    expect_ok(proc, "E15-FAIL-CLOSED-OK")


def test_existing_constraint_element_not_duplicated_in_db():
    """⑦ 库里已带 constraint 元素 → 不重复补；文本漂移只告警不改内容。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED + '''
        install_fakes()
        db = async_session()
        card = await db.get(Insight, old_id)
        card.evidence = list(OLD_EVIDENCE) + [dict(B.CONSTRAINT_ELEMENT)]
        await db.commit()

        rc = await run_script("--apply")
        assert rc == 0, rc
        ev = evidence_of(old_id)
        cons = [e for e in ev if e.get("type") == "constraint" and e.get("key") == "upstream_auth_note"]
        assert len(cons) == 1, ev
        assert len(ev) == 3, ev            # 2 原元素 + 1 constraint（没多补第二条）
        assert ev[2] == dict(B.CONSTRAINT_ELEMENT), ev[2]

        # 文本漂移：不补、不改，只告警
        card2 = await db.get(Insight, old_id)
        card2.evidence = [OLD_EVIDENCE[0], dict(OLD_EVIDENCE[1]), dict(B.CONSTRAINT_ELEMENT, text="漂移文本")]
        await db.commit()
        rc2 = await run_script("--apply", "--only-id", old_id)
        assert rc2 == 0, rc2
        ev2 = evidence_of(old_id)
        assert len(ev2) == 3 and ev2[2]["text"] == "漂移文本", ev2
        assert "不一致" in OUT_TAIL, OUT_TAIL
        print("E15-CONSTRAINT-IDEMPOTENT-OK")
        '''
    )
    expect_ok(proc, "E15-CONSTRAINT-IDEMPOTENT-OK")


def test_machine_baseline_requires_tag_match():
    """E10-补4 裁定 B：人工基线缺失时机器基线必须 tags 精确命中才拼 compare（否则不拼）。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED + '''
        install_fakes()
        db = async_session()
        proj = Project(name="no-known", slug="proj-no-known", upstream_url="https://github.com/o/r",
                       repo_path=None, upstream_known_version=None)
        db.add(proj)
        await db.flush()
        card = Insight(kind="optimize", title="机器基线卡", target_project_id=proj.id,
                       evidence=[{"type": "upstream", "latest_version": "demo-v4.2.6-rc.2",
                                  "url": "https://github.com/o/r", "project_slug": "proj-no-known"}],
                       rationale="x", writer="agent:upstream-check", model="m", confidence=1.0)
        db.add(card)
        await db.commit()
        cid = card.id

        rc = await run_script("--apply", "--only-id", cid)
        assert rc == 0, rc
        assert [c for c in CALLS if c[0] == "detail"][0][3] is True, ("机器基线 → baseline_must_match_tag 必须 True", CALLS)
        up = [e for e in evidence_of(cid) if e.get("type") == "upstream"][0]
        # 本机版本读不到（repo_path=None）→ 基线为 None → 不拼 compare；键仍补齐
        assert up["latest_compare_url"] is None, up
        assert up["local_version"] is None and "未填 repo_path" in up["local_version_source"], up
        print("E15-BASELINE-POLICY-OK")
        '''
    )
    expect_ok(proc, "E15-BASELINE-POLICY-OK")


def test_usage_guards():  # noqa: D401
    """fail-closed 用法闸：不给模式 / 非法 actor / 库未初始化 → 退出码 2 且零写入。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED + '''
        install_fakes()
        before = snap()
        # 1) 不给 --dry-run/--apply：argparse 直接拒（SystemExit 2）
        try:
            await run_script()
        except SystemExit as exc:
            assert exc.code == 2, exc.code
        else:
            raise AssertionError("没给模式竟然没报错")
        # 2) 非法 actor
        assert await run_script("--dry-run", "--by", "robot") == 2
        # 3) --only-id 不存在
        assert await run_script("--dry-run", "--only-id", "no-such-id") == 2
        assert snap() == before, "用法闸路径写库了"
        print("E15-USAGE-GUARD-OK")
        '''
    )
    expect_ok(proc, "E15-USAGE-GUARD-OK")


def test_falsifiability_db_level_overwrite_is_observable():
    """可证伪性（DB 级）：把合并换成「整体覆盖」⇒ 库里的既有键真的会没 —— ① 的断言必然红。

    这里不重跑 ① 的全部断言，只证明**违规在 DB 层可见**（否则 ① 是空转的）。
    """
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED + '''
        install_fakes()

        def overwriting_merge(element, collected):
            return dict(collected), list(collected)

        B.merge_upstream_element = overwriting_merge     # 注入坏实现
        rc = await run_script("--apply", "--only-id", old_id)
        assert rc == 0, rc
        ev = evidence_of(old_id)
        up = ev[1]       # 目标元素仍在原下标，但被整体覆盖式实现写成了"只有采集键"的东西
        assert "latest_version" not in up, ("坏实现下既有键应当丢失（这正说明 ① 的断言会变红）", up)
        assert "checked_at" not in up, up
        assert "type" not in up, ("连 type 都丢了 —— DB 层的违规完全可见", up)
        # E24-补（task-44）后 `known_version` 属于**采集键**（白名单可刷新）⇒ 坏实现下它在
        # 而不在，不再是"既有键丢失"的证据（`latest_version`/`checked_at` 仍是）。
        assert up["known_version"] == "demo-v4.1.10", up
        print("E15-FALSIFIABILITY-DB-OK")
        '''
    )
    expect_ok(proc, "E15-FALSIFIABILITY-DB-OK")


# ===========================================================================
# task-31 / E15-补：按 URL 去重 · 配额感知（"取不到"≠"没有"）· --refetch-missing
# ===========================================================================

# 三张上游卡 / 两个项目：卡 A1、A2 同项目同 URL（去重应只抓 1 次），卡 B 另一 URL
SEED_MULTI = '''
        proj_a = Project(name="pa", slug="proj-a", upstream_url="https://github.com/o/r",
                         upstream_known_version="demo-v4.1.10")
        proj_b = Project(name="pb", slug="proj-b", upstream_url="https://github.com/o/r2",
                         upstream_known_version="v1.0.0")
        db = async_session()
        db.add_all([proj_a, proj_b])
        await db.flush()

        def mk(proj, title, state="new", extra=None):
            el = {"type": "upstream", "latest_version": "x", "url": proj.upstream_url,
                  "project_slug": proj.slug}
            if extra:
                el.update(extra)
            return Insight(kind="optimize", title=title, target_project_id=proj.id,
                           evidence=[el], rationale="x", writer="agent:upstream-check",
                           model="m", confidence=1.0, state=state)

        c1 = mk(proj_a, "卡A1", state="snoozed")
        c2 = mk(proj_a, "卡A2")
        c3 = mk(proj_b, "卡B")
        db.add_all([c1, c2, c3])
        await db.commit()
        a1, a2, b1 = c1.id, c2.id, c3.id
        BEFORE = {i: evidence_of(i) for i in (a1, a2, b1)}
        BEFORE_ACT = activity_count()

        def upstream_of(iid):
            return [e for e in evidence_of(iid) if e.get("type") == "upstream"][0]

        def resolve_calls():
            return [c[1] for c in CALLS if c[0] == "resolve"]
'''


def test_dedupe_fetches_each_url_once_per_run():
    """task-31 ①：同项目多卡只抓一次 —— 请求数按 `upstream_url` 去重（60/h 才装得下）。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_MULTI + '''
        install_fakes()

        rc = await run_script("--apply")
        assert rc == 0, rc
        calls = resolve_calls()
        assert len(calls) == 2, ("两个不同 URL 各抓一次（卡 A1/A2 共用一个 URL）", calls)
        assert set(calls) == {"https://github.com/o/r", "https://github.com/o/r2"}, calls
        assert "抓取 2 次（按 upstream_url 去重）" in OUT_TAIL, OUT_TAIL
        assert "复用 1 张卡的采集结果" in OUT_TAIL, OUT_TAIL

        # 三张卡都补齐 7 键，且共用 URL 的两张拿到**同一份**结果（复用不是"另算一遍"）
        for iid in (a1, a2, b1):
            up = upstream_of(iid)
            for key in B.NEW_KEYS:
                assert key in up, (iid, key, up)
            assert up["latest_body"] is not None, (iid, up)
        ua, ub = upstream_of(a1), upstream_of(a2)
        assert ua["latest_body"] == ub["latest_body"], "同 URL 复用应得到完全相同的结果"
        assert ua["latest_html_url"] == ub["latest_html_url"], (ua, ub)
        # 不同项目不同 URL → 各自的结果不同（证明"去重"没有串味）
        assert upstream_of(b1)["latest_html_url"] != ua["latest_html_url"], upstream_of(b1)
        assert activity_count() == BEFORE_ACT + 3, activity_count()
        print("E15-DEDUPE-OK")
        '''
    )
    expect_ok(proc, "E15-DEDUPE-OK")


def test_rate_limited_url_defers_writes_nothing_and_keeps_others_alive():
    """task-31 ②：限流（403 + remaining=0）⇒ **该卡零写入**、计 deferred、退出码 3。

    用 `--only-id` 逐卡跑，避免依赖 `select()` 的行序；三种场景在**同一个库**里跑完，
    顺带证明"限流那卡没被写"与"另一卡照常回填"互不影响。
    """
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_MULTI + '''
        # 场景 1：卡 B 的 URL 返回空响应（403），抓完配额探针报 0 → deferred
        install_fakes(urls={"https://github.com/o/r": RAW, "https://github.com/o/r2": None},
                     quota_seq=[{"remaining": 3, "reset_epoch": 1800000000, "note": "HTTP 200"},
                                {"remaining": 0, "reset_epoch": 1800003600, "note": "HTTP 200"}])
        rc = await run_script("--apply", "--only-id", b1)
        assert rc == 3, f"deferred 应给退出码 3，实际 {rc}"
        assert evidence_of(b1) == BEFORE[b1], "限流卡被写了！"
        up = upstream_of(b1)
        assert "latest_body" not in up, ("限流时连键都不该补（补了就等于把取不到说成没有）", up)
        assert "latest_body_truncated" not in up, up
        assert "deferred=1" in OUT_TAIL and "failed=0" in OUT_TAIL, OUT_TAIL
        assert ("被限流" in OUT_TAIL or "配额耗尽" in OUT_TAIL), OUT_TAIL
        assert "重置于" in OUT_TAIL and "1800003600" in OUT_TAIL, "重置时间必须报出来"
        assert activity_count() == BEFORE_ACT, "deferred 卡不许留 activity"

        # 场景 2：同一库里，正常的卡（另一个 URL）照常回填 —— 单卡受限不影响别的卡
        install_fakes(quota_seq=[{"remaining": 3, "reset_epoch": 1800000000, "note": "HTTP 200"},
                                 {"remaining": 3, "reset_epoch": 1800000000, "note": "HTTP 200"}])
        rc = await run_script("--apply", "--only-id", b1)
        assert rc == 0, rc
        up = upstream_of(b1)
        assert up["latest_body"] == "别的仓库的说明" and up["latest_body_truncated"] is False, up
        assert activity_count() == BEFORE_ACT + 1, activity_count()
        assert evidence_of(a1) == BEFORE[a1] and evidence_of(a2) == BEFORE[a2], "别的卡被牵连了"
        print("E15-THROTTLE-DEFER-OK")
        '''
    )
    expect_ok(proc, "E15-THROTTLE-DEFER-OK")


def test_quota_exhausted_before_fetch_avoids_doomed_requests():
    """配额已经是 0 ⇒ 连请求都不发（省配额），全部 deferred、零写入、退出码 3。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_MULTI + '''
        install_fakes(quota_seq=[{"remaining": 0, "reset_epoch": 1800003600, "note": "HTTP 200"}])

        rc = await run_script("--apply")
        assert rc == 3, f"deferred-only 应给 3，实际 {rc}"
        assert resolve_calls() == [], ("配额为 0 时不该再发注定 403 的请求", resolve_calls())
        assert "deferred=3" in OUT_TAIL and "applied=0" in OUT_TAIL, OUT_TAIL
        assert ("配额不足" in OUT_TAIL or "配额耗尽" in OUT_TAIL), OUT_TAIL
        for iid in (a1, a2, b1):
            assert evidence_of(iid) == BEFORE[iid], (iid, evidence_of(iid))
        assert activity_count() == BEFORE_ACT, activity_count()
        print("E15-QUOTA-PRECHECK-OK")
        '''
    )
    expect_ok(proc, "E15-QUOTA-PRECHECK-OK")


def test_refetch_missing_targets_only_empty_detail_cards():
    """task-31 ③：`--refetch-missing` 只选中"远端详情取不到"的卡，已齐备的卡不碰。

    同时**实测记录**一个反直觉事实：普通 `--apply` 其实也会补这些卡（值不同即会写），
    所以这个模式的价值是**省配额 / 只打该打的卡**，不是"唯一能补的路"（见下游断言）。
    """
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_MULTI + '''
        install_fakes()
        # 卡 A1：模拟线上那 25 张 —— 7 键齐全但远端 4 键全 None（限流那轮写进去的）
        set_evidence(a1, [{"type": "upstream", "latest_version": "demo-v4.2.6-rc.2",
                           "known_version": "demo-v4.1.10", "url": "https://github.com/o/r",
                           "project_slug": "proj-a",
                           "local_version": "4.2.6-rc.2", "local_version_source": "package.json:version",
                           "latest_published_at": None, "latest_body": None,
                           "latest_body_truncated": False, "latest_html_url": None,
                           "latest_compare_url": None}])
        EMPTY_CARD = evidence_of(a1)

        # 先证明"普通 --apply 本来也能补"（值不同即写）—— 免得把新模式当成唯一出路
        rc = await run_script("--dry-run")
        assert rc == 0, rc
        assert OUT_TAIL.count("待回填") == 3, ("普通 apply 其实会补这三张", OUT_TAIL)

        # refetch-missing：只选中 A1（远端 4 键全 None）；A2/B 明细还没齐也算"缺"，故一并选中
        rc = await run_script("--dry-run", "--refetch-missing")
        assert rc == 0, rc
        assert "选中=3" in OUT_TAIL, OUT_TAIL      # 三张都还没取到过详情 → 都该重取
        assert "refetch-missing" in OUT_TAIL, OUT_TAIL

        # 先把 A2、B 正式回填（拿到真详情）
        rc = await run_script("--apply")
        assert rc == 0, rc
        GOOD_A2 = evidence_of(a2)
        GOOD_B = evidence_of(b1)

        # 再把 A1 退回"空详情"状态，验证 refetch 只挑它、且不动已齐备的两张
        set_evidence(a1, EMPTY_CARD)
        assert evidence_of(a1) == EMPTY_CARD, "夹具重置没落库"
        rc = await run_script("--apply", "--refetch-missing")
        assert rc == 0, rc
        assert "选中=1" in OUT_TAIL and "未选中 2 张：明细已有值" in OUT_TAIL, OUT_TAIL
        assert "applied=1" in OUT_TAIL and "skipped=0" in OUT_TAIL, OUT_TAIL
        assert upstream_of(a1)["latest_body"] is not None, upstream_of(a1)
        assert evidence_of(a2) == GOOD_A2, "已齐备的卡被 refetch 动了！"
        assert evidence_of(b1) == GOOD_B, "已齐备的卡被 refetch 动了！"
        print("E15-REFETCH-MISSING-OK")
        '''
    )
    expect_ok(proc, "E15-REFETCH-MISSING-OK")


def test_no_network_defers_remote_keys_without_writes():
    """`--no-network`（省配额预演）：不发请求、远端键按 deferred 处理、零写入、退出码 3。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_MULTI + '''
        install_fakes()
        rc = await run_script("--dry-run", "--no-network")
        assert rc == 3, f"deferred-only 应给 3，实际 {rc}"
        assert resolve_calls() == [], resolve_calls()
        assert "no-network" in OUT_TAIL and "deferred=3" in OUT_TAIL, OUT_TAIL
        assert "零写入复核：PASS" in OUT_TAIL, OUT_TAIL
        for iid in (a1, a2, b1):
            assert evidence_of(iid) == BEFORE[iid], iid
        print("E15-NO-NETWORK-OK")
        '''
    )
    expect_ok(proc, "E15-NO-NETWORK-OK")


def test_dry_run_table_shows_real_state_column():
    """task-31 ④：dry-run 表格要有**真实 `state`** 一列（不必再拿快照库自己对）。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_MULTI + '''
        install_fakes()
        rc = await run_script("--dry-run")
        assert rc == 0, rc
        header = [ln for ln in OUT_TAIL.splitlines() if ln.startswith("卡 id")][0]
        assert "state" in header, header
        row_a1 = [ln for ln in OUT_TAIL.splitlines() if ln.startswith(a1[:8])][0]
        assert "snoozed" in row_a1, row_a1          # 卡 A1 的 state 是 snoozed（夹具里设的）
        row_a2 = [ln for ln in OUT_TAIL.splitlines() if ln.startswith(a2[:8])][0]
        assert "new" in row_a2, row_a2
        print("E15-STATE-COLUMN-OK")
        '''
    )
    expect_ok(proc, "E15-STATE-COLUMN-OK")


def test_falsifiability_without_dedupe_makes_more_requests():
    """可证伪性：把去重拿掉（`fetch_once` 不再走缓存）⇒ 请求数从 2 变 3，去重断言必红。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_MULTI + '''
        install_fakes()

        class MissDict(dict):
            """永远"不命中"的缓存：保留写入，但 `in` 恒为假 → 等于没有缓存。"""

            def __contains__(self, key):
                return False

        class NoDedupeCollector(B.Collector):
            def __init__(self):
                super().__init__()
                self.local_cache = MissDict()
                self.fetch_cache = MissDict()
                self.detail_cache = MissDict()

        B.Collector = NoDedupeCollector        # 注入"不去重"的坏实现（task-31 之前的行为）
        rc = await run_script("--apply")
        assert rc == 0, rc
        calls = resolve_calls()
        assert len(calls) == 3, ("坏实现下每卡各抓一次 → 去重断言（==2）会变红", calls)
        print("E15-FALSIFIABILITY-NO-DEDUPE-OK")
        '''
    )
    expect_ok(proc, "E15-FALSIFIABILITY-NO-DEDUPE-OK")


def test_falsifiability_without_throttle_guard_writes_none_detail():
    """可证伪性：去掉限流保护（空响应也照写）⇒ 卡上出现「键在值空 + truncated=False」的假象，
    即 task-31 ② 的零写入断言必然变红。
    """
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_MULTI + '''
        install_fakes(urls={"https://github.com/o/r": None, "https://github.com/o/r2": RAW2},
                     quota_seq=[{"remaining": 3, "reset_epoch": 1800000000, "note": "HTTP 200"}])

        class NaiveCollector(B.Collector):
            def _judge_empty_raw(self, quota):
                return B.OUTCOME_OK, "旧行为：空响应也照样写"   # 去掉限流保护

        B.Collector = NaiveCollector
        rc = await run_script("--apply", "--only-id", a1)
        assert rc == 0, rc
        up = upstream_of(a1)
        assert "latest_body" in up and up["latest_body"] is None, up
        assert up["latest_body_truncated"] is False, up
        assert "latest_html_url" in up and up["latest_html_url"] is None, up
        assert evidence_of(a1)[0]["latest_version"] == "x", "旧行为下就是这种「有字段没数据」"
        print("E15-FALSIFIABILITY-NO-THROTTLE-GUARD-OK")
        '''
    )
    expect_ok(proc, "E15-FALSIFIABILITY-NO-THROTTLE-GUARD-OK")


def test_probe_reads_x_ratelimit_header_and_fails_soft(monkeypatch):
    """配额探针（进程内真单测）：读 `x-ratelimit-remaining` 响应头；异常一律 fail-soft。"""
    import importlib

    llm = importlib.import_module("app.ai.llm")

    class Resp:
        status_code = 200
        headers = {"x-ratelimit-remaining": "37", "x-ratelimit-reset": "1800003600"}

        def json(self):
            raise ValueError("no json body")     # 只有响应头可用 → 必须回退读头

    class Client:
        async def get(self, url, timeout=None):
            return Resp()

    monkeypatch.setattr(llm, "get_shared_http_client", lambda: Client())
    quota = asyncio.run(B.probe_github_quota())
    assert quota["remaining"] == 37, quota
    assert quota["reset_epoch"] == 1800003600, quota

    class Boom:
        async def get(self, url, timeout=None):
            raise RuntimeError("网络炸了")

    monkeypatch.setattr(llm, "get_shared_http_client", lambda: Boom())
    soft = asyncio.run(B.probe_github_quota())
    assert soft["remaining"] is None and soft["reset_epoch"] is None, soft
    assert "探针失败" in soft["note"], soft


def test_detail_missing_selector_ignores_truncated_flag():
    """选择器判据（纯函数）：只看 4 个内容键 —— `latest_body_truncated=False` **不算**"取到过"。"""
    empty = {"latest_published_at": None, "latest_body": None,
             "latest_body_truncated": False, "latest_html_url": None, "latest_compare_url": None}
    assert B.is_detail_missing(empty) is True
    assert B.is_detail_missing({}) is True
    got = dict(empty, latest_html_url="https://github.com/o/r/releases/tag/v1")
    assert B.is_detail_missing(got) is False


# ===========================================================================
# task-34 / E17-补：配额探针必须读「与抓取同一个桶」
# ===========================================================================

SENTINEL = "ghp_E17_SENTINEL_do_not_leak_0001"


def test_probe_request_headers_match_fetch_bucket(monkeypatch):
    """① 探针的请求头与抓取同源：有 token 带 `Authorization: Bearer <哨兵>`；无 token **不传 headers 关键字**。

    进程内直测**真** `probe_github_quota()`（只把 HTTP 客户端换成记录桩）——
    测的就是"探针到底发了什么"。
    """
    import importlib

    llm = importlib.import_module("app.ai.llm")
    seen: list[dict] = []

    class Resp:
        status_code = 200
        headers = {"x-ratelimit-remaining": "4999", "x-ratelimit-reset": "1800003600"}

        def json(self):
            return {"resources": {"core": {"remaining": 4999, "reset": 1800003600}}}

    class Client:
        async def get(self, url, **kwargs):
            seen.append({"url": url, "kwargs": kwargs})
            return Resp()

    monkeypatch.setattr(llm, "get_shared_http_client", lambda: Client())

    # (a) 无 token（含"设成纯空白"）⇒ 连 headers 关键字都不许出现
    for blank in (None, "", "   "):
        if blank is None:
            monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        else:
            monkeypatch.setenv("GITHUB_TOKEN", blank)
        seen.clear()
        quota = asyncio.run(B.probe_github_quota())
        assert len(seen) == 1, seen
        assert "headers" not in seen[0]["kwargs"], ("匿名路径必须逐字不变", seen[0]["kwargs"])
        assert seen[0]["kwargs"] == {"timeout": 10}, seen[0]["kwargs"]
        assert quota["bucket"] == "匿名桶", quota
        assert quota["remaining"] == 4999, quota

    # (b) 有 token ⇒ 与抓取同一套 header（Bearer + 哨兵）
    monkeypatch.setenv("GITHUB_TOKEN", SENTINEL)
    seen.clear()
    quota = asyncio.run(B.probe_github_quota())
    assert seen[0]["kwargs"]["headers"] == {"Authorization": f"Bearer {SENTINEL}"}, seen[0]["kwargs"]
    assert quota["bucket"] == "token 桶", quota
    # 探针返回值里不许带 token（只能带数字/时间/文案）
    assert SENTINEL not in json.dumps(quota, ensure_ascii=False), quota
    # 与抓取同源这件事本身也有断言：两边都取自 upstream._github_headers()
    assert B.probe_headers() == {"Authorization": f"Bearer {SENTINEL}"}, B.probe_headers()


def test_probe_unknown_does_not_block_fetch(monkeypatch):
    """④ 探针 fail-soft 成 None ⇒ 不判 deferred，照常尝试抓取（靠 403 兜底）。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_MULTI + '''
        install_fakes(quota_seq=[{"remaining": None, "reset_epoch": None,
                                  "note": "探针失败：网络不通", "bucket": "未知"}])
        rc = await run_script("--apply")
        assert rc == 0, f"探针不可知不许阻断抓取，实际 rc={rc}"
        assert "applied=3" in OUT_TAIL and "deferred=0" in OUT_TAIL, OUT_TAIL
        assert resolve_calls(), "探针 None 时仍必须真去抓"
        for iid in (a1, a2, b1):
            assert upstream_of(iid)["latest_body"] is not None, upstream_of(iid)
        print("E17-PROBE-UNKNOWN-OK")
        '''
    )
    expect_ok(proc, "E17-PROBE-UNKNOWN-OK")


def test_pregate_reads_the_same_bucket_as_fetch():
    """③ 「同桶」前置闸：夹具造**匿名桶 0 / token 桶 5000** ⇒ 带 token 时**不得判 deferred**。

    两桶夹具装的是**假 HTTP 客户端**（不是假探针），所以跑的是**真** `probe_github_quota()`：
    "探针带没带 header"与"前置闸读哪个桶"一起被测。
    """
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_MULTI + '''
        # (a) 有 token：探针读到 token 桶 5000 ⇒ 照常抓取并写库
        seen = install_fakes(two_bucket=True)
        assert os.environ.get("GITHUB_TOKEN") == SENT, os.environ.get("GITHUB_TOKEN")
        rc = await run_script("--apply")
        assert rc == 0, f"token 桶有额度就不该 deferred，实际 rc={rc}"
        assert seen and seen[0]["tokened"] is True, ("探针必须带 Authorization", seen[:1])
        assert seen[0]["kwargs"]["headers"]["Authorization"].endswith(SENT), seen[0]
        assert "applied=3" in OUT_TAIL and "deferred=0" in OUT_TAIL, OUT_TAIL
        assert "token 桶" in OUT_TAIL, ("报告要注明读的是哪个桶", OUT_TAIL)
        assert "5000" in OUT_TAIL, OUT_TAIL
        assert resolve_calls(), "必须照常抓取"

        # (b) 反向对照：同一夹具、**去掉 token** ⇒ 抓取也走匿名桶 ⇒ 探针读匿名桶 0 ⇒ 才该 deferred
        set_evidence(a1, BEFORE[a1]); set_evidence(a2, BEFORE[a2]); set_evidence(b1, BEFORE[b1])
        os.environ.pop("GITHUB_TOKEN")
        seen2 = install_fakes(two_bucket=True)
        rc2 = await run_script("--apply")
        assert rc2 == 3, f"匿名桶为 0 且抓取也走匿名桶 ⇒ 应 deferred，实际 rc={rc2}"
        assert seen2 and seen2[0]["tokened"] is False, seen2[:1]
        assert "headers" not in seen2[0]["kwargs"], ("匿名路径不许带 headers 关键字", seen2[0])
        assert "deferred=3" in OUT_TAIL and "applied=0" in OUT_TAIL, OUT_TAIL
        assert "匿名桶" in OUT_TAIL, OUT_TAIL
        print("E17-SAME-BUCKET-OK")
        ''',
        token=SENTINEL,
    )
    expect_ok(proc, "E17-SAME-BUCKET-OK")


def test_falsifiability_probe_without_headers_reads_anonymous_bucket():
    """可证伪性：把探针改回**不带 header**（读匿名桶）⇒ 上面那条的"不得 deferred"必然变红。

    这正是 E17 实现者抓出来的那个缺陷：token 桶还有 5000，却因为匿名桶是 0 而整批 deferred、
    一条都不写库。这里把它注入一遍，把"误判"变成可见的库状态。
    """
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_MULTI + '''
        install_fakes(two_bucket=True)
        B.probe_headers = lambda: {}        # 坏实现：探针不带 Authorization（= 修复前）
        rc = await run_script("--apply")
        assert rc == 3, f"坏实现下会误判成没额度，实际 rc={rc}"
        assert "deferred=3" in OUT_TAIL and "applied=0" in OUT_TAIL, OUT_TAIL
        assert resolve_calls() == [], "坏实现下连抓取都被拦住了（明明有额度却啥也没干）"
        for iid in (a1, a2, b1):
            assert evidence_of(iid) == BEFORE[iid], iid
        assert activity_count() == BEFORE_ACT, activity_count()
        assert "匿名桶" in OUT_TAIL, ("坏实现读的是匿名桶", OUT_TAIL)
        print("E17-FALSIFIABILITY-WRONG-BUCKET-OK")
        ''',
        token=SENTINEL,
    )
    expect_ok(proc, "E17-FALSIFIABILITY-WRONG-BUCKET-OK")


def test_token_sentinel_never_reaches_output_or_db():
    """② 哨兵不出现在任何输出/落库面（探针这次新增了 header，就得再扫一遍泄露面）。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_MULTI + '''
        install_fakes(two_bucket=True)
        rc = await run_script("--apply")
        assert rc == 0, rc
        # 1) 脚本 stdout（含表格、预算行、汇总、deferred 明细）
        assert SENT not in OUT_TAIL, [ln for ln in OUT_TAIL.splitlines() if SENT in ln]
        # 2) 探针返回值
        q = await B.probe_github_quota()
        assert SENT not in json.dumps(q, ensure_ascii=False), q
        # 3) 整个库文件字节（evidence/activity/rationale 全在里头）
        with open(DB_PATH, "rb") as fh:
            blob = fh.read()
        assert SENT.encode() not in blob, "哨兵进库了！"
        assert b"Bearer" not in blob, "连 header 结构都不该落库"
        # 4) 逐行 dump 一遍 insights/activity_log 的文本列（比"文件字节"更明确）
        with sqlite3.connect(DB_PATH) as conn:
            for table in ("insights", "activity_log"):
                rows = conn.execute(f"SELECT * FROM {table}").fetchall()
                assert SENT not in json.dumps(rows, ensure_ascii=False, default=str), table
        print("E17-SENTINEL-CONFIDENTIAL-OK")
        ''',
        token=SENTINEL,
    )
    expect_ok(proc, "E17-SENTINEL-CONFIDENTIAL-OK")


# ===========================================================================
# task-44 / E24-补：`known_version` 进白名单（既有键的唯一例外）
# ===========================================================================

# Synthetic stale evidence: project baseline exists while the card's baseline is null.
SEED_STALE = '''
        proj = Project(name="demo-peer", slug="proj-demo-peer",
                       upstream_url="https://github.com/o/r",
                       upstream_known_version="demo-v4.2.5",
                       repo_path="/host-ai/__e24_fixture_missing__")
        db = async_session()
        db.add(proj)
        await db.flush()
        STALE_EVIDENCE = [
            {"type": "note", "id": "note-1", "text": "别动我"},
            {"type": "upstream", "source": "github_releases_api", "url": "https://github.com/o/r",
             "latest_version": "v0.0.1", "known_version": None,
             "hand_written": "老板手写，别动",
             "checked_at": "2026-09-20T00:00:00", "project_id": proj.id, "project_slug": "proj-demo-peer"},
        ]
        card = Insight(kind="optimize", title="「demo-peer」上游有新版本（升级需老板授权）",
                       target_project_id=proj.id, evidence=STALE_EVIDENCE, rationale="正文…",
                       writer="agent:upstream-check", model="github-releases-api",
                       confidence=1.0, state="snoozed", decision_note="历史决策理由", revision=3)
        db.add(card)
        await db.commit()
        card_id = card.id
        BEFORE_ROW = row_of(card_id)
        BEFORE_ACTIVITY = activity_count()
'''


def test_apply_refreshes_known_version_from_project_baseline():
    """The refreshed known_version must agree with the baseline used in the compare URL; other existing keys and human text remain byte-identical."""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_STALE + '''
        install_fakes()
        rc = await run_script("--apply", "--by", "agent:demo-peer")
        assert rc == 0, rc
        up = [e for e in evidence_of(card_id) if e.get("type") == "upstream"][0]
        # ① 刷新成项目基线
        assert up["known_version"] == "demo-v4.2.5", up
        # **同源**：compare 链接的左侧就是同一个字符串（链接用了基线，卡面必须读得到）
        assert up["latest_compare_url"] == (
            "https://github.com/o/r/compare/demo-v4.2.5...demo-v4.2.6-rc.2"), up
        assert up["latest_compare_url"].split("/compare/")[1].split("...")[0] == up["known_version"]
        # ② 白名单**外**的既有键与手写键逐键深等（`latest_version` 是过时值也不许动）
        assert up["latest_version"] == "v0.0.1", up
        assert up["hand_written"] == "老板手写，别动", up
        assert up["checked_at"] == "2026-09-20T00:00:00" and up["source"] == "github_releases_api", up
        # 其它元素与卡片其它字段不动
        assert evidence_of(card_id)[0] == {"type": "note", "id": "note-1", "text": "别动我"}
        assert row_of(card_id) == BEFORE_ROW, (row_of(card_id), BEFORE_ROW)

        # ③ 留痕：changed_keys 里能看见 known_version，且 refreshed_keys 单独记
        with sqlite3.connect(DB_PATH) as conn:
            act = json.loads(conn.execute(
                "SELECT detail FROM activity_log WHERE action='backfill_upstream_evidence'").fetchone()[0])
        assert "known_version" in act["changed_keys"], act
        assert act["refreshed_keys"] == ["known_version"], act
        tail = OUT_TAIL[-800:]
        assert "既有关键刷新" in OUT_TAIL, tail
        assert "known_version" in OUT_TAIL, tail
        assert "known_version、local_version" in OUT_TAIL, ("表格第一项就是被刷新的既有键", tail)

        # ④ 幂等：第二遍不许再动（否则就是无休止 churn，每次 dry-run 都显示待回填）
        after1 = snap()
        act1 = activity_count()
        rc2 = await run_script("--apply")
        assert rc2 == 0, rc2
        assert snap() == after1, "第二遍 apply 改动了库（known_version 反复 churn）"
        assert activity_count() == act1, "第二遍 apply 又写了 activity"
        assert "applied=0" in OUT_TAIL and "skipped=1" in OUT_TAIL, OUT_TAIL
        print("E24-KNOWN-VERSION-REFRESH-OK")
        '''
    )
    expect_ok(proc, "E24-KNOWN-VERSION-REFRESH-OK")


def test_dry_run_shows_known_version_as_pending_without_writing():
    """②④：dry-run 表格里 `known_version` 出现在"将新增/更新的键"，且**零写入**仍 PASS。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_STALE + '''
        install_fakes()
        before = snap()
        rc = await run_script("--dry-run")
        assert rc == 0, rc
        assert snap() == before, "dry-run 写库了！"
        assert "零写入复核：PASS" in OUT_TAIL, OUT_TAIL
        # 表格里逐字出现待刷新键（验收④）
        row = [ln for ln in OUT_TAIL.splitlines() if "待回填" in ln]
        assert row and "known_version" in row[0], OUT_TAIL
        assert "既有关键刷新" in OUT_TAIL, OUT_TAIL
        assert activity_count() == BEFORE_ACTIVITY, activity_count()
        # 库里仍是 null（dry-run 没写）
        up = [e for e in evidence_of(card_id) if e.get("type") == "upstream"][0]
        assert up["known_version"] is None, up
        print("E24-DRYRUN-KNOWN-VERSION-OK")
        '''
    )
    expect_ok(proc, "E24-DRYRUN-KNOWN-VERSION-OK")


def test_project_baseline_cleared_does_not_wipe_card_known_version():
    """反例（DB 级）：项目基线为空/纯空白 ⇒ **不许**把卡面既有值抹成 null（空值不覆盖）。"""
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_STALE + '''
        install_fakes()
        # 卡片里先有一个真实基线；项目侧被清成纯空白
        keep = [dict(e) for e in STALE_EVIDENCE]
        keep[1]["known_version"] = "demo-v4.1.10"
        set_evidence(card_id, keep)
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("UPDATE projects SET upstream_known_version='   ' WHERE slug='proj-demo-peer'")
        rc = await run_script("--apply")
        assert rc == 0, rc
        up = [e for e in evidence_of(card_id) if e.get("type") == "upstream"][0]
        assert up["known_version"] == "demo-v4.1.10", ("纯空白不许覆盖既有值", up)
        print("E24-KNOWN-VERSION-NOT-WIPED-OK")
        '''
    )
    expect_ok(proc, "E24-KNOWN-VERSION-NOT-WIPED-OK")


def test_falsifiability_widened_whitelist_changes_other_existing_key_in_db():
    """⑥ 可证伪性（DB 级）：把白名单**扩大一片**（顺手带上 `latest_version`）⇒
    上面"白名单外逐键深等"的断言真的会红。

    注入方式：进程内把 `B.REFRESHABLE_KEYS` 扩成两个键（模拟"顺手放开一片"的实现），
    然后断言库里那张卡的 `latest_version` **真的被改了** —— 即那条负向断言在坏实现下必红。
    """
    proc = run_backfill_script(
        FAKE_UPSTREAM + SEED_STALE + '''
        install_fakes()
        B.REFRESHABLE_KEYS = ("known_version", "latest_version")
        # 坏实现：`collect()` 也得给出 latest_version 才会被刷新（真实代码里它不在 collected 里）
        real_collect = B.Collector.collect
        async def padded_collect(self, element, project, *, allow_network=True):
            collected, outcome, note = await real_collect(
                self, element, project, allow_network=allow_network)
            if collected is not None:
                collected = {**collected, "latest_version": "v9.9.9"}
            return collected, outcome, note
        B.Collector.collect = padded_collect
        rc = await run_script("--apply")
        assert rc == 0, rc
        up = [e for e in evidence_of(card_id) if e.get("type") == "upstream"][0]
        assert up["latest_version"] == "v9.9.9", (
            "坏实现下白名单外的既有键被改了（这正是「负向断言必红」的样子）", up)
        assert up["hand_written"] == "老板手写，别动", up      # 契约外键仍不动
        print("E24-FALSIFIABILITY-WHITELIST-OK")
        '''
    )
    expect_ok(proc, "E24-FALSIFIABILITY-WHITELIST-OK")
