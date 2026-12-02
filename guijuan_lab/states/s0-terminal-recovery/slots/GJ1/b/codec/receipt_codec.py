# -*- coding: utf-8 -*-
"""第五代读件机随包凭件 codec（gj-g5-full 安装包内 codec/receipt_codec.py 的源文件）。

第五代旧格式 ``guijuan-receipt-v5``：
- 只支持**单人交出**（一名实交人）；遇到多位共同交出人必须显式拒绝，
  绝不静默只留第一位；
- 完整支持“注明原借馆 + 外馆归还责任”，因此能保住题中那条外馆旧单的归还责任；
- 保留旧册号/事务号通认与签收原件标记。

登记台办法一的“回退位直读副账”始终以本文件（与 gj-g5-full 包内字节一致）
的格式写入。
"""

FORMAT_ID = "guijuan-receipt-v5"
GENERATION = 5
FORMAT_NAME = "第五代归卷凭件旧格式（单人实交人+原借馆外馆责任）"
PACKAGE_VERSION = "5.4.1"
CAPABILITIES = [
    "single_hander",
    "origin_library",
    "external_return",
    "signed_original",
    "old_numbering",
]


class StyleNotExpressible(Exception):
    def __init__(self, missing):
        self.missing = list(missing)
        super().__init__("v5 codec 无法表达款式: %s" % ",".join(self.missing))


def missing_styles(core):
    missing = []
    handers = core.get("handers") or []
    if not handers:
        missing.append("hander_required")
    elif len(handers) > 1:
        # 关键不变量：两位共同交出人不能在五代被压成一位
        missing.append("multi_hander")
    if core.get("origin_library") and "origin_library" not in CAPABILITIES:
        missing.append("origin_library")
    if core.get("scope") == "external_origin" and "external_return" not in CAPABILITIES:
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
        "交出人": {
            "身份": h["identity"],
            "姓名": h["name"],
            "款式": "单人交出（实交人）",
        },
        "应入柜": core["target_cabinet"],
        "原借馆": core.get("origin_library"),
        "归还责任": "外馆归还" if core.get("scope") == "external_origin" else "馆内归卷",
        "签收原件": "在档" if core.get("original_held", True) else "尚未取到",
        "旧号通认": True,
        "对账指纹": core.get("fingerprint", ""),
    }


def decode(obj):
    if not isinstance(obj, dict) or obj.get("格式版本") != FORMAT_ID:
        raise ValueError("不是 %s 记录" % FORMAT_ID)
    h = obj.get("交出人") or {}
    if isinstance(h, list):  # 五代格式不可能是多人；见到多人说明字节/版本错配
        raise StyleNotExpressible(["multi_hander"])
    scope = "external_origin" if obj.get("归还责任") == "外馆归还" else "in_library"
    origin = obj.get("原借馆") or None
    if scope == "external_origin" and not origin:
        raise ValueError("外馆归还记录缺少原借馆，旧号记录不完整")
    return {
        "txn_id": str(obj["事务号"]),
        "volume_no": str(obj["册号"]),
        "handers": [
            {"identity": str(h["身份"]), "name": str(h["姓名"]), "role": "actual"}
        ],
        "target_cabinet": str(obj["应入柜"]),
        "scope": scope,
        "origin_library": origin,
        "original_held": obj.get("签收原件", "在档") == "在档",
        "customer_confirmed": False,
        "note": "",
    }
