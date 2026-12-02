"""夜班归卷登记台命令行（只读写本地状态目录，无网络）。

典型流程::

    python3 -m guijuan_desk.cli --state-dir ./night-desk init
    python3 -m guijuan_desk.cli --state-dir ./night-desk policy \\
        --deadline 2026-12-01T23:00:00+08:00 --quota 256 --window 300 --budget 2 \\
        --urgent JG-W-2025-1142
    python3 -m guijuan_desk.cli --state-dir ./night-desk submit \\
        --txn TX-0001 --volume JG-W-2025-1142 --cabinet 外馆归还柜 B-02-07 \\
        --hander P-10023:周衡 --scope external --origin-library 临江师范学院图书馆 \\
        --customer-confirmed
    python3 -m guijuan_desk.cli --state-dir ./night-desk sign --txn TX-0001
    python3 -m guijuan_desk.cli --state-dir ./night-desk receive --txn TX-0001
    python3 -m guijuan_desk.cli --state-dir ./night-desk inspect
    python3 -m guijuan_desk.cli --state-dir ./night-desk evaluate
    python3 -m guijuan_desk.cli --state-dir ./night-desk switch --slip SW-...
    python3 -m guijuan_desk.cli --state-dir ./night-desk readback
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from museum_update.store import utc_now

from . import __version__
from .cutover import CutoverEvaluator, make_policy
from .desk_store import GuijuanStore
from .errors import GuijuanError
from .pkgbuild import DEFAULT_PACKAGES_DIR, build_all
from .registry import RegistrationDesk
from .terminal_bridge import TerminalBridge


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=False))


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="guijuan-desk",
                                 description="馆内夜班本地归卷登记台（双槽读件机切回闸门）")
    p.add_argument("--state-dir", default=__import__("os").environ.get("GUJUAN_STATE_DIR", "guijuan_state"),
                  help="本地状态目录（含 museum_update 控制器状态与 guijuan/ 台账）；须放在子命令前")
    p.add_argument("--packages-dir", default=str(DEFAULT_PACKAGES_DIR),
                   help="归卷读件机发布包目录（默认仓库 guijuan_packages）；须放在子命令前")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="输出 JSON")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("drill", parents=[common], help="跑题设全部演练并生成报告")

    sub.add_parser("build-packages", parents=[common], help="构建四个归卷读件机发布包")

    pi = sub.add_parser("init", parents=[common],
                        help="初始化一台 GJ1 读件机 + 登记台并装好 A 六/B 五槽")
    pi.add_argument("--strategy", choices=["dual", "original"], default="dual",
                    help="回退办法：dual=双常驻账；original=原始卷重组")
    pi.add_argument("--fallback", default="gj-g5-full",
                    choices=["gj-g5-full", "gj-g5-inlib", "gj-g5-broken"],
                    help="B 槽预备版本（演练可用 inlib/broken）")

    ps = sub.add_parser("submit", parents=[common], help="提交一条归卷凭件（进入待受理）")
    ps.add_argument("--txn", required=True)
    ps.add_argument("--volume", required=True, help="册号")
    ps.add_argument("--cabinet", required=True, help="应入柜")
    ps.add_argument("--hander", action="append", required=True,
                    help="交出人，格式 身份:姓名[:actual|co]；可重复以记录多位共同交出人")
    ps.add_argument("--scope", choices=["in_library", "external_origin"], default="in_library")
    ps.add_argument("--origin-library", default=None, help="原借馆（外馆责任必填）")
    po = ps.add_mutually_exclusive_group()
    po.add_argument("--original-held", dest="original_held", action="store_true", default=True)
    po.add_argument("--original-missing", dest="original_held", action="store_false")
    ps.add_argument("--customer-confirmed", action="store_true")
    ps.add_argument("--note", default="")

    pn = sub.add_parser("sign", parents=[common], help="签收待受理凭件，记入已办账并按策略落副本")
    pn.add_argument("--txn", required=True)
    pn.add_argument("--by", default="night-clerk")

    pr = sub.add_parser("receive", parents=[common], help="登记某卷已立即收讫入柜")
    pr.add_argument("--txn", required=True)

    sub.add_parser("recheck", parents=[common], help="对全部已办凭件逐件复查")

    sub.add_parser("inspect", parents=[common], help="从启机凭条/确切装件/探针证据三源检视组件与款式")

    pp = sub.add_parser("policy", parents=[common], help="写入/查看馆方独立政策")
    pp.add_argument("--json-file", default=None, help="从 JSON 文件读取完整政策")
    pp.add_argument("--deadline", default=None)
    pp.add_argument("--window", type=float, default=None, help="转换时段秒数")
    pp.add_argument("--budget", type=float, default=None, help="切位停机限值秒数")
    pp.add_argument("--quota", type=int, default=None, help="过渡期留盘额度（盘格）")
    pp.add_argument("--urgent", default=None, help="必须立即收讫的册号，逗号分隔")
    pp.add_argument("--no-require-original", action="store_true")

    pe = sub.add_parser("evaluate", parents=[common], help="运行切回闸门评估；通过则签发收尾条（退出码 3=阻断）")
    pe.add_argument("--target", default="b")
    pe.add_argument("--policy-json", default=None)

    pw = sub.add_parser("switch", parents=[common], help="凭收尾条执行切位并做切后真实读回")
    pw.add_argument("--slip", required=True, help="收尾条 slip_id")
    pw.add_argument("--target", default="b")

    prb = sub.add_parser("readback", parents=[common], help="用目标槽确切 codec 真实读回当前账")
    prb.add_argument("--slot", default="b")

    sub.add_parser("status", parents=[common], help="登记台总览")
    return p


def _lab_parts(args: argparse.Namespace):
    bridge = TerminalBridge(args.state_dir, args.packages_dir)
    store = GuijuanStore(args.state_dir)
    desk = RegistrationDesk(store, strategy=_strategy_from_desk(store))
    evaluator = CutoverEvaluator(desk, bridge)
    return bridge, store, desk, evaluator


def _strategy_from_desk(store: GuijuanStore) -> str:
    try:
        return store.load_desk().get("strategy", "dual")
    except FileNotFoundError:
        return "dual"


def cmd_drill(args: argparse.Namespace) -> int:
    from .drill import run_all
    recs = run_all()
    return 0 if all(r.ok for r in recs) else 1


def cmd_build_packages(args: argparse.Namespace) -> int:
    built = build_all(args.packages_dir)
    for variant, path in built.items():
        print(f"built {variant} -> {path}")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    packages = Path(args.packages_dir)
    if not (packages / "gj-g6-full" / "approval.json").is_file():
        build_all(packages)
    bridge = TerminalBridge(args.state_dir, packages)
    bridge.init_controller(force=True)
    bridge.desk.init_desk(strategy=args.strategy, machine_id="GJ1")
    cur = bridge.setup_current("gj-g6-full")
    fb = bridge.prepare_fallback(args.fallback)
    store = bridge.desk
    if store.policy_path.is_file():
        policy = store.load_policy()
    else:
        policy = make_policy(
            deadline_at=_plus_hours(2), transition_window_s=300.0,
            switch_stop_budget_s=2.0, disk_quota_cells=256, urgent_volume_nos=[],
            note="init 生成的宽松默认政策；请用 policy 子命令按馆方决定覆盖")
        store.save_policy(policy)
    print(f"已初始化本地归卷登记台 v{__version__}：{args.state_dir}")
    print(f"  A 槽现役：gj-g6-full（启机回执 {cur['receipt']['receipt_id']}，"
          f"探针 {cur['probe']['status']}）")
    print(f"  B 槽预备：{args.fallback}（试启回执 {fb['receipt']['receipt_id']}，"
          f"探针 {fb['probe']['status']}）")
    print(f"  回退办法：{args.strategy}；默认政策已写入（可 `policy --help` 修改）")
    return 0


def _plus_hours(hours: int) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(timespec="seconds")


def cmd_submit(args: argparse.Namespace) -> int:
    _bridge, store, desk, _ev = _lab_parts(args)
    outcome = desk.submit(
        txn_id=args.txn, volume_no=args.volume, target_cabinet=args.cabinet,
        handers=args.hander, scope=args.scope, origin_library=args.origin_library,
        original_held=args.original_held, customer_confirmed=args.customer_confirmed,
        note=args.note)
    _print_json({"duplicate": outcome.duplicate, "reason": outcome.reason,
                  "stage": outcome.stage, "receipt": outcome.receipt.to_dict()})
    return 0


def cmd_sign(args: argparse.Namespace) -> int:
    _b, _s, desk, _e = _lab_parts(args)
    out = desk.sign(args.txn, by=args.by)
    _print_json({"already": out.already, "committed": out.committed,
                 "txn_id": out.receipt.txn_id, "usage": out.usage,
                 "evidence": out.evidence})
    return 0


def cmd_receive(args: argparse.Namespace) -> int:
    _b, _s, desk, _e = _lab_parts(args)
    recv = desk.mark_received(args.txn)
    _print_json(recv)
    return 0


def cmd_recheck(args: argparse.Namespace) -> int:
    _b, _s, desk, _e = _lab_parts(args)
    report = desk.recheck_all()
    if args.json:
        _print_json(report)
    else:
        print(f"复查 {report['total']} 笔，all_ok={report['all_ok']}（报告 {desk.store.recheck_path}）")
        for item in report["items"]:
            print(f"- {'✅' if item['ok'] else '❌'} {item['txn_id']} {item['volume_no']} "
                  f"交出人 {item['hander_count']} 位（{item['hander_summary']}）")
    return 0 if report["all_ok"] else 1


def cmd_inspect(args: argparse.Namespace) -> int:
    bridge = TerminalBridge(args.state_dir, args.packages_dir)
    insp = bridge.inspect()
    _print_json(insp if args.json else _human_inspect(insp))
    return 0


def _human_inspect(insp: dict[str, Any]) -> str:
    lines = [f"机器 {insp['machine_id']}（{insp['machine_label']} {insp['serial']}）"
             f" 当前现役槽={insp['active_slot_now']}（{insp['controller_state']}）", ""]
    cur = insp["current_on_duty_from_boot_receipt"]
    r = cur["receipt"] or {}
    sv = cur["slot_view"] or {}
    lines += ["【实际接班组件 · 来源：启机凭条 + 确切装件】",
              f"  回执 {r.get('receipt_id')} {r.get('slot')}槽 第{r.get('generation')}代 "
              f"result={r.get('result')} 签名有效={r.get('signature_valid')}",
              f"  装件 {sv.get('package_id')} v{sv.get('package_version')} "
              f"set_digest={sv.get('set_digest')}",
              f"  槽内字节重算相符={sv.get('actual_bytes_rehash_match')} 组件数={sv.get('component_count')}", ""]
    fb = insp["prepared_rollback_from_exact_install"]
    fsv = fb["slot_view"] or {}
    tr = fb["trial_receipt"] or {}
    lines += ["【预备回去的版本 · 来源：确切装件 + 退路真试启回执】",
              f"  装件 {fsv.get('package_id')} v{fsv.get('package_version')} 第{fsv.get('generation')}代 "
              f"status={fsv.get('status')} 重算相符={fsv.get('actual_bytes_rehash_match')}",
              f"  试启回执 {tr.get('receipt_id')} result={tr.get('result')} "
              f"签名有效={tr.get('signature_valid')}", ""]
    lines.append("【各组件能完整表达的凭件款式 · 来源：真实探针 style 往返】")
    evidence_rows = list(fb.get("probe_evidence", [])) + list(fb.get("current_slot_probe", []))
    for pe in evidence_rows:
        lines.append(f"  - {pe['tag']}: {pe['codec_format_id']} 探针={pe['status']} "
                     f"款式=[{','.join(pe.get('observed_capabilities') or [])}]")
    return "\n".join(lines)


def cmd_policy(args: argparse.Namespace) -> int:
    store = GuijuanStore(args.state_dir)
    if args.json_file:
        policy = json.loads(Path(args.json_file).read_text(encoding="utf-8"))
    elif args.deadline or args.quota is not None or args.window is not None or args.budget is not None:
        old = store.load_policy() or {}
        policy = make_policy(
            deadline_at=args.deadline or old.get("deadline_at") or _plus_hours(2),
            transition_window_s=args.window if args.window is not None else old.get("transition_window_s", 300.0),
            switch_stop_budget_s=args.budget if args.budget is not None else old.get("switch_stop_budget_s", 2.0),
            disk_quota_cells=args.quota if args.quota is not None else old.get("disk_quota_cells", 256),
            urgent_volume_nos=([x.strip() for x in args.urgent.split(",") if x.strip()]
                                if args.urgent is not None else old.get("urgent_volume_nos", [])),
            require_signed_original=not args.no_require_original and old.get("require_signed_original", True),
            require_original_txn_ids=old.get("require_original_txn_ids", []),
        )
    else:
        policy = store.load_policy()
        if policy is None:
            print("尚未设置政策；用参数设置或 --json-file")
            return 2
    store.ensure_dirs()
    store.save_policy(policy)
    _print_json(policy if args.json else policy)
    return 0


def cmd_evaluate(args: argparse.Namespace) -> int:
    _b, store, desk, evaluator = _lab_parts(args)
    override = None
    if args.policy_json:
        override = json.loads(Path(args.policy_json).read_text(encoding="utf-8"))
    ev = evaluator.evaluate(target_slot=args.target, policy_override=override)
    if args.json:
        _print_json(ev)
    else:
        for c in ev["checks"]:
            mark = "✅" if c["ok"] else ("·" if not c["blocking"] else "❌")
            print(f"{mark} [{c['code']}] {c['detail']}")
        print(f"\n结论：{ev['verdict']}（ready={ev['ready']}）")
        if ev.get("slip_id"):
            print(f"收尾条：{ev['slip_id']}\n  JSON: {ev.get('slip_json')}\n  MD:   {ev.get('slip_markdown')}")
        else:
            print(f"未发收尾条；评估：{ev.get('_path')}；挂账说明见 guijuan/挂账说明-{ev['eval_id']}.md")
    return 0 if ev["ready"] else 3


def cmd_switch(args: argparse.Namespace) -> int:
    bridge = TerminalBridge(args.state_dir, args.packages_dir)
    store = GuijuanStore(args.state_dir)
    desk = RegistrationDesk(store, strategy=_strategy_from_desk(store))
    sw = bridge.switch_to_target(args.slip, target_slot=args.target)
    codec = bridge.load_slot_codec(args.target)
    records = desk.strategy.readback(store, codec)
    out = {"switch_receipt": sw.get("receipt", {}).get("receipt_id"),
           "rolled_back": sw.get("rolled_back", False),
           "active_slot": bridge.load_state()["machines"]["GJ1"]["active_slot"],
           "target_format": getattr(codec, "FORMAT_ID", None),
           "readback_count": len(records), "records": records}
    _print_json(out)
    return 0


def cmd_readback(args: argparse.Namespace) -> int:
    bridge = TerminalBridge(args.state_dir, args.packages_dir)
    store = GuijuanStore(args.state_dir)
    desk = RegistrationDesk(store, strategy=_strategy_from_desk(store))
    codec = bridge.load_slot_codec(args.slot)
    records = desk.strategy.readback(store, codec)
    _print_json({"slot": args.slot, "format": getattr(codec, "FORMAT_ID", None),
                 "count": len(records), "records": records})
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    store = GuijuanStore(args.state_dir)
    desk = RegistrationDesk(store, strategy=_strategy_from_desk(store))
    status = {
        "state_dir": str(store.state_dir),
        "desk": store.load_desk() if store.desk_path.is_file() else None,
        "policy": store.load_policy(),
        "committed_count": len(desk.committed_cores()),
        "pending": list(desk.pending().keys()),
        "exceptions": len(store.exceptions()),
        "slips": [p.name for p in store.slips()],
        "accounts": {p.name: p.stat().st_size for p in store.accounts.glob("*") if p.is_file()},
    }
    _print_json(status)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "drill": cmd_drill, "build-packages": cmd_build_packages, "init": cmd_init,
        "submit": cmd_submit, "sign": cmd_sign, "receive": cmd_receive,
        "recheck": cmd_recheck, "inspect": cmd_inspect, "policy": cmd_policy,
        "evaluate": cmd_evaluate, "switch": cmd_switch, "readback": cmd_readback,
        "status": cmd_status,
    }
    try:
        return handlers[args.command](args)
    except GuijuanError as exc:
        print(f"登记台错误：{exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"缺少状态：{exc}（请先 init 或运行 drill）", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
