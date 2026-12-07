"""#7（挂账卡 892e2361）：handoff 的 activity_size **默认值必须单一来源**。

## 修前的形态（静默分叉）
```
CLI 侧    : add_argument("--activity-size", type=int, default=20, ...)   <- 硬编码 20
服务端侧  : HANDOFF_ACTIVITY_DEFAULT = 20                                <- 也硬编码 20
```
**值恰好一致，但各自硬编码** => 改一边不会同步，且**没有任何测试会红**。

## 修法
CLI **不传该键**（params 里省略）=> 由服务端决定 => **真正的单一来源**。
⚠️ **不能传 None** —— 服务端签名是 int = Query(default=..., ge=1)，传 None 会 **422**。
必须**整个键不出现**。

## 判据（成对）

· **S1** CLI 侧**不得**再硬编码该默认值（--activity-size 的 default 必须是 None）；
· **S2 成对** CLI 侧**不得传 None**（那会 422）—— 必须「整个键不出现」。

★ **S2 的必要性**：只断言 S1 的话，把 default=20 改成 default=None 就绿 ——
而那样 params={"activity_size": None} 会让**所有 handoff 调用 422**（比原来更糟）。
两条一起才钉住「**省略键**」这个正确形态。

· **S3** 服务端默认值**必须存在且 >=1**（它是现在的唯一来源）。
"""
from __future__ import annotations

from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "app" / "cli.py"


def _src() -> str:
    return CLI.read_text(encoding="utf-8")


def test_s1_cli_does_not_hardcode_the_default():
    """S1：CLI 不得硬编码 activity-size 的默认值。"""
    src = _src()
    hits = [l for l in src.splitlines() if "--activity-size" in l and "add_argument" in l]
    assert hits, "没找到 --activity-size 的 add_argument（判据锚点失效，需更新）"
    for line in hits:
        assert "default=None" in line, (
            "★ CLI 仍在硬编码 activity-size 的默认值 —— 与服务端双源，改一边不会同步", line.strip())


def test_s2_cli_omits_the_key_instead_of_sending_none():
    """S2 成对：必须「省略键」，不得传 None（传 None 会 422）。"""
    src = _src()
    bad = [l for l in src.splitlines()
           if "activity_size" in l and "params" in l and "if args.activity_size is None" not in l]
    assert not bad, (
        "★ 必须用「空 dict if None else 带键」的写法省略键 —— 直接传 args.activity_size（None 时）会让服务端 422",
        bad,
    )
    assert "if args.activity_size is None" in src, "没找到省略键的写法（判据锚点失效）"


def test_s3_server_default_exists_and_is_positive():
    """S3：服务端默认值是**现在的唯一来源**，必须存在且 >=1。"""
    from app.api.tasks_ext import HANDOFF_ACTIVITY_DEFAULT

    assert isinstance(HANDOFF_ACTIVITY_DEFAULT, int) and HANDOFF_ACTIVITY_DEFAULT >= 1, (
        HANDOFF_ACTIVITY_DEFAULT)
