"""演练/测试共用的本地实验室装配：一个状态目录 = 一台 GJ1 读件机 + 一个登记台。"""
from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import museum_update.store as mus_store

from .cutover import CutoverEvaluator, make_policy
from .desk_store import GuijuanStore
from .pkgbuild import DEFAULT_PACKAGES_DIR, build_all
from .registry import RegistrationDesk
from .terminal_bridge import TerminalBridge

FIXED_NOW = "2026-12-01T13:30:00+00:00"   # 北京时间 21:30，夜班
FIXED_DEADLINE = "2026-12-01T15:00:00+00:00"  # 馆方要求 23:00（北京）前转到备用位


@dataclass
class Lab:
    root: Path
    packages_dir: Path
    bridge: TerminalBridge
    store: GuijuanStore
    desk: RegistrationDesk
    evaluator: CutoverEvaluator
    now: str

    def save_policy(self, **kwargs: Any) -> dict[str, Any]:
        policy = make_policy(
            issued_at=kwargs.pop("issued_at", FIXED_NOW),
            deadline_at=kwargs.pop("deadline_at", FIXED_DEADLINE),
            transition_window_s=kwargs.pop("transition_window_s", 300.0),
            switch_stop_budget_s=kwargs.pop("switch_stop_budget_s", 2.0),
            disk_quota_cells=kwargs.pop("disk_quota_cells", 256),
            urgent_volume_nos=kwargs.pop("urgent_volume_nos", []),
            **kwargs,
        )
        self.store.save_policy(policy)
        return policy


_CLOCK_PATCHED = False


def patch_clock(now: str = FIXED_NOW) -> None:
    """让既有控制器的事件/状态时间戳也固定到演练时钟，便于逐字节比对“只改了退路回执”。"""
    global _CLOCK_PATCHED
    mus_store.utc_now = lambda: now  # type: ignore[assignment]
    _CLOCK_PATCHED = True


def new_lab(root: str | Path, *, strategy: str = "dual",
            fallback: str = "gj-g5-full", now: str | None = FIXED_NOW,
            packages_dir: str | Path | None = None,
            build_packages: bool = False) -> Lab:
    root = Path(root)
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    packages_dir = Path(packages_dir) if packages_dir else DEFAULT_PACKAGES_DIR
    if build_packages:
        build_all(packages_dir)
    if now is not None:
        patch_clock(now)

    bridge = TerminalBridge(root, packages_dir)
    bridge.init_controller(force=True)
    bridge.desk.init_desk(
        strategy=strategy, machine_id="GJ1", clock_now=now or None)
    bridge.setup_current("gj-g6-full")
    bridge.prepare_fallback(fallback, tag="b-trial-" + fallback.replace("gj-", ""))

    desk = RegistrationDesk(bridge.desk, strategy=strategy, clock=now)
    evaluator = CutoverEvaluator(desk, bridge)
    return Lab(root=root, packages_dir=packages_dir, bridge=bridge,
               store=bridge.desk, desk=desk, evaluator=evaluator,
               now=now or "real-clock")
