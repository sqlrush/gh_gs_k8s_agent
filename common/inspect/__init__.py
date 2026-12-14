"""巡检(v1.7.0):巡检编排与落盘共用的公共代码。

naming.py   落盘子文件夹命名、日期目录、状态注释的拆分、report.json(inspect-report/v1)的组装与校验 ——
            纯函数,只用标准库;镜像里的落盘守护进程(docker/inspect_archiver.py)与巡检编排都 import 它,
            两边算出来的文件夹名因此一字不差。
其余模块由巡检编排维护。
"""
