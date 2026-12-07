"""coder.py 路径穿越修复（L2）的净化函数单测 —— 纯函数，不触库。

回归对象：_finalize_spec 用 LLM 返回的 name 拼文件名，旧实现只做
[:30].replace(" ", "_")，`../../../../../../tmp/pwned` 可逃逸 DOCS_OUTPUT_DIR。
"""
import os

from app.ai.coder import sanitize_doc_name


def test_traversal_variants_never_produce_separators():
    """所有绕过变体净化后都不含路径分隔符或回溯片段。"""
    for evil in [
        "../../../../../../tmp/pwned",   # 实测可逃逸的原始用例
        "..\\..\\windows\\evil",         # Windows 反斜杠回溯
        "\\\\srv\\share\\x",            # UNC 路径
        "name:ads",                      # NTFS ADS 冒号
        "a/b/c",                         # 正斜杠
        "..",                            # 纯回溯
    ]:
        stem = sanitize_doc_name(evil)
        assert "/" not in stem, (evil, stem)
        assert "\\" not in stem, (evil, stem)
        assert ":" not in stem, (evil, stem)
        assert ".." not in stem, (evil, stem)


def test_escaped_name_stays_inside_output_dir():
    """端到端语义：净化后的词干 + 时间戳前缀仍落在输出目录内。"""
    out_root = os.path.realpath("D:/generated")
    for evil in ["../../../../../../tmp/pwned", "..\\..\\x", "/etc/passwd", "C:\\Windows\\evil"]:
        stem = sanitize_doc_name(evil)
        path = os.path.realpath(os.path.join(out_root, f"20260101_000000_{stem}.md"))
        assert os.path.dirname(path) == out_root, (evil, path)


def test_edge_and_reserved_inputs():
    """空/非法/非字符串入参均回落默认词干（不会产出裸保留名）。"""
    assert sanitize_doc_name("") == "app"
    assert sanitize_doc_name("   ") == "app"
    assert sanitize_doc_name("...") == "app"
    assert sanitize_doc_name("///") == "app"
    assert sanitize_doc_name(None) == "app"          # raw 非 str → 按空处理
    assert sanitize_doc_name(123) == "app"
    assert sanitize_doc_name([]) == "app"
    # 保留名本身保留，但始终有时间戳前缀兜底，不会成为裸 CON/NUL
    assert sanitize_doc_name("CON") == "CON"


def test_normal_names_preserved_including_cjk():
    """正常名称（含中文、空格、连字符）语义不丢，长度受限。"""
    assert sanitize_doc_name("测试 应用-01") == "测试_应用-01"
    assert len(sanitize_doc_name("x" * 100)) <= 30
    assert sanitize_doc_name("my-app") == "my-app"


def test_dot_names_are_folded():
    """旧实现保留点号（a.b → a.b.md 双扩展名），新实现折叠，属安全收敛。"""
    assert sanitize_doc_name("a.b") == "a_b"
    assert sanitize_doc_name("v1.2.3") == "v1_2_3"