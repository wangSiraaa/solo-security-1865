# -*- coding: utf-8 -*-
"""故意损坏的第五代试启组件（gj-g5-broken 安装包内 codec/receipt_codec.py）。

包的 approval/manifest/摘要全部合法（损坏字节本身就是发布方获准的那套字节），
所以 ``museum_update.verify_package`` 能过；但真实试启探针 import 本文件时
会触发 SyntaxError，探针以 status=failed 落盘、退出码 2——用来演练
“材料合格但真实试启失败 → 控制器自动回到另一槽”。
"""

FORMAT_ID = "guijuan-receipt-v5-broken"
GENERATION = 5

def encode(core):
    return {
        "broken":
