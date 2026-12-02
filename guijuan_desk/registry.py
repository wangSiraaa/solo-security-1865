"""夜班归卷登记台服务：提交、签收、收讫、逐件复查、挂账。

两条回退路线（dual/original）共用本类的全部业务约束：
事务号唯一、册号唯一承诺、交出人身份集合去重，以及“同一事务号内容必须一致”。
策略只决定账副本怎么落，不参与去重与承诺判定。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from museum_update.store import utc_now

from .desk_store import GuijuanStore
from .errors import (CommitConstraintError, DuplicateConflict, QuotaPaused,
                     StyleNotExpressible, ValidationError)
from .model import Hander, ReceiptCore, validate_core
from .strategies import MigrationStrategy, get_strategy


@dataclass
class SubmitOutcome:
    duplicate: bool
    reason: str
    receipt: ReceiptCore
    stage: str = "pending"
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class SignOutcome:
    committed: bool
    receipt: ReceiptCore
    evidence: dict[str, Any]
    usage: dict[str, Any]
    already: bool = False


class RegistrationDesk:
    def __init__(self, store: GuijuanStore, strategy: str | MigrationStrategy = "dual",
                 clock: Callable[[], str] | str | None = None):
        self.store = store
        self.strategy: MigrationStrategy = (
            strategy if isinstance(strategy, MigrationStrategy) else get_strategy(strategy))
        if clock is None:
            self._clock = utc_now
        elif callable(clock):
            self._clock = clock
        else:
            fixed = clock
            self._clock = lambda: fixed  # noqa: E731

    def now(self) -> str:
        return self._clock()

    # ---- 读取 ----
    def committed_cores(self) -> list[ReceiptCore]:
        return [ReceiptCore.from_dict(e["core"]) for e in self.store.committed_events()]

    def pending(self) -> dict[str, dict[str, Any]]:
        return self.store.load_pending()

    def received_map(self) -> dict[str, dict[str, Any]]:
        path = self.store.root / "received.json"
        return self.store.read_json(path) if path.is_file() else {}

    # ---- 提交（受理前登记，不进已办账） ----
    def submit(self, *, txn_id: str, volume_no: str,
               handers: list[dict[str, str]], target_cabinet: str,
               scope: str = "in_library", origin_library: str | None = None,
               original_held: bool = True, customer_confirmed: bool = False,
               note: str = "") -> SubmitOutcome:
        core = ReceiptCore(
            txn_id=txn_id.strip(), volume_no=volume_no.strip(),
            handers=[Hander(**_make_hander(h)) for h in handers],
            target_cabinet=target_cabinet.strip(), scope=scope,
            origin_library=(origin_library.strip() if origin_library else None),
            original_held=original_held, customer_confirmed=customer_confirmed,
            note=note or "",
        )
        try:
            validate_core(core)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        committed = self.committed_cores()

        # 第一层：事务号。同号同内容=重试幂等；同号不同内容=冲突，绝不覆盖。
        for existing in committed:
            if existing.txn_id == core.txn_id:
                if existing.to_dict() == core.to_dict():
                    return SubmitOutcome(True, "same_txn_replay_committed", existing,
                                         stage="committed")
                raise DuplicateConflict(
                    "事务号 %s 已存在且凭件内容不同：已办=%s；拒绝覆盖"
                    % (core.txn_id, json.dumps(existing.to_dict(), ensure_ascii=False)))

        # 第二层（册号唯一承诺）：同一册号已在已办账中时，只有“业务内容完全相同的
        # 重提”（允许换新事务号）算重复提交并返回原册；交出人集合/柜位/责任/原件任一
        # 不同（包括把两位共同交出人改成一位、换一名交出人）都违反已承诺归卷约束。
        key = core.natural_key()
        core_business = {k: v for k, v in core.to_dict().items() if k != "txn_id"}
        for existing in committed:
            if existing.volume_no != core.volume_no:
                continue
            existing_business = {k: v for k, v in existing.to_dict().items() if k != "txn_id"}
            if existing_business == core_business:
                return SubmitOutcome(True, "volume_duplicate_replay_committed",
                                     existing, stage="committed")
            raise CommitConstraintError(
                "册号 %s 已作出归卷承诺（%s）；同一册不得另立一册，"
                "交出人/责任/柜位不一致的提交被拒绝（不得把两位交出人变成一位）"
                % (core.volume_no, existing.hander_summary()))

        # 第三层（册号+身份复合键兜底）：防御跨入口的同 (册号, 身份集合) 重复登记。
        for existing in committed:
            if existing.natural_key() == key:
                return SubmitOutcome(True, "volume_identity_duplicate_committed",
                                     existing, stage="committed")

        pending = self.store.load_pending()
        if core.txn_id in pending:
            old = ReceiptCore.from_dict(pending[core.txn_id]["core"])
            if old.to_dict() == core.to_dict():
                return SubmitOutcome(True, "same_txn_replay_pending", old)
            raise DuplicateConflict("事务号 %s 的待受理凭件内容不同" % core.txn_id)
        for old_rec in pending.values():
            old = ReceiptCore.from_dict(old_rec["core"])
            if old.volume_no == core.volume_no:
                old_business = {k: v for k, v in old.to_dict().items() if k != "txn_id"}
                if old_business == core_business:
                    return SubmitOutcome(True, "volume_duplicate_replay_pending", old)
                raise CommitConstraintError(
                    "册号 %s 已有待受理凭件（%s），冲突提交不新增册"
                    % (core.volume_no, old.hander_summary()))
            if old.natural_key() == key:
                return SubmitOutcome(True, "volume_identity_duplicate_pending", old)

        pending[core.txn_id] = {"core": core.to_dict(),
                                "submitted_at": self.now(),
                                "strategy": self.strategy.key}
        self.store.save_pending(pending)
        return SubmitOutcome(False, "accepted_pending", core)

    # ---- 签收（已办凭件入账；策略落副本，共享约束与额度先过闸） ----
    def sign(self, txn_id: str, *, by: str = "night-clerk") -> SignOutcome:
        pending = self.store.load_pending()
        if txn_id not in pending:
            for ev in self.store.committed_events():
                if ev["core"]["txn_id"] == txn_id:
                    core = ReceiptCore.from_dict(ev["core"])
                    return SignOutcome(True, core, ev.get("account_evidence", {}),
                                       {"strategy": ev.get("strategy")}, already=True)
            raise ValidationError("没有待受理凭件: %s" % txn_id)

        core = ReceiptCore.from_dict(pending[txn_id]["core"])
        try:
            validate_core(core)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        committed = self.committed_cores()
        for existing in committed:
            if existing.txn_id == core.txn_id:
                raise DuplicateConflict("事务号 %s 已签收" % txn_id)
            if existing.volume_no == core.volume_no:
                raise CommitConstraintError(
                    "册号 %s 已承诺归卷，不能重复签收" % core.volume_no)

        cores_after = committed + [core]
        try:
            usage = self.strategy.projected_usage(cores_after)
        except Exception as exc:  # noqa: BLE001 - 独立 codec 抛自带 StyleNotExpressible
            if type(exc).__name__ == "StyleNotExpressible" and getattr(exc, "missing", None):
                raise StyleNotExpressible(
                    getattr(exc, "format_id", "target-codec"), list(exc.missing),
                    txn_id=core.txn_id, volume_no=core.volume_no) from exc
            raise

        policy = self.store.load_policy()
        quota = int(policy["disk_quota_cells"]) if policy and policy.get("disk_quota_cells") else None
        if quota is not None and usage["resident_cells"] > quota:
            raise QuotaPaused(
                self.strategy.key,
                used_cells=self.strategy.resident_usage(self.store)["resident_cells"],
                projected_cells=usage["resident_cells"], quota_cells=quota)

        now = self.now()
        evidence = self.strategy.commit(self.store, cores_after, core, now)

        self.store.append_jsonl(self.store.receipts_path, {
            "seq": len(committed) + 1, "at": now, "by": by,
            "txn_id": core.txn_id, "volume_no": core.volume_no,
            "core": core.to_dict(), "restore_fp": core.restore_fp(),
            "strategy": self.strategy.key, "account_evidence": evidence,
        })

        pending.pop(txn_id)
        self.store.save_pending(pending)
        return SignOutcome(True, core, evidence, usage)

    # ---- 立即收讫（实物入柜确认；馆方急卷清单的闸门依据） ----
    def mark_received(self, txn_id: str, *, by: str = "night-clerk") -> dict[str, Any]:
        core = self._require_committed(txn_id)
        received = self.received_map()
        received[txn_id] = {
            "txn_id": txn_id, "volume_no": core.volume_no,
            "target_cabinet": core.target_cabinet,
            "received_at": self.now(), "by": by,
        }
        self.store.write_json(self.store.root / "received.json", received)
        self.store.append_jsonl(self.store.root / "received.jsonl",
                                {"at": self.now(), "txn_id": txn_id,
                                 "volume_no": core.volume_no, "kind": "volume_received",
                                 "by": by})
        return received[txn_id]

    def _require_committed(self, txn_id: str) -> ReceiptCore:
        for c in self.committed_cores():
            if c.txn_id == txn_id:
                return c
        raise ValidationError("该事务尚未签收归卷: %s" % txn_id)

    # ---- 挂账 ----
    def suspend(self, *, kind: str, reason: str, core: ReceiptCore | dict[str, Any] | None,
                detail: dict[str, Any] | None = None) -> dict[str, Any]:
        core_dict = core.to_dict() if isinstance(core, ReceiptCore) else (core or {})
        entry = {
            "at": self.now(), "kind": kind, "status": "suspended_open",
            "reason": reason,
            "txn_id": core_dict.get("txn_id"),
            "volume_no": core_dict.get("volume_no"),
            "handers": core_dict.get("handers"),
            "scope": core_dict.get("scope"),
            "origin_library": core_dict.get("origin_library"),
            "detail": detail or {},
        }
        self.store.append_exception(entry)
        return entry

    # ---- 客户已确认旧记录逐件复查 ----
    def recheck_all(self) -> dict[str, Any]:
        report_items: list[dict[str, Any]] = []
        events = self.store.committed_events()
        for idx, ev in enumerate(events, start=1):
            core = ReceiptCore.from_dict(ev["core"])
            checks: list[dict[str, Any]] = []

            checks.append({"name": "commit_seq_continuous", "ok": ev.get("seq") == idx,
                           "detail": "seq=%s" % ev.get("seq")})
            checks.append({"name": "restore_fingerprint",
                           "ok": ev.get("restore_fp") == core.restore_fp(),
                           "detail": core.restore_fp()})

            if self.strategy.key == "dual":
                cons_path = self.store.accounts / "consistency.json"
                cons = self.store.read_json(cons_path) if cons_path.is_file() else None
                ok_cons = bool(cons and cons.get("semantic_fingerprint_matched"))
                item_cons = next((i for i in (cons or {}).get("items", [])
                                  if i.get("txn_id") == core.txn_id), None)
                checks.append({"name": "dual_copy_consistency",
                               "ok": bool(ok_cons and item_cons and item_cons.get("ok")),
                               "detail": "主账/副账语义指纹一致" if ok_cons else "一致性凭证缺失"})
                fb = self.store.accounts / "fallback_v5.json"
                checks.append({"name": "fallback_ledger_present", "ok": fb.is_file(),
                               "detail": str(fb.name)})
            else:
                chain_ok, chain_detail = self.strategy.verify_chain(self.store)
                checks.append({"name": "original_volume_hash_chain", "ok": chain_ok,
                               "detail": chain_detail})
                op = self.store.accounts / "original_volume.jsonl"
                checks.append({"name": "original_volume_present", "ok": op.is_file(),
                               "detail": op.name})

            all_ok = all(c["ok"] for c in checks)
            report_items.append({
                "txn_id": core.txn_id, "volume_no": core.volume_no,
                "hander_count": len(core.handers),
                "handers": [h.to_dict() for h in core.handers],
                "hander_summary": core.hander_summary(),
                "target_cabinet": core.target_cabinet,
                "scope": core.scope, "origin_library": core.origin_library,
                "original_held": core.original_held,
                "customer_confirmed": core.customer_confirmed,
                "customer_confirmed_can_recheck": bool(core.customer_confirmed),
                "ok": all_ok, "checks": checks,
            })

        report = {
            "schema": "guijuan-recheck-report/v1",
            "generated_at": self.now(), "strategy": self.strategy.key,
            "total": len(report_items),
            "all_ok": all(i["ok"] for i in report_items),
            "items": report_items,
        }
        self.store.write_json(self.store.recheck_path, report)
        return report


def _make_hander(h: dict[str, str] | tuple[str, str] | str) -> dict[str, str]:
    if isinstance(h, dict):
        return {"identity": str(h["identity"]).strip(),
                "name": str(h["name"]).strip(),
                "role": str(h.get("role") or "actual").strip()}
    if isinstance(h, tuple):
        identity, name = h[0], h[1]
        role = h[2] if len(h) > 2 else "actual"
        return {"identity": str(identity).strip(), "name": str(name).strip(), "role": role}
    # 形如 "P-10023:周衡" 或 "P-10023:周衡:co"
    parts = str(h).split(":")
    if len(parts) < 2:
        raise ValidationError("交出人格式应为 身份:姓名[:角色]，收到 %r" % h)
    role = parts[2] if len(parts) > 2 else "actual"
    return {"identity": parts[0].strip(), "name": parts[1].strip(), "role": role.strip()}
