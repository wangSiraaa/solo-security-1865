# -*- coding: utf-8 -*-
"""第五代“馆内专用”在役组件 codec（gj-g5-inlib 安装包）。

这是另一条退路演练中“只改变退路真试启回执”所 attest 的确切装件：
它的合法记录只能写**馆内归卷**——没有“原借馆”字段，也不承认外馆归还责任。
对题中那条注明原借馆、要求保住外馆归还责任的旧单，它必须：

1. ``missing_styles`` 报告缺 ``origin_library`` / ``external_return``；
2. ``encode`` 直接抛 :class:`StyleNotExpressible`，绝不改写成馆内单；
3. ``decode`` 读到完整 v5 副账里的外馆记录时显式失败，而不是悄悄丢责任。

探针实跑成功（组件本身能启动），但款式覆盖不足——这正是“试启合格 ≠ 能恢复全部获准归卷”。
"""

FORMAT_ID = "guijuan-receipt-v5-inlib"
GENERATION = 5
FORMAT_NAME = "第五代馆内归卷专用组件（仅馆内责任）"
PACKAGE_VERSION = "5.0.9-inlib"
CAPABILITIES = [
    "single_hander",
    "signed_original",
    "old_numbering",
    # 刻意没有 origin_library / external_return / multi_hander
]


class StyleNotExpressible(Exception):
    def __init__(self, missing):
        self.missing = list(missing)
        super().__init__("馆内专用 v5 codec 无法表达款式: %s" % ",".join(self.missing))


def missing_styles(core):
    missing = []
    handers = core.get("handers") or []
    if not handers:
        missing.append("hander_required")
    elif len(handers) > 1:
        missing.append("multi_hander")
    if core.get("origin_library"):
        missing.append("origin_library")
    if core.get("scope") == "external_origin":
        missing.append("external_return")
    return missing


def encode(core):
    missing = missing_styles(core)
    if missing:
        raise StyleNotExpressible(missing)
    h = core["handers"][0]
    return {
        "格式版本": FORMAT_ID,
        "事务号": core["txn_id"],
        "册号": core["volume_no"],
        "交出人": {"身份": h["identity"], "姓名": h["name"], "款式": "单人交出（馆内）"},
        "应入柜": core["target_cabinet"],
        # 刻意不写“原借馆”：该组件的合法记录款式里没有这个位置
        "归还责任": "馆内归卷",
        "签收原件": "在档" if core.get("original_held", True) else "尚未取到",
        "旧号通认": True,
        "对账指纹": core.get("fingerprint", ""),
    }


def decode(obj):
    if not isinstance(obj, dict):
        raise ValueError("不是馆内专用 v5 记录")
    # 读到五代全款式副账（含外馆责任/原借馆）时，必须响亮地拒绝
    if obj.get("格式版本") == "guijuan-receipt-v5":
        if obj.get("归还责任") == "外馆归还" or obj.get("原借馆"):
            raise StyleNotExpressible(["origin_library", "external_return"])
    if obj.get("格式版本") != FORMAT_ID:
        raise ValueError("不是 %s 记录" % FORMAT_ID)
    h = obj.get("交出人") or {}
    return {
        "txn_id": str(obj["事务号"]),
        "volume_no": str(obj["册号"]),
        "handers": [
            {"identity": str(h["身份"]), "name": str(h["姓名"]), "role": "actual"}
        ],
        "target_cabinet": str(obj["应入柜"]),
        "scope": "in_library",
        "origin_library": None,
        "original_held": obj.get("签收原件", "在档") == "在档",
        "customer_confirmed": False,
        "note": "",
    }
