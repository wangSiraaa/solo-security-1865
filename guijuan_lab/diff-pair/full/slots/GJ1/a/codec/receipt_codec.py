# -*- coding: utf-8 -*-
"""第六代读件机随包凭件 codec（gj-g6-full 安装包内 codec/receipt_codec.py 的源文件）。

本文件被打包脚本逐字节复制进发布包负载，真实试启探针会从“槽内确切装件”目录
直接 import 它。它只依赖标准库，是第六代归卷新格式的合法记录款式：
支持多位共同交出人、原借馆、外馆归还责任、签收原件标记与旧号通认。
"""

FORMAT_ID = "guijuan-receipt-v6"
GENERATION = 6
FORMAT_NAME = "第六代归卷凭件新格式（支持多位共同交出人）"
PACKAGE_VERSION = "6.2.0"
CAPABILITIES = [
    "single_hander",
    "multi_hander",
    "origin_library",
    "external_return",
    "signed_original",
    "old_numbering",
]

_ROLE_TO_CN = {"actual": "实交人", "co": "共同交出人"}
_CN_TO_ROLE = {"实交人": "actual", "共同交出人": "co"}


class StyleNotExpressible(Exception):
    def __init__(self, missing):
        self.missing = list(missing)
        super().__init__("v6 codec 无法表达款式: %s" % ",".join(self.missing))


def missing_styles(core):
    """返回该核心凭件在本代格式下无法完整表达的款式列表；空列表=全能表达。"""
    missing = []
    handers = core.get("handers") or []
    if not handers:
        missing.append("hander_required")
    if len(handers) > 1 and "multi_hander" not in CAPABILITIES:
        missing.append("multi_hander")
    if core.get("origin_library") and "origin_library" not in CAPABILITIES:
        missing.append("origin_library")
    if core.get("scope") == "external_origin" and "external_return" not in CAPABILITIES:
        missing.append("external_return")
    return missing


def _encode_hander(h):
    return {
        "身份": h["identity"],
        "姓名": h["name"],
        "交出角色": _ROLE_TO_CN.get(h.get("role", "actual"), h.get("role", "actual")),
    }


def encode(core):
    missing = missing_styles(core)
    if missing:
        raise StyleNotExpressible(missing)
    return {
        "格式版本": FORMAT_ID,
        "事务号": core["txn_id"],
        "册号": core["volume_no"],
        "交出人": [_encode_hander(h) for h in core["handers"]],
        "应入柜": core["target_cabinet"],
        "原借馆": core.get("origin_library"),
        "归还责任": "外馆归还" if core.get("scope") == "external_origin" else "馆内归卷",
        "签收原件": "在档" if core.get("original_held", True) else "尚未取到",
        "客户已确认": bool(core.get("customer_confirmed", False)),
        "备注": core.get("note", ""),
        "对账指纹": core.get("fingerprint", ""),
    }


def decode(obj):
    if not isinstance(obj, dict) or obj.get("格式版本") != FORMAT_ID:
        raise ValueError("不是 %s 记录" % FORMAT_ID)
    raw_handers = obj.get("交出人") or []
    if isinstance(raw_handers, dict):  # 容错：旧款式单人对象
        raw_handers = [raw_handers]
    handers = [
        {
            "identity": str(h["身份"]),
            "name": str(h["姓名"]),
            "role": _CN_TO_ROLE.get(h.get("交出角色", "实交人"), "actual"),
        }
        for h in raw_handers
    ]
    return {
        "txn_id": str(obj["事务号"]),
        "volume_no": str(obj["册号"]),
        "handers": handers,
        "target_cabinet": str(obj["应入柜"]),
        "scope": "external_origin" if obj.get("归还责任") == "外馆归还" else "in_library",
        "origin_library": obj.get("原借馆") or None,
        "original_held": obj.get("签收原件", "在档") == "在档",
        "customer_confirmed": bool(obj.get("客户已确认", False)),
        "note": str(obj.get("备注", "") or ""),
    }
