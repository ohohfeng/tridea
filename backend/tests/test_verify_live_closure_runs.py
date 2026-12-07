"""Synthetic complete/stale run contracts, real-source mutations and offline inventory.

Only stale running records normalize; complete and fresh running are controls.
Every payload here is synthetic. Normalization runs the actual extracted source;
all mutations use physical copies. Transport success/failure is injected without
any connection, database access or production-state claim.
"""

from __future__ import annotations

import ast
import datetime as _dt
import importlib.util
import shutil
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
GATE = BACKEND_ROOT / "scripts" / "verify_live_closure.py"
#: 只读语义真源；所有变异只能发生在物理 shadow。
FILES_API = BACKEND_ROOT / "app" / "api" / "files.py"
DEAD_URL = "http://synthetic.invalid"

#: Synthetic payload with the complete run response's public fourteen-key shape.
LIVE_COMPLETE_RUN = {
    "id": "synthetic-complete",
    "status": "complete",
    "scanned_count": 3,
    "new_count": 1,
    "updated_count": 2,
    "skipped_links": 0,
    "error_message": None,
    "started_at": "2000-01-01T00:00:00",
    "finished_at": "2000-01-01T00:01:00",
    "normalized": False,
    "normalized_from": None,
    "normalized_reason": None,
    "display_finished_at": None,
    "stale_seconds": 1800,
}

#: Synthetic stale running: failed display status and explicit pre-normalized status.
#: 时间必须**相对现在**算：库里的 started_at 是 naive UTC，写死日期会在几小时后过期
#: （第一版写死 00:00 就踩了：跑起来时它落在「未来」⇒ age 为负 ⇒ 不是 stale ⇒ 假红）。
def _stale_run(hours_ago: int = 7) -> dict:
    started = _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None) - _dt.timedelta(hours=hours_ago)
    return {
        **LIVE_COMPLETE_RUN,
        "id": "synthetic-stale",
        "status": "failed",
        "normalized": True,
        "normalized_from": "running",
        "normalized_reason": "stale: running > 1800s (process restart?)",
        "started_at": started.isoformat(),
        "finished_at": None,
        "display_finished_at": started.isoformat(),
    }


LIVE_STALE_RUN = _stale_run()


def _load_gate(name: str = "vlc_runs", *, path: Path = GATE):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _offline_gate(name, monkeypatch):
    """Synthetic transport failure; never connect even to an assumed dead port."""
    from urllib.error import URLError
    mod = _load_gate(name)
    def unreachable(*_args, **_kwargs):
        raise URLError("synthetic offline transport")
    monkeypatch.setattr(mod, "_get", unreachable)
    return mod


# ── 1. 正常态必须 PASS（旧实现恒 FAIL 的那一态）─────────────────────────────

def test_01_complete_latest_run_passes():
    """最近一条 run 是 complete ⇒ `runs_normalized` 必须 PASS。

    修复前：判据要求 `items[0].normalized is True`，complete 恒 False ⇒ FAIL。
    Complete is a synthetic control that must remain unnormalized.
    """
    r = _load_gate()._runs_normalized_shape([LIVE_COMPLETE_RUN])
    assert r["ok"] is True, f"complete 态必须 PASS，实际 {r}"
    # 正证确实被执行了，而不是「结构对上了就放过」
    assert "stale(" in r["detail"] and "normalized=True" in r["detail"], r["detail"]
    assert "live-consistency=match" in r["detail"], r["detail"]


def test_02_stale_latest_run_passes_too():
    """最近一条恰好是 stale running（历史判据唯一能过的情形）仍必须 PASS。

    防「把判据换成另一种赌运气」：两种真实形态都得过。
    """
    r = _load_gate()._runs_normalized_shape([LIVE_STALE_RUN])
    assert r["ok"] is True, f"stale 态也必须 PASS，实际 {r}"


# ── 2. 变异红：改坏 stale 分支 ⇒ 判据必 FAIL ────────────────────────────────

def _mutate_files_api(tmp_path: Path, mutate) -> Path:
    """把 files.py 复制到临时目录并施加变异，返回副本路径。

    ⚠️ **不直接改仓内文件**：`verify_live_closure.py` 的取数路径指向真实
    `app/api/files.py`，直接改会被并发跑的其它测试（以及服务本身）看到。
    做法是给闸模块**打桩它的源文件路径**，让它读变异副本 —— 判据仍然走
    「AST 抽真函数 → exec 真代码」的同一条链，只是源码内容被改坏。
    """
    dst = tmp_path / "files_mutated.py"
    shutil.copyfile(FILES_API, dst)
    src = dst.read_text(encoding="utf-8")
    mutated = mutate(src)
    assert mutated != src, "变异未生效（替换串没命中）—— 本用例会变成假绿"
    dst.write_text(mutated, encoding="utf-8")
    return dst


def _run_on_mutated(tmp_path: Path, mutate, items=None):
    mod = _load_gate("vlc_runs_mut")
    mod.FILES_API = _mutate_files_api(tmp_path, mutate)   # 只改取数源，不改判据
    return mod._runs_normalized_shape(items if items is not None else [LIVE_COMPLETE_RUN])


def test_03_mutation_stale_branch_broken_goes_red(tmp_path):
    """变异 A：`is_stale` 加 `and False` ⇒ stale 输入不再归一 ⇒ 判据必须 FAIL。

    这是本卡最重要的判据：证明新判据**能失败**，不是又一个恒绿装饰。
    """
    r = _run_on_mutated(
        tmp_path,
        lambda s: s.replace(
            'is_stale = run.status == "running" and age is not None and age > stale_seconds',
            'is_stale = run.status == "running" and age is not None and age > stale_seconds and False',
        ),
    )
    assert r["ok"] is False, f"stale 分支被改坏后判据必须 FAIL，实际 {r}"
    assert "normalized=False" in r["detail"], r["detail"]


def test_04_mutation_always_normalized_goes_red(tmp_path):
    """变异 B：把归一改成「一律 True」⇒ fresh/complete 对照必须抓住（防假绿反方向）。

    只验「stale ⇒ True」是不够的：一个 `return {**base, "normalized": True}` 的
    实现也能过；正证里的两条 False 对照就是为它准备的。
    """
    def mutate(src: str) -> str:
        return src.replace(
            '    if not is_stale:\n        return base',
            '    if not is_stale:\n        return {**base, "normalized": True}',
        )

    r = _run_on_mutated(tmp_path, mutate)
    assert r["ok"] is False, f"一律归一为 True 时判据必须 FAIL，实际 {r}"


def test_05_mutation_live_view_drift_goes_red(tmp_path):
    """变异 C：只改 stale 分支的 `normalized` 字段值 ⇒ 现役一致性也必须抓到。

    这一条钉的是「部署中的服务与仓内逻辑同一份」：合成正证可能恰好没被这次
    改坏（比如只改了 stale 的 status），但真实那条 run 的重放结果会对不上。
    """
    mod = _load_gate("vlc_runs_drift")
    # 服务返回的是「按仓内原逻辑」算出的 complete/False，这里注入一个不匹配的实现
    r = mod._runs_normalized_shape([{**LIVE_COMPLETE_RUN, "normalized": True}])
    assert r["ok"] is False, f"现役响应与仓内逻辑不一致时判据必须 FAIL，实际 {r}"
    assert "MISMATCH" in r["detail"], r["detail"]


# ── 3. 判据零 HTTP / 零数据库 ───────────────────────────────────────────────

def test_06_shape_check_makes_no_http_calls(monkeypatch):
    """`_runs_normalized_shape()` 必须**零 HTTP**：它只做视图层计算。

    与 `test_r58_audit_isolation.py` 同口径：patch 最底层 `urllib.request.urlopen`，
    只要真发请求就必然经过它。
    """
    import urllib.request

    calls = {"n": 0}

    def boom(req, *a, **kw):
        calls["n"] += 1
        raise AssertionError(f"判据不该发 HTTP：{req!r}")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    r = _load_gate("vlc_runs_nonet")._runs_normalized_shape([LIVE_COMPLETE_RUN])
    assert r["ok"] is True, r
    assert calls["n"] == 0, f"判据发了 {calls['n']} 次 HTTP"


def test_07_gate_never_opens_the_production_db():
    """闸脚本的取数路径不得 import `app.database`（那会绑定生产库 engine）。

    这是把 `_normalize_run_view()` 选 AST 抽取而不是 `import app.api.files`
    的理由写成机械断言：否则「纯 stdlib、不碰生产库」的口径就破了。
    """
    src = GATE.read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    # 只在兜底分支里允许懒 import app.api.files；顶层不许出现任何 app.* 依赖
    top_level = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level.add(node.module)
    assert not [m for m in top_level if m.startswith("app")], f"顶层不许 import app.*：{top_level}"
    assert "app.database" not in imported, "闸脚本不得 import app.database（会建生产库 engine）"
    assert "sqlalchemy" not in imported, "闸脚本必须保持纯 stdlib"


def test_08_normalizer_is_real_code_not_text_match():
    """取到的是**真函数**（可调用 + 有默认参数），不是文本比对/正则。"""
    fn, src = _load_gate("vlc_runs_real")._normalize_run_view()
    assert callable(fn), src
    assert (fn.__kwdefaults__ or {}).get("stale_seconds") == 1800, (src, fn.__kwdefaults__)
    assert "ast:" in src, f"应走 AST 抽取（同一份源码的真身），实际来源 {src!r}"


def test_09_empty_runs_list_is_red():
    """空列表：没有真实 run 可核结构 ⇒ FAIL（但原因是「空」，不是逻辑不过）。"""
    r = _load_gate("vlc_runs_empty")._runs_normalized_shape([])
    assert r["ok"] is False, r
    assert "空" in r["detail"] or "empty" in r["detail"], r["detail"]


def _physical_gate_tree(tmp_path):
    """Keep real repo-relative lookup wiring while changing only disposable bytes."""
    repo = BACKEND_ROOT.parent
    shadow = tmp_path / "repo"
    paths = (
        "backend/scripts/verify_live_closure.py", "backend/app/api/files.py",
        "backend/app/services/file_scan.py", "backend/run_app.py",
        "backend/scripts/verify_native_deploy.py", "启动tridea（原生）.vbs",
        "启动tridea（容器+挂件）.vbs",
    )
    for relative in paths:
        destination = shadow / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo / relative, destination)
        assert destination.read_bytes() == (repo / relative).read_bytes()
        assert not destination.samefile(repo / relative)
    return shadow


# ── 3.5 Real relative lookup in a physical shadow; original files stay read-only ──

def test_11_mutation_on_real_source_is_red_then_green(tmp_path):
    """Real lookup in a complete source shadow: green, stale mutation red, restored green."""
    import hashlib
    source_hash = hashlib.sha256(FILES_API.read_bytes()).hexdigest()
    shadow = _physical_gate_tree(tmp_path)
    gate = shadow / "backend/scripts/verify_live_closure.py"
    files = shadow / "backend/app/api/files.py"
    original = files.read_bytes()
    needle = b'is_stale = run.status == "running" and age is not None and age > stale_seconds'
    assert original.count(needle) == 1, "stale mutation must identify one real branch"
    module = _load_gate("vlc_runs_real_green", path=gate)
    assert module.FILES_API == files
    assert module._runs_normalized_shape([LIVE_COMPLETE_RUN])["ok"] is True
    files.write_bytes(original.replace(needle, needle + b" and False", 1))
    red = _load_gate("vlc_runs_real_red", path=gate)._runs_normalized_shape([LIVE_COMPLETE_RUN])
    assert red["ok"] is False, red
    assert "normalized=False" in red["detail"], red["detail"]
    files.write_bytes(original)
    green = _load_gate("vlc_runs_real_green2", path=gate)._runs_normalized_shape([LIVE_COMPLETE_RUN])
    assert green["ok"] is True, green
    assert hashlib.sha256(FILES_API.read_bytes()).hexdigest() == source_hash


# ── 4. 服务离线仍可用（上一轮的兜底不许弄坏）───────────────────────────────

def test_10_check_survives_unreachable_server(monkeypatch):
    """Synthetic transport refusal returns diagnostics without raising or connecting."""
    results = _offline_gate("vlc_runs_dead", monkeypatch).check(DEAD_URL)
    assert isinstance(results, list) and results, results
    assert any(r["name"] == "health_200_capability" and not r["ok"] for r in results), results


# ── 5. 离线完整性：项数在线==离线（卡 ec190ee7 收口，lead 2026-11-17 指出的缺口）──

def test_12_offline_item_count_equals_manifest(monkeypatch):
    """离线时**必须报全部判据**（各条 ok=False），不是只剩 2 条。

    修复前：不可达分支手抄 `add(health)` + `add(launcher)` 后直接 return ⇒ 2 条。
    调用方拿到 2 条会以为「闸只有 2 项」，而不是「有 10 项没验成」——
    信息缺失伪装成正常，与「恒假判据被当噪声」同病。

    判据：离线项数 == 清单长度（在线离线同一份清单，见 `NETWORK_CHECKS`/`LOCAL_CHECKS`）。
    """
    mod = _offline_gate("vlc_runs_offline_count", monkeypatch)
    manifest = list(mod.NETWORK_CHECKS) + list(mod.LOCAL_CHECKS)
    offline = mod.check(DEAD_URL)
    assert len(offline) == len(manifest), (
        f"离线只报 {len(offline)} 条，清单有 {len(manifest)} 条 —— "
        f"缺的是 {[n for n, _ in manifest] and sorted({n for n, _ in manifest} - {r['name'] for r in offline})}")
    assert [r["name"] for r in offline] == [n for n, _ in manifest], "顺序/名称必须与清单一致"
    # 依赖网络的必须如实报 ok=False + 诊断；零 HTTP 的必须仍给真实结论
    for r in offline:
        if r["name"] in dict(manifest) and r["name"] != "launcher_probe_shape":
            assert r["ok"] is False, f"{r['name']} 离线时应 ok=False，实际 {r}"
            assert "unreachable" in r["detail"], f"{r['name']} 应写明 unreachable，实际 {r['detail']!r}"
    shape = next(r for r in offline if r["name"] == "launcher_probe_shape")
    assert shape["ok"] is True, f"launcher_probe_shape 零 HTTP，离线不该受影响：{shape}"


def test_13_offline_count_equals_online_count(monkeypatch):
    """Synthetic responses and synthetic refusal traverse the same complete inventory."""
    from urllib.error import URLError
    replay = importlib.util.spec_from_file_location("vlc_count_replay", Path(__file__).with_name("test_r40_live_closure_gate.py"))
    fixture = importlib.util.module_from_spec(replay)
    replay.loader.exec_module(fixture)
    mod = _load_gate("vlc_runs_count_cmp")
    def response(_base, path):
        status, content_type, body = fixture._payload(path)
        return status, {"Content-Type": content_type}, body
    monkeypatch.setattr(mod, "_get", response)
    online = mod.check("http://synthetic.invalid")
    def unreachable(*_args, **_kwargs):
        raise URLError("synthetic offline transport")
    monkeypatch.setattr(mod, "_get", unreachable)
    offline = mod.check(DEAD_URL)
    assert [r["name"] for r in online] == [r["name"] for r in offline], (
        f"在线 {len(online)} 条 vs 离线 {len(offline)} 条 —— 判据清单必须同一份")
    assert len(online) >= 12, online


def test_14_mutation_dropping_a_check_goes_red(monkeypatch):
    """变异：让离线路径**漏报**判据 ⇒ 本契约必须转红（证明 test_12 有牙）。

    做法：不改判据本身，只把 `check()` 的第一条（可达性探针）打成必抛，逼它走
    离线分支；再用「旧实现」的返回形状（只报 health + launcher 两条）冒充离线结果，
    断言 test_12 用的那条契约在这里**确实会失败**。

    这样证明的是：契约绑的是「清单长度 vs 实际返回项数」这个可失败的关系，
    不是硬编码 12 —— 以后加判据忘了在离线路径产出，项数对不上就红。
    """
    mod = _offline_gate("vlc_runs_manifest_mut", monkeypatch)
    manifest = list(mod.NETWORK_CHECKS) + list(mod.LOCAL_CHECKS)

    # Deliberately incomplete synthetic return: only health + launcher rows.
    buggy = [
        {"name": "health_200_capability", "ok": False, "detail": "unreachable: URLError"},
        {"name": "launcher_probe_shape", "ok": True, "detail": "{}"},
    ]
    contract = len(buggy) == len(manifest)
    assert contract is False, (
        "契约必须能识破「离线只报 2 条」的旧实现；若这里为 True，说明契约是假的")

    # 正向：真实实现下契约成立
    real = mod.check(DEAD_URL)
    assert len(real) == len(manifest), f"{len(real)} != {len(manifest)}"

    # 摘掉一条网络判据 ⇒ 清单变短，契约仍成立（说明它跟随清单，不是硬编码）
    monkeypatch.setattr(mod, "NETWORK_CHECKS",
                        tuple(c for c in mod.NETWORK_CHECKS if c[0] != "denied_preview_403"))
    shrunk = mod.check(DEAD_URL)
    assert "denied_preview_403" not in [r["name"] for r in shrunk], shrunk
    assert len(shrunk) == len(mod.NETWORK_CHECKS) + len(mod.LOCAL_CHECKS), (
        "项数必须等于清单长度；硬编码 12 的写法在这里会红")
    assert len(shrunk) == len(manifest) - 1, (len(shrunk), len(manifest))
