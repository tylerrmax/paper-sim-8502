#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""8502 生产入口（2026-12-03 模型交易生产批次接线）。

现行生产应用 = 四页终端 model_terminal_app.py（01 工作台 /
02 模型交易 / 03 账户 / 04 选股与机构），本文件只做入口转发，
不含业务逻辑。原六页应用整体保存在 app_legacy.py（与晋升前
afe372b:app.py 字节一致）；回滚 = 恢复 app_legacy.py 为 app.py
并重启服务，或 git revert 本次接线提交。
"""
import os
import runpy

_HERE = os.path.dirname(os.path.abspath(__file__))

runpy.run_path(os.path.join(_HERE, "model_terminal_app.py"),
               run_name="__main__")
