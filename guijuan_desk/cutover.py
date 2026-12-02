"""切回第五代的可行性闸门与“可切回收尾条”签发。

闸门把题目要求落成一组可审计检查，全部 blocking 检查通过才写收尾条：

1. 现役位的启机凭条真实有效且与槽内确切装件摘要互证；
2. 目标位存在**匹配本机/本槽/本套字节**的成功真实试启回执与探针证据；
   从未试启或最近试启失败的位一律不得顶替；
3. 目标槽确切装件里的 codec 能对每一笔**已获准归卷**做款式表达与往返；
4. 两条路线分别完成真实读回/重组且归卷语义指纹逐件一致（一笔不丢、两人不变一人）；
5. 旧册号/事务号在目标格式中逐字仍通；
6. 馆方政策：最迟转位时刻、过渡期盘格额度、急卷全部收讫、签收原件要求、
   以及按办法实测的重组/切位时限。

任何一项不过：写评估、把无法表达/缺原件的凭件挂账并出说明，**不产生收尾条**。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from museum_update.store import utc_now

from . import MACHINE_ID
from .model import STYLE_LABELS, ReceiptCore
from .registry import RegistrationDesk
from .strategies import PrepareResult
from .terminal_bridge import TerminalBridge


def make_policy(*, deadline_at: str, transition_window_s: float,
                switch_stop_budget_s: float, disk_quota_cells: int,
                urgent_volume_nos: list[str],
                issued_by: str = "校图书馆（馆方独立确定，非登记台自定）",
                issued_at: str | None = None,
                require_signed_original: bool = True,
                require_original_txn_ids: list[str] | None = None,
                note: str = "") -> dict[str, Any]:
    return {
        "schema": "guijuan-library-policy/v1",
        "issued_by": issued_by,
        "issued_at": issued_at or utc_now(),
        "deadline_at": deadline_at,
        "transition_window_s": float(transition_window_s),
        "switch_stop_budget_s": float(switch_stop_budget_s),
        "disk_quota_cells": int(disk_quota_cells),
        "urgent_volume_nos": list(urgent_volume_nos),
        "require_signed_original": bool(require_signed_original),
        "require_original_txn_ids": list(require_original_txn_ids or []),
        "note": note,
    }


def _parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        from datetime import timezone
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class CutoverEvaluator:
    def __init__(self, desk: RegistrationDesk, bridge: TerminalBridge):
        self.desk = desk
        self.store = desk.store
        self.bridge = bridge

    def evaluate(self, *, target_slot: str = "b", now: str | None = None,
                policy_override: dict[str, Any] | None = None,
                issue_slip: bool = True) -> dict[str, Any]:
        now = now or self.desk.now()
        policy = policy_override or self.store.load_policy()
        if policy is None:
            raise ValueError("尚未写入馆方政策 policy.json")

        state = self.bridge.load_state()
        machine = state["machines"][MACHINE_ID]
        checks: list[dict[str, Any]] = []

        def add(code: str, title: str, ok: bool, detail: str, *,
                blocking: bool = True, evidence: Any = None) -> dict[str, Any]:
            chk = {"code": code, "title": title, "ok": bool(ok),
                   "blocking": blocking, "detail": detail}
            if evidence is not None:
                chk["evidence"] = evidence
            checks.append(chk)
            return chk

        committed = self.desk.committed_cores()
        committed_by_txn = {c.txn_id: c for c in committed}
        committed_by_volume = {c.volume_no: c for c in committed}
        received = self.desk.received_map()

        # ---- 1. 现役位启机凭条 ----
        active = machine["active_slot"]
        cur_receipt = None
        for r in machine.get("receipts", []):
            if r.get("slot") == active and r.get("result") == "pass":
                cur_receipt = r
        if cur_receipt:
            sig_ok = self.bridge.verify_receipt_signature(cur_receipt)
            a_info = machine["slots"].get(active, {})
            digest_ok = cur_receipt.get("package_set_digest") == a_info.get("set_digest")
            hash_match, _ = self.bridge.slot_actual_hash_match(active)
            add("current_boot_receipt", "现役组件可由启机凭条+确切装件互证",
                sig_ok and digest_ok and hash_match,
                f"现役 {active} 槽第{cur_receipt.get('generation')}代 "
                f"回执 {cur_receipt.get('receipt_id')} 签名={'有效' if sig_ok else '无效'}，"
                f"整套摘要绑定={'一致' if digest_ok else '不一致'}，槽内字节重算={'相符' if hash_match else '不符'}",
                evidence={"receipt_id": cur_receipt.get("receipt_id"),
                          "signature_valid": sig_ok, "digest_bound": digest_ok,
                          "rehash_match": hash_match})
        else:
            add("current_boot_receipt", "现役组件启机凭条", False,
                f"现役 {active} 槽没有合格启机回执")

        # ---- 2. 目标位真实试启（不得拿从未试启的位顶替） ----
        target_info = machine["slots"].get(target_slot)
        trial_receipt = None
        for r in machine.get("receipts", []):
            if r.get("slot") == target_slot and r.get("kind") == "trial" and r.get("result") == "pass":
                trial_receipt = r
        if target_info is None:
            add("target_slot_installed", f"目标槽 {target_slot} 有确切装件", False,
                f"槽 {target_slot} 不存在任何装件记录")
        else:
            hash_match_t, _ = self.bridge.slot_actual_hash_match(target_slot)
            add("target_slot_installed", f"目标槽 {target_slot} 确切装件哈希相符",
                hash_match_t,
                f"包={target_info.get('package_id')} 代次={target_info.get('generation')} "
                f"版本={target_info.get('package_version')} 组件数={len(target_info.get('components', []))}；"
                f"槽内字节重算{'相符' if hash_match_t else '不符'}",
                evidence={"package_id": target_info.get("package_id"),
                          "version": target_info.get("package_version"),
                          "set_digest": target_info.get("set_digest"),
                          "rehash_match": hash_match_t})

        latest_target = None
        for r in machine.get("receipts", []):
            if r.get("slot") == target_slot:
                latest_target = r
        if latest_target is None:
            add("target_real_trial", "目标位有真实试启回执（从未试启不得顶替）", False,
                f"{target_slot} 槽没有任何试启/开机回执：不得用从未试启的位顶替现行位")
        elif latest_target.get("result") != "pass":
            add("target_real_trial", "目标位最近一次真实试启合格", False,
                f"{target_slot} 槽最近回执 {latest_target.get('receipt_id')} "
                f"结果={latest_target.get('result')}（kind={latest_target.get('kind')}）；"
                "试启失败位不得作为切回目标，应先回另一槽并重新装件试启")
        elif trial_receipt is None:
            add("target_real_trial", "目标位有合格的退路试启回执", False,
                f"{target_slot} 槽虽有开机回执但无 kind=trial 的合格试启回执")
        else:
            sig_t = self.bridge.verify_receipt_signature(trial_receipt)
            digest_t = trial_receipt.get("package_set_digest") == (target_info or {}).get("set_digest")
            add("target_real_trial", "目标位退路真试启回执真实且绑定本套字节",
                sig_t and digest_t,
                f"试启回执 {trial_receipt.get('receipt_id')}（{trial_receipt.get('kind')}）"
                f"签名={'有效' if sig_t else '无效'}，回执整套摘要与槽内装件"
                f"{'一致' if digest_t else '不一致'}",
                evidence={"receipt_id": trial_receipt.get("receipt_id"),
                          "signature_valid": sig_t, "digest_bound": digest_t})

        # 探针证据：逐字节哈希 + 实跑 codec
        probe_evidence = self._find_matching_probe(target_slot, target_info)
        if probe_evidence is None:
            add("target_probe_evidence", "目标位真实探针证据（实跑 codec+款式往返）", False,
                "未找到与目标槽当前字节摘要完全匹配且成功的探针证据")
        else:
            add("target_probe_evidence", "目标位真实探针实跑成功",
                probe_evidence.get("status") == "success",
                f"证据 {probe_evidence.get('_tag')}：codec={probe_evidence.get('codec_format_id')} "
                f"状态={probe_evidence.get('status')} 耗时={probe_evidence.get('elapsed_ms')}ms；"
                f"实测可表达款式=[{','.join(probe_evidence.get('observed_capabilities', [])) or '无'}]",
                evidence={"tag": probe_evidence.get("_tag"),
                          "codec_format_id": probe_evidence.get("codec_format_id"),
                          "style_results": probe_evidence.get("style_results")})

        # 加载目标槽确切 codec
        target_codec = None
        codec_err = None
        if target_info is not None:
            try:
                target_codec = self.bridge.load_slot_codec(target_slot)
            except Exception as exc:  # noqa: BLE001
                codec_err = "%s: %s" % (type(exc).__name__, exc)
        add("target_codec_loadable", "目标槽 codec 可从确切装件加载",
            target_codec is not None, codec_err or
            f"已加载 {getattr(target_codec, 'FORMAT_ID', None)} "
            f"({getattr(target_codec, 'PACKAGE_VERSION', None)})")

        # ---- 3. 馆方时间政策 ----
        deadline_ok = True
        deadline_detail = "未设截止时刻"
        if policy.get("deadline_at"):
            try:
                deadline_ok = _parse_ts(now) <= _parse_ts(policy["deadline_at"])
                deadline_detail = (f"当前 {now}；馆方要求下一班最迟 "
                                   f"{policy['deadline_at']} 转到备用位；"
                                   f"{'未逾时' if deadline_ok else '已逾最迟转位时刻'}")
            except Exception as exc:  # noqa: BLE001
                deadline_ok = False
                deadline_detail = "截止时刻解析失败: %s" % exc
        add("library_deadline", "馆方最迟转位时刻", deadline_ok, deadline_detail)

        # ---- 4. 盘格额度 ----
        usage = self.desk.strategy.resident_usage(self.store)
        quota = int(policy["disk_quota_cells"])
        quota_ok = usage["resident_cells"] <= quota
        acct_desc = "；".join(f"{a['label']}={a['cells']}格({a['bytes']}B)"
                              for a in usage.get("accounts", []))
        add("disk_quota", "过渡期留盘额度（按所选办法核）", quota_ok,
            f"办法={self.desk.strategy.key}；常驻账占用 {usage['resident_cells']} 格：{acct_desc}；"
            f"馆方额度 {quota} 格；{'在额度内' if quota_ok else '超额度→必须暂缓收件/先清退'}",
            evidence={"usage": usage, "quota_cells": quota})

        # ---- 5. 急卷立即收讫 ----
        urgent = policy.get("urgent_volume_nos", [])
        urgent_bad = []
        for vol in urgent:
            core = committed_by_volume.get(vol)
            if core is None:
                urgent_bad.append(f"册号 {vol} 不在已签收归卷中")
                continue
            if core.txn_id not in received:
                urgent_bad.append(f"册号 {vol}（事务 {core.txn_id}）尚未登记收讫入柜")
        add("urgent_received", "馆方指定当前必须立即收讫的卷全部收讫",
            not urgent_bad,
            "急卷清单=%s；%s" % (urgent or "（空）",
                                 "全部已收讫" if not urgent_bad else "；".join(urgent_bad)),
            evidence={"urgent": urgent, "received": {k: v for k, v in received.items()}})

        # ---- 6. 签收原件要求 ----
        original_bad: list[str] = []
        if policy.get("require_signed_original"):
            required_txns = policy.get("require_original_txn_ids") or [c.txn_id for c in committed]
            for txn in required_txns:
                core = committed_by_txn.get(txn)
                if core is None:
                    original_bad.append(f"案 {txn} 不在已办账中")
                elif not core.original_held:
                    original_bad.append(
                        f"{txn}/册号 {core.volume_no} 尚未取到签收原件，馆方要求保留该案→不能作已全")
        add("signed_original", "馆方要求保留的签收原件均已在档",
            not original_bad,
            "；".join(original_bad) if original_bad else "所有应保留案件的签收原件均已取到在档",
            evidence={"missing": original_bad})

        # ---- 7. 款式覆盖（逐件，用目标槽确切 codec） ----
        gap_records: list[dict[str, Any]] = []
        coverage_ok = target_codec is not None
        if target_codec is not None:
            for core in committed:
                cd = core.to_dict()
                try:
                    missing = list(target_codec.missing_styles(cd))
                except Exception as exc:  # noqa: BLE001
                    missing = ["codec_error:%s" % exc]
                if missing:
                    coverage_ok = False
                    gap_records.append({
                        "txn_id": core.txn_id, "volume_no": core.volume_no,
                        "hander_count": len(core.handers),
                        "hander_summary": core.hander_summary(),
                        "scope": core.scope, "origin_library": core.origin_library,
                        "required_styles": core.require_styles(),
                        "missing_styles": missing,
                        "reason": "目标在役组件的合法记录款式无法完整表达该凭件"})
        add("style_coverage", "目标读件机可完整表达全部获准归卷款式", coverage_ok,
            ("全部 %d 笔凭件所需款式均可由目标 codec 表达" % len(committed))
            if coverage_ok else
            "款式缺口 %d 笔：%s" % (len(gap_records),
                                   "; ".join(f"{g['txn_id']} 缺 {','.join(g['missing_styles'])}"
                                             for g in gap_records)),
            evidence={"gaps": gap_records,
                      "target_format": getattr(target_codec, "FORMAT_ID", None)})

        # ---- 8. 真实恢复读回/重组（两条路线同一闸门语义） ----
        prep = None
        restore_ok = False
        if target_codec is not None:
            prep = self.desk.strategy.prepare(self.store, target_codec, now)
            restore_ok = bool(prep.ok)
        add("full_restore_readback", "目标机确能恢复全部获准归卷（真实读回/重组+指纹）",
            restore_ok,
            self._restore_detail(prep, committed),
            evidence=prep.to_dict() if prep else None)

        # ---- 9. 旧号仍通 ----
        old_ok = target_codec is not None and (
            "old_numbering" in getattr(target_codec, "CAPABILITIES", [])) and restore_ok
        id_mismatch = []
        if prep:
            for item in prep.items:
                if item.get("ok") is False and item.get("reason") != "style_not_expressible":
                    id_mismatch.append(item.get("txn_id"))
        add("old_numbering_still_works", "旧册号/事务号在目标格式仍通且逐字一致",
            old_ok and not id_mismatch,
            "目标格式 %s 声明旧号通认；%d 笔编号经真实往返保留"
            % (getattr(target_codec, "FORMAT_ID", None), len(committed))
            if old_ok else "旧号通认或编号往返存在问题: %s" % id_mismatch)

        # ---- 10. 切位时限（按所选办法的真实代价） ----
        time_ok, time_detail, time_evidence = self._time_gate(policy, prep)
        add("cutover_time_budget", "切位时限/重组时间经实测满足馆方收紧后的限值",
            time_ok, time_detail, evidence=time_evidence)

        # ---- 非阻断披露：未受理件 ----
        pending = self.desk.pending()
        pending_info = [{"txn_id": v["core"]["txn_id"], "volume_no": v["core"]["volume_no"],
                         "hander_count": len(v["core"].get("handers", [])),
                         "submitted_at": v.get("submitted_at")}
                        for v in pending.values()]

        blocking_failed = [c for c in checks if c["blocking"] and not c["ok"]]
        ready = not blocking_failed

        eval_seq = len(list(self.store.evaluations_dir.glob("*.json"))) + 1
        evaluation: dict[str, Any] = {
            "schema": "guijuan-cutover-evaluation/v1",
            "eval_id": "EVAL-%04d" % eval_seq,
            "evaluated_at": now,
            "machine_id": machine["id"],
            "strategy": self.desk.strategy.key,
            "policy": policy,
            "target_slot": target_slot,
            "active_slot_before": active,
            "committed_count": len(committed),
            "committed": [{"txn_id": c.txn_id, "volume_no": c.volume_no,
                           "restore_fp": c.restore_fp(),
                           "hander_count": len(c.handers),
                           "hander_summary": c.hander_summary(),
                           "scope": c.scope, "origin_library": c.origin_library,
                           "original_held": c.original_held,
                           "customer_confirmed": c.customer_confirmed}
                          for c in committed],
            "pending_not_accepted": pending_info,
            "checks": checks,
            "gap_records": gap_records,
            "resource_usage": usage,
            "restore_prepare": prep.to_dict() if prep else None,
            "ready": ready,
            "verdict": "ISSUE_SLIP" if ready else "BLOCKED_NO_SLIP",
        }
        eval_path = self.store.write_evaluation(evaluation)
        evaluation["_path"] = str(eval_path)

        if not ready:
            self._suspend_blockers(evaluation, gap_records, original_bad, urgent_bad,
                                   probe_evidence is None, target_info is None)
            notice = self._suspense_notice_markdown(evaluation)
            notice_path = self.store.root / ("挂账说明-%s.md" % evaluation["eval_id"])
            notice_path.write_text(notice, encoding="utf-8")
            evaluation["suspense_notice"] = str(notice_path)
            return evaluation

        slip = self._build_slip(evaluation, probe_evidence, now)
        md = render_slip_markdown(slip)
        jpath, mpath = self.store.write_slip(slip, md)
        evaluation["slip_id"] = slip["slip_id"]
        evaluation["slip_json"] = str(jpath)
        evaluation["slip_markdown"] = str(mpath)
        # 把 slip 引用回写评估文件
        self.store.write_evaluation(evaluation)
        return evaluation

    # ---- 辅助 ----
    def _find_matching_probe(self, slot: str, target_info: dict[str, Any] | None):
        if target_info is None:
            return None
        target_dir = self.bridge.store.slot_dir(MACHINE_ID, slot).resolve()
        best = None
        for p in self.store.evidence_dir.glob("*.json"):
            if p.name.endswith("-expect.json"):
                continue
            try:
                ev = self.store.read_json(p)
            except Exception:  # noqa: BLE001
                continue
            if ev.get("status") != "success":
                continue
            try:
                if Path(ev.get("slot_dir", "")).resolve() != target_dir:
                    continue
            except Exception:  # noqa: BLE001
                continue
            if ev.get("component_hashes") == target_info.get("file_digests"):
                ev["_tag"] = p.stem
                best = ev
        return best

    @staticmethod
    def _restore_detail(prep: PrepareResult | None, committed) -> str:
        if prep is None:
            return "目标 codec 未加载，未执行恢复"
        ok_items = [i for i in prep.items if i.get("ok")]
        bad = [i for i in prep.items if not i.get("ok")]
        base = f"路线={prep.method}；真实处理 {len(prep.items)} 笔，成功 {len(ok_items)}，失败 {len(bad)}；实测耗时 {prep.elapsed_ms}ms"
        if prep.chain_ok is not None:
            base += f"；原始卷链：{prep.chain_detail}"
        if bad:
            base += "；失败明细=" + json.dumps(bad, ensure_ascii=False)[:600]
        return base

    def _time_gate(self, policy: dict[str, Any], prep) -> tuple[bool, str, dict[str, Any]]:
        if self.desk.strategy.key == "original":
            plan = (prep.plan if prep else None) or {}
            required = float(plan.get("required_reorg_s", plan.get("required_reorg_s", 0.0)))
            required = float(plan.get("required_reorg_s") or required)
            window = float(policy["transition_window_s"])
            ok = required <= window
            detail = (f"办法二须在切位前完成确定性重组：实测基准要求 {required:.4f}s"
                      f"（{plan.get('measured_pass_ms')}ms/遍，安全系数 {plan.get('safety_factor')}），"
                      f"馆方给的转换时段 {window}s；{'足够' if ok else '不足→必须提前重组或暂缓切位'}")
            return ok, detail, {"required_reorg_s": required, "window_s": window, "plan": plan}
        verify_s = (prep.elapsed_ms / 1000.0) if prep else 0.0
        budget = float(policy["switch_stop_budget_s"])
        ok = verify_s <= budget
        detail = (f"办法一切位无需重组；目标槽直读副账+指纹核对实测 {verify_s:.4f}s，"
                  f"馆方极短停机限值 {budget}s；{'满足' if ok else '超限→应暂缓并收紧操作窗口'}")
        return ok, detail, {"measured_verify_s": verify_s, "stop_budget_s": budget}

    def _suspend_blockers(self, evaluation, gap_records, original_bad, urgent_bad,
                          probe_missing, install_missing) -> None:
        cores_by_txn = {c.txn_id: c for c in self.desk.committed_cores()}
        for g in gap_records:
            self.desk.suspend(
                kind="target_style_gap",
                reason="退路目标组件只能写其合法款式；该旧单要求的责任/交出人款式无法完整表达，"
                       "不得改写或删减，挂账并说明缺口",
                core=cores_by_txn.get(g["txn_id"]),
                detail={k: g[k] for k in ("txn_id", "volume_no", "hander_count",
                                          "hander_summary", "scope", "origin_library",
                                          "required_styles", "missing_styles")})
        for msg in original_bad:
            txn = msg.split("/")[0].replace("案 ", "").strip()
            core_obj = next((c for c in self.desk.committed_cores() if c.txn_id == txn), None)
            self.desk.suspend(
                kind="signed_original_outstanding",
                reason="馆方要求保留该案签收原件，但原件尚未取到；即使五代可表达数据也不能作已全",
                core=core_obj, detail={"message": msg})
        if probe_missing or install_missing:
            self.desk.suspend(
                kind="target_trial_not_qualified",
                reason="目标位缺少与确切装件绑定的成功真实试启证据，不得顶替现行位",
                core=None, detail={"probe_missing": probe_missing, "install_missing": install_missing})
        if urgent_bad:
            self.desk.suspend(
                kind="urgent_volume_not_received",
                reason="馆方急卷未全部收讫，不具备切回条件", core=None,
                detail={"urgent_bad": urgent_bad})

    def _suspense_notice_markdown(self, ev: dict[str, Any]) -> str:
        lines = [
            "# 挂账与缺口说明（不发收尾条）",
            "",
            f"- 评估号：{ev['eval_id']}　时间：{ev['evaluated_at']}",
            f"- 机器：{ev['machine_id']}　所选办法：{ev['strategy']}",
            f"- 结论：**{ev['verdict']}**——切回条件未全部满足，值班员不得切回。",
            "",
            "## 未通过的阻断项",
        ]
        for c in ev["checks"]:
            if c.get("blocking") and not c.get("ok"):
                lines.append(f"- [{c['code']}] {c['title']}：{c['detail']}")
        if ev.get("gap_records"):
            lines += ["", "## 款式缺口逐件"]
            for g in ev["gap_records"]:
                lines.append(
                    f"- {g['txn_id']} / 册号 {g['volume_no']}：交出人 {g['hander_count']} 位"
                    f"（{g['hander_summary']}），责任={g['scope']}，原借馆={g['origin_library']}；"
                    f"目标缺款式 {','.join(g['missing_styles'])}。")
        lines += [
            "",
            "## 处置原则",
            "- 已办归卷在登记台总账/原始卷中一笔未丢；缺口是**目标代次表达能力**或**原件/收讫手续**问题；",
            "- 先修退路装件（换可表达全部获准款式的第五代构建）或补齐签收原件/收讫，再重新评估；",
            "- 绝不允许先发成功条再漏记录。",
            "",
        ]
        return "\n".join(lines)

    def _build_slip(self, ev: dict[str, Any], probe_evidence: dict[str, Any] | None,
                    now: str) -> dict[str, Any]:
        compact = (now.replace("+00:00", "Z").replace("-", "").replace(":", ""))
        slip_id = "SW-GJ1-" + compact  # 例：SW-GJ1-20261201T133000Z
        prep_items = {i.get("txn_id"): i for i in (ev.get("restore_prepare") or {}).get("items", [])}
        records = []
        for c in ev["committed"]:
            item = prep_items.get(c["txn_id"], {})
            records.append({
                "txn_id": c["txn_id"], "volume_no": c["volume_no"],
                "hander_count": c["hander_count"], "hander_summary": c["hander_summary"],
                "target_scope": c["scope"], "origin_library": c["origin_library"],
                "original_held": c["original_held"],
                "customer_confirmed": c["customer_confirmed"],
                "restore_fp": c["restore_fp"],
                "restored_via": item.get("method"),
                "readback_elapsed_ms": ev["restore_prepare"]["elapsed_ms"] if ev.get("restore_prepare") else None,
            })
        target_check = next((c for c in ev["checks"] if c["code"] == "target_real_trial"), {})
        install_check = next((c for c in ev["checks"] if c["code"] == "target_slot_installed"), {})
        return {
            "schema": "guijuan-cutover-slip/v1",
            "slip_id": slip_id,
            "title": "可切回收尾条（夜班归卷登记台签发）",
            "issued_at": now,
            "issuer": "夜班归卷登记台（本地运行，无网络外发）",
            "machine_id": ev["machine_id"],
            "strategy": ev["strategy"],
            "library_policy": ev["policy"],
            "active_slot_before": ev["active_slot_before"],
            "target_slot": ev["target_slot"],
            "target_package": {
                "evidence_tag": (probe_evidence or {}).get("_tag"),
                "codec_format_id": (probe_evidence or {}).get("codec_format_id"),
                "codec_format_name": (probe_evidence or {}).get("codec_format_name"),
                "trial_receipt": (target_check.get("evidence") or {}).get("receipt_id"),
                "install_evidence": install_check.get("evidence"),
                "observed_capabilities": (probe_evidence or {}).get("observed_capabilities"),
            },
            "committed_count": ev["committed_count"],
            "records": records,
            "checks": ev["checks"],
            "resource_usage": ev["resource_usage"],
            "restore_prepare": ev["restore_prepare"],
            "pending_not_accepted_disclosed": ev["pending_not_accepted"],
            "verdict": "ISSUE_SLIP_SWITCH_BACK",
            "authorization": "馆方政策闸门全部通过：目标读件机确能恢复全部获准归卷且旧号仍通；"
                             "值班员可据此把读件机切回目标备用位。",
            "operator_instruction": [
                "1. 凭本收尾条在终端执行切回（登记台将调用既有控制器 boot 到目标槽并留签名回执）；",
                "2. 切后立即执行真实读回，逐件核对事务号/册号/交出人人数身份/原借馆/责任/柜位；",
                "3. 若真实读回任何一件不符，立即切回现役槽并按 exceptions.jsonl 挂账，不得继续收件。",
            ],
        }


def render_slip_markdown(slip: dict[str, Any]) -> str:
    lines = [
        "# ✅ 可切回收尾条 " + slip["slip_id"],
        "",
        f"- 签发时间：{slip['issued_at']}　签发方：{slip['issuer']}",
        f"- 机器：{slip['machine_id']}　切回方向：{slip['active_slot_before']} 槽（第六代在役）"
        f" → {slip['target_slot']} 槽（第五代预备版）",
        f"- 回退办法：{slip['strategy']}",
        f"- 目标组件：{slip['target_package'].get('codec_format_name')} "
        f"（格式 {slip['target_package'].get('codec_format_id')}，"
        f"试启回执 {slip['target_package'].get('trial_receipt')}，"
        f"探针证据 {slip['target_package'].get('evidence_tag')}）",
        f"- 馆方最迟转位时刻：{slip['library_policy']['deadline_at']}",
        f"- 留盘额度：{slip['resource_usage']['resident_cells']} / "
        f"{slip['library_policy']['disk_quota_cells']} 盘格",
        f"- 获准归卷件数：**{slip['committed_count']}**（未受理件不计入，见末节）",
        "",
        "## 逐件恢复清单（真实读回指纹一致）",
        "",
        "| 事务号 | 册号 | 交出人(人数) | 责任/原借馆 | 原件 | 恢复路径 |",
        "|---|---|---|---|---|---|",
    ]
    for r in slip["records"]:
        resp = "外馆→%s" % r["origin_library"] if r["target_scope"] == "external_origin" else "馆内"
        lines.append(
            f"| {r['txn_id']} | {r['volume_no']} | {r['hander_summary']}（{r['hander_count']}）"
            f" | {resp} | {'在档' if r['original_held'] else '未取到'} | {r['restored_via']} |")
    lines += ["", "## 闸门检查", ""]
    for c in slip["checks"]:
        mark = "✅" if c["ok"] else ("⚠️非阻断" if not c.get("blocking") else "❌")
        lines.append(f"- {mark} [{c['code']}] {c['title']}：{c['detail']}")
    if slip.get("pending_not_accepted_disclosed"):
        lines += ["", "## 未受理（不在本次切回恢复集内，切换后不得在五代强行受理）"]
        for p in slip["pending_not_accepted_disclosed"]:
            lines.append(f"- {p['txn_id']} / 册号 {p['volume_no']}：{p['hander_count']} 位交出人，"
                         f"提交于 {p['submitted_at']}，仍在待受理队列。")
    lines += [
        "",
        "## 值班员操作",
        *[f"- {s}" for s in slip["operator_instruction"]],
        "",
        "> 本条只在全部阻断检查通过后生成；任何后续真实读回失败都以挂账为准，不追认成功。",
        "",
    ]
    return "\n".join(lines)
