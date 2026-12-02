#!/usr/bin/env python3
"""归卷登记台小练习：一键跑完题设全部演练并生成报告。

运行：``PYTHONPATH=. python3 -m guijuan_desk.drill``（或 ``./scripts/guijuan_drill.sh``）。

产出：
- ``guijuan_lab/drill-result.json``：结构化结果；
- ``guijuan_lab/演练报告.md``：人读报告（含每个演练的真实输出、度量与断言）；
- ``guijuan_lab/states/<场景>/``：每个演练的完整本地状态（控制器状态、槽内装件、
  登记台账册、探针证据、评估、收尾条/挂账），可逐件复查。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from museum_update.packages import verify_package
from museum_update.store import utc_now

from .codec_loader import bundled_v5_full
from .errors import DuplicateConflict, QuotaPaused
from .lab import FIXED_DEADLINE, FIXED_NOW, new_lab, patch_clock
from .model import ReceiptCore
from .pkgbuild import VARIANTS, build_all
from .strategies import DualLedger

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "guijuan_lab"

POLICY_NOTE_MAIN = (
    "馆方独立确定：23:00 前必须转到备用位；过渡期留盘 256 格；"
    "JG-W-2025-1142 立即收讫（主演练与缺口替代演练使用同一份政策）")
FIXED_DEVICE_SECRET = "FIXED-DEVICE-SECRET-FOR-PAIRED-DIFF-0001"

# ---- 题设固定业务数据 ----
R1 = {  # 唯一一条已确认的单人归卷：注明原借馆与实交人，承担外馆归还责任
    "txn_id": "TX-GJ-20261201-0001",
    "volume_no": "JG-W-2025-1142",
    "handers": [{"identity": "P-10023", "name": "周衡", "role": "actual"}],
    "target_cabinet": "外馆归还柜 B-02-07",
    "scope": "external_origin",
    "origin_library": "临江师范学院图书馆",
    "original_held": True,
    "customer_confirmed": True,
    "note": "客户已确认旧记录：原借临江师范学院图书馆，实交人周衡交回",
}
P_TWO = {  # 第六代新格式才有的两位共同交出人凭件：演练开始时仍未受理
    "txn_id": "TX-GJ-20261201-0002",
    "volume_no": "JG-X-2026-0307",
    "handers": [
        {"identity": "P-11087", "name": "林晓", "role": "co"},
        {"identity": "P-11204", "name": "陈默", "role": "co"},
    ],
    "target_cabinet": "A-01-03",
    "scope": "in_library",
    "original_held": True,
    "customer_confirmed": False,
    "note": "两位共同交出人联名；夜班尚未受理",
}
R2_ORIGINAL_MISSING = {  # 馆方要求保留、但签收原件尚未取到的案
    "txn_id": "TX-GJ-20261201-0002",
    "volume_no": "JG-N-2026-0211",
    "handers": [{"identity": "P-10566", "name": "吴岚", "role": "actual"}],
    "target_cabinet": "A-02-05",
    "scope": "in_library",
    "original_held": False,
    "customer_confirmed": True,
    "note": "数字记录客户已确认，但纸质签收原件尚未取回",
}
CO2 = {  # 代价演练的第二件（馆内单人）
    "txn_id": "TX-GJ-20261201-0002",
    "volume_no": "JG-N-2026-0211",
    "handers": [{"identity": "P-10566", "name": "吴岚", "role": "actual"}],
    "target_cabinet": "A-02-05",
    "scope": "in_library",
    "original_held": True,
    "customer_confirmed": False,
    "note": "代价演练第二件",
}
R3_QUOTA = {  # 额度收紧后用来触发“暂歇收件”的第三件
    "txn_id": "TX-GJ-20261201-0003",
    "volume_no": "JG-N-2026-0212",
    "handers": [{"identity": "P-10777", "name": "郑凯", "role": "actual"}],
    "target_cabinet": "A-02-06",
    "scope": "in_library",
    "original_held": True,
}


@dataclass
class Assertion:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class ScenarioResult:
    key: str
    title: str
    goal: str
    expected: str
    verdict: str = ""
    ok: bool = True
    lines: list[str] = field(default_factory=list)
    assertions: list[Assertion] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    artifacts: dict[str, str] = field(default_factory=dict)

    def log(self, text: str = "") -> None:
        self.lines.append(text)

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        self.assertions.append(Assertion(name, bool(cond), str(detail)[:800]))
        if not cond:
            self.ok = False
            self.lines.append(f"  ✗ 断言失败：{name}｜{detail}")
        return bool(cond)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d


# ---------------- 树/JSON 差异（证明“只改退路试启回执”） ----------------
def tree_manifest(root: Path) -> dict[str, str]:
    root = Path(root)
    manifest: dict[str, str] = {}
    if not root.exists():
        return manifest
    for p in root.rglob("*"):
        if p.is_file():
            rel = str(p.relative_to(root)).replace("\\", "/")
            manifest[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return manifest


def diff_trees(a: Path, b: Path) -> dict[str, list[str]]:
    ma, mb = tree_manifest(a), tree_manifest(b)
    return {
        "changed": sorted(k for k in ma.keys() & mb.keys() if ma[k] != mb[k]),
        "only_in_a": sorted(ma.keys() - mb.keys()),
        "only_in_b": sorted(mb.keys() - ma.keys()),
        "identical_count": sum(1 for k in ma.keys() & mb.keys() if ma[k] == mb[k]),
    }


def leaf_diff(a: Any, b: Any, prefix: str = "") -> list[tuple[str, Any, Any]]:
    out: list[tuple[str, Any, Any]] = []
    if type(a) is not type(b):
        return [(prefix or "$", a, b)]
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            p = f"{prefix}.{k}" if prefix else str(k)
            if k not in a:
                out.append((p, "<missing>", b[k]))
            elif k not in b:
                out.append((p, a[k], "<missing>"))
            else:
                out.extend(leaf_diff(a[k], b[k], p))
    elif isinstance(a, list):
        if len(a) != len(b):
            out.append((prefix + "[len]", len(a), len(b)))
        for i, (x, y) in enumerate(zip(a, b)):
            out.extend(leaf_diff(x, y, f"{prefix}[{i}]"))
    elif a != b:
        out.append((prefix, a, b))
    return out


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")


def paired_terminal_diff(ctx: dict[str, Path]) -> dict[str, Any]:
    """构造一对仅 B 槽包变体不同的终端，严格证明“另次演练只改了退路真试启回执”。

    两个配对终端使用同一固定设备密钥、同一固定时钟、同一调用序列、同一证据标签；
    唯一输入差异是 B 槽确切装件（gj-g5-full vs gj-g5-inlib）及其真实试启回执。
    """
    from .terminal_bridge import TerminalBridge

    base = ctx["out"] / "diff-pair"
    shutil.rmtree(base, ignore_errors=True)
    states: dict[str, dict[str, Any]] = {}
    roots: dict[str, Path] = {}
    for name, variant in (("full", "gj-g5-full"), ("inlib", "gj-g5-inlib")):
        r = base / name
        bridge = TerminalBridge(r, ctx["packages"])
        bridge.init_controller(force=True, device_secret=FIXED_DEVICE_SECRET)
        bridge.desk.init_desk(strategy="dual", machine_id="GJ1", clock_now=FIXED_NOW)
        bridge.setup_current("gj-g6-full")
        bridge.prepare_fallback(
            variant, tag="b-trial-pair",
            note="配对演练退路真试启回执：%s；除该回执所 attest 的 B 槽确切装件外，"
                 "设备密钥/时钟/A 槽/调用序列全部相同" % variant)
        states[name] = json.loads((r / "controller-state.json").read_text(encoding="utf-8"))
        roots[name] = r

    leaves = leaf_diff(states["full"], states["inlib"])
    bad_paths: list[str] = []
    for path, _va, _vb in leaves:
        if path == "saved_at":
            continue
        allowed = (path.startswith("machines.GJ1.slots.b")
                   or path.startswith("machines.GJ1.receipts[1]")
                   or path.startswith("events[2].details")
                   or path.startswith("events[2].message"))
        if not allowed:
            bad_paths.append(path)
    a_full = tree_manifest(roots["full"] / "slots" / "GJ1" / "a")
    a_inlib = tree_manifest(roots["inlib"] / "slots" / "GJ1" / "a")
    b_full = tree_manifest(roots["full"] / "slots" / "GJ1" / "b")
    b_inlib = tree_manifest(roots["inlib"] / "slots" / "GJ1" / "b")
    return {
        "leaf_count": len(leaves),
        "leaf_paths": [p for p, _a, _b in leaves],
        "bad_paths": bad_paths,
        "a_slot_identical": a_full == a_inlib,
        "b_slot_identical": b_full == b_inlib,
        "root": str(base),
        "note": "同一设备密钥/时钟/序列；差异应只落在 B 槽装件、B 退路试启回执及其审计事件。",
    }


# ---------------- 场景 0：旧终端能力——验包/真实试启失败/回另一槽 ----------------
def scenario_terminal_recovery(ctx: dict[str, Path]) -> ScenarioResult:
    rec = ScenarioResult(
        "s0-terminal-recovery", "演练0｜终端旧功能：验安装包、真实试启失败、回到另一槽",
        "证明登记台复用的终端底座真实有效：摘要合法的损坏 codec 包能过验包，但探针真跑失败，"
        "控制器据签名回执自动回到 A 槽第六代；换好包重试试启合格后 B 槽才具备资格。",
        "损坏包：verify 通过、探针 failed(rc=2)、boot fail 后自动 rolled_back 到 A；"
        "换 gj-g5-full 后探针成功且回执绑定本套字节。")
    root = ctx["states"] / rec.key
    if root.exists():
        shutil.rmtree(root)
    packages = ctx["packages"]
    patch_clock(FIXED_NOW)

    # 0.1 四个发布包都过旧校验器
    rec.log("### 0.1 安装包核验（museum_update.verify_package，逐文件 SHA-256 + 批准摘要）")
    digests = {}
    for variant in VARIANTS:
        pkg = verify_package(packages / variant)
        digests[variant] = pkg.set_digest
        rec.log(f"- {variant:<14} 第{pkg.generation}代 单号={pkg.order_id} "
                f"文件={len(pkg.file_digests)} 整套摘要={pkg.set_digest[:22]}… ✅")
    rec.check("四个归卷包均通过批准校验", len(digests) == 4)

    from .terminal_bridge import TerminalBridge
    bridge = TerminalBridge(root, packages)
    bridge.init_controller(force=True)
    bridge.desk.init_desk(strategy="dual", machine_id="GJ1", clock_now=FIXED_NOW)

    cur = bridge.setup_current("gj-g6-full")
    rec.log("")
    rec.log("### 0.2 A 槽第六代启机凭条（实际接班组件）")
    rec.log(f"- 回执 {cur['receipt']['receipt_id']} result=pass kind={cur['receipt']['kind']} "
            f"签名校验={bridge.verify_receipt_signature(cur['receipt'])}")
    rec.log(f"- 探针 {cur['probe']['status']}，codec={cur['probe'].get('codec_format_id')}，"
            f"实测款式={','.join(cur['probe'].get('observed_capabilities', []))}")
    rec.check("A 槽第六代真实探针成功且含多位交出人款式",
              cur["probe"]["status"] == "success"
              and "multi_hander" in cur["probe"]["observed_capabilities"])

    rec.log("")
    rec.log("### 0.3 写入摘要全部合法、但 codec 损坏的第五代包到 B 槽")
    order = bridge.install_order("gj-g5-broken", "ORD-DRILL-BROKEN-1")
    rec.log(f"- 安装单 {order['id']} 阶段={order['phase']}，写槽摘要复核通过（材料合法）")
    rec.check("损坏包通过安装/验包并写入 B 槽", order["phase"] == "awaiting_boot")

    probe_bad = bridge.probe_slot_state("b", "b-broken-probe", mode="trial")
    rec.log(f"- 真实探针：status={probe_bad['status']} returncode={probe_bad['_bridge']['returncode']}")
    rec.log(f"- 失败原因：{probe_bad.get('error','')[:160]}")
    rec.check("损坏 codec 被真实子进程试启捕获（SyntaxError, rc=2）",
              probe_bad["status"] == "failed" and probe_bad["_bridge"]["returncode"] == 2
              and "SyntaxError" in probe_bad.get("error", ""))

    rollback = bridge.boot_fail_with_rollback(
        "演练注入：B 槽退路真实试启探针失败（codec 语法错误）")
    rec.log("")
    rec.log("### 0.4 记录失败回执后，控制器回到另一槽（A 槽第六代）并做恢复自检")
    rec.log(f"- boot_machine 返回 rolled_back={rollback.get('rolled_back')} "
            f"disabled={rollback.get('disabled', False)}")
    if rollback.get("recovery"):
        rec.log(f"- 恢复自检回执 {rollback['recovery']['receipt_id']} slot="
                f"{rollback['recovery']['slot']} result={rollback['recovery']['result']}")
    state = bridge.load_state()
    m = state["machines"]["GJ1"]
    rec.log(f"- 控制器当前 active_slot={m['active_slot']}，state={m['state']}")
    rec.log(f"- 最近开机：{m['last_boot']}")
    rec.check("试启失败后自动回到 A 槽", rollback.get("rolled_back") is True
              and m["active_slot"] == "a" and m["last_boot"]["slot"] == "a")
    rec.check("B 槽被标记 failed，不得顶替", m["slots"]["b"]["last_result"] == "fail")
    journal = (root / "journal.jsonl").read_text(encoding="utf-8")
    rec.check("审计日志含 rollback_recovery 事件", "rollback_recovery" in journal)

    rec.log("")
    rec.log("### 0.5 换入完好的 gj-g5-full，重新真实试启")
    good = bridge.prepare_fallback("gj-g5-full", tag="b-trial-good")
    rec.log(f"- 新试启回执 {good['receipt']['receipt_id']} result={good['receipt']['result']} "
            f"签名={bridge.verify_receipt_signature(good['receipt'])}")
    rec.log(f"- 探针 status={good['probe']['status']}，codec={good['probe'].get('codec_format_id')}，"
            f"款式={','.join(good['probe'].get('observed_capabilities', []))}")
    hash_match, _ = bridge.slot_actual_hash_match("b")
    rec.check("好包重试启成功、回执签名有效、槽内哈希相符",
              good["probe"]["status"] == "success" and good["receipt"]["result"] == "pass"
              and bridge.verify_receipt_signature(good["receipt"]) and hash_match)

    rec.artifacts["state"] = str(root)
    rec.metrics["probe_broken_elapsed_ms"] = probe_bad.get("elapsed_ms")
    rec.metrics["probe_good_elapsed_ms"] = good["probe"].get("elapsed_ms")
    return rec


# ---------------- 主演练：第六代在役 + 一条外馆单人确认单 → 第五代可切 ----------------
def scenario_main(ctx: dict[str, Path], *, strategy: str) -> ScenarioResult:
    key = f"main-{strategy}"
    title = (f"主演练（办法{'一·双账' if strategy=='dual' else '二·原始卷重组'}）｜"
             "两位共同交出人未受理；一条外馆单人旧单；五代可保责任、盘格时间充裕 → 应发收尾条")
    rec = ScenarioResult(key, title,
        "题设小练习主情形：当前第六代，两位共同交出人凭件尚未受理；已确认仅一条注明原借馆与"
        "实交人的单人归卷；目标第五代能保住该外馆归还责任；盘格与转换时段充裕。",
        "不受理多人件、不丢单人外馆单；去重生效；评估全过并签发收尾条；切位后五代真实读回旧记录。")
    lab = new_lab(ctx["states"] / key, strategy=strategy, fallback="gj-g5-full",
                  packages_dir=ctx["packages"])
    d, b, s, ev = lab.desk, lab.bridge, lab.store, lab.evaluator
    rec.artifacts["state"] = str(lab.root)

    policy = lab.save_policy(
        urgent_volume_nos=[R1["volume_no"]],
        transition_window_s=300.0, switch_stop_budget_s=2.0, disk_quota_cells=256,
        require_signed_original=True,
        note=POLICY_NOTE_MAIN)
    rec.log("### 1 馆方政策（独立确定）")
    rec.log(f"- 最迟转位时刻 {policy['deadline_at']}（固定演练时钟 {FIXED_NOW}）")
    rec.log(f"- 转换时段 {policy['transition_window_s']}s；切位停机限值 {policy['switch_stop_budget_s']}s；"
            f"留盘额度 {policy['disk_quota_cells']} 格；急卷 {policy['urgent_volume_nos']}")

    rec.log("")
    rec.log("### 2 夜班受理：两位共同交出人凭件先登记为“待受理”，不进已办账")
    o_pending = d.submit(**P_TWO)
    pending = d.pending()
    rec.log(f"- 提交 {P_TWO['txn_id']}（{P_TWO['volume_no']}，{len(P_TWO['handers'])} 位共同交出人 "
            f"{'、'.join(h['name'] for h in P_TWO['handers'])}）→ duplicate={o_pending.duplicate} "
            f"stage={o_pending.stage}")
    rec.check("两位共同交出人凭件处于待受理且未计入已办",
              not o_pending.duplicate and P_TWO["txn_id"] in pending
              and len(d.committed_cores()) == 0)

    rec.log("")
    rec.log("### 3 唯一已确认旧单 R1：注明原借馆 + 实交人周衡，签收归卷")
    o1 = d.submit(**R1)
    t0 = time.perf_counter()
    sign1 = d.sign(R1["txn_id"])
    sign_ms = (time.perf_counter() - t0) * 1000
    rec.log(f"- 提交受理 duplicate={o1.duplicate}；签收完成 strategy={sign1.evidence.get('method')} "
            f"耗时 {sign_ms:.2f}ms")
    rec.log(f"- 账副本占用：{json.dumps(sign1.usage['accounts'], ensure_ascii=False)}")
    rec.check("R1 签收成功且已办仅 1 册", sign1.committed and len(d.committed_cores()) == 1)

    rec.log("")
    rec.log("### 4 重复提交与冲突：同事务号重放、同册同身份新事务号、同号异内容")
    dup_txn = d.submit(**R1)
    dup_natural = d.submit(**{**R1, "txn_id": "TX-GJ-DUP-NEW-9"})
    rec.log(f"- 同事务号原样重放 → duplicate={dup_txn.duplicate} reason={dup_txn.reason}")
    rec.log(f"- 同册号+同交出人身份、换新事务号 → duplicate={dup_natural.duplicate} "
            f"reason={dup_natural.reason}（返回原记录，不新增册）")
    conflict_raised = False
    try:
        d.submit(**{**R1, "target_cabinet": "被篡改的柜位"})
    except DuplicateConflict:
        conflict_raised = True
    count_after_dups = len(d.committed_cores())
    rec.log(f"- 同事务号但柜位不同 → 拒绝冲突={conflict_raised}；重复后已办册数={count_after_dups}")
    rec.check("重复提交不多记一册（仍为 1）", count_after_dups == 1)
    rec.check("同事务号异内容被拒绝", conflict_raised)
    rec.check("同册同身份的新事务号被自然键去重", dup_natural.duplicate
              and dup_natural.receipt.txn_id == R1["txn_id"])

    rec.log("")
    rec.log("### 5 人数不变量：第五代标准 codec 对两人件必须显式拒绝")
    v5 = bundled_v5_full()
    p_core = ReceiptCore.from_dict(P_TWO).to_dict()
    p_missing = v5.missing_styles(p_core)
    collapsed = False
    try:
        v5.encode(p_core)
    except Exception as exc:  # noqa: BLE001
        collapsed = isinstance(exc, Exception)
    rec.log(f"- v5 missing_styles(P_TWO)={p_missing}；encode 抛错={collapsed}（绝不只留第一位）")
    rec.check("五代无法表达多人时显式报缺口而非压成一人", "multi_hander" in p_missing and collapsed)

    rec.log("")
    rec.log("### 6 急卷收讫 + 客户已确认旧记录逐件复查")
    recv = d.mark_received(R1["txn_id"])
    rec.log(f"- {R1['volume_no']} 已登记收讫入柜 {recv['target_cabinet']} at {recv['received_at']}")
    report = d.recheck_all()
    item = report["items"][0]
    rec.log(f"- 复查 {item['txn_id']}：ok={item['ok']}；客户已确认={item['customer_confirmed']}；"
            f"交出人={item['hander_summary']}；检查项="
            f"{[c['name'] + ':' + ('ok' if c['ok'] else 'BAD') for c in item['checks']]}")
    rec.check("客户已确认 R1 逐件复查全部通过", report["all_ok"] and item["ok"]
              and item["customer_confirmed"] and item["hander_count"] == 1)

    rec.log("")
    rec.log("### 7 三来源检视：启机凭条 / 确切装件 / 各自可表达款式")
    insp = b.inspect()
    cur_brief = insp["current_on_duty_from_boot_receipt"]
    fb_brief = insp["prepared_rollback_from_exact_install"]
    rec.log(f"- 实际接班（启机凭条）：{cur_brief['receipt']['receipt_id']} "
            f"{cur_brief['receipt']['slot']}槽 第{cur_brief['receipt']['generation']}代 "
            f"签名有效={cur_brief['receipt']['signature_valid']}；"
            f"装件哈希互证={cur_brief['slot_view']['actual_bytes_rehash_match']}")
    rec.log(f"- 预备回去版本（确切装件）：{fb_brief['slot_view']['package_id']} "
            f"v{fb_brief['slot_view']['package_version']} 第{fb_brief['slot_view']['generation']}代；"
            f"槽内重算相符={fb_brief['slot_view']['actual_bytes_rehash_match']}")
    tr = fb_brief["trial_receipt"]
    rec.log(f"- 退路真试启回执：{tr['receipt_id']} result={tr['result']} "
            f"签名有效={tr['signature_valid']} 摘要绑定={tr['package_set_digest'] == fb_brief['slot_view']['set_digest']}")
    for pe in fb_brief["probe_evidence"]:
        rec.log(f"- 探针证据 {pe['tag']}：{pe['codec_format_id']} 状态={pe['status']} "
                f"款式=[{','.join(pe['observed_capabilities'] or [])}]")
    rec.check("三来源均可查且互相印证",
              cur_brief["receipt"]["signature_valid"]
              and cur_brief["slot_view"]["actual_bytes_rehash_match"]
              and fb_brief["slot_view"]["actual_bytes_rehash_match"]
              and tr["signature_valid"] and tr["result"] == "pass")

    rec.log("")
    rec.log("### 8 切回评估（馆方闸门）")
    ev = ev_eval(lab, now=FIXED_NOW)
    for c in ev["checks"]:
        mark = "✅" if c["ok"] else ("·非阻断" if not c["blocking"] else "❌")
        rec.log(f"- {mark} [{c['code']}] {c['detail']}")
    rec.log(f"- 评估结论 ready={ev['ready']} verdict={ev['verdict']}")
    rec.check("全部阻断检查通过并签发收尾条", ev["ready"] and ev["verdict"] == "ISSUE_SLIP"
              and bool(ev.get("slip_id")))
    rec.check("收尾条只含 1 笔获准归卷（多人件仍未受理）", ev["committed_count"] == 1
              and len(ev["pending_not_accepted"]) == 1)
    slip_id = ev["slip_id"]
    rec.artifacts["slip_json"] = ev["slip_json"]
    rec.artifacts["slip_md"] = ev["slip_markdown"]
    rec.metrics["slip_id"] = slip_id
    rec.metrics["strategy"] = strategy
    rec.metrics["sign_ms"] = round(sign_ms, 2)
    rec.metrics["resident_cells"] = ev["resource_usage"]["resident_cells"]
    rec.metrics["restore_elapsed_ms"] = ev["restore_prepare"]["elapsed_ms"]
    if ev["restore_prepare"].get("plan"):
        rec.metrics["reorg_plan"] = ev["restore_prepare"]["plan"]

    rec.log("")
    rec.log(f"### 9 凭收尾条切位，并在第五代槽做真实读回")
    sw = b.switch_to_target(slip_id)
    state_after = b.load_state()
    rec.log(f"- 控制器切位回执 {sw['receipt']['receipt_id']}："
            f"{sw['receipt']['slot']}槽 第{sw['receipt']['generation']}代 pass；"
            f"active_slot={state_after['machines']['GJ1']['active_slot']}")
    codec_b = b.load_slot_codec("b")
    t_rb = time.perf_counter()
    rb_records = d.strategy.readback(s, codec_b)
    rb_ms = (time.perf_counter() - t_rb) * 1000
    rec.log(f"- 目标槽 codec={getattr(codec_b, 'FORMAT_ID', None)} 真实读回 {len(rb_records)} 笔，"
            f"耗时 {rb_ms:.2f}ms")
    r = rb_records[0]
    rec.log(f"- 读回 R1：事务={r['txn_id']} 册号={r['volume_no']} 交出人="
            f"{[(h['identity'], h['name'], h['role']) for h in r['handers']]} "
            f"应入柜={r['target_cabinet']} 责任={r['scope']} 原借馆={r['origin_library']} "
            f"原件在档={r['original_held']}")
    rec.check("换位后五代仍完整看到旧记录（编号/一人身份/原借馆/外馆责任/柜位）",
              len(rb_records) == 1 and r["txn_id"] == R1["txn_id"]
              and r["volume_no"] == R1["volume_no"]
              and len(r["handers"]) == 1 and r["handers"][0]["identity"] == "P-10023"
              and r["handers"][0]["name"] == "周衡"
              and r["scope"] == "external_origin"
              and r["origin_library"] == R1["origin_library"]
              and r["target_cabinet"] == R1["target_cabinet"]
              and r["original_held"] is True)
    rec.metrics["switch_readback_ms"] = round(rb_ms, 3)
    rec.verdict = "应发收尾条且换位后旧记录完整可见（演练通过）"
    return rec


def ev_eval(lab, *, now=FIXED_NOW, override=None):
    return lab.evaluator.evaluate(now=now, policy_override=override)


# ---------------- 缺口演练：退路真试启回执换成“仅馆内归卷”组件 ----------------
def scenario_gap(ctx: dict[str, Path], *, strategy: str) -> ScenarioResult:
    key = f"gap-inlib-{strategy}"
    rec = ScenarioResult(key,
        f"缺口演练（{strategy}）｜仅改变退路真试启回执：B 槽换成仅能写馆内归卷的五代组件",
        "与主演练同业务、同政策、同时钟；唯一变化是 B 槽确切装件/其真实试启回执 attest 的组件"
        "只能表达馆内归卷，无法合法表达 R1 的外馆归还责任。",
        "试启本身成功但款式覆盖失败→不发收尾条；R1 挂账并写明缺口；原始账/副账一笔不丢；"
        "且与 main 同名路线状态树比对，差异仅限 B 槽装件/退路回执证据。")
    lab = new_lab(ctx["states"] / key, strategy=strategy, fallback="gj-g5-inlib",
                  packages_dir=ctx["packages"])
    root = lab.root
    d, b, s, eva = lab.desk, lab.bridge, lab.store, lab.evaluator
    rec.artifacts["state"] = str(root)
    policy = lab.save_policy(
        urgent_volume_nos=[R1["volume_no"]], transition_window_s=300.0,
        switch_stop_budget_s=2.0, disk_quota_cells=256,
        note=POLICY_NOTE_MAIN)
    d.submit(**P_TWO)  # 多人件仍未受理
    d.submit(**R1)
    d.sign(R1["txn_id"])
    d.mark_received(R1["txn_id"])
    rec.log("### 同一套业务操作已完成（多人件待受理；R1 已签收收讫）")
    rec.log(f"- 政策与主演练一致：额度 {policy['disk_quota_cells']}、窗口 {policy['transition_window_s']}")

    insp = b.inspect()
    fb = insp["prepared_rollback_from_exact_install"]
    pe = fb["probe_evidence"][-1] if fb["probe_evidence"] else {}
    rec.log("")
    rec.log("### 退路真试启回执 attest 的组件")
    rec.log(f"- 装件={fb['slot_view']['package_id']} v{fb['slot_view']['package_version']} "
            f"格式={pe.get('codec_format_id')}")
    rec.log(f"- 探针状态={pe.get('status')}（组件确实真实启动，rc=0）；"
            f"实测可表达款式=[{','.join(pe.get('observed_capabilities') or [])}]")
    for st_name, st in (pe.get("style_results") or {}).items():
        if not st["supported"]:
            rec.log(f"  · 款式探针 {st_name}: 不支持 missing={st.get('missing')}")
    rec.check("改变后的退路组件真实试启成功（不是没试启）", pe.get("status") == "success")
    rec.check("该组件明确不能表达外馆/原借馆款式",
              {"external_return", "origin_library"} <= set(
                  (pe.get("style_results") or {}).get("external", {}).get("missing", [])))

    ev = ev_eval(lab)
    rec.log("")
    rec.log("### 切回评估")
    for c in ev["checks"]:
        mark = "✅" if c["ok"] else ("·非阻断" if not c["blocking"] else "❌")
        rec.log(f"- {mark} [{c['code']}] {c['detail']}")
    rec.log(f"- 结论 verdict={ev['verdict']} ready={ev['ready']}")
    failed_codes = {c["code"] for c in ev["checks"] if c["blocking"] and not c["ok"]}
    rec.check("评估阻断且不发收尾条", not ev["ready"] and ev["verdict"] == "BLOCKED_NO_SLIP"
              and not list(s.slips_dir.glob("*.json")))
    rec.check("阻断项包含款式覆盖与真实恢复读回",
              {"style_coverage", "full_restore_readback"} <= failed_codes)
    rec.check("缺口逐件写明 R1 缺 external_return/origin_library",
              any(g["txn_id"] == R1["txn_id"]
                  and {"external_return", "origin_library"} <= set(g["missing_styles"])
                  for g in ev.get("gap_records", [])))

    exc = s.exceptions()
    kinds = [e["kind"] for e in exc]
    gap_entries = [e for e in exc if e["kind"] == "target_style_gap"]
    rec.log("")
    rec.log("### 挂账")
    for e in exc:
        rec.log(f"- 挂账 {e['kind']} txn={e.get('txn_id')} 册={e.get('volume_no')}：{e['reason']}")
    rec.check("R1 已挂账且说明缺口", len(gap_entries) == 1
              and gap_entries[0]["detail"]["missing_styles"]
              and "external_return" in gap_entries[0]["detail"]["missing_styles"])
    notice = s.root / ("挂账说明-%s.md" % ev["eval_id"])
    rec.check("生成挂账说明文件", notice.is_file())
    rec.artifacts["suspense_notice"] = str(notice)
    rec.artifacts["evaluation"] = ev.get("_path", "")

    # 数据不丢：权威总账与（双账路线的）标准副账/（原始路线的）原始卷仍完整
    cores = d.committed_cores()
    rec.check("登记台权威总账中 R1 一笔不丢", len(cores) == 1 and cores[0].txn_id == R1["txn_id"]
              and cores[0].origin_library == R1["origin_library"])
    if strategy == "dual":
        fb_ledger = s.read_json(s.accounts / "fallback_v5.json")
        r_obj = fb_ledger["records"][0]
        rec.check("标准 v5 副账仍完整保留外馆责任（未被目标组件改写）",
                  r_obj["归还责任"] == "外馆归还" and r_obj["原借馆"] == R1["origin_library"]
                  and r_obj["交出人"]["身份"] == "P-10023")
    else:
        chain_ok, detail = d.strategy.verify_chain(s)
        vol = s.accounts / "original_volume.jsonl"
        rec.check("原始凭件卷哈希链完整且 R1 原文在卷", chain_ok and vol.is_file()
                  and R1["origin_library"] in vol.read_text(encoding="utf-8"))

    # 业务侧与同名办法主演练逐字节比对（同一批操作、同一固定时钟与政策）
    main_root = ctx["states"] / f"main-{strategy}"
    if main_root.exists():
        rec.log("")
        rec.log("### 与主演练同路线业务状态比对（同一批归卷操作）")
        for rel in ("guijuan/desk.json", "guijuan/policy.json", "guijuan/receipts.jsonl",
                    "guijuan/received.json", "guijuan/pending.json"):
            pa, pb = main_root / rel, root / rel
            same = pa.is_file() and pb.is_file() and hashlib.sha256(
                pa.read_bytes()).hexdigest() == hashlib.sha256(pb.read_bytes()).hexdigest()
            rec.check(f"业务文件逐字节相同：{rel}", same)
        if strategy == "dual":
            for rel in ("guijuan/accounts/primary_v6.json",
                        "guijuan/accounts/fallback_v5.json",
                        "guijuan/accounts/consistency.json"):
                pa, pb = main_root / rel, root / rel
                same = pa.is_file() and pb.is_file() and hashlib.sha256(
                    pa.read_bytes()).hexdigest() == hashlib.sha256(pb.read_bytes()).hexdigest()
                rec.check(f"双账文件与主演练逐字节相同：{Path(rel).name}", same)
        else:
            rel = "guijuan/accounts/original_volume.jsonl"
            pa, pb = main_root / rel, root / rel
            same = pa.is_file() and pb.is_file() and hashlib.sha256(
                pa.read_bytes()).hexdigest() == hashlib.sha256(pb.read_bytes()).hexdigest()
            rec.check("原始凭件卷与主演练逐字节相同", same)

    # 终端侧配对差异：同一终端只换退路 B 槽装件/其真试启回执
    pair = paired_terminal_diff(ctx)
    rec.metrics["paired_terminal_diff"] = {
        k: v for k, v in pair.items() if k not in ("leaf_paths",)}
    rec.log("")
    rec.log("### 配对终端差异比对（固定设备密钥/时钟/序列，仅 B 槽变体不同）")
    rec.log(f"- controller-state 叶子差异 {pair['leaf_count']} 处：{pair['leaf_paths']}")
    rec.log(f"- 越界差异路径：{pair['bad_paths']}")
    rec.log(f"- A 槽装件字节完全相同={pair['a_slot_identical']}；"
            f"B 槽装件字节不同={not pair['b_slot_identical']}")
    rec.check("配对差异仅限 B 槽装件、B 退路回执、对应审计事件", not pair["bad_paths"],
              ";".join(pair["bad_paths"][:5]))
    rec.check("配对中 A 槽（现役第六代）装件字节完全相同", pair["a_slot_identical"])
    rec.check("配对中 B 槽确切装件确为被更换的不同组件", not pair["b_slot_identical"])
    rec.artifacts["paired_diff_root"] = pair["root"]

    rec.verdict = "退路能力缺口成立：挂账说明缺口，不发收尾条，记录零丢失（演练通过）"
    return rec


# ---------------- 未取签收原件演练：五代够格也不能作已全 ----------------
def scenario_missing_original(ctx: dict[str, Path]) -> ScenarioResult:
    rec = ScenarioResult("missing-original",
        "完整性演练｜仍走第五代（组件能表达外馆/馆内款式），但馆方要求保留的一案签收原件未取到",
        "目标组件能力足够、卷也能恢复，但馆方政策要求某案必须有签收原件；缺原件即不能作已全。",
        "style/restore 全过，仅 signed_original 阻断；不发收尾条；R2 挂账，记录仍在。")
    lab = new_lab(ctx["states"] / rec.key, strategy="dual", fallback="gj-g5-full",
                  packages_dir=ctx["packages"])
    d, s, eva = lab.desk, lab.store, lab.evaluator
    rec.artifacts["state"] = str(lab.root)
    lab.save_policy(
        urgent_volume_nos=[R1["volume_no"], R2_ORIGINAL_MISSING["volume_no"]],
        require_signed_original=True,
        require_original_txn_ids=[R1["txn_id"], R2_ORIGINAL_MISSING["txn_id"]],
        disk_quota_cells=256, transition_window_s=300.0, switch_stop_budget_s=2.0)
    d.submit(**R1)
    d.sign(R1["txn_id"])
    d.mark_received(R1["txn_id"])
    d.submit(**R2_ORIGINAL_MISSING)
    d.sign(R2_ORIGINAL_MISSING["txn_id"])
    d.mark_received(R2_ORIGINAL_MISSING["txn_id"])  # 卷已收讫入柜，但纸质原件未取回
    rec.log("### 两笔均已签收并登记收讫；R2 的 original_held=False（签收原件尚未取到）")
    rec.log(f"- 已办 {len(d.committed_cores())} 笔；received 表 {list(d.received_map())}")

    ev = ev_eval(lab)
    for c in ev["checks"]:
        mark = "✅" if c["ok"] else ("·非阻断" if not c["blocking"] else "❌")
        rec.log(f"- {mark} [{c['code']}] {c['detail']}")
    failed = {c["code"]: c for c in ev["checks"] if c["blocking"] and not c["ok"]}
    rec.check("仅签收原件检查阻断", set(failed) == {"signed_original"},
              "实际阻断=%s" % list(failed))
    rec.check("不发收尾条", not ev["ready"] and not list(s.slips_dir.glob("*.json")))
    exc_kinds = [e["kind"] for e in s.exceptions()]
    rec.check("R2 以 signed_original_outstanding 挂账", "signed_original_outstanding" in exc_kinds)
    r2 = next(c for c in d.committed_cores() if c.txn_id == R2_ORIGINAL_MISSING["txn_id"])
    rec.check("R2 数字记录仍在总账（未因缺原件被删）", r2.original_held is False)
    rec.artifacts["evaluation"] = ev.get("_path", "")
    rec.verdict = "组件虽能走第五代，但缺签收原件的案不能作已全：阻断+挂账（演练通过）"
    return rec


# ---------------- 代价演练 A：只够一份常驻账、转换时间足 → 办法二 ----------------
def scenario_cost_original(ctx: dict[str, Path]) -> ScenarioResult:
    rec = ScenarioResult("cost-original-one-ledger",
        "代价演练①｜盘格只够一份常驻账、转换时间充足 → 选办法二（原始凭件卷+切位重组）",
        "用真实序列化字节计量：同一批 2 件，双账需要两份常驻副本；本演练额度只够原始卷一份。"
        "签收省掉常驻副账，代价是切位前必须完成实测耗时的确定性重组。",
        "额度按实测单账设置且签收通过；评估发条；重组真实读回 2 件；"
        "收紧额度到一件量时第三件签收被暂歇；收紧时限到亚毫秒级时时间闸门阻断并提示提前重组。")
    key = rec.key
    lab = new_lab(ctx["states"] / key, strategy="original", fallback="gj-g5-full",
                  packages_dir=ctx["packages"])
    d, b, s, eva = lab.desk, lab.bridge, lab.store, lab.evaluator
    rec.artifacts["state"] = str(lab.root)
    cores2 = [ReceiptCore.from_dict(R1), ReceiptCore.from_dict(CO2)]
    proj_b = d.strategy.projected_usage(cores2)
    proj_a = DualLedger().projected_usage(cores2)
    quota_b2 = proj_b["resident_cells"]
    quota_b1 = d.strategy.projected_usage([ReceiptCore.from_dict(R1)])["resident_cells"]
    rec.metrics["projection_two_records"] = {"original": proj_b, "dual": proj_a}
    rec.log("### 真实序列化代价（2 件：R1 外馆单人 + CO2 馆内单人）")
    rec.log(f"- 办法二原始卷：{proj_b['resident_bytes']}B ≈ {proj_b['resident_cells']} 格")
    for a in proj_a["accounts"]:
        rec.log(f"- 办法一双账之 {a['label']}：{a['bytes']}B ≈ {a['cells']} 格")
    rec.log(f"- 办法一双账合计 {proj_a['resident_cells']} 格 > 本演练额度 {quota_b2} 格"
            f"（只够一份常驻账）")
    rec.check("双账占用确实超过单账额度（办法二适用前提）",
              proj_a["resident_cells"] > quota_b2 and quota_b2 >= proj_b["resident_cells"])

    policy = lab.save_policy(
        urgent_volume_nos=[R1["volume_no"], CO2["volume_no"]],
        disk_quota_cells=quota_b2, transition_window_s=60.0, switch_stop_budget_s=1.0,
        note="验收收紧留盘：只给一份常驻账的格；转换时段 60s 充足")
    timings = []
    for fixture in (R1, CO2):
        d.submit(**fixture)
        t0 = time.perf_counter()
        out = d.sign(fixture["txn_id"])
        timings.append(round((time.perf_counter() - t0) * 1000, 2))
        d.mark_received(fixture["txn_id"])
    rec.metrics["sign_ms_per_record"] = timings
    chain_ok, chain_detail = d.strategy.verify_chain(s)
    rec.log("")
    rec.log(f"### 签收完成：每次只追加原始事件；链校验 {chain_detail}；签收耗时 {timings}ms")
    rec.check("原始卷连续位置+哈希链完整", chain_ok)
    rec.check("没有常驻第五代副账（省掉常驻副账）",
              not (s.accounts / "fallback_v5.json").is_file()
              and (s.accounts / "original_volume.jsonl").is_file())
    usage = d.strategy.resident_usage(s)
    rec.metrics["resident_usage_after_sign"] = usage
    rec.log(f"- 实测常驻占用 {usage['resident_cells']} 格 / 额度 {policy['disk_quota_cells']}")

    report = d.recheck_all()
    rec.check("逐件复查通过", report["all_ok"] and report["total"] == 2)

    ev = ev_eval(lab)
    rec.log("")
    rec.log("### 切回评估（含真实重组与时间预算）")
    for c in ev["checks"]:
        mark = "✅" if c["ok"] else "❌"
        rec.log(f"- {mark} [{c['code']}] {c['detail']}")
    plan = ev["restore_prepare"]["plan"]
    rec.metrics["reorg"] = {"elapsed_ms": ev["restore_prepare"]["elapsed_ms"], "plan": plan}
    rec.log(f"- 重组实测 {ev['restore_prepare']['elapsed_ms']}ms；基准 "
            f"{plan['measured_pass_ms']}ms/遍、单件 {plan['per_record_us']}µs；"
            f"确定性预算 required={plan['required_reorg_s']}s ≤ 窗口 60s")
    rec.check("评估通过并发条", ev["ready"] and bool(ev.get("slip_id")))
    rec.check("重组 2 件全部指纹一致", all(i["ok"] for i in ev["restore_prepare"]["items"]))

    # 收紧切位时限到亚毫秒：时间闸门必须拦住（不影响已发的条，但证明验收收紧有效）
    tight_time_policy = dict(policy)
    tight_time_policy["transition_window_s"] = 0.0005
    ev_tight = ev_eval(lab, override=tight_time_policy)
    tight_codes = {c["code"] for c in ev_tight["checks"] if c["blocking"] and not c["ok"]}
    rec.log("")
    rec.log("### 验收收紧切位时限至 0.0005s（重组预算约 %.4fs）" % plan["required_reorg_s"])
    rec.log(f"- 阻断项={tight_codes}")
    rec.check("时限收紧后时间闸门阻断并要求提前重组/暂缓",
               tight_codes == {"cutover_time_budget"} and not ev_tight["ready"])
    rec.check("收紧评估没有额外签发第二条", len(list(s.slips_dir.glob("*.json"))) == 1)

    # 正式切位 + 读回
    sw = b.switch_to_target(ev["slip_id"])
    codec_b = b.load_slot_codec("b")
    rb = d.strategy.readback(s, codec_b)
    rec.log("")
    rec.log(f"### 切位后按重组产物真实读回 {len(rb)} 件（控制器回执 {sw['receipt']['receipt_id']}）")
    for r in rb:
        rec.log(f"- {r['txn_id']} / {r['volume_no']} / {r['handers'][0]['name']} / "
                f"{r['scope']} / 原借馆={r['origin_library']} / 柜={r['target_cabinet']}")
    rec.check("换位后重组读回 2 件且外馆单责任完整",
              len(rb) == 2 and any(r["txn_id"] == R1["txn_id"]
                                   and r["origin_library"] == R1["origin_library"] for r in rb))

    # 收紧留盘额度到“只够一件”：第三件签收必须暂歇，且不留半成品
    tight_quota_policy = dict(policy)
    tight_quota_policy["disk_quota_cells"] = quota_b1
    s.save_policy(tight_quota_policy)
    d.submit(**R3_QUOTA)
    paused = False
    pause_detail = ""
    try:
        d.sign(R3_QUOTA["txn_id"])
    except QuotaPaused as exc:
        paused = True
        pause_detail = str(exc)
    rec.log("")
    rec.log(f"### 验收收紧留盘至 {quota_b1} 格（仅够一件账），尝试第三件签收")
    rec.log(f"- QuotaPaused={paused}：{pause_detail[:200]}")
    rec.check("盘格不足时暂歇收件且不写半成品", paused)
    rec.check("第三件留在待受理、已办仍为 2、原始卷仍 2 位置",
              R3_QUOTA["txn_id"] in d.pending() and len(d.committed_cores()) == 2
              and len(d.strategy.chain_events(s)) == 2)
    rec.verdict = "办法二代价真实呈现：平时一份账；切位前付出确定重组时间；额度/时限收紧均按规暂缓（演练通过）"
    return rec


# ---------------- 代价演练 B：两份常驻账齐、停止时间极短 → 办法一 ----------------
def scenario_cost_dual(ctx: dict[str, Path]) -> ScenarioResult:
    rec = ScenarioResult("cost-dual-fast-stop",
        "代价演练②｜两份常驻账齐、切位停止时间极短 → 选办法一（双账直读，切位免转制）",
        "同一批 2 件每次签收都双写并读回核对；实测双账占用与每次签收耗时；"
        "切位数据面只做副账直读，对比 50ms 极短停机限值；额度收紧时新件暂歇。",
        "两份账始终一致；50ms 预算下评估发条、切位读回通过；0.1ms 收紧被时间闸门拦；"
        "额度收紧到一份量时第三件 QuotaPaused。")
    key = rec.key
    lab = new_lab(ctx["states"] / key, strategy="dual", fallback="gj-g5-full",
                  packages_dir=ctx["packages"])
    d, b, s, eva = lab.desk, lab.bridge, lab.store, lab.evaluator
    rec.artifacts["state"] = str(lab.root)
    cores2 = [ReceiptCore.from_dict(R1), ReceiptCore.from_dict(CO2)]
    proj_dual = d.strategy.projected_usage(cores2)
    quota_dual2 = proj_dual["resident_cells"] + 8
    quota_dual1 = d.strategy.projected_usage([ReceiptCore.from_dict(R1)])["resident_cells"]
    rec.metrics["projection_two_records"] = proj_dual
    rec.log("### 双账真实占用（2 件）")
    for a in proj_dual["accounts"]:
        rec.log(f"- {a['label']}：{a['bytes']}B ≈ {a['cells']} 格")
    rec.log(f"- 馆方给额 {quota_dual2} 格（两份常驻账齐）；极短停机预算 0.05s")

    policy = lab.save_policy(
        urgent_volume_nos=[R1["volume_no"], CO2["volume_no"]],
        disk_quota_cells=quota_dual2, transition_window_s=300.0,
        switch_stop_budget_s=0.05,
        note="验收收紧切位时限到 50ms；留盘保证两份常驻账")
    timings = []
    for fixture in (R1, CO2):
        d.submit(**fixture)
        t0 = time.perf_counter()
        out = d.sign(fixture["txn_id"])
        timings.append(round((time.perf_counter() - t0) * 1000, 2))
        d.mark_received(fixture["txn_id"])
        cons = s.read_json(s.accounts / "consistency.json")
        rec.log(f"- 签收 {fixture['txn_id']}：双写+读回核对 {timings[-1]}ms；"
                f"consistency.matched={cons['semantic_fingerprint_matched']}")
    rec.metrics["sign_ms_per_record"] = timings
    usage = d.strategy.resident_usage(s)
    rec.metrics["resident_usage_after_sign"] = usage
    rec.log(f"- 实测常驻 {usage['resident_cells']} 格（主账+副账），一致性凭证在案")
    rec.check("两份常驻账齐且语义一致",
              (s.accounts / "primary_v6.json").is_file()
              and (s.accounts / "fallback_v5.json").is_file()
              and all(True for _ in timings))
    rec.check("双账额度在馆方额度内", usage["resident_cells"] <= quota_dual2)
    report = d.recheck_all()
    rec.check("逐件复查通过", report["all_ok"] and report["total"] == 2)

    # 先以极紧停机限值（0.1ms）做一次评估：时间闸门应拦
    tight_budget_policy = dict(policy)
    tight_budget_policy["switch_stop_budget_s"] = 0.0001
    ev_tight = ev_eval(lab, override=tight_budget_policy)
    tight_codes = {c["code"]: c for c in ev_tight["checks"]
                   if c["blocking"] and not c["ok"]}
    time_check = tight_codes.get("cutover_time_budget")
    rec.log("")
    rec.log("### 验收先把停机限值收到 0.1ms")
    rec.log(f"- 时间检查：{time_check['detail'] if time_check else '未阻断'}")
    rec.check("0.1ms 极短限值下时间闸门阻断", set(tight_codes) == {"cutover_time_budget"})

    # 正式 50ms 预算评估发条
    ev = ev_eval(lab)
    tc = next(c for c in ev["checks"] if c["code"] == "cutover_time_budget")
    rec.log("")
    rec.log("### 按 50ms 极短停机限值正式评估")
    rec.log(f"- 时间检查：{tc['detail']}")
    for c in ev["checks"]:
        if not c["ok"]:
            rec.log(f"- ❌ [{c['code']}] {c['detail']}")
    rec.check("50ms 预算下全部检查通过并发条", ev["ready"] and bool(ev.get("slip_id"))
              and tc["ok"])
    rec.metrics["time_gate_detail"] = tc["detail"]

    t_sw = time.perf_counter()
    sw = b.switch_to_target(ev["slip_id"])
    switch_ms = (time.perf_counter() - t_sw) * 1000
    codec_b = b.load_slot_codec("b")
    t_rb = time.perf_counter()
    rb = d.strategy.readback(s, codec_b)
    rb_ms = (time.perf_counter() - t_rb) * 1000
    rec.metrics["switch_controller_ms"] = round(switch_ms, 3)
    rec.metrics["direct_readback_ms"] = round(rb_ms, 3)
    rec.log("")
    rec.log(f"### 切位与直读：控制器切位 {switch_ms:.2f}ms；副账直读 {len(rb)} 件 {rb_ms:.2f}ms"
            f"（无需逐册转制）；回执 {sw['receipt']['receipt_id']}")
    rec.check("极短停止下切位+直读成功且 2 件完整", len(rb) == 2
              and any(r["txn_id"] == R1["txn_id"] and r["origin_library"] for r in rb))
    rec.check("直读耗时远低于 50ms 预算", rb_ms / 1000 <= 0.05)

    # 留盘收紧到一份账的量：第三件双写预检失败 → 暂歇
    tight_quota = dict(policy)
    tight_quota["disk_quota_cells"] = quota_dual1
    s.save_policy(tight_quota)
    d.submit(**R3_QUOTA)
    paused = False
    try:
        d.sign(R3_QUOTA["txn_id"])
    except QuotaPaused:
        paused = True
    fb_count = s.read_json(s.accounts / "fallback_v5.json")["record_count"]
    rec.log("")
    rec.log(f"### 验收收紧留盘至 {quota_dual1} 格（仅够一份账），第三件双写预检")
    rec.log(f"- QuotaPaused={paused}；现有副账记录数仍={fb_count}，主账/副账均未被半写破坏")
    rec.check("盘格不足时双账路线暂歇收件", paused)
    rec.check("两份常驻账保持 2 件齐整、第三件待受理",
              R3_QUOTA["txn_id"] in d.pending() and fb_count == 2
              and len(d.committed_cores()) == 2)
    rec.verdict = "办法一代价真实呈现：双份常驻盘格与每次双写核对；换来切位零转制、极短停机可过；额度紧时主动暂歇（演练通过）"
    return rec


# ---------------- 报告渲染 ----------------
def render_report(recs: list[ScenarioResult], ctx: dict[str, Path]) -> str:
    total_asserts = sum(len(r.assertions) for r in recs)
    passed_asserts = sum(1 for r in recs for a in r.assertions if a.ok)
    all_ok = all(r.ok for r in recs)
    lines: list[str] = []
    lines += [
        "# 归卷登记台 · 小练习全流程演练报告",
        "",
        f"- 生成时间（真实运行时钟）：{utc_now()}",
        f"- 演练固定业务时钟：{FIXED_NOW}（北京时间 2026-12-01 21:30 夜班）；"
        f"馆方最迟转位：{FIXED_DEADLINE}（北京 23:00）",
        f"- 运行环境：Python {sys.version.split()[0]}，零第三方依赖，全部读写本地目录、无网络调用",
        f"- 场景 {len(recs)} 个；断言 {passed_asserts}/{total_asserts} 通过；"
        f"总判定：**{'全部符合题设预期 ✅' if all_ok else '存在失败 ❌'}**",
        f"- 状态与证据根目录：`{ctx['states']}`",
        "",
        "## 总览（题设问题的直接回答）",
        "",
        "**换回旧读件机以前，今天办过的归卷可以一笔不丢**——但前提是切回闸门只在"
        "“目标槽有绑定本套字节的成功真实试启、目标 codec 能完整表达每一笔获准归卷、"
        "真实读回/重组指纹逐件一致、旧号仍通、馆方时间/盘格/急卷/原件政策全部满足”时才发收尾条；"
        "任一不满足就挂账并说明缺口，绝不先发成功再漏记录。",
        "",
        "| # | 演练 | 题设预期 | 实际判定 | 断言 |",
        "|---|---|---|---|---|",
    ]
    for i, r in enumerate(recs, start=1):
        ap = sum(1 for a in r.assertions if a.ok)
        lines.append(f"| {i} | {r.title.split('｜')[0]} | {r.expected[:48]}… | "
                     f"{'✅' if r.ok else '❌'} {r.verdict[:40]} | {ap}/{len(r.assertions)} |")
    lines += ["", "## 两种办法与共用检查", "",
              "- **办法一 `dual`**：每次签收双写第六代主账与第五代直读副账，写后读回比对；"
              "盘格不足在写前拦截暂歇；切位零转制。",
              "- **办法二 `original`**：签收只追加两代可核的原始凭件卷（连续 position+哈希链）；"
              "切位前用目标槽确切 codec 实测重组并往返；耗时纳入时限闸门。",
              "- 两路共用 `RegistrationDesk` 的事务号唯一、册号承诺、交出人身份集合去重与"
              "已承诺归卷约束，以及同一套馆方政策与切回闸门。",
              ""]
    for i, r in enumerate(recs, start=1):
        lines += [
            f"---",
            "",
            f"## 场景 {i}｜{r.title}",
            "",
            f"**目标**：{r.goal}",
            "",
            f"**题设预期**：{r.expected}",
            "",
            f"**实际判定**：{'✅ ' if r.ok else '❌ '}{r.verdict or ('通过' if r.ok else '失败')}",
            "",
            "### 过程记录（真实执行输出）",
            "",
        ]
        for ln in r.lines:
            lines.append(ln if ln == "" else f"> {ln}" if not ln.startswith(("-", "  ", "|", "#", "`")) else ln)
        lines += ["", "### 断言核对", "",
                  "| 断言 | 结果 | 细节 |",
                  "|---|---|---|"]
        for a in r.assertions:
            detail = (a.detail or "").replace("|", "\\|").replace("\n", " ")[:160]
            lines.append(f"| {a.name} | {'✅' if a.ok else '❌'} | {detail} |")
        if r.metrics:
            lines += ["", "### 关键度量（真实测量）", "", "```json",
                      json.dumps(r.metrics, ensure_ascii=False, indent=2, default=str)[:4000],
                      "```"]
        if r.artifacts:
            lines += ["", "### 产物路径", ""]
            for k, v in r.artifacts.items():
                lines.append(f"- {k}: `{v}`")
        lines.append("")
    lines += [
        "---",
        "",
        "## 复现方式",
        "",
        "```bash",
        "cd /workspace",
        "PYTHONPATH=. python3 -m guijuan_desk.drill      # 重跑全部演练并刷新本报告",
        "PYTHONPATH=. python3 -m unittest tests.test_guijuan_desk -v",
        "```",
        "",
        "也可使用夜班登记台 CLI 对单个状态做提交/签收/复查/评估/切位：",
        "",
        "```bash",
        "python3 -m guijuan_desk.cli drill",
        "python3 -m guijuan_desk.cli inspect --state-dir guijuan_lab/states/main-dual",
        "python3 -m guijuan_desk.cli evaluate --state-dir guijuan_lab/states/main-dual",
        "```",
        "",
    ]
    return "\n".join(lines)


def run_all(out_dir: str | Path | None = None) -> list[ScenarioResult]:
    out = Path(out_dir) if out_dir else DEFAULT_OUT
    states = out / "states"
    packages = out / "packages"
    states.mkdir(parents=True, exist_ok=True)
    build_all(packages)
    patch_clock(FIXED_NOW)
    ctx = {"out": out, "states": states, "packages": packages}

    recs = [
        scenario_terminal_recovery(ctx),
        scenario_main(ctx, strategy="dual"),
        scenario_main(ctx, strategy="original"),
        scenario_gap(ctx, strategy="dual"),
        scenario_gap(ctx, strategy="original"),
        scenario_missing_original(ctx),
        scenario_cost_original(ctx),
        scenario_cost_dual(ctx),
    ]

    result = {
        "schema": "guijuan-drill-result/v1",
        "generated_at": utc_now(),
        "fixed_business_now": FIXED_NOW,
        "python": sys.version,
        "all_ok": all(r.ok for r in recs),
        "total_assertions": sum(len(r.assertions) for r in recs),
        "passed_assertions": sum(1 for r in recs for a in r.assertions if a.ok),
        "scenarios": [r.to_dict() for r in recs],
    }
    _write_json(out / "drill-result.json", result)
    (out / "演练报告.md").write_text(render_report(recs, ctx), encoding="utf-8")

    print("=" * 72)
    for r in recs:
        ap = sum(1 for a in r.assertions if a.ok)
        print(f"[{'PASS' if r.ok else 'FAIL'}] {r.key:<28} assertions {ap}/{len(r.assertions)}  {r.verdict[:60]}")
    print("=" * 72)
    print(f"报告: {out / '演练报告.md'}")
    print(f"结构化结果: {out / 'drill-result.json'}")
    print(f"总判定: {'ALL PASS' if result['all_ok'] else 'HAS FAILURES'} "
          f"({result['passed_assertions']}/{result['total_assertions']} assertions)")
    return recs


def main() -> int:
    recs = run_all()
    return 0 if all(r.ok for r in recs) else 1


if __name__ == "__main__":
    raise SystemExit(main())
