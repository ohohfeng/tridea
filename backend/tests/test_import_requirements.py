"""卡 8588d243：三批导入器（import_requirements.py）解析器单测。

用内嵌 fixture 钉住三种台账格式的关键行为：
- standard：R- 头/引用块/上下文/supersedes/掩码时间留空/文件头说明块排除/无头引用块独立收录
- clash：`## 日期（第N轮）· 主题` 双形态节头、标题进 context、无 r_id、多引用块合并
- tridea：`**R-` 内联与 `## R-` 标题式、标记区不越过本条目（防 lookahead 渗漏误判 source）、
  无引用块显式跳过、非条目 `##` 标题显式注记
- standard 混用：`## R-<id> · 标题` 形态（root 实测）捕获 r_id、r_id 日期兜底
- 通用：同文件字节级去重、source 白名单外跳过、一条头多组引用+上下文并入、
  supersedes 只认纯 R-id（部分取代/文外引用 → 显式告警不建链）、
  wechat 早期内联式空节 → 显式 skip 条目
- apply 保护：指向 :8010 无 --live ⇒ exit 2（不发请求）
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = BACKEND_ROOT / "scripts" / "import_requirements.py"
PYTHON = sys.executable

_spec = importlib.util.spec_from_file_location("import_requirements", SCRIPT)
imp = importlib.util.module_from_spec(_spec)
sys.modules["import_requirements"] = imp
_spec.loader.exec_module(imp)


def parse(text: str, suffix: str = ".md"):
    import tempfile

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p = os.path.join(td, "REQUIREMENTS" + suffix)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        return imp.parse_file(p)


STANDARD = """\
> 合成需求示例 1。

### R-20260924-01 | 2026-09-24 | source: user-original

> 合成需求示例 2。
> 合成需求示例 3。

上下文：合成上下文 4。
supersedes: （无）

---

### R-20260924-02 | 2026-09-24 00:4x | source: synthetic-report

> 合成需求示例 5。
"""

CLASH = """\
# REQUIREMENTS —— clash 格式合成台账

> 合成需求示例 6。

## 2026-09-24 · demo-service 合成命令示例

- 用户原话（逐字）：

  > 合成需求示例 7。

- 拆解：
  1. 更新容器。

## 2026-09-29（第三轮）· 拍板：活动列与批次1补丁照做

- 用户原话（逐字）：

  > 合成需求示例 8。

  > 合成需求示例 9。

- 拆解：
  1. 照做。
"""

TRIDEA = """\
# 需求真源台账 · tridea（REQUIREMENTS）

## 2026-09-23 · 任务板四件事

**R-20260923-01（授权：重建镜像）** 原话逐字：
> 合成需求示例 10。

**R-20260923-05（拍板：步骤功能先隐藏）** 原话选项：
> 合成需求示例 11。

**R-20260923-14（Lead 自报的流程失误，已修 + 立规矩）**
- 事实：提交 abc1234 带进了一条红用例。

## R-20260928-01（拍板：纸条结论允许 AI 代写）

**老板原话（2026-09-28）**：

> 合成需求示例 12。

**上下文**：卡 abcd1234。
"""

ROOT_MIXED = """\
> 合成需求示例 13。

### R-20260924-01 | 2026-09-24 | source: user-original

> 合成需求示例 14。

上下文：合成上下文 15。
supersedes: （无）

---

### 待回填：用户先前对 示例项目说过的话

归档说明（非条目，应进注记）。

---

## R-20260930-01 · 合成组件升级（工作区：X:\\Workspace，示例环境）

**用户原话（逐字）**：

> 合成需求示例 16。

**用户追加（逐字）**：

> 合成需求示例 17。

**归档要点**：过程记录。
supersedes: （无）

---

### R-20261012-04 | 2026-10-12 19:43 | source: user-original

> 合成需求示例 18。

上下文：合成上下文 19。
supersedes: SURVEY.md §4 第 3 条、§7 表（原文有误）
"""

WECHAT_INLINE = """\
# 需求真源台账（REQUIREMENTS）

> 合成需求示例 20。

## 2026-09-23 · 长期排版偏好（警示卡弃红改橙）

- **原话**：「正文 红色背景提示，以后我都想改为"橙色"。」
- **解读**：长期规则。

## 2026-09-29 · 新一轮公告

### R-20260929-01 | 2026-09-29 00:29 | source: user-original

> 合成需求示例 21。

上下文：合成上下文 22。
supersedes: （无）
"""

SUPersedes_MIX = """\
### R-20260929-01 | 2026-09-29 00:29 | source: user-original

> 合成需求示例 23。

### R-20260929-02 | 2026-09-29 00:4x | source: user-original

> 合成需求示例 24。

上下文：合成上下文 25。
supersedes: R-20260929-01
"""


def test_standard_basic_and_preamble():
    fmt, entries, notes = parse(STANDARD)
    assert fmt == "standard"
    assert len(entries) == 2
    e1 = entries[0]
    assert e1.r_id == "R-20260924-01"
    assert e1.occurred_at == "2026-09-24"
    assert e1.source == "user-original"
    # 逐字：两行引用，去 "> " 前缀后原样（含第二行）
    assert e1.verbatim == ("合成需求示例 2。\n"
                           "合成需求示例 3。")
    assert e1.context == "合成上下文 4。"
    assert e1.supersedes is None
    # 文件头说明块排除
    assert any("文件头说明块" in n for n in notes)
    # synthetic-report 不在词表 → 显式 skip
    e2 = entries[1]
    assert e2.skip_reason and "source 不在词表" in e2.skip_reason
    assert e2.occurred_at is None and "掩码" in e2.warnings[0]


def test_clash_multiblock_merge():
    fmt, entries, notes = parse(CLASH)
    assert fmt == "clash"
    assert len(entries) == 2
    e1, e2 = entries
    assert e1.r_id is None and e1.occurred_at == "2026-09-24"
    assert e1.context == "demo-service 合成命令示例"
    assert e1.verbatim == "合成需求示例 7。"
    # 两个引用块按序合并（块间空行分隔），显式告警
    assert e2.occurred_at == "2026-09-29"
    assert "（第三轮）" in e2.context
    assert e2.verbatim == "合成需求示例 8。\n\n合成需求示例 9。"
    assert any("多个引用块" in w for w in e2.warnings)
    # 文件头说明块排除
    assert any("文件头说明块" in n for n in notes)


def test_tridea_mixed_styles():
    fmt, entries, notes = parse(TRIDEA)
    assert fmt == "tridea"
    assert len(entries) == 4
    e1, e2, e3, e4 = entries
    assert e1.r_id == "R-20260923-01"
    assert e1.verbatim == "合成需求示例 10。"
    assert e1.occurred_at == "2026-09-23"  # 节日期兜底
    # 回归：标记区不得越过本条目引用块——e1 是「原话逐字」，不能被
    # 下一条的「原话选项」污染成 user-confirmed-brief
    assert e1.source == "user-original"
    # 原话选项 → user-confirmed-brief
    assert e2.source == "user-confirmed-brief"
    assert e2.verbatim == "合成需求示例 11。"
    # Lead 自报无引用块 → 显式跳过
    assert e3.skip_reason and "无用户原话引用块" in e3.skip_reason
    # `## R-` 标题式：标记行括号日期优先于节日期；**上下文**行追加进 context
    # （标题是条目自身摘要，保留不丢——首条显式行静默追加）
    assert e4.r_id == "R-20260928-01"
    assert e4.occurred_at == "2026-09-28"
    assert e4.verbatim == "合成需求示例 12。"
    assert e4.context == "拍板：纸条结论允许 AI 代写\n卡 abcd1234。"
    assert e4.source == "user-original"


def test_root_mixed_r_heading_and_notes():
    """root 实测混用：`## R-<id> · 标题` 条目 + `### 待回填` 归档说明。"""
    fmt, entries, notes = parse(ROOT_MIXED)
    assert fmt == "standard"
    # 3 个 R- 条目（### ×2 + ## R- ×1）
    live = [e for e in entries if e.skip_reason is None]
    assert [e.r_id for e in live] == ["R-20260924-01", "R-20260930-01", "R-20261012-04"]
    r30 = live[1]
    assert r30.line == 18  # ## R- 头所在行（1-based）
    assert r30.occurred_at == "2026-09-30"  # r_id 日期段解码（显式标注）
    assert any("r_id 日期段" in w for w in r30.warnings)
    assert r30.source == "user-original"
    assert "合成组件升级" in (r30.context or "")
    # 两个引用块按序合并
    assert r30.verbatim == "合成需求示例 16。\n\n合成需求示例 17。"
    assert any("多个引用块" in w for w in r30.warnings)
    # ### 待回填 → 文件注记（显式，不静默）
    assert any("待回填" in n and "归档说明" in n for n in notes)
    # supersedes 文外引用 → 保留原值 + 显式告警，不建链
    e4 = live[2]
    assert e4.supersedes == "SURVEY.md §4 第 3 条、§7 表（原文有误）"
    assert any("非条目引用" in w for w in e4.warnings)


def test_wechat_inline_section_explicit_skip():
    """wechat 早期 `- **原话**：「…」` 内联式节：显式 skip 条目，不静默。"""
    fmt, entries, notes = parse(WECHAT_INLINE)
    assert fmt == "standard"
    assert len(entries) == 2
    e1, e2 = entries
    assert e1.skip_reason and "内联式" in e1.skip_reason
    assert e1.r_id is None
    assert "长期排版偏好" in (e1.context or "")
    assert e1.occurred_at == "2026-09-23"
    assert e2.r_id == "R-20260929-01" and e2.skip_reason is None
    assert e2.verbatim == "合成需求示例 21。"


def test_dedupe_and_open_entry_multiblock():
    """字节级去重 + 打开条目内的第二个引用块并入（不拆新条目）。"""
    text = (
        "### R-20260924-01 | 2026-09-24 | source: user-original\n"
        "\n"
        "> 原话A。\n"
        "\n"
        "### R-20260924-01 | 2026-09-24 | source: user-original\n"
        "\n"
        "> 原话A。\n"
        "\n"
        "### R-20260924-02 | 2026-09-24 | source: user-original\n"
        "\n"
        "> 原话B。\n"
        "\n"
        "> 原话B 的第二条。\n"
    )
    fmt, entries, notes = parse(text)
    assert len(entries) == 3
    live = [e for e in entries if e.skip_reason is None]
    assert len(live) == 2  # 字节级重复的那条被跳过
    assert entries[1].skip_reason and "字节级重复" in entries[1].skip_reason
    # 第二个引用块并入当前条目（有 R- 头在打开状态，不算无头滑落）
    e2 = live[1]
    assert e2.r_id == "R-20260924-02"
    assert e2.verbatim == "原话B。\n\n原话B 的第二条。"
    assert any("多个引用块" in w for w in e2.warnings)


def test_headerless_quote_before_any_header_is_standalone():
    """cur=None 时的无头引用块（standard）→ 独立条目 + 警告（r_id 留空）。"""
    text = (
        "## 2026-10-12 · 某主题\n"
        "\n"
        "> 无头的原话。\n"
        "\n"
        "### R-20261012-01 | 2026-10-12 | source: user-original\n"
        "\n"
        "> 有头的原话。\n"
    )
    fmt, entries, notes = parse(text)
    assert fmt == "standard"
    assert len(entries) == 2
    e1, e2 = entries
    assert e1.r_id is None and e1.verbatim == "无头的原话。"
    assert any("无 R- 头" in w for w in e1.warnings)
    assert e2.r_id == "R-20261012-01"


def test_multi_context_merge_under_one_header():
    """一条头下多组「引用+上下文」（root R-20261011-07 实测 4 组）：全部并入。"""
    text = (
        "### R-20261011-07 | 2026-10-11 21:00 | source: user-original\n"
        "\n"
        "> 第一句原话。\n"
        "\n"
        "上下文：第一组说明。\n"
        "supersedes: （无）\n"
        "\n"
        "> 第二句原话。\n"
        "\n"
        "上下文：第二组说明。\n"
        "supersedes: （无）\n"
    )
    fmt, entries, notes = parse(text)
    assert len(entries) == 1
    e = entries[0]
    assert e.verbatim == "第一句原话。\n\n第二句原话。"
    assert e.context == "第一组说明。\n第二组说明。"
    assert any("第 2 条上下文行" in w for w in e.warnings)
    assert any("多个引用块" in w for w in e.warnings)


def test_supersedes_classification():
    # 纯 R-id → 可建链
    t, w = imp.classify_supersedes("R-20260929-01")
    assert t == "R-20260929-01" and w is None
    # （无）/空 → None
    assert imp.classify_supersedes("（无）") == (None, None)
    assert imp.classify_supersedes("") == (None, None)
    assert imp.classify_supersedes(None) == (None, None)
    # 部分取代语义 → 显式告警、不建链
    t, w = imp.classify_supersedes("R-20260929-01 中的封面选择（文章内容口径不变）")
    assert t is None and w and "部分取代" in w
    # 文外引用 → 显式告警、不建链
    t, w = imp.classify_supersedes("SURVEY.md §4 第 3 条")
    assert t is None and w and "非条目引用" in w


def test_explicit_rid_supersedes_is_captured():
    fmt, entries, notes = parse(SUPersedes_MIX)
    assert len(entries) == 2
    e2 = entries[1]
    assert e2.supersedes == "R-20260929-01"
    assert e2.warnings == [] or all("取代" not in w for w in e2.warnings)


def test_tridea_ai_correction_quote_excluded():
    """tridea 实测 R-20260928-02（复核修复轮）：条目内 ### 小节是 AI 叙事区，
    其下「⚠️ 更正后的表述…」引用块不是用户原话——不得并入 verbatim（来源分立：
    排除 + 显式告警，不入 context 等任何字段）。夹具 = 真实台账文本节选。"""
    text = """\
## R-20260928-02（拍板：combo 的设计初衷 —— 按需匹配，不是自动生成项目）

**老板原话（2026-09-28，逐字）**：

> combo 目前只做推荐建议而已，不要求做成项目。触发用户主动提出要做什么类型的项目，
> ai 再去 combo 素材库里找，结合网络等各方面 推荐合适用户需要的方案。
> 这就是我一开始设计 combo 的初衷，**并不是为了 自动生成项目**，而且根据用户需要来匹配，
> 因为纸条属于用户平时积累的「需求」，如果能从纸条结合的话，大概率就是合适用户操作习惯和需求的，
> 然后加入网络搜索新的技术栈 达到一个完整的方案推荐。

**为什么这条必须进台账**：它是 **combo 的产品方向定义**。

### 拆成四条可实施要求 + 实测差距

> ⚠️ **更正后的表述**（原版把 1、3 写成「方向相反」/「未参与」，那是把供给方当成了问题）：

| # | 老板要求 | 实测现状 |
"""
    fmt, entries, notes = parse(text)
    assert fmt == "tridea"
    assert len(entries) == 1
    e = entries[0]
    # verbatim 恰为 208 字纯用户原话（AI 更正块被 ### 边界排除）
    assert e.verbatim == (
        "combo 目前只做推荐建议而已，不要求做成项目。触发用户主动提出要做什么类型的项目，\n"
        "ai 再去 combo 素材库里找，结合网络等各方面 推荐合适用户需要的方案。\n"
        "这就是我一开始设计 combo 的初衷，**并不是为了 自动生成项目**，而且根据用户需要来匹配，\n"
        "因为纸条属于用户平时积累的「需求」，如果能从纸条结合的话，大概率就是合适用户操作习惯和需求的，\n"
        "然后加入网络搜索新的技术栈 达到一个完整的方案推荐。"
    )
    assert len(e.verbatim) == 208
    assert "更正后的表述" not in e.verbatim
    assert "更正后的表述" not in (e.context or "")
    # 排除必须显式：告警挂在本条上（不再有「多个引用块」合并告警）
    assert not any("多个引用块" in w for w in e.warnings)
    assert any("非用户原话" in w and "来源分立" in w for w in e.warnings)
    assert e.source == "user-original"


def test_json_apply_dead_baseurl_fails_loud():
    """卡 02e4635e：--json+apply 对不可达实例必须 fail-loud——
    JSON 带 error 标记、exit≠0（旧代码对可达实例会提前 return 0 静默空转）。"""
    import json as _json
    r = subprocess.run(
        [PYTHON, str(SCRIPT), "--mode", "apply", "--json",
         "--base-url", "http://127.0.0.1:8031", str(SCRIPT)],
        capture_output=True, text=True, timeout=60, cwd=str(BACKEND_ROOT),
    )
    assert r.returncode != 0, (r.returncode, r.stdout[:300])
    payload = _json.loads(r.stdout)
    assert "error" in payload and "项目映射失败" in payload["error"]


def _free(port):
    import socket
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def test_json_apply_actually_posts_e2e():
    """卡 02e4635e 核心钉子：--json+apply 必须真 POST 落库（旧代码打印报告后
    提前 return 0、零 POST 静默假绿）。隔离实例 8030 + 临时库，e2e：
    ①--json+apply 落库且 post_result 含逐条 post_status/roundtrip；
    ②幂等防护在 JSON 模式同样生效（exit 4 + apply_error）。"""
    import json as _json
    import tempfile
    import time
    import urllib.request

    assert _free(8030), "端口 8030 被占"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        md = os.path.join(td, "REQUIREMENTS.md")
        with open(md, "w", encoding="utf-8", newline="\n") as f:
            f.write(
                "### R-20260101-01 | 2026-01-01 | source: user-original\n\n"
                "> 合成需求示例 14。\n\n"
                "### R-20260101-02 | 2026-01-01 | source: user-original\n\n"
                "> 第二条原话。\n"
            )
        db = os.path.join(td, "e2e.db")
        env = dict(os.environ)
        env.update({"TRIDEA_DB_PATH": db, "PYTHONPATH": str(BACKEND_ROOT),
                    "no_proxy": "127.0.0.1,localhost", "NO_PROXY": "127.0.0.1,localhost"})
        env.pop("HTTP_PROXY", None)
        env.pop("HTTPS_PROXY", None)
        proc = subprocess.Popen(
            [PYTHON, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", "8030"],
            cwd=str(BACKEND_ROOT), env=env, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            up = False
            for _ in range(60):
                try:
                    with op.open("http://127.0.0.1:8030/api/health", timeout=3) as resp:
                        if resp.status == 200:
                            up = True
                            break
                except Exception:
                    pass
                time.sleep(1)
            assert up, "隔离实例未起来"
            # 夹具项目：repo_path = md 所在目录（映射判据）
            req = urllib.request.Request(
                "http://127.0.0.1:8030/api/projects",
                data=_json.dumps({"name": "imp-e2e", "repo_path": td}).encode(),
                headers={"Content-Type": "application/json", "X-Actor": "agent:test"},
                method="POST")
            with op.open(req, timeout=10) as resp:
                assert resp.status == 201

            # ① --json+apply 真落库
            r = subprocess.run(
                [PYTHON, str(SCRIPT), "--mode", "apply", "--json",
                 "--base-url", "http://127.0.0.1:8030", "--by", "agent:test", md],
                capture_output=True, text=True, timeout=120, cwd=str(BACKEND_ROOT))
            assert r.returncode == 0, (r.returncode, r.stdout[-500:], r.stderr[-500:])
            payload = _json.loads(r.stdout)
            pr = payload["post_result"]
            assert pr["ok"] == 2 and pr["fail"] == 0 and pr["mismatch"] == 0, pr
            assert [p["post_status"] for p in pr["posts"]] == [201, 201]
            assert all(p["sha"] for p in pr["posts"])
            assert pr["roundtrip"] and pr["roundtrip"][0]["match"] is True
            assert pr["roundtrip"][0]["expected"] == 2
            with op.open("http://127.0.0.1:8030/api/projects", timeout=10) as resp:
                pid = _json.loads(resp.read())["items"][0]["id"]
            with op.open(
                    f"http://127.0.0.1:8030/api/projects/{pid}/requirements",
                    timeout=10) as resp:
                rows = _json.loads(resp.read())["items"]
            assert len(rows) == 2
            assert [imp.sha256_12(x["verbatim"]) for x in rows] == \
                [p["sha"] for p in pr["posts"]]

            # ② JSON 模式幂等防护：目标项目已有条目 ⇒ exit 4 + apply_error
            r2 = subprocess.run(
                [PYTHON, str(SCRIPT), "--mode", "apply", "--json",
                 "--base-url", "http://127.0.0.1:8030", "--by", "agent:test", md],
                capture_output=True, text=True, timeout=120, cwd=str(BACKEND_ROOT))
            assert r2.returncode == 4, (r2.returncode, r2.stderr[-300:])
            payload2 = _json.loads(r2.stdout)
            assert "已有" in payload2.get("apply_error", "")
            assert payload2.get("post_result") is None
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
            time.sleep(1)


def test_source_paren_note_merges_into_context():
    text = (
        "## 2026-10-15 · 封面\n\n"
        "### R-20261015-02 | 2026-10-15 07:5x | source: user-original（封面纠错）\n"
        "\n"
        "> 插句话，封面好像看不到预览图？\n"
    )
    fmt, entries, notes = parse(text)
    e = entries[0]
    assert e.source == "user-original"
    assert "封面纠错" in (e.context or "")
    assert any("括号注记" in w for w in e.warnings)


def test_apply_live_guard_exit_2():
    """:8010 无 --live ⇒ exit 2，且不发任何请求（保护在连接前判定）。"""
    r = subprocess.run(
        [PYTHON, str(SCRIPT), "--mode", "apply", "--base-url", "http://127.0.0.1:8010",
         str(SCRIPT)],  # 文件随便给一个存在的路径（保护先于文件读取也成立）
        capture_output=True, text=True, timeout=60,
        cwd=str(BACKEND_ROOT),
    )
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    assert "真实服务" in r.stderr


def test_apply_isolated_guard_requires_mode():
    """不选 --mode 直接拒（防误触发写）。"""
    r = subprocess.run(
        [PYTHON, str(SCRIPT), str(SCRIPT)],
        capture_output=True, text=True, timeout=60, cwd=str(BACKEND_ROOT),
    )
    assert r.returncode != 0
