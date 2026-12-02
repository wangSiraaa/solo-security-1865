"""归卷登记台的错误类型。"""
from __future__ import annotations


class GuijuanError(Exception):
    """登记台所有业务错误的基类。"""


class ValidationError(GuijuanError):
    """凭件字段不合法。"""


class DuplicateConflict(GuijuanError):
    """同一事务号承载了不同业务内容（事务号冲突）。"""


class CommitConstraintError(GuijuanError):
    """违反已承诺归卷约束：册号已承诺却换人/换交出人集合等。"""


class QuotaPaused(GuijuanError):
    """盘格额度不足，按规则暂歇收件；不写任何半成品账。"""

    def __init__(self, account: str, *, used_cells: int, projected_cells: int,
                 quota_cells: int):
        self.account = account
        self.used_cells = used_cells
        self.projected_cells = projected_cells
        self.quota_cells = quota_cells
        super().__init__(
            f"盘格不足：{account} 当前 {used_cells} 格，本件签收后预计 {projected_cells} 格，"
            f"馆方额度 {quota_cells} 格；按规暂歇收件，未提交任何不完整副本"
        )


class StyleNotExpressible(GuijuanError):
    """目标代次的合法记录款式无法完整表达某笔凭件（严禁静默删人/丢责任）。"""

    def __init__(self, format_id: str, missing: list[str], *, txn_id: str | None = None,
                 volume_no: str | None = None):
        self.format_id = format_id
        self.missing = list(missing)
        self.txn_id = txn_id
        self.volume_no = volume_no
        super().__init__(
            f"款式 {format_id} 无法完整表达 {txn_id or ''}/{volume_no or ''}："
            f"缺 {','.join(self.missing)}"
        )


class ProbeError(GuijuanError):
    """真实试启探针未能执行或验件失败。"""


class CutoverBlocked(GuijuanError):
    """切回条件未全部满足；不签发收尾条。"""

    def __init__(self, evaluation: dict):
        self.evaluation = evaluation
        failed = [c["code"] for c in evaluation.get("checks", [])
                  if c.get("blocking") and not c.get("ok")]
        super().__init__(f"切回评估未通过，阻断项：{','.join(failed)}；不发收尾条")
