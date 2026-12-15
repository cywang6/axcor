# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# This program is free software, you can redistribute it and/or modify it under the terms and conditions of
# CANN Open Software License Agreement Version 2.0 (the "License").
# Please refer to the License for details. You may not use this file except in compliance with the License.
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR IMPLIED,
# INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE.
# See LICENSE in the root of the software repository for the full text of the License.

"""Translate provider settings into the model and environment used by a driver."""

from __future__ import annotations

from dataclasses import dataclass, field

_DRIVER_ENV_KEYS = (
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL",
    "OPENCODE_CONFIG_CONTENT",
    "model_catalog_path",
)


@dataclass(frozen=True)
class ProviderSettings:
    """Provider settings and defaults supplied by the host for one query."""

    key: str | None = field(default=None, repr=False)
    model: str | None = None
    base_url: str | None = None
    default_model: str | None = None
    default_url: str | None = None
    model_catalog_path: str | None = None
    provider_kind: str | None = None
    provider_kind_url: str | None = None
    is_subscription: bool = False


class ProviderEnvBuilder:
    """Translate provider settings using the selected driver's conventions."""

    @staticmethod
    def apply_provider_settings(env: dict[str, str], settings: ProviderSettings) -> dict[str, str]:
        """Overlay provider credentials and defaults on the caller's working copy."""
        if not settings.key:
            return env

        env["ANTHROPIC_API_KEY"] = settings.key
        if base_url := settings.base_url or settings.default_url:
            env["ANTHROPIC_BASE_URL"] = base_url
            env["ANTHROPIC_AUTH_TOKEN"] = settings.key
        if model := settings.model or settings.default_model:
            env["ANTHROPIC_MODEL"] = model
        return env

    @staticmethod
    def _select_model(model: str, env: dict[str, str], host_env: dict[str, str]) -> str:
        """Fall back to the host model for a normal query."""
        return model or host_env.get("ANTHROPIC_MODEL", "")

    def prepare_model_and_env(
        self,
        requested_model: str,
        *,
        settings: ProviderSettings | None,
        host_env: dict[str, str],
        env_overrides: dict[str, str] | None = None,
        for_provider_probe: bool = False,
    ) -> tuple[str, dict[str, str]]:
        """Resolve the model before applying session environment overrides."""
        if for_provider_probe:
            env = self.apply_provider_settings({}, settings) if settings is not None else {}
            return env.get("ANTHROPIC_MODEL") or requested_model, filter_driver_env(env)

        env = {}
        if settings is not None:
            base_env = {
                key: value for key, value in host_env.items() if key != "model_catalog_path"
            }
            env = filter_driver_env(self.apply_provider_settings(base_env, settings))
        return self._select_model(requested_model, env, host_env), {**env, **(env_overrides or {})}


DEFAULT_PROVIDER_ENV_BUILDER = ProviderEnvBuilder()


def filter_driver_env(env: dict[str, str]) -> dict[str, str]:
    """Keep the provider variables explicitly allowed into driver queries."""
    return {key: str(env[key]) for key in _DRIVER_ENV_KEYS if env.get(key)}
