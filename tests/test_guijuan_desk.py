"""归卷登记台关键不变量的回归测试（零第三方依赖，临时目录本地运行）。"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from museum_update.packages import verify_package  # noqa: E402

from guijuan_desk.codec_loader import bundled_v5_full, bundled_v6  # noqa: E402
from guijuan_desk.cutover import CutoverEvaluator, make_policy  # noqa: E402
from guijuan_desk.errors import (  # noqa: E402
    CommitConstraintError, DuplicateConflict, QuotaPaused, StyleNotExpressible)
from guijuan_desk.lab import FIXED_DEADLINE, FIXED_NOW, new_lab  # noqa: E402
from guijuan_desk.model import ReceiptCore  # noqa: E402
from guijuan_desk.pkgbuild import VARIANTS, build_all  # noqa: E402
from guijuan_desk.registry import RegistrationDesk  # noqa: E402
from guijuan_desk.terminal_bridge import TerminalBridge  # noqa: E402

R1 = {
    "txn_id": "TX-T-1", "volume_no": "JG-W-2025-1142",
    "handers": [{"identity": "P-10023", "name": "周衡", "role": "actual"}],
    "target_cabinet": "外馆归还柜 B-02-07", "scope": "external_origin",
    "origin_library": "临江师范学院图书馆", "original_held": True,
    "customer_confirmed": True,
}
P_TWO = {
    "txn_id": "TX-T-2", "volume_no": "JG-X-2026-0307",
    "handers": [{"identity": "P-11087", "name": "林晓", "role": "co"},
                {"identity": "P-11204", "name": "陈默", "role": "co"}],
    "target_cabinet": "A-01-03", "scope": "in_library", "original_held": True,
}
R_MISSING = {
    "txn_id": "TX-T-3", "volume_no": "JG-N-2026-0211",
    "handers": [{"identity": "P-10566", "name": "吴岚", "role": "actual"}],
    "target_cabinet": "A-02-05", "scope": "in_library", "original_held": False,
}


class GuijuanTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="guijuan-test-"))
        self.packages = self.tmp / "packages"
        build_all(self.packages)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def lab(self, key: str = "lab", **kw):
        return new_lab(self.tmp / key, packages_dir=self.packages,
                       now=FIXED_NOW, **kw)

    def ample_policy(self, lab, **kw):
        kw.setdefault("urgent_volume_nos", [R1["volume_no"]])
        return lab.save_policy(**kw)


class PackageAndCodecTests(GuijuanTestBase):
    def test_all_packages_pass_legacy_verifier(self):
        for variant in VARIANTS:
            pkg = verify_package(self.packages / variant)
            self.assertGreaterEqual(pkg.generation, 5)
            self.assertTrue((self.packages / variant / "approval.json").is_file())

    def test_v6_preserves_two_handers_v5_refuses_without_collapse(self):
        v6 = bundled_v6()
        core = ReceiptCore.from_dict(P_TWO)
        obj = v6.encode(core.to_dict() | {"fingerprint": core.restore_fp()})
        back = v6.decode(obj)
        self.assertEqual(len(back["handers"]), 2)
        self.assertEqual({h["identity"] for h in back["handers"]},
                         {"P-11087", "P-11204"})

        v5 = bundled_v5_full()
        missing = v5.missing_styles(core.to_dict())
        self.assertIn("multi_hander", missing)
        try:
            v5.encode(core.to_dict())  # 绝不静默只留一位
            self.fail("v5 对多人件必须抛款式缺口")
        except Exception as exc:  # 随包 codec 自带 StyleNotExpressible
            self.assertEqual(type(exc).__name__, "StyleNotExpressible")
            self.assertIn("multi_hander", getattr(exc, "missing", []))

    def test_v5_full_keeps_external_responsibility(self):
        v5 = bundled_v5_full()
        core = ReceiptCore.from_dict(R1)
        obj = v5.encode(core.to_dict() | {"fingerprint": core.restore_fp()})
        self.assertEqual(obj["归还责任"], "外馆归还")
        self.assertEqual(obj["原借馆"], "临江师范学院图书馆")
        back = v5.decode(obj)
        self.assertEqual(back["scope"], "external_origin")
        self.assertEqual(back["origin_library"], "临江师范学院图书馆")


class DedupAndConstraintTests(GuijuanTestBase):
    def test_repeated_submission_never_adds_volume(self):
        lab = self.lab(strategy="dual")
        d = lab.desk
        self.ample_policy(lab)
        d.submit(**R1)
        d.sign(R1["txn_id"])
        # 同事务号原样重放
        dup1 = d.submit(**R1)
        self.assertTrue(dup1.duplicate)
        # 同册同身份换新事务号
        dup2 = d.submit(**{**R1, "txn_id": "TX-DUP-NEW"})
        self.assertTrue(dup2.duplicate)
        self.assertEqual(dup2.receipt.txn_id, R1["txn_id"])
        self.assertEqual(len(d.committed_cores()), 1)

    def test_same_txn_different_content_conflicts(self):
        lab = self.lab()
        self.ample_policy(lab)
        lab.desk.submit(**R1)
        lab.desk.sign(R1["txn_id"])
        with self.assertRaises(DuplicateConflict):
            lab.desk.submit(**{**R1, "target_cabinet": "篡改柜"})

    def test_same_volume_different_handers_rejected(self):
        lab = self.lab()
        self.ample_policy(lab)
        lab.desk.submit(**R1)
        lab.desk.sign(R1["txn_id"])
        bad = {**R1, "txn_id": "TX-OTHER",
               "handers": [{"identity": "P-99999", "name": "冒名人", "role": "actual"}]}
        with self.assertRaises(CommitConstraintError):
            lab.desk.submit(**bad)

    def test_quota_pause_writes_no_partial_ledger(self):
        lab = self.lab(strategy="dual")
        lab.save_policy(disk_quota_cells=1, urgent_volume_nos=[])
        lab.desk.submit(**R1)
        with self.assertRaises(QuotaPaused):
            lab.desk.sign(R1["txn_id"])
        self.assertIn(R1["txn_id"], lab.desk.pending())
        self.assertFalse((lab.store.accounts / "fallback_v5.json").is_file())
        self.assertEqual(len(lab.desk.committed_cores()), 0)


class CutoverGateTests(GuijuanTestBase):
    def test_main_happy_path_slip_then_real_readback(self):
        lab = self.lab("happy-dual", strategy="dual")
        d, b = lab.desk, lab.bridge
        self.ample_policy(lab)
        d.submit(**P_TWO)  # 多人件保持未受理
        d.submit(**R1)
        d.sign(R1["txn_id"])
        d.mark_received(R1["txn_id"])
        ev = lab.evaluator.evaluate(now=FIXED_NOW)
        self.assertTrue(ev["ready"], json.dumps(ev["checks"], ensure_ascii=False))
        self.assertEqual(ev["verdict"], "ISSUE_SLIP")
        self.assertEqual(ev["committed_count"], 1)
        self.assertEqual(len(ev["pending_not_accepted"]), 1)
        self.assertTrue(lab.store.slips())

        sw = b.switch_to_target(ev["slip_id"])
        self.assertFalse(sw.get("rolled_back", False))
        codec = b.load_slot_codec("b")
        records = d.strategy.readback(lab.store, codec)
        self.assertEqual(len(records), 1)
        r = records[0]
        self.assertEqual(r["volume_no"], R1["volume_no"])
        self.assertEqual(len(r["handers"]), 1)
        self.assertEqual(r["handers"][0]["identity"], "P-10023")
        self.assertEqual(r["scope"], "external_origin")
        self.assertEqual(r["origin_library"], R1["origin_library"])
        self.assertEqual(b.load_state()["machines"]["GJ1"]["active_slot"], "b")

    def test_never_trialed_slot_cannot_be_target(self):
        root = self.tmp / "untrialed"
        bridge = TerminalBridge(root, self.packages)
        bridge.init_controller(force=True, device_secret="SECRET-TEST")
        bridge.desk.init_desk(strategy="dual", machine_id="GJ1", clock_now=FIXED_NOW)
        bridge.setup_current("gj-g6-full")
        pkg = verify_package(self.packages / "gj-g5-full")
        copied = bridge.store.copy_verified_payload(
            "GJ1", "b", pkg.payload_root, list(pkg.file_digests))
        state = bridge.load_state()
        state["machines"]["GJ1"]["slots"]["b"] = bridge._slot_info(
            pkg, copied, "gj-g5-full", last_result=None)
        bridge.store.save(state)
        desk = RegistrationDesk(bridge.desk, strategy="dual", clock=FIXED_NOW)
        bridge.desk.save_policy(make_policy(
            deadline_at=FIXED_DEADLINE, transition_window_s=300,
            switch_stop_budget_s=2, disk_quota_cells=256, urgent_volume_nos=[]))
        ev = CutoverEvaluator(desk, bridge).evaluate(now=FIXED_NOW)
        self.assertFalse(ev["ready"])
        codes = {c["code"] for c in ev["checks"] if c["blocking"] and not c["ok"]}
        self.assertIn("target_real_trial", codes)
        self.assertIn("target_probe_evidence", codes)
        self.assertFalse(list(bridge.desk.slips_dir.glob("*.json")))

    def test_failed_trial_rolls_back_to_other_slot_then_good_trial(self):
        root = self.tmp / "recovery"
        bridge = TerminalBridge(root, self.packages)
        bridge.init_controller(force=True, device_secret="SECRET-TEST2")
        bridge.desk.init_desk(strategy="dual", machine_id="GJ1", clock_now=FIXED_NOW)
        bridge.setup_current("gj-g6-full")
        bridge.install_order("gj-g5-broken", "ORD-TEST-BROKEN")
        probe = bridge.probe_slot_state("b", "test-broken", mode="trial")
        self.assertEqual(probe["status"], "failed")
        self.assertEqual(probe["_bridge"]["returncode"], 2)
        rb = bridge.boot_fail_with_rollback("测试失败回槽")
        self.assertTrue(rb["rolled_back"])
        self.assertEqual(bridge.load_state()["machines"]["GJ1"]["active_slot"], "a")
        good = bridge.prepare_fallback("gj-g5-full", tag="test-good")
        self.assertEqual(good["probe"]["status"], "success")
        self.assertEqual(good["receipt"]["result"], "pass")

    def test_inlib_fallback_blocks_and_suspends_gap(self):
        lab = self.lab("gap", strategy="dual", fallback="gj-g5-inlib")
        d, s = lab.desk, lab.store
        self.ample_policy(lab)
        d.submit(**R1)
        d.sign(R1["txn_id"])
        d.mark_received(R1["txn_id"])
        ev = lab.evaluator.evaluate(now=FIXED_NOW)
        self.assertFalse(ev["ready"])
        codes = {c["code"] for c in ev["checks"] if c["blocking"] and not c["ok"]}
        self.assertIn("style_coverage", codes)
        self.assertIn("full_restore_readback", codes)
        self.assertFalse(list(s.slips_dir.glob("*.json")))
        gaps = [e for e in s.exceptions() if e["kind"] == "target_style_gap"]
        self.assertEqual(len(gaps), 1)
        self.assertIn("external_return", gaps[0]["detail"]["missing_styles"])
        # 标准 v5 副账里的外馆责任原文仍在，未被目标组件改写
        ledger = s.read_json(s.accounts / "fallback_v5.json")
        self.assertEqual(ledger["records"][0]["归还责任"], "外馆归还")

    def test_multi_hander_committed_under_original_is_flagged_not_collapsed(self):
        lab = self.lab("multi-orig", strategy="original", fallback="gj-g5-full")
        d, s = lab.desk, lab.store
        lab.save_policy(disk_quota_cells=256, urgent_volume_nos=[])
        d.submit(**P_TWO)
        d.sign(P_TWO["txn_id"])  # 原始卷如实保存两人
        chain_ok, _ = d.strategy.verify_chain(s)
        self.assertTrue(chain_ok)
        raw = (s.accounts / "original_volume.jsonl").read_text(encoding="utf-8")
        self.assertIn("林晓", raw)
        self.assertIn("陈默", raw)
        ev = lab.evaluator.evaluate(now=FIXED_NOW)
        self.assertFalse(ev["ready"])
        self.assertTrue(any(
            g["txn_id"] == P_TWO["txn_id"] and "multi_hander" in g["missing_styles"]
            for g in ev["gap_records"]))
        self.assertFalse(list(s.slips_dir.glob("*.json")))

    def test_missing_signed_original_blocks_even_with_capable_gen5(self):
        lab = self.lab("missing-orig", strategy="dual", fallback="gj-g5-full")
        d = lab.desk
        lab.save_policy(urgent_volume_nos=[R1["volume_no"], R_MISSING["volume_no"]],
                        require_original_txn_ids=[R1["txn_id"], R_MISSING["txn_id"]])
        d.submit(**R1)
        d.sign(R1["txn_id"])
        d.mark_received(R1["txn_id"])
        d.submit(**R_MISSING)
        d.sign(R_MISSING["txn_id"])
        d.mark_received(R_MISSING["txn_id"])
        ev = lab.evaluator.evaluate(now=FIXED_NOW)
        self.assertFalse(ev["ready"])
        failed = {c["code"] for c in ev["checks"] if c["blocking"] and not c["ok"]}
        self.assertEqual(failed, {"signed_original"})
        self.assertTrue(any(e["kind"] == "signed_original_outstanding"
                            for e in lab.store.exceptions()))

    def test_original_strategy_reassembles_and_issues_slip(self):
        lab = self.lab("orig-happy", strategy="original", fallback="gj-g5-full")
        d = lab.desk
        self.ample_policy(lab, transition_window_s=60.0)
        d.submit(**R1)
        out = d.sign(R1["txn_id"])
        self.assertEqual(out.evidence["position"], 1)
        d.mark_received(R1["txn_id"])
        ev = lab.evaluator.evaluate(now=FIXED_NOW)
        self.assertTrue(ev["ready"], json.dumps(ev["checks"], ensure_ascii=False))
        self.assertEqual(ev["restore_prepare"]["method"],
                         "reassemble_target_format_from_original_volume")
        self.assertTrue((lab.store.accounts / "reassembled_v5.json").is_file())
        codec = lab.bridge.load_slot_codec("b")
        records = d.strategy.readback(lab.store, codec)
        self.assertEqual(records[0]["origin_library"], R1["origin_library"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
