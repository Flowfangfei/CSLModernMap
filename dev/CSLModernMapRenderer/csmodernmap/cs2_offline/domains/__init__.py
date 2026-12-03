"""各数据域的离线映射：复刻 ``codemod/CS2`` 导出器的制图规则。

每个模块暴露 ``build(...) -> DomainResult``，不读写磁盘、不互相导入；
共享几何工具放在 ``cs2_offline/geometry.py``。
"""
