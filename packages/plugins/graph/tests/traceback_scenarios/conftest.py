# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# This program is free software, you can redistribute it and/or modify it under the terms and conditions of
# CANN Open Software License Agreement Version 2.0 (the "License").
# Please refer to the License for details. You may not use this file except in compliance with the License.
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR IMPLIED,
# INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE.
# See LICENSE in the root of the software repository for the full text of the License.

"""场景套件的收尾：打印世界报告、打扫闸门进程、断言没有残留。"""

import pytest

from .harness import TracebackWorld


@pytest.fixture(autouse=True)
async def worlds_cleanup():
    """世界收尾：先打印世界报告（用例失败时显示），再结束全部闸门进程并断言没有残留。

    闸门进程独立成会话、不随 pytest 退出，所以必须按登记表逐个结束；残留用
    pytest.fail 报出而不是 assert，免得被缺口用例的 xfail(raises=...) 吞掉。
    """
    TracebackWorld.open_case()
    yield
    for world in TracebackWorld.live():
        print(await world.report())
    leftovers = [proc for world in TracebackWorld.live() for proc in await world.close()]
    if leftovers:
        pytest.fail(f"用例结束后仍有闸门进程活着：{[proc.describe() for proc in leftovers]}")
