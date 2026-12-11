# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# This program is free software, you can redistribute it and/or modify it under the terms and conditions of
# CANN Open Software License Agreement Version 2.0 (the "License").
# Please refer to the License for details. You may not use this file except in compliance with the License.
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR IMPLIED,
# INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE.
# See LICENSE in the root of the software repository for the full text of the License.

"""真实模型下的冒烟：需要实模凭证，--live 才实跑。

与离线用例跑同一份场景函数，断言完全一致；差别只在谁来应答模型请求。
模型名取环境变量 ANTHROPIC_MODEL，未设置时用仓内实模用例的缺省模型名。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from . import smoke_scenarios as scenarios
from .live_plane import live_plane, report

pytestmark = pytest.mark.live_llm


async def test_real_model_agent_executor_with_agent_acceptance(project_dir: Path) -> None:
    """真实模型：agent 执行器加 agent 验收，产出经集成进根检出。"""
    async with live_plane(project_dir) as plane:
        report(await scenarios.executor_with_agent_acceptance(plane))


async def test_real_model_generator_writes_subgraph(project_dir: Path) -> None:
    """真实模型：agent 型 generator 写出子图，子图节点被执行。"""
    async with live_plane(project_dir) as plane:
        report(await scenarios.generator_writes_subgraph(plane))


async def test_real_model_restart_reuses_executor_session(project_dir: Path) -> None:
    """真实模型：长眠期间进程被强杀，重启后续用原会话跑到 passed。"""
    report(await scenarios.restart_reuses_executor_session(project_dir))


if TYPE_CHECKING:
    from pathlib import Path
