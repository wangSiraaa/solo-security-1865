"""两种回退办法的持久化与切位准备实现。

- :class:`DualLedger`（办法一）：每次签收把**同一批已承诺归卷**写成两份账——
  第六代主账 ``accounts/primary_v6.json`` 与第五代直读副账
  ``accounts/fallback_v5.json``（用与 gj-g5-full 包同源的 v5 codec 编码），
  写后立即读回逐件比对；盘格不足在写之前由登记台拦截暂歇。切位时目标槽
  自己的 codec 直接读副账，无需逐册转制。
- :class:`OriginalVolume`（办法二）：签收只追加两代可核的原始凭件卷
  ``accounts/original_volume.jsonl``（连续 position + 前向哈希链），
  平时没有常驻副账；切位前用目标槽确切装件里的 codec 真实重组出
  ``accounts/reassembled_v5.json`` 并往返读回，重组耗时被实测并纳入时限闸门。

两条路线的签收前校验（册号/身份/事务去重、已承诺归卷约束、额度）在
``registry.RegistrationDesk`` 中同一份代码里完成。
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from museum_update.security import canonical_json

from .codec_loader import bundled_v5_full, bundled_v6
from .desk_store import GuijuanStore, json_size
from .errors import StyleNotExpressible
from .model import ReceiptCore, cells_for_bytes, restore_fingerprint_of


def pretty_bytes(obj: Any) -> int:
    return len((json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def compact_line_bytes(event: dict[str, Any]) -> int:
    return len((json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))


def _encode_with(codec, core: ReceiptCore) -> dict[str, Any]:
    d = core.to_dict()
    d["fingerprint"] = core.restore_fp()
    return codec.encode(d)


def _decode_restore_fp(codec, obj: dict[str, Any]) -> str:
    decoded = codec.decode(obj)
    return restore_fingerprint_of(decoded), decoded


def _style_missing(exc: Exception) -> list[str] | None:
    """各代 codec 是随包独立加载的，其 StyleNotExpressible 与本包 errors 类不同源；
    只要异常带 missing 列表且类名相符，就按款式缺口处理（绝不静默吞成普通错误）。"""
    if type(exc).__name__ == "StyleNotExpressible" and getattr(exc, "missing", None):
        return list(exc.missing)
    return None


@dataclass
class PrepareResult:
    strategy_key: str
    ok: bool
    method: str
    artifact: str | None
    elapsed_ms: float
    items: list[dict[str, Any]]
    chain_ok: bool | None = None
    chain_detail: str = ""
    plan: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_key": self.strategy_key, "ok": self.ok, "method": self.method,
            "artifact": self.artifact, "elapsed_ms": round(self.elapsed_ms, 3),
            "items": self.items, "chain_ok": self.chain_ok,
            "chain_detail": self.chain_detail, "plan": self.plan,
        }


class MigrationStrategy:
    key = "base"
    label = "基类"

    # 签收后常驻、且回退位依赖的账副本（用于盘格额度）
    resident_files: tuple[str, ...] = ()

    def projected_usage(self, cores_after: list[ReceiptCore]) -> dict[str, Any]:
        raise NotImplementedError

    def resident_usage(self, store: GuijuanStore) -> dict[str, Any]:
        raise NotImplementedError

    def commit(self, store: GuijuanStore, cores_after: list[ReceiptCore],
               new_core: ReceiptCore, now: str) -> dict[str, Any]:
        raise NotImplementedError

    def prepare(self, store: GuijuanStore, target_codec, now: str) -> PrepareResult:
        raise NotImplementedError

    def readback(self, store: GuijuanStore, target_codec) -> list[dict[str, Any]]:
        raise NotImplementedError


class DualLedger(MigrationStrategy):
    key = "dual"
    label = "办法一·双常驻账（签收即保证第六代主账与第五代直读副账一致）"
    resident_files = ("accounts/primary_v6.json", "accounts/fallback_v5.json")

    def _build_primary(self, cores: list[ReceiptCore]) -> dict[str, Any]:
        codec = bundled_v6()
        return {
            "schema": "guijuan-ledger-v6/v1",
            "format": codec.FORMAT_ID,
            "generation": 6,
            "record_count": len(cores),
            "records": [_encode_with(codec, c) for c in cores],
        }

    def _build_fallback(self, cores: list[ReceiptCore], codec=None) -> dict[str, Any]:
        codec = codec or bundled_v5_full()
        return {
            "schema": "guijuan-ledger-v5/v1",
            "format": codec.FORMAT_ID,
            "generation": 5,
            "writer_codec": getattr(codec, "FORMAT_ID", None),
            "record_count": len(cores),
            "records": [_encode_with(codec, c) for c in cores],
        }

    def projected_usage(self, cores_after: list[ReceiptCore]) -> dict[str, Any]:
        primary = self._build_primary(cores_after)
        fallback = self._build_fallback(cores_after)  # 多人件在此显式报错
        b1, b2 = pretty_bytes(primary), pretty_bytes(fallback)
        return {
            "strategy": self.key,
            "accounts": [
                {"name": "primary_v6.json", "label": "第六代主账", "bytes": b1,
                 "cells": cells_for_bytes(b1)},
                {"name": "fallback_v5.json", "label": "第五代直读副账", "bytes": b2,
                 "cells": cells_for_bytes(b2)},
            ],
            "resident_bytes": b1 + b2,
            "resident_cells": cells_for_bytes(b1) + cells_for_bytes(b2),
        }

    def resident_usage(self, store: GuijuanStore) -> dict[str, Any]:
        accounts = []
        total_bytes = 0
        total_cells = 0
        for rel, label in (("accounts/primary_v6.json", "第六代主账"),
                           ("accounts/fallback_v5.json", "第五代直读副账")):
            p = store.root / rel
            n = p.stat().st_size if p.is_file() else 0
            cells = cells_for_bytes(n) if n else 0
            total_bytes += n
            total_cells += cells
            accounts.append({"name": Path(rel).name, "label": label, "bytes": n, "cells": cells})
        cons = store.accounts / "consistency.json"
        cons_bytes = cons.stat().st_size if cons.is_file() else 0
        return {"strategy": self.key, "accounts": accounts,
                "consistency_bytes": cons_bytes,
                "resident_bytes": total_bytes, "resident_cells": total_cells}

    def commit(self, store: GuijuanStore, cores_after: list[ReceiptCore],
              new_core: ReceiptCore, now: str) -> dict[str, Any]:
        primary = self._build_primary(cores_after)
        fallback = self._build_fallback(cores_after)
        primary_path = store.accounts / "primary_v6.json"
        fallback_path = store.accounts / "fallback_v5.json"
        # 两份都由同一批已承诺核心序列化；先落盘再读回核对，任一不符则抛错，
        # 登记台不会追加签收事件（调用方据此中止，绝不可能“先发成功”）。
        store.write_json(primary_path, primary)
        store.write_json(fallback_path, fallback)

        read_back = store.read_json(fallback_path)
        v5 = bundled_v5_full()
        items = []
        for core, obj in zip(cores_after, read_back["records"]):
            rfp, _decoded = _decode_restore_fp(v5, obj)
            items.append({"txn_id": core.txn_id, "ok": rfp == core.restore_fp(),
                          "expected_fp": core.restore_fp(), "readback_fp": rfp})
        matched = all(i["ok"] for i in items) and read_back["record_count"] == len(cores_after)
        consistency = {
            "schema": "guijuan-dual-consistency/v1",
            "checked_at": now,
            "strategy": self.key,
            "record_count": len(cores_after),
            "primary_sha256": hashlib.sha256(primary_path.read_bytes()).hexdigest(),
            "fallback_sha256": hashlib.sha256(fallback_path.read_bytes()).hexdigest(),
            "semantic_fingerprint_matched": matched,
            "items": items,
        }
        store.write_json(store.accounts / "consistency.json", consistency)
        if not matched:
            raise RuntimeError("双账一致性读回失败：%s" % [i for i in items if not i["ok"]])
        return {"method": "dual_write_then_readback", "matched": True,
                "record_count": len(cores_after),
                "primary": str(primary_path.relative_to(store.state_dir)),
                "fallback": str(fallback_path.relative_to(store.state_dir)),
                "consistency": "guijuan/accounts/consistency.json",
                "cells": self.resident_usage(store)["resident_cells"]}

    def prepare(self, store: GuijuanStore, target_codec, now: str) -> PrepareResult:
        t0 = time.perf_counter()
        fb_path = store.accounts / "fallback_v5.json"
        if not fb_path.is_file():
            return PrepareResult(self.key, False, "direct_read_fallback", None,
                                 (time.perf_counter() - t0) * 1000,
                                 [{"ok": False, "reason": "副账不存在"}], )
        ledger = store.read_json(fb_path)
        cores = {c.txn_id: c for c in _cores_from_events(store)}
        items = []
        all_ok = True
        for obj in ledger.get("records", []):
            txn = obj.get("事务号") or obj.get("txn_id")
            core = cores.get(txn)
            try:
                rfp, decoded = _decode_restore_fp(target_codec, obj)
                expected = core.restore_fp() if core else None
                ok = expected is None or rfp == expected
                items.append({"txn_id": txn, "ok": ok,
                              "method": "target_codec_direct_read",
                              "target_format": getattr(target_codec, "FORMAT_ID", None),
                              "readback_fp": rfp, "expected_fp": expected})
                all_ok = all_ok and ok
            except Exception as exc:  # noqa: BLE001
                all_ok = False
                missing = _style_missing(exc)
                item = {"txn_id": txn, "ok": False,
                        "method": "target_codec_direct_read"}
                if missing is not None:
                    item.update(reason="style_not_expressible", missing=missing, error=str(exc))
                else:
                    item.update(reason="%s: %s" % (type(exc).__name__, exc))
                items.append(item)
        elapsed = (time.perf_counter() - t0) * 1000
        return PrepareResult(self.key, all_ok, "target_direct_read_v5_ledger",
                             "guijuan/accounts/fallback_v5.json", elapsed, items,
                             plan={"reorg_required_s": 0.0,
                                   "note": "办法一切位无需重组，目标槽直接读副账"})

    def readback(self, store: GuijuanStore, target_codec) -> list[dict[str, Any]]:
        ledger = store.read_json(store.accounts / "fallback_v5.json")
        out = []
        for obj in ledger["records"]:
            _rfp, decoded = _decode_restore_fp(target_codec, obj)
            out.append(decoded)
        return out


class OriginalVolume(MigrationStrategy):
    key = "original"
    label = "办法二·原始凭件卷（两代可核+连续位置哈希链，切位前确定性重组）"
    resident_files = ("accounts/original_volume.jsonl",)

    def _event_for(self, core: ReceiptCore, seq: int, prev_hash: str, now: str,
                   *, hash_value: str | None = None) -> dict[str, Any]:
        body = {
            "seq": seq, "position": seq, "at": now,
            "txn_id": core.txn_id, "core": core.to_dict(),
            "restore_fp": core.restore_fp(), "prev_hash": prev_hash,
        }
        event = dict(body)
        event["event_hash"] = hash_value or (
            "ev:" + hashlib.sha256(canonical_json(body)).hexdigest())
        return event

    def projected_usage(self, cores_after: list[ReceiptCore]) -> dict[str, Any]:
        events = [self._event_for(c, i + 1, "GENESIS" if i == 0 else "prev", "")
                  for i, c in enumerate(cores_after)]
        total = sum(compact_line_bytes(e) for e in events)
        return {
            "strategy": self.key,
            "accounts": [{"name": "original_volume.jsonl",
                          "label": "原始凭件卷（两代可核）", "bytes": total,
                          "cells": cells_for_bytes(total)}],
            "resident_bytes": total, "resident_cells": cells_for_bytes(total),
        }

    def resident_usage(self, store: GuijuanStore) -> dict[str, Any]:
        p = store.accounts / "original_volume.jsonl"
        n = p.stat().st_size if p.is_file() else 0
        scratch = store.accounts / "reassembled_v5.json"
        sn = scratch.stat().st_size if scratch.is_file() else 0
        return {"strategy": self.key,
                "accounts": [{"name": "original_volume.jsonl",
                              "label": "原始凭件卷（两代可核）", "bytes": n,
                              "cells": cells_for_bytes(n) if n else 0}],
                "transition_scratch": {"name": "reassembled_v5.json", "bytes": sn,
                                       "cells": cells_for_bytes(sn) if sn else 0},
                "resident_bytes": n, "resident_cells": cells_for_bytes(n) if n else 0}

    def chain_events(self, store: GuijuanStore) -> list[dict[str, Any]]:
        return store.read_jsonl(store.accounts / "original_volume.jsonl")

    def verify_chain(self, store: GuijuanStore) -> tuple[bool, str]:
        events = self.chain_events(store)
        prev = "GENESIS"
        for i, ev in enumerate(events, start=1):
            if ev.get("position") != i or ev.get("seq") != i:
                return False, "连续位置断裂于第 %d 行" % i
            if ev.get("prev_hash") != prev:
                return False, "哈希链前驱不符于第 %d 行" % i
            body = {k: v for k, v in ev.items() if k != "event_hash"}
            expect = "ev:" + hashlib.sha256(canonical_json(body)).hexdigest()
            if ev.get("event_hash") != expect:
                return False, "事件哈希不符于第 %d 行" % i
            prev = ev["event_hash"]
        return True, "连续位置 1..%d 哈希链完整" % len(events)

    def commit(self, store: GuijuanStore, cores_after: list[ReceiptCore],
               new_core: ReceiptCore, now: str) -> dict[str, Any]:
        events = self.chain_events(store)
        seq = len(events) + 1
        prev_hash = events[-1]["event_hash"] if events else "GENESIS"
        event = self._event_for(new_core, seq, prev_hash, now)
        store.append_jsonl(store.accounts / "original_volume.jsonl", event)
        chain_ok, detail = self.verify_chain(store)
        if not chain_ok:
            raise RuntimeError("原始凭件卷哈希链校验失败：" + detail)
        return {"method": "append_original_event_with_chain", "matched": True,
                "position": seq, "event_hash": event["event_hash"],
                "path": "guijuan/accounts/original_volume.jsonl",
                "chain": detail, "cells": self.resident_usage(store)["resident_cells"]}

    def benchmark_reorg(self, cores: list[ReceiptCore], target_codec, rounds: int = 40) -> dict[str, float]:
        """对真实 encode+decode 做基准，给出确定性重组耗时预算（毫秒）。"""
        sample = [_encode_with(target_codec, c) for c in cores]
        t0 = time.perf_counter()
        for _ in range(rounds):
            for core, obj in zip(cores, sample):
                encoded = target_codec.encode(core.to_dict() | {"fingerprint": core.restore_fp()})
                target_codec.decode(encoded)
        elapsed_s = time.perf_counter() - t0
        pass_ms = elapsed_s * 1000.0 / rounds
        per_record_us = pass_ms * 1000.0 / max(1, len(cores))
        required_s = pass_ms / 1000.0 * 3 + 0.01  # 3 倍安全系数 + 链校验/出条固定开销
        return {"rounds": rounds, "records_per_pass": len(cores),
                "measured_pass_ms": round(pass_ms, 4),
                "per_record_us": round(per_record_us, 3),
                "required_reorg_s": round(required_s, 4),
                "safety_factor": 3.0, "fixed_overhead_s": 0.01}

    def prepare(self, store: GuijuanStore, target_codec, now: str) -> PrepareResult:
        t0 = time.perf_counter()
        chain_ok, chain_detail = self.verify_chain(store)
        events = self.chain_events(store)
        records: list[dict[str, Any]] = []
        items: list[dict[str, Any]] = []
        all_ok = chain_ok
        cores: list[ReceiptCore] = []
        for ev in events:
            core = ReceiptCore.from_dict(ev["core"])
            cores.append(core)
            cd = core.to_dict()
            cd["fingerprint"] = core.restore_fp()
            try:
                missing = list(target_codec.missing_styles(cd))
                if missing:
                    raise StyleNotExpressible(getattr(target_codec, "FORMAT_ID", "?"), missing)
                obj = target_codec.encode(cd)
                decoded = target_codec.decode(obj)
                rfp = restore_fingerprint_of(decoded)
                ok = rfp == core.restore_fp()
                if not ok:
                    raise RuntimeError("重组往返指纹不一致")
                records.append(obj)
                items.append({"txn_id": core.txn_id, "ok": True, "position": ev["position"],
                              "method": "reassemble_from_original",
                              "target_format": getattr(target_codec, "FORMAT_ID", None),
                              "readback_fp": rfp})
            except Exception as exc:  # noqa: BLE001
                all_ok = False
                missing = _style_missing(exc)
                item = {"txn_id": core.txn_id, "ok": False, "position": ev["position"],
                        "method": "reassemble_from_original"}
                if missing is not None:
                    item.update(reason="style_not_expressible", missing=missing, error=str(exc))
                else:
                    item.update(reason="%s: %s" % (type(exc).__name__, exc))
                items.append(item)
        artifact = None
        if events:
            reassembled = {
                "schema": "guijuan-reassembled-ledger/v1",
                "source": "guijuan/accounts/original_volume.jsonl",
                "generated_at": now,
                "target_format": getattr(target_codec, "FORMAT_ID", None),
                "chain": chain_detail,
                "positions": [ev["position"] for ev in events],
                "record_count": len(records),
                "records": records,
            }
            path = store.accounts / "reassembled_v5.json"
            store.write_json(path, reassembled)
            artifact = "guijuan/accounts/reassembled_v5.json"
        elapsed = (time.perf_counter() - t0) * 1000
        plan = None
        if cores:
            try:
                plan = self.benchmark_reorg(cores, target_codec)
            except Exception as exc:  # noqa: BLE001 - 款式不可表达时基准本身也会失败
                plan = {"required_reorg_s": 1.0,
                        "benchmark_error": "%s: %s" % (type(exc).__name__, exc)}
        return PrepareResult(self.key, all_ok, "reassemble_target_format_from_original_volume",
                             artifact, elapsed, items, chain_ok=chain_ok,
                             chain_detail=chain_detail, plan=plan)

    def readback(self, store: GuijuanStore, target_codec) -> list[dict[str, Any]]:
        path = store.accounts / "reassembled_v5.json"
        ledger = store.read_json(path)
        out = []
        for obj in ledger["records"]:
            _rfp, decoded = _decode_restore_fp(target_codec, obj)
            out.append(decoded)
        return out


def _cores_from_events(store: GuijuanStore) -> list[ReceiptCore]:
    return [ReceiptCore.from_dict(e["core"]) for e in store.committed_events()]


STRATEGIES: dict[str, MigrationStrategy] = {
    "dual": DualLedger(),
    "original": OriginalVolume(),
}


def get_strategy(key: str) -> MigrationStrategy:
    if key not in STRATEGIES:
        raise KeyError("未知迁移办法: %s（可选 dual/original）" % key)
    return STRATEGIES[key]
