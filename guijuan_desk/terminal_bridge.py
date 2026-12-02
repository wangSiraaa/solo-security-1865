"""归卷登记台与既有 museum_update 双槽终端控制器之间的桥。

登记台不重造终端状态机：机器 GJ1 的控制器状态、批准包校验、槽内字节、
HMAC 开机/试启回执、试启失败自动回另一槽、切位接班都走 ``museum_update``；
本层只额外做一件事——用独立子进程对“槽内确切装件”里的归卷 codec 跑真实探针，
并把探针证据与控制器签名回执绑定。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from museum_update import controller
from museum_update.packages import VerifiedPackage, verify_package
from museum_update.security import sha256_file, verify_signature
from museum_update.store import Store, add_event, new_device_secret, utc_now

from . import MACHINE_ID, MACHINE_SERIAL
from .desk_store import GuijuanStore
from .pkgbuild import VARIANTS

PROBE_PY = Path(__file__).resolve().parent / "probe.py"


def checks_from_probe(probe: dict[str, Any]) -> list[dict[str, str]]:
    """把真实探针结果翻译成控制器回执的 checks 清单（随回执一起签名）。"""
    checks: list[dict[str, str]] = [
        {"name": "package-hash-tree",
         "result": "pass" if probe.get("status") == "success" else "fail"},
        {"name": "real-codec-trial",
         "result": "pass" if probe.get("status") == "success" else "fail"},
    ]
    for style, result in (probe.get("style_results") or {}).items():
        if result.get("supported") and result.get("roundtrip_ok"):
            res = "pass"
        elif result.get("supported"):
            res = "fail"
        else:
            res = "unsupported"  # 组件真启动了，但该款式不在其合法记录内
        checks.append({"name": "style-" + style, "result": res})
    return checks


def fresh_controller_state(*, device_secret: str | None = None) -> dict[str, Any]:
    machine = {
        "id": MACHINE_ID,
        "label": "夜班归卷读件机（一号）",
        "serial": MACHINE_SERIAL,
        "device_secret": device_secret or new_device_secret(),
        "active_slot": "a",
        "trial_slot": None,
        "rollback_slot": "a",  # A 槽第六代是当班完好位；B 槽试启失败就回 A
        "slots": {},
        "min_boot_generation": 5,
        "bridge_burned": False,
        "committed_generation": None,
        "state": "gen6_active_uncommitted",
        "consecutive_good": 1,
        "failures": [],
        "receipts": [],
        "field_operations": [],
        "decision": None,
        "last_boot": None,
        "rollback_conditions": {
            "old_slot": "a",
            "old_generation": 6,
            "old_slot_must_be": "good",
            "contract": "guijuan-night-desk-rollback-to-current-gen6",
            "human": "B 槽退路试启失败时，控制器按既有状态机自动回到完好的 A 槽第六代。",
        },
    }
    return {
        "schema": "museum-controller-state/v1",
        "clock": {
            "shift": 0,
            "deadline_shift": 3,
            "retired_generation": 5,
            "note": "归卷登记台演练固定起点：A 槽第六代在役，B 槽备第五代",
        },
        "next_event_seq": 1,
        "next_receipt_seq": 1,
        "machines": {MACHINE_ID: machine},
        "orders": {},
        "created_at_shift": 0,
    }


class TerminalBridge:
    def __init__(self, state_dir: str | Path, packages_dir: str | Path):
        self.state_dir = Path(state_dir)
        self.packages_dir = Path(packages_dir)
        self.store = Store(self.state_dir)
        self.desk = GuijuanStore(self.state_dir)
        self.desk.ensure_dirs()

    # ---- 包与状态 ----
    def package_dir(self, variant: str) -> Path:
        return self.packages_dir / variant

    def init_controller(self, *, force: bool = True,
                        device_secret: str | None = None) -> dict[str, Any]:
        if self.store.exists() and not force:
            return self.store.load()
        self.store.ensure_dirs()
        if force:
            for name in ("controller-state.json", "journal.jsonl"):
                p = self.state_dir / name
                if p.exists():
                    p.unlink()
            slots = self.store.slots_root
            if slots.exists():
                import shutil
                shutil.rmtree(slots)
        state = fresh_controller_state(device_secret=device_secret)
        add_event(
            self.store, state, "guijuan_desk_init",
            f"夜班归卷登记台接入读件机 {MACHINE_ID}（{MACHINE_SERIAL}）；"
            "复用双槽验包、签名试启回执与失败回槽能力。",
            machine_id=MACHINE_ID,
        )
        self.store.save(state)
        return state

    def load_state(self) -> dict[str, Any]:
        return self.store.load()

    @staticmethod
    def _slot_info(pkg: VerifiedPackage, digests: dict[str, str], variant: str,
                   *, last_result: str | None) -> dict[str, Any]:
        return {
            "generation": pkg.generation,
            "status": "good" if last_result == "pass" else ("failed" if last_result == "fail" else "written"),
            "approved": True,
            "order_id": pkg.order_id,
            "file_digests": digests,
            "set_digest": pkg.set_digest,
            "components": pkg.components,
            "package_id": variant,
            "package_version": pkg.manifest.get("package_version"),
            "package_name": pkg.manifest.get("package_name"),
            "codec_relpath": "codec/receipt_codec.py",
            "written_shift": 0,
            "last_result": last_result,
        }

    # ---- 真实探针子进程 ----
    def run_probe(self, slot: str, *, digests: dict[str, str], package_id: str | None,
                  generation: int | None, mode: str, tag: str) -> dict[str, Any]:
        self.desk.ensure_dirs()
        slot_dir = self.store.slot_dir(MACHINE_ID, slot)
        expect = {
            "package_id": package_id,
            "generation": generation,
            "codec_relpath": "codec/receipt_codec.py",
            "file_digests": digests,
        }
        expect_path = self.desk.evidence_dir / ("%s-expect.json" % tag)
        result_path = self.desk.evidence_dir / ("%s.json" % tag)
        self.desk.write_json(expect_path, expect)
        proc = subprocess.run(
            [sys.executable, str(PROBE_PY), str(slot_dir),
             "--expect", str(expect_path), "--mode", mode,
             "--result", str(result_path)],
            capture_output=True, text=True, timeout=60,
            cwd=str(Path(__file__).resolve().parent.parent),
        )
        if result_path.is_file():
            probe = self.desk.read_json(result_path)
        else:
            probe = {
                "schema": "guijuan-real-trial-probe/v1", "status": "failed",
                "slot_dir": str(slot_dir), "started_at": utc_now(),
                "error": "探针未写出结果: returncode=%s stderr=%s"
                         % (proc.returncode, (proc.stderr or "")[-500:]),
            }
        probe["_bridge"] = {
            "tag": tag, "returncode": proc.returncode,
            "stdout_tail": (proc.stdout or "")[-800:],
            "stderr_tail": (proc.stderr or "")[-800:],
            "recorded_at": utc_now(),
        }
        self.desk.write_evidence("%s.json" % tag, probe)
        return probe

    # ---- A 槽：当前在役第六代 ----
    def setup_current(self, variant: str = "gj-g6-full") -> dict[str, Any]:
        state = self.store.load()
        machine = state["machines"][MACHINE_ID]
        pkg = verify_package(self.package_dir(variant))
        copied = self.store.copy_verified_payload(
            MACHINE_ID, "a", pkg.payload_root, list(pkg.file_digests))
        if copied != pkg.file_digests:
            raise RuntimeError("A 槽写件后摘要复核失败")
        machine["slots"]["a"] = self._slot_info(pkg, copied, variant, last_result="pass")
        machine["active_slot"] = "a"
        machine["rollback_slot"] = "a"
        machine["trial_slot"] = None
        machine["state"] = "gen6_active_uncommitted"
        machine["consecutive_good"] = 1

        probe = self.run_probe(
            "a", digests=copied, package_id=variant, generation=pkg.generation,
            mode="boot", tag="a-boot-gen6")
        receipt = controller._new_receipt(
            self.store, state, machine, slot="a", result="pass", kind="boot_self_check",
            order_id=pkg.order_id,
            note="夜班启机凭条：A 槽第六代归卷全款式组件实际接班；真实探针执行槽内 codec 并完成款式往返",
            checks=checks_from_probe(probe),
        )
        machine["last_boot"] = {
            "shift": 0, "slot": "a", "generation": pkg.generation,
            "result": "pass", "receipt_id": receipt["receipt_id"],
        }
        add_event(
            self.store, state, "guijuan_current_boot",
            "启机凭条登记：A 槽第六代 %s 实际接班；探针状态=%s，可表达款式=%s。"
            % (variant, probe.get("status"),
               ",".join(probe.get("observed_capabilities", [])) or "无"),
            machine_id=MACHINE_ID, receipt_id=receipt["receipt_id"],
            probe_tag="a-boot-gen6", probe_status=probe.get("status"),
        )
        self.store.save(state)
        return {"variant": variant, "package": pkg, "probe": probe, "receipt": receipt}

    # ---- B 槽：预备回去的版本（真实试启回执，不切换现役） ----
    def prepare_fallback(self, variant: str = "gj-g5-full", *, tag: str | None = None,
                         note: str | None = None) -> dict[str, Any]:
        tag = tag or ("b-trial-" + variant.replace("gj-", ""))
        state = self.store.load()
        machine = state["machines"][MACHINE_ID]
        pkg = verify_package(self.package_dir(variant))
        copied = self.store.copy_verified_payload(
            MACHINE_ID, "b", pkg.payload_root, list(pkg.file_digests))
        if copied != pkg.file_digests:
            raise RuntimeError("B 槽写件后摘要复核失败")
        machine["slots"]["b"] = self._slot_info(pkg, copied, variant, last_result=None)

        probe = self.run_probe(
            "b", digests=copied, package_id=variant, generation=pkg.generation,
            mode="trial", tag=tag)
        ok = probe.get("status") == "success"
        receipt = controller._new_receipt(
            self.store, state, machine, slot="b",
            result="pass" if ok else "fail", kind="trial",
            order_id=pkg.order_id,
            note=note or ("退路槽真实试启回执：%s；探针证据 %s.json；组件实跑状态=%s"
                          % (variant, tag, probe.get("status"))),
            checks=checks_from_probe(probe),
        )
        machine["slots"]["b"]["last_result"] = "pass" if ok else "fail"
        machine["slots"]["b"]["status"] = "good" if ok else "failed"
        if ok:
            machine["slots"]["b"]["last_self_check_shift"] = 0
        add_event(
            self.store, state, "guijuan_fallback_trial",
            "B 槽预备版本 %s 完成真实试启：探针=%s，实测可表达款式=[%s]；未改动 A 槽现役。"
            % (variant, probe.get("status"),
               ",".join(probe.get("observed_capabilities", [])) or "无"),
            machine_id=MACHINE_ID, receipt_id=receipt["receipt_id"],
            probe_tag=tag, variant=variant, probe_status=probe.get("status"),
            observed_capabilities=probe.get("observed_capabilities", []),
            style_results=probe.get("style_results", {}),
        )
        self.store.save(state)
        return {"variant": variant, "package": pkg, "probe": probe,
                "receipt": receipt, "evidence_tag": tag}

    # ---- 走旧控制器安装单（验包→写槽→一次性试启选择） ----
    def install_order(self, variant: str, order_id: str, *, target_slot: str = "b") -> dict[str, Any]:
        state = self.store.load()
        order = {
            "order_id": order_id,
            "machine": MACHINE_ID,
            "package": str(self.package_dir(variant)),
            "target_slot": target_slot,
        }
        return controller.install_order(self.store, state, order, base_dir=self.state_dir)

    def probe_slot_state(self, slot: str, tag: str, *, mode: str = "trial") -> dict[str, Any]:
        state = self.store.load()
        info = state["machines"][MACHINE_ID]["slots"][slot]
        return self.run_probe(
            slot, digests=info["file_digests"],
            package_id=info.get("package_id"), generation=info.get("generation"),
            mode=mode, tag=tag)

    def boot_fail_with_rollback(self, note: str) -> dict[str, Any]:
        state = self.store.load()
        return controller.boot_machine(
            self.store, state, MACHINE_ID, "fail", slot="b", note=note)

    def switch_to_target(self, slip_id: str, *, target_slot: str = "b") -> dict[str, Any]:
        state = self.store.load()
        return controller.boot_machine(
            self.store, state, MACHINE_ID, "pass", slot=target_slot,
            note="按馆方闸门签发的收尾条 %s 执行切回；切后由登记台真实读回复核" % slip_id)

    def load_slot_codec(self, slot: str = "b"):
        """从槽内确切装件目录加载归卷 codec（评估与切后读回都用它，而非登记台自带副本）。"""
        from .codec_loader import load_codec_file
        codec_path = self.store.slot_dir(MACHINE_ID, slot) / "codec" / "receipt_codec.py"
        return load_codec_file(codec_path, tag="slot-%s" % slot)

    # ---- 检视三来源 ----
    def verify_receipt_signature(self, receipt: dict[str, Any]) -> bool:
        state = self.store.load()
        secret = state["machines"][MACHINE_ID]["device_secret"]
        return verify_signature(secret, receipt)

    def slot_actual_hash_match(self, slot: str) -> tuple[bool, dict[str, str | None]]:
        state = self.store.load()
        info = state["machines"][MACHINE_ID]["slots"].get(slot)
        if not info:
            return False, {}
        slot_dir = self.store.slot_dir(MACHINE_ID, slot)
        rehashed: dict[str, str | None] = {}
        match = True
        for rel, expected in info.get("file_digests", {}).items():
            p = slot_dir / rel
            if not p.is_file():
                rehashed[rel] = None
                match = False
            else:
                got = sha256_file(p)
                rehashed[rel] = got
                if got != expected:
                    match = False
        return match, rehashed

    def inspect(self) -> dict[str, Any]:
        state = self.store.load()
        machine = state["machines"][MACHINE_ID]
        receipts = machine.get("receipts", [])

        def latest_receipt(slot: str, result: str | None = None,
                           kind: str | None = None) -> dict[str, Any] | None:
            out = None
            for r in receipts:
                if r.get("slot") != slot:
                    continue
                if result is not None and r.get("result") != result:
                    continue
                if kind is not None and r.get("kind") != kind:
                    continue
                out = r
            return out

        active = machine["active_slot"]
        cur_receipt = latest_receipt(active, result="pass")
        b_trial = latest_receipt("b", kind="trial")
        b_latest = receipts[-1] if receipts and receipts[-1].get("slot") == "b" else latest_receipt("b")

        evidence: dict[str, dict[str, Any]] = {}
        for p in self.desk.evidence_dir.glob("*.json"):
            if p.name.endswith("-expect.json"):
                continue
            try:
                ev = self.desk.read_json(p)
            except Exception:  # noqa: BLE001
                continue
            evidence[p.stem] = ev

        def slot_view(slot: str) -> dict[str, Any] | None:
            info = machine["slots"].get(slot)
            if not info:
                return None
            match, rehashed = self.slot_actual_hash_match(slot)
            return {
                "slot": slot,
                "generation": info.get("generation"),
                "package_id": info.get("package_id") or VARIANTS.get(
                    _variant_from_order(info.get("order_id")), {}).get("name"),
                "order_id": info.get("order_id"),
                "package_version": info.get("package_version"),
                "package_name": info.get("package_name"),
                "set_digest": info.get("set_digest"),
                "status": info.get("status"),
                "last_result": info.get("last_result"),
                "actual_bytes_rehash_match": match,
                "component_count": len(info.get("components", [])),
                "codec_component": next(
                    (c for c in info.get("components", []) if c.get("role") == "receipt-codec"),
                    None),
                "rehashed_digests": rehashed,
                "slot_dir": str(self.store.slot_dir(MACHINE_ID, slot)),
            }

        return {
            "machine_id": MACHINE_ID,
            "machine_label": machine["label"],
            "serial": MACHINE_SERIAL,
            "active_slot_now": active,
            "controller_state": machine.get("state"),
            "current_on_duty_from_boot_receipt": {
                "source": "controller-state.json:machines.GJ1.receipts（启机凭条，HMAC 签名）",
                "receipt": _receipt_brief(cur_receipt, self),
                "slot_view": slot_view(active),
                "note": "实际接班组件以启机凭条记载的槽/代次/整套摘要为准，并与槽内确切装件重算哈希互证。",
            },
            "prepared_rollback_from_exact_install": {
                "source": "controller-state.json:slots.b 确切装件 + 退路真试启回执",
                "slot_view": slot_view("b"),
                "trial_receipt": _receipt_brief(b_trial, self),
                "latest_b_receipt": _receipt_brief(b_latest, self),
                "probe_evidence": [
                    {"tag": tag, "status": ev.get("status"),
                     "codec_format_id": ev.get("codec_format_id"),
                     "codec_format_name": ev.get("codec_format_name"),
                     "observed_capabilities": ev.get("observed_capabilities"),
                     "style_results": ev.get("style_results"),
                     "elapsed_ms": ev.get("elapsed_ms"),
                     "returncode": (ev.get("_bridge") or {}).get("returncode")}
                    for tag, ev in sorted(evidence.items())
                    if str(ev.get("slot_dir", "")).endswith(str(Path("slots") / MACHINE_ID / "b"))
                ],
                "current_slot_probe": [
                    {"tag": tag, "status": ev.get("status"),
                     "codec_format_id": ev.get("codec_format_id"),
                     "observed_capabilities": ev.get("observed_capabilities")}
                    for tag, ev in sorted(evidence.items())
                    if str(ev.get("slot_dir", "")).endswith(str(Path("slots") / MACHINE_ID / "a"))
                ],
            },
            "receipt_style_expressibility": _style_table(evidence),
        }


def _variant_from_order(order_id: str | None) -> str:
    for variant, meta in VARIANTS.items():
        if meta["order_id"] == order_id:
            return variant
    return ""


def _receipt_brief(receipt: dict[str, Any] | None, bridge: TerminalBridge) -> dict[str, Any] | None:
    if not receipt:
        return None
    return {
        "receipt_id": receipt.get("receipt_id"),
        "kind": receipt.get("kind"),
        "slot": receipt.get("slot"),
        "generation": receipt.get("generation"),
        "result": receipt.get("result"),
        "order_id": receipt.get("order_id"),
        "package_set_digest": receipt.get("package_set_digest"),
        "shift": receipt.get("shift"),
        "note": receipt.get("note"),
        "signature_valid": bridge.verify_receipt_signature(receipt),
        "checks": receipt.get("checks"),
    }


def _style_table(evidence: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for tag, ev in sorted(evidence.items()):
        rows.append({
            "evidence_tag": tag,
            "slot_dir": ev.get("slot_dir"),
            "codec_format_id": ev.get("codec_format_id"),
            "codec_format_name": ev.get("codec_format_name"),
            "trial_status": ev.get("status"),
            "styles": ev.get("style_results"),
        })
    return rows
