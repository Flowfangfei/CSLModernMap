"""组件布局：各数据域用到的逐实体组件 / Prefab 组件的 numpy dtype。

每个布局都注明 IL 依据（类型、``Serialize`` 方法、字段写入顺序）与数据验证结果；
布局由 ``Game.<Type>.Serialize(IWriter)`` 的写入顺序决定，不一定等于结构体内存布局
（自定义 ``Serialize`` 可以只写字段的子集）。

布局自检：:func:`csmodernmap.cs2_offline.layouts.buildings.check_layouts`。
"""

from __future__ import annotations
