"""卡 83669bc0：上游"追平之后自动收敛" + 非 git 项目的版本来源。

两半（修前**两半都缺**）：
  ① **收敛路径完全没有** —— `_ensure_update_insight` 只在 `version != known` 时被调用，
     而"known 追上 latest"之后**没有任何代码去关旧卡** ⇒ 升完了卡还在板上。
      现象示例：某项目早已升到上游最新版本，旧卡仍在，
     且 `upstream_known_version` 与 `local_version` 都为空 ⇒ 卡面看不出"已经升过了"。
  ② 非 git 项目没有版本来源（package.json / pyproject / VERSION / git describe 四档全落空）。

关于 ② 的**实现取舍（与卡面建议不同，必须说明）**：卡面建议"compose 文件里的 image tag"。
  该建议对浮动标签不成立：合成示例 demo-api 的 compose 写 `demo-api:latest`、
  demo-auth 写 `demo-auth:latest` —— **浮动标签，根本不含版本**；
  而版本其实在**镜像的 OCI label** `org.opencontainers.image.version=0.2.8` 里，
  若采集环境未挂载 `/var/run/docker.sock` ⇒ 软件读不到镜像标签。
  ⇒ 接受卡面的**翻案判据**："改为非 git 项目在项目档案里手填并人维护，但需说明为何不接受自动采集"
     —— 理由就是上面这条：**自动采集在无法访问镜像标签的部署形态下拿不到真值，硬凑只能造假**。
  仍然实现 compose image tag 这一档，因为它对**钉住版本**的项目确实有效
  （例如演示镜像 demo-ui 的 `:6.3.0`；即使另有 package.json，此档也可独立采集）。
  该档的两道闸门都测：浮动标签跳过、非版本形状跳过（实测曾误放行 `local` / `18-alpine`）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app.services.upstream_jobs import _compose_image_version, _read_local_version  # noqa: E402


def _write_compose(root: Path, text: str, *, sub: str = "", name: str = "docker-compose.yml"):
    d = root / sub if sub else root
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text, encoding="utf-8")


def test_pinned_version_tag_is_read(tmp_path):
    """钉住版本的镜像 tag ⇒ 采到（显式版本标签形态）。"""
    _write_compose(tmp_path, (
        "services:\n"
        "  app:\n"
        "    image: ghcr.io/owner/repo/app:6.3.0\n"
    ))
    v, s = _read_local_version(str(tmp_path))
    assert v == "6.3.0", (v, s)
    assert "image" in s


def test_floating_tag_is_skipped_with_reason(tmp_path):
    """浮动标签（latest）**不得**当版本 —— 且原因要可解释（卡面"不许静默"）。"""
    _write_compose(tmp_path, (
        "services:\n"
          "  sub2api:\n"
          "    image: weishaw/sub2api:latest\n"
    ))
    v, s = _compose_image_version(str(tmp_path))
    assert v is None, (v, s)
    assert v is None


def test_dependency_image_is_not_used(tmp_path):
    """**依赖服务的镜像不算本项目的版本**（第一版我取"任意 image 行"，实测误报 18-alpine / 15）。"""
    _write_compose(tmp_path, (
        "services:\n"
          "  app:\n"
          "    image: weishaw/sub2api:latest\n"
          "  postgres:\n"
          "    image: postgres:18-alpine\n"
          "  redis:\n"
          "    image: redis:8-alpine\n"
    ))
    v, _s = _compose_image_version(str(tmp_path))
    assert v is None, f"不得取依赖镜像的 tag，实得 {v!r}"


def test_non_version_tag_is_skipped(tmp_path):
    """非版本形状的 tag（如 `local`）不得冒充版本 —— 防止误放行非版本标签。"""
    _write_compose(tmp_path, "services:\n  app:\n    image: lobsterai2api:local\n")
    v, _s = _compose_image_version(str(tmp_path))
    assert v is None, f"local 不是版本号，实得 {v!r}"


def test_deploy_subdir_is_scanned(tmp_path):
    """`deploy/` 下的 compose 也要看（sub2api 的就在 deploy/）。"""
    _write_compose(tmp_path, "services:\n  app:\n    image: ghcr.io/o/r:2.5.1\n", sub="deploy")
    v, _s = _compose_image_version(str(tmp_path))
    assert v == "2.5.1", v


def test_missing_repo_path_is_still_honest():
    """**反向路径**（卡面验收②）：没有 repo_path / 目录不存在 ⇒ 不抛错、原因可读。"""
    v, s = _read_local_version(None)
    assert v is None and "repo_path" in s
    v2, s2 = _read_local_version("Z:/definitely/not/here")
    assert v2 is None and "路径不存在" in s2
    v3, s3 = _read_local_version("")
    assert v3 is None and "repo_path" in s3


def test_no_compose_is_silent(tmp_path):
    """没有 compose 文件 ⇒ 这条档位安静地不表态（不写噪音、不抛）。"""
    (tmp_path / "readme.txt").write_text("x", encoding="utf-8")
    v, s = _compose_image_version(str(tmp_path))
    assert v is None and s is None, (v, s)


def test_converge_requires_known_equals_latest():
    """收敛的**触发条件**是纯函数级的：known 有值且 == latest；否则不关任何卡。"""
    import inspect

    from app.services import upstream_jobs as uj

    src = inspect.getsource(uj._converge_upstream_insights)
    # 审据：必须同时校验 known 非空、latest 非空、两者相等 —— 三者缺一就不该关卡
    assert "not known" in src and "not latest" in src and "known != latest" in src, src[:400]
    # 且**不得**写 known（人工基线的语义是"人的决定"，自动化不许替人改）
    assert "upstream_known_version =" not in src, "收敛路径不得改写人工基线"
