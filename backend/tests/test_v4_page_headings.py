"""静态检查 V4Shell 和桌面路由页面中的 JSX 标题与字面类名。"""

import re
from pathlib import Path

import pytest


SRC = Path(__file__).resolve().parents[2] / "frontend" / "src"
COMMENTS = re.compile(r"/\*.*?\*/|^[ \t]*//[^\n]*", re.MULTILINE | re.DOTALL)
H1 = re.compile(r"<h1(?=[\s/>])")
CLASS_NAME = re.compile(r"""(?<![\w-])className\s*=\s*(?:\{\s*)?(["'`])(.*?)\1""", re.DOTALL)


def _class_tokens(source: str) -> list[str]:
    return [token for _, value in CLASS_NAME.findall(source) for token in value.split()]


def _page_heading_violations(source: str) -> set[str]:
    code = COMMENTS.sub("", source)
    violations = {f".{token}" for token in _class_tokens(code) if token in {"hd", "sub"}}
    if H1.search(code):
        violations.add("<h1>")
    return violations


def test_v4_shell_renders_one_route_title_and_description():
    shell = COMMENTS.sub("", (SRC / "components/V4Shell.tsx").read_text(encoding="utf-8"))
    assert len(H1.findall(shell)) == 1, "V4Shell 应渲染一个 <h1>"
    assert re.search(r"<h1\b[^>]*>\s*\{\s*crumb\.t\s*\}\s*</h1>", shell), (
        "V4Shell 的 <h1> 应渲染 crumb.t"
    )
    descriptions = re.findall(r"<([a-z][\w-]*)(\s+[^<>]*)>\s*\{\s*crumb\.s\s*\}\s*</\1>", shell)
    assert len(descriptions) == 1 and "crumb-sub" in _class_tokens(descriptions[0][1]), (
        "V4Shell 应在 .crumb-sub 内渲染 crumb.s"
    )
    assert _class_tokens(shell).count("crumb-sub") == 1, "V4Shell 应只有一个 .crumb-sub"


def test_route_pages_do_not_add_heading_regions():
    pages = sorted((SRC / "pages").rglob("*Page.tsx"))
    assert pages, "frontend/src/pages 下未找到路由页面"
    violations = []
    for page in pages:
        markers = _page_heading_violations(page.read_text(encoding="utf-8"))
        if markers:
            violations.append(f"{page.relative_to(SRC)}: {', '.join(sorted(markers))}")
    assert not violations, "路由标题区由 V4Shell 渲染，以下页面仍有标题区标记\n" + "\n".join(violations)


def test_spec_name_is_a_content_heading():
    spec = COMMENTS.sub("", (SRC / "pages/SpecPage.tsx").read_text(encoding="utf-8"))
    assert re.search(r"<h2\b[^>]*>\s*\{\s*spec\.name\s*\}\s*</h2>", spec), (
        "方案名称 spec.name 应渲染为内容区的 <h2>"
    )


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        pytest.param(
            '<div className="hd"><h1>编排 / 后台整理</h1>'
            '<span className="sub">软件只做软件的事 —— 规则层内置永不停摆，语义层交给外部 agent</span></div>',
            {"<h1>", ".hd", ".sub"},
            id="old-orch-header",
        ),
        pytest.param('<h1 data-testid="title">第二个标题</h1>', {"<h1>"}, id="title-alone"),
        pytest.param(
            '<p\n  data-testid="description"\n  className="muted sub"\n>另一种措辞的页面描述</p>',
            {".sub"},
            id="different-wording",
        ),
    ],
)
def test_route_heading_guard_rejects_legacy_markup(markup, expected):
    assert _page_heading_violations(f"<V4Shell>{markup}</V4Shell>") == expected


def test_route_heading_guard_allows_independent_content():
    assert not _page_heading_violations("""\
        <V4Shell>
          {/* <div className="hd"><h1>旧标题</h1></div> */}
          <h2>{spec.name}</h2>
          <p className="set-sub">使用说明</p>
          <span role="status">已保存</span>
          <button>刷新</button>
        </V4Shell>
        """)
