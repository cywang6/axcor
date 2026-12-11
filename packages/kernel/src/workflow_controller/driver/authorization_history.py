# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# This program is free software, you can redistribute it and/or modify it under the terms and conditions of
# CANN Open Software License Agreement Version 2.0 (the "License").
# Please refer to the License for details. You may not use this file except in compliance with the License.
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR IMPLIED,
# INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE.
# See LICENSE in the root of the software repository for the full text of the License.

"""Durable history for authorizations previously confirmed by a driver."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

_FILENAME = ".workflow-controller-authorization.sqlite3"


def confirmed_authorizations(directory: Path, runtime: str, project: Path) -> set[str]:
    """Read the previously confirmed permissions without creating a history store."""
    database = directory / _FILENAME
    if not database.exists():
        return set()
    # Open read-only so an unreadable or corrupt store cannot be mistaken for first use.
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as conn:
        try:
            rows = conn.execute(
                "SELECT permission FROM authorization WHERE runtime = ? AND project = ?",
                (runtime, str(project)),
            )
        except sqlite3.OperationalError as exc:
            # 建库与建表之间进程被杀会留下零字节库；缺表按首次使用处理，避免永久失败。
            if "no such table" in str(exc):
                return set()
            raise
        return {row[0] for row in rows}


def record_authorizations(
    directory: Path, runtime: str, project: Path, permissions: Iterable[str]
) -> None:
    """Atomically record the permissions confirmed for a project and runtime."""
    database = directory / _FILENAME
    fd = os.open(database, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS authorization (
                runtime TEXT, project TEXT, permission TEXT,
                PRIMARY KEY (runtime, project, permission)
            )
            """
        )
        conn.executemany(
            "INSERT OR IGNORE INTO authorization VALUES (?, ?, ?)",
            ((runtime, str(project), permission) for permission in permissions),
        )
