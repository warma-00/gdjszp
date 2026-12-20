# -*- coding: utf-8 -*-
"""统一的 httpx 客户端构造。

有些环境的 NO_PROXY 写法（例如带 [::1]）会让 httpx 在解析代理时抛 InvalidURL，
连客户端都建不出来。这里统一兜一层：建不出来就退回不用代理直连。
"""
from __future__ import annotations

import httpx


def client(**kw) -> httpx.Client:
    try:
        return httpx.Client(**kw)
    except Exception:  # noqa: BLE001
        return httpx.Client(trust_env=False, **kw)
