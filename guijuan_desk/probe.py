#!/usr/bin/env python3
"""归卷读件机的真实试启/启机探针（只依赖标准库）。

用法::

    python3 probe.py <slot_dir> --expect expect.json --mode trial \\
        --result evidence.json

``expect.json`` 形如::

    {"package_id": "gj-g5-full", "generation": 5,
     "codec_relpath": "codec/receipt_codec.py",
     "file_digests": {"codec/receipt_codec.py": "sha256:...", ...}}

探针做三件“真”事：

1. 逐文件重算槽内确切装件摘要，与获准清单比对，并核对文件集合（不多不少）；
2. 用 importlib 从槽内目录加载 ``codec/receipt_codec.py``（试启 = 真的把组件跑起来）；
3. 对每种凭件款式构造核心样例，调用该 codec 的 ``missing_styles/encode/decode``
   做真实往返，核对交出人人数/身份、原借馆、责任范围等语义不被改写。

任何异常都写入 ``--result`` 的 ``status=failed``，并以退出码 2 结束；
成功但款式不全时 ``status`` 仍是 ``success``（组件确实启动了），
款式缺口由 ``style_results`` 如实呈现，交给切回闸门裁决。
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 探针要加载“槽内确切装件”里的 codec；绝不能在装件目录留下 __pycache__，
# 否则会改变被核验的文件集合本身。
sys.dont_write_bytecode = True


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def load_codec(codec_path: Path):
    spec = importlib.util.spec_from_file_location("slot_receipt_codec_%d" % id(codec_path), codec_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("无法为 %s 建立模块规格" % codec_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # 语法错误/导入错误会在这里真实抛出
    return module


def _core(style: str) -> dict[str, Any]:
    base = {
        "txn_id": "TX-PROBE-" + style.upper(),
        "volume_no": "VOL-PROBE-" + style,
        "target_cabinet": "PROBE-CAB",
        "scope": "in_library",
        "origin_library": None,
        "original_held": True,
        "customer_confirmed": False,
        "note": "probe",
        "fingerprint": "fp-probe",
    }
    if style == "single":
        base["handers"] = [{"identity": "P-0001", "name": "探针甲", "role": "actual"}]
    elif style == "multi":
        base["handers"] = [
            {"identity": "P-0001", "name": "探针甲", "role": "co"},
            {"identity": "P-0002", "name": "探针乙", "role": "co"},
        ]
    elif style == "origin":
        base["handers"] = [{"identity": "P-0001", "name": "探针甲", "role": "actual"}]
        base["origin_library"] = "探针原借馆"
    elif style == "external":
        base["handers"] = [{"identity": "P-0001", "name": "探针甲", "role": "actual"}]
        base["origin_library"] = "探针原借馆"
        base["scope"] = "external_origin"
    elif style == "original_missing":
        base["handers"] = [{"identity": "P-0001", "name": "探针甲", "role": "actual"}]
        base["original_held"] = False
    elif style == "numbering":
        base.update({"txn_id": "TX-OLD-1998-007", "volume_no": "JG-OLD-1998-42"})
        base["handers"] = [{"identity": "P-0001", "name": "探针甲", "role": "actual"}]
    else:
        raise ValueError("未知探针款式: " + style)
    return base


STYLE_PROBES = ["single", "multi", "origin", "external", "original_missing", "numbering"]

# 探针款式名 -> 题面/模型中的凭件款式标识
STYLE_TO_CAPABILITY = {
    "single": "single_hander",
    "multi": "multi_hander",
    "origin": "origin_library",
    "external": "external_return",
    "original_missing": "signed_original",
    "numbering": "old_numbering",
}


def _semantic_equal(core: dict, back: dict) -> tuple[bool, str]:
    if back.get("txn_id") != core["txn_id"]:
        return False, "事务号往返改变"
    if back.get("volume_no") != core["volume_no"]:
        return False, "册号往返改变"
    bh = back.get("handers") or []
    ch = core["handers"]
    if len(bh) != len(ch):
        return False, "交出人数被改变: %d -> %d" % (len(ch), len(bh))
    for a, b in zip(ch, bh):
        if a["identity"] != b.get("identity") or a["name"] != b.get("name"):
            return False, "交出人身份/姓名被改写: %r vs %r" % (a, b)
    if back.get("target_cabinet") != core["target_cabinet"]:
        return False, "应入柜改变"
    if back.get("scope") != core["scope"]:
        return False, "归还责任范围被改写: %s -> %s" % (core.get("scope"), back.get("scope"))
    if (back.get("origin_library") or None) != (core.get("origin_library") or None):
        return False, "原借馆丢失/改写"
    if bool(back.get("original_held")) != bool(core.get("original_held")):
        return False, "签收原件状态改变"
    return True, "ok"


def run_probe(slot_dir: Path, expect: dict, mode: str) -> dict[str, Any]:
    started_perf = time.perf_counter()
    result: dict[str, Any] = {
        "schema": "guijuan-real-trial-probe/v1",
        "probe_mode": mode,
        "slot_dir": str(slot_dir),
        "package_id": expect.get("package_id"),
        "generation": expect.get("generation"),
        "started_at": now_iso(),
        "pid": __import__("os").getpid(),
        "python": sys.version.split()[0],
        "status": "success",
    }
    try:
        digests = expect.get("file_digests") or {}
        if not digests:
            raise RuntimeError("expect.file_digests 为空")
        actual_hashes: dict[str, str] = {}
        for rel, expected in digests.items():
            fp = slot_dir / rel
            if not fp.is_file():
                raise RuntimeError("槽内缺件: %s" % rel)
            got = sha256_file(fp)
            actual_hashes[rel] = got
            if got != expected:
                raise RuntimeError("摘要不符 %s: expected=%s actual=%s" % (rel, expected, got))
        on_disk = {
            str(p.relative_to(slot_dir)).replace("\\", "/")
            for p in slot_dir.rglob("*") if p.is_file()
        }
        listed = set(digests)
        if on_disk != listed:
            raise RuntimeError(
                "槽内文件集合与确切装件不一致; 缺少=%s 未获准额外=%s"
                % (sorted(listed - on_disk), sorted(on_disk - listed))
            )

        codec_rel = expect.get("codec_relpath", "codec/receipt_codec.py")
        codec_path = slot_dir / codec_rel
        codec = load_codec(codec_path)

        style_results: dict[str, Any] = {}
        for style in STYLE_PROBES:
            core = _core(style)
            try:
                missing = list(codec.missing_styles(core))
            except Exception as exc:  # noqa: BLE001 - 探针要如实记录组件异常
                style_results[style] = {
                    "supported": False, "roundtrip_ok": False,
                    "missing": ["codec_error"], "detail": "%s: %s" % (type(exc).__name__, exc),
                }
                continue
            entry: dict[str, Any] = {
                "supported": not missing, "missing": missing, "roundtrip_ok": False,
                "detail": "",
            }
            if not missing:
                try:
                    encoded = codec.encode(core)
                    decoded = codec.decode(encoded)
                    ok, why = _semantic_equal(core, decoded)
                    entry["roundtrip_ok"] = ok
                    entry["detail"] = why
                except Exception as exc:  # noqa: BLE001
                    entry["detail"] = "往返异常: %s: %s" % (type(exc).__name__, exc)
            else:
                entry["detail"] = "本代合法记录款式无法表达"
            style_results[style] = entry

        result.update({
            "codec_format_id": getattr(codec, "FORMAT_ID", None),
            "codec_format_name": getattr(codec, "FORMAT_NAME", None),
            "codec_package_version": getattr(codec, "PACKAGE_VERSION", None),
            "declared_capabilities": list(getattr(codec, "CAPABILITIES", [])),
            "component_hashes": actual_hashes,
            "style_results": style_results,
            "observed_capabilities": [
                STYLE_TO_CAPABILITY[style] for style, r in style_results.items()
                if r["supported"] and r["roundtrip_ok"]
            ],
        })
    except Exception as exc:  # noqa: BLE001 - 探针的失败本身就是要记录的真实试启结果
        result["status"] = "failed"
        result["error"] = "%s: %s" % (type(exc).__name__, exc)
        result["traceback_tail"] = traceback.format_exc(limit=4)
    result["finished_at"] = now_iso()
    result["elapsed_ms"] = round((time.perf_counter() - started_perf) * 1000, 3)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="归卷读件机真实试启探针")
    parser.add_argument("slot_dir", type=Path)
    parser.add_argument("--expect", type=Path, required=True)
    parser.add_argument("--mode", default="trial", choices=["trial", "boot"])
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args(argv)

    expect = json.loads(args.expect.read_text(encoding="utf-8"))
    result = run_probe(args.slot_dir.resolve(), expect, args.mode)
    args.result.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.result.with_name(args.result.name + ".tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(args.result)
    print(json.dumps({"status": result["status"], "result": str(args.result),
                      "elapsed_ms": result["elapsed_ms"]}, ensure_ascii=False))
    return 0 if result["status"] == "success" else 2


if __name__ == "__main__":
    raise SystemExit(main())
