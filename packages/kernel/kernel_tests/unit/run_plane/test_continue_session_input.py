# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# This program is free software, you can redistribute it and/or modify it under the terms and conditions of
# CANN Open Software License Agreement Version 2.0 (the "License").
# Please refer to the License for details. You may not use this file except in compliance with the License.
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR IMPLIED,
# INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE.
# See LICENSE in the root of the software repository for the full text of the License.

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from workflow_controller.core.orchestrator import Orchestrator


async def test_continue_session_prompt_uses_feedback_queue_without_manual_event() -> None:
    """超时续跑提示走程序化反馈通道，不记录人工输入事件。"""
    orchestrator = Orchestrator.__new__(Orchestrator)
    session = MagicMock()
    orchestrator.pool = MagicMock()
    orchestrator.pool.get.return_value = session
    orchestrator.pool.inject_feedback = AsyncMock()
    orchestrator.stop_session = AsyncMock()
    orchestrator.pool.resume = AsyncMock()
    orchestrator.bus = MagicMock()
    orchestrator.bus.emit = AsyncMock()

    async def activate_session(target, *, prepare) -> None:
        """Run the continuation callback after checking pre-activation state."""
        assert target is session
        orchestrator.pool.resume.assert_not_awaited()
        orchestrator.pool.inject_feedback.assert_not_awaited()
        await prepare()

    activate_mock = AsyncMock(side_effect=activate_session)
    setattr(orchestrator, "_activate_session", activate_mock)
    await orchestrator.continue_session("session-1", "继续执行剩余工作")

    activate_mock.assert_awaited_once()
    orchestrator.pool.resume.assert_awaited_once_with("session-1")
    orchestrator.pool.inject_feedback.assert_awaited_once_with("session-1", "继续执行剩余工作")
    orchestrator.bus.emit.assert_not_awaited()
