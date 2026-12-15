# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# This program is free software, you can redistribute it and/or modify it under the terms and conditions of
# CANN Open Software License Agreement Version 2.0 (the "License").
# Please refer to the License for details. You may not use this file except in compliance with the License.
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR IMPLIED,
# INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE.
# See LICENSE in the root of the software repository for the full text of the License.

"""traceback 冒烟的共用夹具：内核存储锚定的项目目录与离线假模型。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from workflow_controller.driver import factory

from . import live_plane
from .scripted_gateway import ScriptedGateway
from .smoke_scenarios import SCRIPTS

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _evidence_log_level(caplog: pytest.LogCaptureFixture) -> None:
    """report() 以 INFO 记录实跑证据；放开该级别，让证据出现在失败报告的捕获日志里。"""
    caplog.set_level(logging.INFO, logger=live_plane.__name__)


@pytest.fixture
def project_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """内核存储锚定的项目目录：启动入口以当前工作目录为锚，测试内切过去。"""
    # 启动入口会改驱动工厂的全局 runtime，登记当前值让测试后还原
    monkeypatch.setattr(factory, "_config_runtime", getattr(factory, "_config_runtime"))
    directory = tmp_path / "project"
    directory.mkdir()
    monkeypatch.chdir(directory)
    return directory


@pytest.fixture
def offline_model(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """把模型接入指向 loopback 上的脚本化假模型：不触网、不需要凭证。"""
    gateway = ScriptedGateway(SCRIPTS)
    gateway.start()
    try:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", gateway.base_url)
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "offline-scripted-model")
        monkeypatch.setenv("ANTHROPIC_MODEL", "offline-scripted-model")
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        # 关掉捆绑 CLI 的非必要外联（遥测、更新检查），只与假模型通信
        monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
        yield
    finally:
        gateway.close()
