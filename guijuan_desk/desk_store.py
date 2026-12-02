"""归卷登记台自己的本地持久化（位于终端状态目录下的 ``guijuan/`` 子树）。

布局::

    <state-dir>/
      controller-state.json      # 既有 museum_update 终端控制器状态（GJ1 双槽）
      journal.jsonl
      slots/GJ1/a|b/...          # 槽内确切装件字节
      guijuan/
        desk.json                # 登记台元数据（策略、机器、时钟）
        policy.json              # 馆方独立确定的切换政策
        pending.json             # 已提交未受理凭件 {txn: record}
        receipts.jsonl           # 已签收归卷事务总账（两条路线共用的权威事件流）
        exceptions.jsonl         # 挂账（款式缺口/原件缺失等）
        accounts/                # 办法一两份账 / 办法二原始卷与重组件
        terminal-evidence/       # 真实探针结果与 expect 清单
        evaluations/             # 每次切回评估
        slips/                   # 收尾条 json + md
        recheck-report.json
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable

from museum_update.store import utc_now


class GuijuanStore:
    def __init__(self, state_dir: str | Path):
        self.state_dir = Path(state_dir).resolve()
        self.root = self.state_dir / "guijuan"
        self.accounts = self.root / "accounts"
        self.evidence_dir = self.root / "terminal-evidence"
        self.evaluations_dir = self.root / "evaluations"
        self.slips_dir = self.root / "slips"
        self.desk_path = self.root / "desk.json"
        self.policy_path = self.root / "policy.json"
        self.pending_path = self.root / "pending.json"
        self.receipts_path = self.root / "receipts.jsonl"
        self.exceptions_path = self.root / "exceptions.jsonl"
        self.recheck_path = self.root / "recheck-report.json"

    def ensure_dirs(self) -> None:
        for p in (self.root, self.accounts, self.evidence_dir,
                  self.evaluations_dir, self.slips_dir):
            p.mkdir(parents=True, exist_ok=True)

    # ---- 原子 JSON ----
    @staticmethod
    def write_json(path: Path, obj: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        _fsync_dir(path.parent)

    def read_json(self, path: Path) -> Any:
        return json.loads(path.read_text(encoding="utf-8"))

    # ---- 追加 JSONL ----
    def append_jsonl(self, path: Path, event: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())

    def read_jsonl(self, path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                rows.append(json.loads(line))
        return rows

    # ---- 元数据 / 政策 / 待受理 ----
    def init_desk(self, *, strategy: str, machine_id: str, clock_now: str | None = None,
                  extra: dict[str, Any] | None = None) -> dict[str, Any]:
        self.ensure_dirs()
        if self.desk_path.is_file():
            return self.read_json(self.desk_path)
        desk = {
            "schema": "guijuan-desk/v1",
            "desk_id": "GUJUAN-NIGHT-DESK-01",
            "machine_id": machine_id,
            "strategy": strategy,  # dual | original
            "created_at": clock_now or utc_now(),
            "local_only": True,
            "network": "no outbound calls",
        }
        if extra:
            desk.update(extra)
        self.write_json(self.desk_path, desk)
        if not self.pending_path.is_file():
            self.write_json(self.pending_path, {})
        return desk

    def load_desk(self) -> dict[str, Any]:
        return self.read_json(self.desk_path)

    def save_policy(self, policy: dict[str, Any]) -> None:
        self.write_json(self.policy_path, policy)

    def load_policy(self) -> dict[str, Any] | None:
        return self.read_json(self.policy_path) if self.policy_path.is_file() else None

    def load_pending(self) -> dict[str, dict[str, Any]]:
        return self.read_json(self.pending_path) if self.pending_path.is_file() else {}

    def save_pending(self, pending: dict[str, dict[str, Any]]) -> None:
        self.write_json(self.pending_path, pending)

    # ---- 业务流 ----
    def committed_events(self) -> list[dict[str, Any]]:
        return self.read_jsonl(self.receipts_path)

    def committed_cores(self) -> list[dict[str, Any]]:
        return [e["core"] for e in self.committed_events()]

    def append_exception(self, entry: dict[str, Any]) -> None:
        self.append_jsonl(self.exceptions_path, entry)

    def exceptions(self) -> list[dict[str, Any]]:
        return self.read_jsonl(self.exceptions_path)

    def write_evaluation(self, evaluation: dict[str, Any]) -> Path:
        path = self.evaluations_dir / ("%s.json" % evaluation["eval_id"])
        self.write_json(path, evaluation)
        return path

    def write_slip(self, slip: dict[str, Any], markdown: str) -> tuple[Path, Path]:
        jpath = self.slips_dir / ("%s.json" % slip["slip_id"])
        mpath = self.slips_dir / ("%s.md" % slip["slip_id"])
        self.write_json(jpath, slip)
        mpath.write_text(markdown, encoding="utf-8")
        return jpath, mpath

    def slips(self) -> list[Path]:
        return sorted(self.slips_dir.glob("*.json")) if self.slips_dir.is_dir() else []

    def write_evidence(self, name: str, payload: dict[str, Any]) -> Path:
        path = self.evidence_dir / name
        self.write_json(path, payload)
        return path

    def list_evidence(self) -> list[Path]:
        return sorted(self.evidence_dir.glob("*.json")) if self.evidence_dir.is_dir() else []


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def json_size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def iter_files(root: Path) -> Iterable[Path]:
    if not root.exists():
        return []
    return [p for p in root.rglob("*") if p.is_file()]
