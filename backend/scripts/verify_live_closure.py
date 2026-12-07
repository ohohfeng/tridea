#!/usr/bin/env python3
"""R40 · 现役软件闭环验收闸（纯 stdlib，只发 GET，零写入/零外发）。

散落在 25 份 plan 里的「现役是否工作」证据收成一条可重跑命令：
  python backend/scripts/verify_live_closure.py --url http://127.0.0.1:8010
退出码 0=全过 / 1=有失败 / 2=连不上。绝不发 POST/PUT/DELETE，不调 /vision，不碰生产库。
"""
from __future__ import annotations
import argparse, ast, datetime as _dt, json, re, sys, types, urllib.error, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DIST = ROOT / "frontend" / "dist"
NORMAL_ID = "38d5ab53-a078-4f67-9bce-fdfc9a5576b4"
DENIED_ID = "b2f29db0-1068-4e4f-ad59-7a33990dfa4d"

#: 卡 ec190ee7：`normalize_run_view` 的语义真源与它依赖的常量所在文件。
FILES_API = ROOT / "backend" / "app" / "api" / "files.py"
FILE_SCAN_SERVICE = ROOT / "backend" / "app" / "services" / "file_scan.py"

#: `/api/files/runs` 的冻结响应键集（14 键，与 test_file_scan_multiroot.py 同口径）。
RUNS_FROZEN_KEYS = (
    "id", "status", "scanned_count", "new_count", "updated_count", "skipped_links",
    "error_message", "started_at", "finished_at", "normalized", "normalized_from",
    "normalized_reason", "display_finished_at", "stale_seconds",
)

def _get(base: str, path: str):
    """返回 (status, headers_dict, body_bytes)。非 2xx 不抛，供逐条判据使用。"""
    req = urllib.request.Request(base + path, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()

def _json(body: bytes):
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return None

def _literal_consts(path: Path) -> dict:
    """取模块里**顶层字面量**常量（只认 `NAME = <字面量>`，别的形态一律不猜）。"""
    out: dict = {}
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                out[node.targets[0].id] = ast.literal_eval(node.value)
            except (ValueError, SyntaxError, TypeError):
                continue
    return out


def _datetime_bindings(tree: ast.Module) -> dict:
    """按 files.py 自己的 import 形态给 `datetime` 绑定正确的对象（class 或 module）。"""
    out: dict = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "datetime":
            for a in node.names:
                obj = getattr(_dt, a.name, None)
                if obj is not None:
                    out[a.asname or a.name] = obj
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "datetime":
                    out[a.asname or "datetime"] = _dt
    return out


def _normalize_run_view():
    """取出**真身** `normalize_run_view`，返回 (函数, 来源标签)。

    ## 为什么用 AST 抽取，而不是 `from app.api.files import normalize_run_view`

    两条都是实测，不是偏好：

    1. 本脚本文件头写着「纯 stdlib、零写入、不碰生产库」。`import app.api.files`
       在 import 期就算出 `DB_PATH`、对父目录 `mkdir`、建 async engine 指向生产库
       （实测 1.0s，且把生产库路径拉进进程）—— 与这个口径直接冲突。
    2. AST 抽出来的是**同一份源码的同一个函数体**（含 `is_stale` 那一行与默认参数），
       不是正则/文本比对 ⇒ 改坏 stale 分支，判据必 FAIL（变异证据见
       tests/test_verify_live_closure_runs.py::test_03）。

    ## 兜底（绝不静默降级成文本比对）

    抽取失败（例如上游把 `is_stale` 拆成新 helper、或改了 import 形态）⇒ 退回
    **懒 import `app.api.files`** 取真函数重跑；两条路都执行真代码。两条都失败就抛，
    由调用方记 FAIL 并给出诊断，不会假装通过。
    """
    tree = ast.parse(FILES_API.read_text(encoding="utf-8", errors="replace"))
    defs = {n.name: n for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.decorator_list}
    consts = _literal_consts(FILE_SCAN_SERVICE)
    for node in tree.body:                       # files.py 自己的顶层字面量常量
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                consts[node.targets[0].id] = ast.literal_eval(node.value)
            except (ValueError, SyntaxError, TypeError):
                continue
    dt_bind = _datetime_bindings(tree)
    if "normalize_run_view" in defs and dt_bind:
        picked: list[ast.AST] = []
        seen: set[str] = set()
        need = ["normalize_run_view"]
        while need:                              # 传递闭包：函数体里用到的同模块顶层 def 一并取
            name = need.pop()
            if name in seen or name not in defs:
                continue
            seen.add(name)
            picked.append(defs[name])
            for sub in ast.walk(defs[name]):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id in defs:
                    need.append(sub.id)
        ns = {"__name__": "vlc_run_view", **dt_bind, **consts}
        try:
            exec(compile(ast.Module(body=picked, type_ignores=[]), str(FILES_API), "exec"), ns)
            return ns["normalize_run_view"], f"ast:{'+'.join(sorted(seen))}"
        except Exception as exc:  # noqa: BLE001 —— 抽取不出来就退兜底，原因进 detail
            why = f"{type(exc).__name__}: {str(exc)[:80]}"
    else:
        why = "normalize_run_view/datetime 绑定未在源码中定位"
    sys.path.insert(0, str(ROOT / "backend"))    # 兜底：懒 import 真模块
    try:
        from app.api.files import normalize_run_view  # noqa: PLC0415
        return normalize_run_view, f"import(app.api.files) after ast-miss({why})"
    finally:
        sys.path.pop(0)


def _mk_run(*, status: str = "running", started_at=None, finished_at=None) -> types.SimpleNamespace:
    """构造**假 run**（不碰数据库）：只给 normalize_run_view 会读的字段。"""
    return types.SimpleNamespace(
        id="synthetic-run", status=status, scanned_count=0, new_count=0, updated_count=0,
        skipped_links=0, error_message=None, started_at=started_at, finished_at=finished_at,
    )


def _parse_iso(v):
    """响应里的时间串 → naive datetime；解析不了返回 None（判不了，不猜）。"""
    if not v:
        return None
    try:
        return _dt.datetime.fromisoformat(str(v))
    except ValueError:
        return None


def _utcnow_naive() -> _dt.datetime:
    """库里的 started_at 是 **naive UTC**（files.py 用 utcnow），比较基准必须是同一把尺。

    ⚠️ 实测坑：用本地时间 `datetime.now()` 做基准时本机是 UTC+8，age 会被凭空多算 8 小时
    ⇒「刚开跑的 running」被判成 stale，现役一致性那一段就会**假红**。
    """
    return _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)


def _runs_normalized_shape(items: list) -> dict:
    """卡 ec190ee7：`runs_normalized` 的判定体（**零 HTTP**，测试可直接驱动）。

    ## 旧判据为什么必须改（恒假）

    旧：`items[0].get("normalized") is True`。而 `normalize_run_view` 的语义是
    **只有「status=running 且 age > STALE_RUN_SECONDS」才 normalized=True**，
    正常完成的 run 永远 False（tests/test_health_runs_r3.py:353 把这条冻结了）。
    ⇒ 旧判据实际要求「最近一条 run 恰好是 stale running」，而生产常态是 complete
    ⇒ 只要当时没人在跑扫描就恒 FAIL（自引入 commit b7a7497 起）。它长期占着一条
    FAIL 被当噪声看 —— 比恒真更隐蔽。

    ## 新判据 = 正证，两段都必须成立

    ① **逻辑正证**（不依赖库里恰好有什么）：在视图层喂**合成**输入给真函数 ——
       stale running ⇒ failed/normalized=True/normalized_from=running；
       fresh running 与 complete ⇒ normalized=False（对照，防「一律 True」假绿）。
       stale 输入的时刻由**函数自己的默认阈值**算出（`__kwdefaults__`），不写死 1800。
    ② **现役一致性**：真实最近一条 run 的 14 键齐全；再把它按响应字段重建后喂同一个
       真函数，得到的 status/normalized 必须与**服务返回的**逐字相同
       ⇒ 证明「部署中这条视图用的就是仓内这份逻辑」，不是另写一份。

       ⚠️ 重建时必须用**归一前**的 status：`/api/files/runs` 返回的 `status` 是**展示态**
       （stale running 已被归一成 failed），直接拿展示态去重放会必然 mismatch。
       `normalized_from` 正是「原状态」的记录，所以 normalized=True 时按它重放。
       （这条是自测抓出来的：第一版没这么做，于是「最近一条恰好是 stale」那天会**假红**
       —— 等于把旧判据的赌运器反过来又装回去了。）
       时钟差：仅当真实 run 仍 running 且 age 落在 stale±120s 才跳过比较（那时判不了，
       不是逻辑不同），并如实写进 detail。
    """
    notes: list[str] = []
    fn, src = _normalize_run_view()
    stale_seconds = (fn.__kwdefaults__ or {}).get("stale_seconds")
    if not isinstance(stale_seconds, int) or stale_seconds <= 0:
        return {"ok": False, "detail": f"normalize_run_view 默认 stale_seconds 不可用: {stale_seconds!r} ({src})"}
    now = _utcnow_naive()
    # ① 逻辑正证 —— 合成输入，零数据库
    stale = fn(_mk_run(started_at=now - _dt.timedelta(seconds=stale_seconds + 600)), now)
    fresh = fn(_mk_run(started_at=now - _dt.timedelta(seconds=10)), now)
    complete_syn = fn(_mk_run(status="complete", started_at=now - _dt.timedelta(hours=7),
                              finished_at=now - _dt.timedelta(hours=6)), now)
    proof_ok = (stale.get("status") == "failed" and stale.get("normalized") is True
                and stale.get("normalized_from") == "running"
                and fresh.get("status") == "running" and fresh.get("normalized") is False
                and complete_syn.get("status") == "complete" and complete_syn.get("normalized") is False)
    notes.append(f"stale({stale_seconds}+600s)->{stale.get('status')}/normalized={stale.get('normalized')}"
                 f"/from={stale.get('normalized_from')}; fresh->{fresh.get('normalized')}; "
                 f"complete->{complete_syn.get('normalized')}; src={src}")
    # ② 真实最近一条：结构完整性 + 现役视图与仓内逻辑一致
    shape_ok, live_ok = bool(items), True
    if shape_ok:
        it = items[0]
        missing = [k for k in RUNS_FROZEN_KEYS if k not in it]
        shape_ok = not missing and isinstance(it.get("status"), str) and isinstance(it.get("normalized"), bool)
        notes.append(f"live status={it.get('status')} keys={len(it)}/"
                     f"{len(RUNS_FROZEN_KEYS)}" + (f" missing={missing}" if missing else ""))
        started = _parse_iso(it.get("started_at"))
        # 重放要用归一**前**的 status：normalized=True ⇒ 原状态记在 normalized_from
        raw_status = it.get("normalized_from") if it.get("normalized") is True else it.get("status")
        raw_status = raw_status if isinstance(raw_status, str) and raw_status else it.get("status")
        rebuilt = fn(_mk_run(status=raw_status, started_at=started,
                             finished_at=_parse_iso(it.get("finished_at"))), now)
        age = None if started is None else (now - started).total_seconds()
        near_boundary = raw_status == "running" and age is not None and abs(age - stale_seconds) <= 120
        if near_boundary:
            notes.append("live-consistency=skipped(近 stale 边界，秒级时钟差判不了)")
        else:
            live_ok = (rebuilt.get("status") == it.get("status")
                       and rebuilt.get("normalized") == it.get("normalized"))
            notes.append("live-consistency=" + ("match" if live_ok else
                        f"MISMATCH server={it.get('status')}/{it.get('normalized')} "
                        f"replay(raw={raw_status})={rebuilt.get('status')}/{rebuilt.get('normalized')}"))
    else:
        notes.append("runs 列表为空 —— 没有真实 run 可核结构")
    return {"ok": bool(proof_ok and shape_ok and live_ok), "detail": "; ".join(notes)}


def _launcher_probe_shape(*, source_paths: dict[str, Path] | None = None,
                          external_monitor: str = "INCONCLUSIVE") -> dict:
    """R58 第 12 条：只读审计两个启动器的判活形状。

    Each launcher is classified independently:

    * ``real_known_proof`` uses an approved structural JSON contract;
    * ``only_http_200`` is the historical weak shape, retained as a diagnostic;
    * ``changed_re_audit`` is neither known shape and needs a fresh audit.

    The native launcher delegates to ``run_app.py --health-probe``.  The
    container/widget launcher cannot assume the host virtualenv, so it parses
    the fixed loopback response with PowerShell ``ConvertFrom-Json`` and checks
    app/status/ready/db.state explicitly.  A weak or unknown shape never passes
    this gate; the external monitor remains explicitly INCONCLUSIVE.
    """
    repo = Path(__file__).resolve().parents[2]
    overrides = source_paths or {}

    def read(key: str, path: Path) -> str:
        return (overrides.get(key) or path).read_text(encoding="utf-8", errors="replace")

    native = read("launcher_native", repo / "启动tridea（原生）.vbs")
    container = read("launcher_container", repo / "启动tridea（容器+挂件）.vbs")
    run_app = read("run_app", repo / "backend" / "run_app.py")
    deploy = read("verify_native_deploy", repo / "backend" / "scripts" / "verify_native_deploy.py")
    gate_source = read("verify_live_closure", Path(__file__))

    def shared_python_proof(source: str) -> bool:
        lowered = source.lower()
        return all(marker in lowered for marker in (
            "run_app.py", "--health-probe live", "--health-probe ready", "--timeout",
        ))

    def powershell_json_proof(source: str) -> bool:
        lowered = source.lower()
        return all(marker in lowered for marker in (
            "powershell.exe -noprofile -noninteractive -command",
            "convertfrom-json", "/api/health/ready",
            "$response.statuscode -eq", "responsecontentread", "cancellationtokensource",
            "$j -is [system.management.automation.pscustomobject]",
            "$j.app -is [string]", "$j.app -ceq 'tridea'",
            "$j.status -is [string]", "$j.status -ceq 'ok'",
            "$j.ready -is [bool]", "$j.ready -eq $true",
            "$j.db -is [system.management.automation.pscustomobject]",
            "$j.db.state -is [string]", "$j.db.state -ceq 'ok'",
        )) and "new regexp" not in lowered

    run_app_lower = run_app.lower()
    strong_runapp = all(marker in run_app_lower for marker in (
        "def health_response_result", "elif app_name != \"tridea\"",
        "elif status_code != 200 or status != \"ok\"",
        "readiness is not true", "db_state != \"ok\"", "alive is not true",
        "--health-probe", "asyncio.timeout", "trust_env=false", "json.dumps",
        '"db_state"', '"error"',
    ))
    strong_deploy = all(marker in deploy for marker in (
        "required.issubset", "status != db_state", "db_state not in",
    ))
    strong_self = "health_200_capability" in gate_source

    def classify(source: str, *, native_launcher: bool) -> str:
        # Legacy HTTP-only lines varied between launcher revisions; keep both
        # spellings visible as a diagnostic, never as a passing proof.
        lowered = source.lower()
        weak = (
            "xhr.status = 200" in lowered
            or 'code = "200"' in lowered
            or "statuscode = 200" in lowered
        )
        recognized = (shared_python_proof(source) and strong_runapp if native_launcher
                      else powershell_json_proof(source))
        if recognized:
            return "real_known_proof"
        if weak:
            return "only_http_200"
        return "changed_re_audit"

    native_shape = classify(native, native_launcher=True)
    container_shape = classify(container, native_launcher=False)
    facts = {
        "launcher_native": native_shape,
        "launcher_native_proof": "shared_python_json" if native_shape == "real_known_proof" else "n/a",
        "launcher_container": container_shape,
        "launcher_container_proof": "powershell_convertfrom_json" if container_shape == "real_known_proof" else "n/a",
        "run_app": "body_checked" if strong_runapp else "changed_re_audit",
        "verify_native_deploy": "body_checked" if strong_deploy else "changed_re_audit",
        "verify_live_closure": "body_checked" if strong_self else "changed_re_audit",
        "external_monitor": external_monitor,
    }
    # PASS means both launchers have recognized structural proof; a weak shape
    # is an honest FAIL even though it remains a useful diagnostic fact.
    ok12 = (
        native_shape == "real_known_proof"
        and container_shape == "real_known_proof"
        and strong_runapp and strong_deploy and strong_self
        and external_monitor == "INCONCLUSIVE"
    )
    return {"name": "launcher_probe_shape", "ok": bool(ok12), "detail": str(facts)[:400]}


def _ev_health(base: str):
    """判据 1：健康端点强判活（200 + app/status/db.state/capability + 键集）。"""
    s, h, b = _get(base, "/api/health")
    j = _json(b)
    return (s == 200 and isinstance(j, dict)
            and j.get("status") == "ok" and j.get("app") == "Tridea"
            and (j.get("db") or {}).get("state") == "ok"
            and (j.get("db") or {}).get("capability") == "no-fd-proof"
            and {"status", "app", "db", "github_token_configured"}.issubset(j),
            f"status={s} body={b[:120]!r}")


def _ev_root_bundle(base: str):
    """判据 2：根页引用的 bundle 必须与仓内 dist 中同名文件对得上。"""
    s, h, b = _get(base, "/")
    m = re.search(r"assets/(index-[^\"']+\.js)", b.decode("utf-8", "replace"))
    bundle = m.group(1) if m else ""
    exists = (DIST / "assets" / bundle).is_file() if bundle else False
    return (s == 200 and bool(bundle) and exists,
            f"status={s} bundle={bundle} dist_exists={exists}")


def _make_search_ev(query: str, expect: str):
    """判据 3/4：按文件名搜到指定 rel_path（两个样本各一条）。"""
    def ev(base: str):
        s, h, b = _get(base, "/api/files/search?q=" + query + "&limit=20")
        items = (_json(b) or {}).get("items") or []
        return (s == 200 and len(items) >= 1 and any(x.get("rel_path") == expect for x in items),
                f"status={s} items={len(items)}")
    return ev


def _ev_caption_search(base: str):
    """判据 5：按图注内容搜索必须能命中（不是只搜文件名）。"""
    s, h, b = _get(base, "/api/files/search?q=%E6%96%87%E4%BB%B6%E5%B7%A1%E6%A3%80%E7%95%8C%E9%9D%A2&limit=20")
    n = len((_json(b) or {}).get("items") or [])
    return s == 200 and n >= 1, f"status={s} items={n}"


def _ev_normal_detail(base: str):
    s, h, b = _get(base, "/api/files/" + NORMAL_ID)
    j = _json(b) or {}
    return (s == 200 and bool(j.get("caption")) and j.get("has_preview") is True
            and j.get("vision_status") == "ok",
            f"status={s} keys={len(j)} caption={bool(j.get('caption'))}")


def _ev_normal_preview(base: str):
    s, h, b = _get(base, "/api/files/" + NORMAL_ID + "/preview")
    ct = next((v for k, v in h.items() if str(k).lower() == "content-type"), "")
    return s == 200 and "image" in str(ct), f"status={s} ct={ct}"


def _ev_normal_raw(base: str):
    s, h, b = _get(base, "/api/files/" + NORMAL_ID + "/raw")
    return s == 415, f"status={s}"


def _ev_denied_detail(base: str):
    s, h, b = _get(base, "/api/files/" + DENIED_ID)
    j = _json(b) or {}
    return (s == 200 and not j.get("caption") and j.get("has_preview") is False,
            f"status={s} caption={bool(j.get('caption'))} has_preview={j.get('has_preview')}")


def _ev_denied_preview(base: str):
    s, h, b = _get(base, "/api/files/" + DENIED_ID + "/preview")
    return s == 403 and "path_denied" in b.decode("utf-8", "replace"), f"status={s} body={b[:80]!r}"


def _ev_runs_normalized(base: str):
    """判据 11：`runs_normalized`（卡 ec190ee7 起是正证，见 `_runs_normalized_shape`）。"""
    s, h, b = _get(base, "/api/files/runs?limit=1")
    items = (_json(b) or {}).get("items") or []
    if s != 200:
        return False, f"status={s}"
    try:
        rn = _runs_normalized_shape(items)
    except Exception as exc:  # noqa: BLE001 —— 抽不到真函数时记 FAIL 带诊断，绝不崩
        return False, f"status={s} normalizer unavailable: {type(exc).__name__}: {str(exc)[:180]}"
    return rn["ok"], f"status={s} {rn['detail']}"


#: **依赖现役服务**的判据清单 —— 唯一真源。`check()` 在线/离线都遍历它。
#: 元素 = (name, evaluator(base) -> (ok, detail))。加判据只改这里。
#: 第 1 条（health）同时充当可达性探针：它自己就是"服务在不在"的判据，不额外多发请求。
NETWORK_CHECKS: tuple[tuple[str, object], ...] = (
    ("health_200_capability", _ev_health),
    ("root_active_bundle_present", _ev_root_bundle),
    ("filename_search_demo_ui_current", _make_search_ev("demo_ui_current", "agent-work/demo_ui_current.png")),
    ("filename_search_ui_v14_apikey", _make_search_ev("ui_v14_apikey", "agent-work/ui_v14_apikey.png")),
    ("caption_content_search", _ev_caption_search),
    ("normal_detail_caption", _ev_normal_detail),
    ("normal_preview_bytes", _ev_normal_preview),
    ("normal_raw_415", _ev_normal_raw),
    ("denied_detail_no_preview", _ev_denied_detail),
    ("denied_preview_403", _ev_denied_preview),
    ("runs_normalized", _ev_runs_normalized),
)

#: **零 HTTP** 的判据清单（只读仓内源文件）。服务离线时仍必须给出真实结论。
LOCAL_CHECKS: tuple[tuple[str, object], ...] = (
    ("launcher_probe_shape", _launcher_probe_shape),
)


def check(base: str) -> list[dict]:
    """逐条求值，**永远**返回 len(NETWORK_CHECKS)+len(LOCAL_CHECKS) 项。

    ## 为什么要有「清单 vs 求值」两层（2026-11-17，卡 ec190ee7 收口）

    原实现在不可达分支里手抄两条 `add(...)` 就 `return out` ⇒ 离线只返回 2 条，
    在线 12 条。调用方拿到 2 条会以为「闸只有 2 项」，而不是「有 10 项没验成」——
    **信息缺失伪装成正常**，和「恒假判据被当噪声忽略」是同一种病。

    现在：离线时遍历**同一份清单**，每条都如实记 `ok=False` + `unreachable: <异常类型>`
    （= 没验成，不是通过也不是业务失败）；`launcher_probe_shape` 零 HTTP，照常真判定。
    项数在线/离线恒等，加判据只改清单 ⇒ 不会再出现「离线少报几条」。
    """
    out: list[dict] = []
    def add(name, ok, detail=""):
        # R64：160 会把第 12 条的 facts 截在半个 token 上（external_monitor=INCONCLUSIVE 丢失）；
        # 放宽到 400，detail 仍是 str / 键集不变 / R40 按 name+ok 消费不受影响。
        out.append({"name": name, "ok": bool(ok), "detail": str(detail)[:400]})

    def run_local():
        for name, ev in LOCAL_CHECKS:
            try:
                out.append(ev())
            except Exception as exc:  # noqa: BLE001 —— 读不到源文件也要报项，不崩
                add(name, False, f"audit source unreadable: {type(exc).__name__}")

    # 卡 eeb37701：连不上服务时**不得**让整个 check() 崩掉 —— 它是部署闸，
    # 调用方需要拿到「哪一项失败」的诊断，而不是一个 URLError 回溯。
    # 第一项（health）即可达性探针：它抛异常 ⇒ 服务不可达，后面 10 条网络判据
    # 不必再各撞一次墙（死主机上 8s 超时 × 10 会把闸拖到分钟级）。
    first_name, first_ev = NETWORK_CHECKS[0]
    pre: dict = {}
    try:
        pre[first_name] = first_ev(base)
    except Exception as exc:  # noqa: BLE001
        diag = f"unreachable: {type(exc).__name__}: {str(exc)[:200]}"
        for name, _ev in NETWORK_CHECKS:
            add(name, False, diag)
        run_local()
        return out

    for name, ev in NETWORK_CHECKS:
        if name in pre:
            ok, detail = pre[name]
        else:
            try:
                ok, detail = ev(base)
            except Exception as exc:  # noqa: BLE001 —— 单条炸掉不牵连其余项
                ok, detail = False, f"check raised {type(exc).__name__}: {str(exc)[:180]}"
        add(name, ok, detail)
    run_local()
    return out

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8010")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    base = args.url.rstrip("/")
    try:
        results = check(base)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": "unreachable", "detail": str(exc)[:200]}))
        return 2
    failed = [r for r in results if not r["ok"]]
    payload = {"url": base, "total": len(results), "passed": len(results) - len(failed), "failed": len(failed), "results": results}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        for r in results:
            print(("PASS " if r["ok"] else "FAIL ") + r["name"] + ("  " + r["detail"] if not r["ok"] else ""))
        print(f"=> {payload['passed']}/{payload['total']} PASS")
    return 1 if failed else 0

if __name__ == "__main__":
    sys.exit(main())
