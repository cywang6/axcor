# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://opensource.org/licenses/MIT
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""export_subset cannbot 档裁剪与补丁单测：冻结清单剔除、补丁重放与互锁校验。"""

import importlib.util
import re
import shutil
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "export_subset.py"
if not SCRIPT.is_file():
    # 子集布局不含 scripts/，缺席时跳过（与 sync_dual_repo 同口径）
    pytest.skip("export_subset.py 不在本布局", allow_module_level=True)

_SPEC = importlib.util.spec_from_file_location("export_subset_under_test", SCRIPT)
export_subset = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(export_subset)

# 不再交付的插件名：退役补丁打完后，进档文件里不得残留
RETIRED_PLUGIN_RE = re.compile(rb"agent[-_]traceback", re.IGNORECASE)

# 冻结清单外的邻近保留面：unit/driver 共享单测、unit 顶层与 integration 用例、根测试基建
KEPT_PATHS = (
    "packages/kernel/kernel_tests/unit/driver/test_session.py",
    "packages/kernel/kernel_tests/unit/driver/test_gate.py",
    "packages/kernel/kernel_tests/unit/test_session_api.py",
    "packages/kernel/kernel_tests/integration/test_orchestrator.py",
    "packages/kernel/kernel_tests/workspace/test_repository.py",
    "tests/conftest.py",
    "tests/support/pytest_hermetic.py",
)


def _build_subset_tree(root: Path) -> None:
    """按冻结清单与保留面搭建最小子集树（目录条目带一个内部文件）。"""
    for relative in export_subset.CANNBOT_EXCLUDED_DIRS:
        path = root / relative / "test_sample.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    for relative in export_subset.CANNBOT_EXCLUDED_FILES:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    for relative in export_subset.CANNBOT_EXCLUDED_DOCS:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# guide\n", encoding="utf-8")
    for relative in KEPT_PATHS:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    (root / ".gitignore").write_text(
        "dist/\n" + "\n".join(export_subset.CANNBOT_GITIGNORE_STRIPPED) + "\n",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[tool.ruff.lint.per-file-ignores]\n"tests/**" = ["B009", "B010"]\n'
        + "\n".join(export_subset.CANNBOT_PYPROJECT_STRIPPED)
        + "\n",
        encoding="utf-8",
    )


def test_cannbot_trim_removes_frozen_paths_and_keeps_neighbors(tmp_path: Path) -> None:
    _build_subset_tree(tmp_path)

    export_subset.apply_cannbot_profile(tmp_path)

    trimmed = (
        *export_subset.CANNBOT_EXCLUDED_DIRS,
        *export_subset.CANNBOT_EXCLUDED_FILES,
        *export_subset.CANNBOT_EXCLUDED_DOCS,
    )
    assert not any((tmp_path / relative).exists() for relative in trimmed)
    assert all((tmp_path / relative).is_file() for relative in KEPT_PATHS)


def test_cannbot_trim_strips_dead_config_lines_and_keeps_neighbors(tmp_path: Path) -> None:
    _build_subset_tree(tmp_path)

    export_subset.apply_cannbot_profile(tmp_path)

    gitignore = (tmp_path / ".gitignore").read_text(encoding="utf-8")
    pyproject = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    for dead in (
        *export_subset.CANNBOT_GITIGNORE_STRIPPED,
        *export_subset.CANNBOT_PYPROJECT_STRIPPED,
    ):
        assert dead not in gitignore
        assert dead not in pyproject
    assert "dist/" in gitignore
    assert '"tests/**" = ["B009", "B010"]' in pyproject


def test_cannbot_trim_fails_when_dead_config_line_missing(tmp_path: Path) -> None:
    _build_subset_tree(tmp_path)
    lines = (tmp_path / "pyproject.toml").read_text(encoding="utf-8").splitlines(keepends=True)
    (tmp_path / "pyproject.toml").write_text("".join(lines[:-1]), encoding="utf-8")

    with pytest.raises(export_subset.ExportError, match="冻结死配置行缺席"):
        export_subset.apply_cannbot_profile(tmp_path)


def test_cannbot_trim_fails_when_frozen_path_missing(tmp_path: Path) -> None:
    _build_subset_tree(tmp_path)
    (tmp_path / export_subset.CANNBOT_EXCLUDED_FILES[0]).unlink()

    with pytest.raises(export_subset.ExportError, match="缺席"):
        export_subset.apply_cannbot_profile(tmp_path)


def test_cannbot_trim_fails_when_developer_guide_missing(tmp_path: Path) -> None:
    """包内指南在上游搬移后必须同步清单，不得静默漏剔。"""
    _build_subset_tree(tmp_path)
    (tmp_path / export_subset.CANNBOT_EXCLUDED_DOCS[0]).unlink()

    with pytest.raises(export_subset.ExportError, match="缺席"):
        export_subset.apply_cannbot_profile(tmp_path)


@pytest.mark.parametrize(
    "leak",
    [
        'LEGACY = ".opsbot/snapshots"\n',
        'ROUTE = "/cannbay/api"\n',
        'METADATA_KEY = "agent_traceback"\n',
        'PLUGIN = "Agent-TraceBack"\n',
    ],
)
def test_cannbot_naming_rejects_retired_names(tmp_path: Path, leak: str) -> None:
    """退役名称与不再交付的插件名大小写不敏感零命中。"""
    _build_subset_tree(tmp_path)
    (tmp_path / "packages/kernel/kernel_tests/unit/test_leak.py").write_text(leak, encoding="utf-8")

    with pytest.raises(export_subset.ExportError, match="退役名称"):
        export_subset.validate_cannbot_naming(tmp_path)


def test_cannbot_naming_rejects_internal_repo_name(tmp_path: Path) -> None:
    _build_subset_tree(tmp_path)
    leak = tmp_path / "packages/kernel/kernel_tests/unit/test_leak.py"
    leak.write_text('ROUTE = "https://example.invalid/axcor"\n', encoding="utf-8")

    with pytest.raises(export_subset.ExportError, match="内部仓名"):
        export_subset.validate_cannbot_naming(tmp_path)


def test_cannbot_readme_is_neutral(tmp_path: Path) -> None:
    export_subset.write_readme(tmp_path, ["graph"], export_subset.CANNBOT_PROFILE)

    text = (tmp_path / "README.md").read_text(encoding="utf-8")
    for word in ("上游", "快照", "subtree", "来源提交", "axcor"):
        assert word not in text
    assert not export_subset._RETIRED_NAME_RE.search(text.encode("utf-8"))
    assert "uv run pytest" in text


def test_cannbot_naming_passes_on_clean_tree(tmp_path: Path) -> None:
    _build_subset_tree(tmp_path)

    export_subset.validate_cannbot_naming(tmp_path)


def _copy_patch_targets(target: Path) -> list[str]:
    """把 cannbot 补丁触碰的文件从未打补丁的仓内现树拷进 target，返回相对路径。"""
    paths: list[str] = []
    for relative in export_subset.CANNBOT_PATCHES:
        patch = (export_subset.ROOT / relative).read_text(encoding="utf-8")
        paths += re.findall(r"^diff --git a/(\S+) b/", patch, flags=re.MULTILINE)
    for path in paths:
        destination = target / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(export_subset.ROOT / path, destination)
    return paths


def _retired_plugin_hits(root: Path) -> list[str]:
    return [
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and RETIRED_PLUGIN_RE.search(path.read_bytes())
    ]


def test_cannbot_patch_retires_plugin_only_code_from_current_tree(tmp_path: Path) -> None:
    """补丁对当前树的文件适用，打完后被退役的插件名不再出现。"""
    _copy_patch_targets(tmp_path)
    assert _retired_plugin_hits(tmp_path)

    export_subset.apply_cannbot_patches(tmp_path)

    assert not _retired_plugin_hits(tmp_path)


def test_cannbot_patch_fails_when_not_applicable(tmp_path: Path) -> None:
    """上游改到补丁涉及的位置时导出必须失败，而不是静默产出未打补丁的内容。"""
    paths = _copy_patch_targets(tmp_path)
    (tmp_path / paths[0]).write_text("drifted\n", encoding="utf-8")

    with pytest.raises(export_subset.ExportError, match="补丁不适用"):
        export_subset.apply_cannbot_patches(tmp_path)


@pytest.mark.parametrize(
    "leftover",
    [
        "packages/kernel/kernel_tests/unit/driver/test_codex_extra.py",
        "packages/kernel/kernel_tests/unit/test_provider_extra.py",
    ],
)
def test_cannbot_trim_fails_on_same_category_leftover(tmp_path: Path, leftover: str) -> None:
    _build_subset_tree(tmp_path)
    path = tmp_path / leftover
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n", encoding="utf-8")

    with pytest.raises(export_subset.ExportError, match="须并入冻结清单"):
        export_subset.apply_cannbot_profile(tmp_path)
