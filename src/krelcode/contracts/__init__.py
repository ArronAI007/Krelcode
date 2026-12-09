"""Shared, dependency-light contracts between runtime layers.

导入约定（性能约束）：**按模块导入**，例如
``from krelcode.contracts.budget import TaskBudget``。

历史：这里曾有 4 个 aggregate 模块把 190+ 契约模块 / 900+ 名字一次性 re-export。
任何 ``import krelcode.contracts.<x>`` 都会先执行包 ``__init__``，于是每个入口都
要付整包导入成本（实测 ~2.2s，机器慢时 6s+，是启动慢的主因之一）。契约层禁止
动态导入（原则 II），所以不能改用 ``__getattr__`` 懒加载 —— 直接取消包级聚合，
让"用到哪个模块就导入哪个模块"。
"""

from __future__ import annotations
