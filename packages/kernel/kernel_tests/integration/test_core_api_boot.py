# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# This program is free software, you can redistribute it and/or modify it under the terms and conditions of
# CANN Open Software License Agreement Version 2.0 (the "License").
# Please refer to the License for details. You may not use this file except in compliance with the License.
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR IMPLIED,
# INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE.
# See LICENSE in the root of the software repository for the full text of the License.

"""CoreAPI boot() 对 Web CLI Hook Server 端口覆盖的集成测试。"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from workflow_controller.api.core_api import boot
from workflow_controller.config.settings import (
    AppConfig,
    HookServerConfig,
    ReviewerConfig,
)
from workflow_controller.core.orchestrator import Orchestrator
from workflow_controller.core.run_coordinator import RunCoordinator
from workflow_controller.core.session_run_affiliation import SessionRunAffiliationService

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
async def test_boot_consumes_hook_port_argument(tmp_path: Path, monkeypatch) -> None:
    """boot() 读取调用方传入的 Hook Server 端口。"""
    from workflow_controller.hooks.server import HookServer

    monkeypatch.setattr(
        SessionRunAffiliationService,
        "recover_at_boot",
        AsyncMock(),
    )
    monkeypatch.setattr(RunCoordinator, "recover_at_boot", AsyncMock())
    monkeypatch.setattr(Orchestrator, "shutdown", AsyncMock())
    config = AppConfig(
        project_dir=str(tmp_path),
        runtime="claude_cli",
        hook_server=HookServerConfig(enabled=True, host="127.0.0.1"),
        reviewer=ReviewerConfig(enabled=False),
    )
    monkeypatch.setattr(HookServer, "start", AsyncMock())

    orchestrator, _api = await boot(
        config,
        tmp_path / "workflow-controller-config.yaml",
        settings_dir=tmp_path,
        hook_port=18999,
    )
    try:
        assert orchestrator.effective_hook_server_port == 18999
        assert orchestrator.hook_server_base_url == "http://127.0.0.1:18999"
        assert not hasattr(config.hook_server, "port")

        settings_file = tmp_path / ".claude" / "settings.json"
        data = json.loads(settings_file.read_text(encoding="utf-8"))
        hook = data["hooks"]["Stop"][0]["hooks"][0]
        assert hook["url"] == "http://127.0.0.1:18999/hooks/stop"
    finally:
        await orchestrator.shutdown()


@pytest.mark.asyncio
async def test_boot_rolls_back_started_resources_when_recovery_fails(
    tmp_path: Path, monkeypatch
) -> None:
    """start() 之后的恢复阶段失败必须回滚已启动资源（实例锁、bus、Hook Server）。"""
    from workflow_controller.hooks.server import HookServer

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(HookServer, "start", AsyncMock())
    shutdown = AsyncMock()
    monkeypatch.setattr(Orchestrator, "shutdown", shutdown)
    monkeypatch.setattr(
        SessionRunAffiliationService,
        "recover_at_boot",
        AsyncMock(side_effect=RuntimeError("db recovery failed")),
    )
    config = AppConfig(
        project_dir=str(tmp_path),
        runtime="claude_cli",
        hook_server=HookServerConfig(enabled=True, host="127.0.0.1"),
        reviewer=ReviewerConfig(enabled=False),
    )

    with pytest.raises(RuntimeError, match="db recovery failed"):
        await boot(
            config,
            tmp_path / "workflow-controller-config.yaml",
            settings_dir=tmp_path,
            hook_port=18999,
        )

    shutdown.assert_awaited_once()
