"""归卷凭件的世代无关核心模型。

同一笔业务在第六代新格式（多位共同交出人）、第五代旧格式（单人实交人+原借馆）
和两代可核的原始凭件卷之间流转时，都以 :class:`ReceiptCore` 为唯一语义源；
各代 codec 只负责格式投影，缺款式必须显式报错，绝不允许把两位交出人压成一位、
或把外馆归还责任改写成馆内归卷。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from museum_update.security import canonical_json

from . import CELL_BYTES

SCOPE_IN_LIBRARY = "in_library"          # 馆内归卷（责任止于本馆）
SCOPE_EXTERNAL = "external_origin"       # 外馆归还责任（须注明原借馆）

ROLE_ACTUAL = "actual"    # 实交人
ROLE_CO = "co"            # 共同交出人

STYLE_LABELS = {
    "single_hander": "单人交出（实交人）",
    "multi_hander": "多位共同交出人",
    "origin_library": "注明原借馆",
    "external_return": "保留外馆归还责任",
    "signed_original": "签收原件在档/未取到标记",
    "old_numbering": "旧册号/事务号仍通认",
}


def fingerprint_of(core_dict: dict[str, Any]) -> str:
    """业务语义指纹：覆盖事务号、册号、交出人（含顺序/身份）、柜、责任与原件状态。"""
    return "fp:" + hashlib.sha256(canonical_json(core_dict)).hexdigest()[:20]


# 跨代恢复必须逐字保住的“归卷责任内核”；备注/客户确认标记属于登记台元数据，
# 旧格式 may not carry them，故跨代读回只比这个内核（人数/身份/责任绝不放行）。
RESTORE_FIELDS = (
    "txn_id", "volume_no", "handers", "target_cabinet",
    "scope", "origin_library", "original_held",
)


def restore_fingerprint_of(core_dict: dict[str, Any]) -> str:
    slim = {k: core_dict.get(k) for k in RESTORE_FIELDS}
    return "rfp:" + hashlib.sha256(canonical_json(slim)).hexdigest()[:20]


def cells_for_bytes(num_bytes: int, cell_bytes: int = CELL_BYTES) -> int:
    """持久账副本占用的盘格数：每 ``cell_bytes`` 字节一格，至少一格。"""
    return max(1, (int(num_bytes) + cell_bytes - 1) // cell_bytes)


@dataclass(frozen=True)
class Hander:
    identity: str   # 稳定身份（工号/证件号），去重与“人数不变”靠它
    name: str
    role: str = ROLE_ACTUAL

    def to_dict(self) -> dict[str, str]:
        return {"identity": self.identity, "name": self.name, "role": self.role}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Hander":
        return cls(
            identity=str(d["identity"]).strip(),
            name=str(d["name"]).strip(),
            role=str(d.get("role") or ROLE_ACTUAL).strip(),
        )


@dataclass
class ReceiptCore:
    txn_id: str                 # 唯一事务号
    volume_no: str              # 册号（旧号体系也可）
    handers: list[Hander]       # 至少一人；新格式可多人，顺序即登记顺序
    target_cabinet: str         # 应入柜
    scope: str = SCOPE_IN_LIBRARY
    origin_library: str | None = None   # 原借馆（外馆责任时必填）
    original_held: bool = True          # 签收原件是否已取到在档
    customer_confirmed: bool = False    # 客户已确认的旧记录
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "txn_id": self.txn_id,
            "volume_no": self.volume_no,
            "handers": [h.to_dict() for h in self.handers],
            "target_cabinet": self.target_cabinet,
            "scope": self.scope,
            "origin_library": self.origin_library,
            "original_held": self.original_held,
            "customer_confirmed": self.customer_confirmed,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ReceiptCore":
        return cls(
            txn_id=str(d["txn_id"]),
            volume_no=str(d["volume_no"]),
            handers=[Hander.from_dict(h) for h in d.get("handers", [])],
            target_cabinet=str(d["target_cabinet"]),
            scope=str(d.get("scope") or SCOPE_IN_LIBRARY),
            origin_library=(str(d["origin_library"]) if d.get("origin_library") else None),
            original_held=bool(d.get("original_held", True)),
            customer_confirmed=bool(d.get("customer_confirmed", False)),
            note=str(d.get("note", "")),
        )

    def fingerprint(self) -> str:
        return fingerprint_of(self.to_dict())

    def restore_fp(self) -> str:
        return restore_fingerprint_of(self.to_dict())

    def natural_key(self) -> tuple[str, tuple[str, ...]]:
        """册号 + 交出人身份集合：业务重复提交的自然键（与事务号互为三层去重）。"""
        ids = tuple(sorted(h.identity for h in self.handers))
        return self.volume_no.strip(), ids

    def hander_summary(self) -> str:
        if len(self.handers) == 1:
            h = self.handers[0]
            return f"{h.name}({h.identity})"
        return "、".join(f"{h.name}({h.identity},{h.role})" for h in self.handers)

    def require_styles(self) -> list[str]:
        """这笔凭件完整表达所必需的款式。"""
        styles = ["single_hander" if len(self.handers) == 1 else "multi_hander"]
        if self.origin_library:
            styles.append("origin_library")
        if self.scope == SCOPE_EXTERNAL:
            styles.append("external_return")
        styles.append("signed_original")
        styles.append("old_numbering")
        return styles


def validate_core(core: ReceiptCore) -> None:
    """提交前的字段与责任约束校验（两条路线共用）。"""
    if not core.txn_id or not core.txn_id.strip():
        raise ValueError("事务号不能为空")
    if not core.volume_no or not core.volume_no.strip():
        raise ValueError("册号不能为空")
    if not core.target_cabinet or not core.target_cabinet.strip():
        raise ValueError("应入柜不能为空")
    if not core.handers:
        raise ValueError("每条归卷凭件至少要有一名交出人")
    identities: set[str] = set()
    for h in core.handers:
        if not h.identity.strip() or not h.name.strip():
            raise ValueError("交出人身份与姓名均不能为空")
        if h.identity in identities:
            raise ValueError(f"同一凭件内交出人身份重复: {h.identity}")
        identities.add(h.identity)
    if core.scope not in (SCOPE_IN_LIBRARY, SCOPE_EXTERNAL):
        raise ValueError(f"未知归还责任范围: {core.scope}")
    if core.scope == SCOPE_EXTERNAL and not (core.origin_library and core.origin_library.strip()):
        raise ValueError("外馆归还责任必须注明原借馆")
    if core.scope == SCOPE_IN_LIBRARY and core.origin_library:
        # 馆内归卷不应携带外馆责任；若确有原借馆，应改走 external_origin
        raise ValueError("注明原借馆的归卷必须按外馆归还责任登记")


def dumps_canonical(obj: Any) -> str:
    return canonical_json(obj).decode("utf-8")
