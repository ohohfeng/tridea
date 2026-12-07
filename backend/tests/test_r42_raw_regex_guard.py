"""R42 · 传给 re.* 的正则字面量必须是 raw 字符串（防 Python 3.13 SyntaxWarning）。

Python 3.13 把 invalid escape 升为 SyntaxWarning；-W error 下变 SyntaxError。
test_zero_traffic_retirement 用 ast.parse 扫全树，会编译到每一个普通字符串。
守卫按 AST 精确定位「re.compile/search/match/fullmatch/split/sub/findall 的首参」：
只当它是**非 raw 字符串常量且含反斜杠点号转义**才算命中，docstring / Windows 路径不误判。
"""
from __future__ import annotations
import ast, tokenize, io
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
ROOTS = ("app", "migrations", "scripts", "tests")
RE_FUNCS = {"compile", "search", "match", "fullmatch", "split", "sub", "subn", "findall", "finditer"}

def _nonraw_re_literals() -> list[str]:
    bad: list[str] = []
    for root_name in ROOTS:
        root = BACKEND / root_name
        if not root.is_dir():
            continue
        for p in root.rglob("*.py"):
            if "__pycache__" in p.parts:
                continue
            try:
                tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
            except (OSError, UnicodeError, SyntaxError):
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                f = node.func
                is_re = (isinstance(f, ast.Attribute) and f.attr in RE_FUNCS
                         and isinstance(f.value, ast.Name) and f.value.id in ("re", "_re"))
                if not is_re:
                    continue
                a0 = node.args[0]
                if not isinstance(a0, ast.Constant) or not isinstance(a0.value, str):
                    continue
                # 取该字面量在源码里的前缀：含 r ⇒ raw
                seg = ast.get_source_segment(p.read_text(encoding="utf-8"), a0) or ""
                q = min((i for i, c in enumerate(seg) if c in "\"'"), default=len(seg))
                if "r" in seg[:q].lower():
                    continue
                if r"\." in a0.value:
                    bad.append(f"{p.relative_to(BACKEND)}:{a0.lineno} {a0.value[:50]}")
    return bad

def test_01_no_nonraw_re_literal_in_backend_py():
    bad = _nonraw_re_literals()
    assert not bad, "non-raw re literals: " + "; ".join(bad[:5])

def test_02_guard_itself_can_fail():
    """注入一个 re.search 非 raw 反斜杠点号文件 ⇒ 守卫必须报出来（防恒绿）。"""
    probe = BACKEND / "tests" / "_r42_inject_probe.py"
    try:
        probe.write_text("import re\nX = re.search(\"a\\.b\", \"\")\n", encoding="utf-8")
        bad = _nonraw_re_literals()
        assert any("_r42_inject_probe.py" in x for x in bad), "guard missed injected non-raw re literal"
    finally:
        probe.unlink(missing_ok=True)
