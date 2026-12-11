# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# This program is free software, you can redistribute it and/or modify it under the terms and conditions of
# CANN Open Software License Agreement Version 2.0 (the "License").
# Please refer to the License for details. You may not use this file except in compliance with the License.
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR IMPLIED,
# INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE.
# See LICENSE in the root of the software repository for the full text of the License.

"""ProviderEnvBuilder 的模型与环境准备测试。"""

from __future__ import annotations

from workflow_controller.driver.provider_env_builder import (
    ProviderEnvBuilder,
    ProviderSettings,
)


class _LeakyBuilder(ProviderEnvBuilder):
    """模拟未来 builder 产出白名单外的键。"""

    def apply_provider_settings(
        self, env: dict[str, str], settings: ProviderSettings
    ) -> dict[str, str]:
        env = super().apply_provider_settings(env, settings)
        env["UNLISTED_PROBE_VAR"] = "leak"
        return env


def test_provider_probe_env_is_filtered_to_driver_whitelist() -> None:
    """探测路径与普通查询一致经过白名单过滤：builder 新增白名单外键时不会
    静默漏进探测环境（claude_sdk 的探测环境是整体替换环境）。
    """
    settings = ProviderSettings(key="sk", model="m", base_url="https://example.test/v1")

    model, env = _LeakyBuilder().prepare_model_and_env(
        "m", settings=settings, host_env={}, for_provider_probe=True
    )

    assert model == "m"
    assert env == {
        "ANTHROPIC_API_KEY": "sk",
        "ANTHROPIC_BASE_URL": "https://example.test/v1",
        "ANTHROPIC_AUTH_TOKEN": "sk",
        "ANTHROPIC_MODEL": "m",
    }
    assert "UNLISTED_PROBE_VAR" not in env
