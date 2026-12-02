"""构建归卷读件机发布包（与 museum_update.verify_package 完全兼容）。

每个包都是标准 ``approval.json + manifest.json + files/`` 结构，
``files/codec/receipt_codec.py`` 是真正可执行的凭件款式组件，
其余 system/components 小文件模拟终端配套组件。构建幂等，可重复运行。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from museum_update.security import canonical_json, set_digest, sha256_bytes, sha256_file  # noqa: E402

SOURCES = Path(__file__).resolve().parent / "codec_sources"
DEFAULT_PACKAGES_DIR = ROOT / "guijuan_packages"

# variant -> (发布单号, 代次, 版本, 包名, codec 源文件名, 终端组件描述)
VARIANTS: dict[str, dict[str, Any]] = {
    "gj-g6-full": {
        "order_id": "ORD-GJ-G6-001", "generation": 6, "version": "6.2.0",
        "name": "第六代归卷读件机全款式组件", "codec_source": "v6_codec.py",
        "core": "Guijuan reader core, generation 6\nreceipt contract: guijuan-receipt-v6\n"
                "supports multi co-handers / origin library / external return\n",
    },
    "gj-g5-full": {
        "order_id": "ORD-GJ-G5-001", "generation": 5, "version": "5.4.1",
        "name": "第五代归卷读件机全款式组件（保外馆归还责任）", "codec_source": "v5_codec.py",
        "core": "Guijuan reader core, generation 5\nreceipt contract: guijuan-receipt-v5\n"
                "single actual hander + origin library + external return preserved\n",
    },
    "gj-g5-inlib": {
        "order_id": "ORD-GJ-G5-INLIB-001", "generation": 5, "version": "5.0.9-inlib",
        "name": "第五代馆内归卷专用组件（仅馆内责任）", "codec_source": "v5_inlib_codec.py",
        "core": "Guijuan reader core, generation 5 in-library build\n"
                "receipt contract: guijuan-receipt-v5-inlib\n"
                "write scope: in-library returns only; no origin-library field\n",
    },
    "gj-g5-broken": {
        "order_id": "ORD-GJ-G5-BROKEN-001", "generation": 5, "version": "5.4.1-broken",
        "name": "第五代试启损坏组件（codec 语法错误，摘要仍获准）",
        "codec_source": "broken_codec.py",
        "core": "Guijuan reader core, generation 5 (trial-broken codec payload)\n",
    },
}

_COMPONENT_FILES = [
    ("system/core.bin", "system", "core"),
    ("system/selftest.bin", "system", "selftest"),
    ("components/reader.pack", "companion", "reader"),
    ("components/archive-index.pack", "companion", "archive-index"),
    ("components/fonts.pack", "companion", "fonts"),
]


def _payload_files(variant: str, meta: dict[str, Any]) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for rel, _role, cname in _COMPONENT_FILES:
        if rel == "system/core.bin":
            data = meta["core"]
        elif rel == "system/selftest.bin":
            data = (
                "simulated self-test descriptor for %s %s\n"
                "checks=hash-tree,real-codec-probe,style-roundtrip\n"
                % (variant, meta["version"])
            )
        elif cname == "reader":
            data = "guijuan reader component for %s\n" % variant
        elif cname == "archive-index":
            data = "guijuan archive index component for %s\n" % variant
        else:
            data = "guijuan font component for %s\n" % variant
        files[rel] = data.encode("utf-8")
    codec_bytes = (SOURCES / meta["codec_source"]).read_bytes()
    files["codec/receipt_codec.py"] = codec_bytes
    return files


def build_package(base_dir: str | Path, variant: str) -> Path:
    if variant not in VARIANTS:
        raise KeyError("未知包变体: %s" % variant)
    meta = VARIANTS[variant]
    pkg_dir = Path(base_dir) / variant
    # 整包重建，避免上一次探针/导入在 files/ 里留下 __pycache__ 等未获准额外文件
    import shutil
    shutil.rmtree(pkg_dir, ignore_errors=True)
    payload = pkg_dir / "files"
    payload.mkdir(parents=True, exist_ok=True)

    files = _payload_files(variant, meta)
    for rel, data in files.items():
        target = payload / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    file_digests = {rel: sha256_bytes(data) for rel, data in files.items()}

    components = [
        {"name": cname, "path": rel, "role": role}
        for rel, role, cname in _COMPONENT_FILES
    ]
    components.append({
        "name": "receipt-codec",
        "path": "codec/receipt_codec.py",
        "role": "receipt-codec",
    })

    manifest = {
        "schema": "museum-update-manifest/v1",
        "order_id": meta["order_id"],
        "generation": meta["generation"],
        "package_version": meta["version"],
        "package_name": meta["name"],
        "payload_root": "files",
        "components": components,
        "files": file_digests,
    }
    manifest_path = pkg_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    component_set = [
        {"name": c["name"], "path": c["path"], "role": c["role"],
         "digest": file_digests[c["path"]]}
        for c in components
    ]
    approval = {
        "schema": "museum-update-approval/v1",
        "order_id": meta["order_id"],
        "generation": meta["generation"],
        "package_version": meta["version"],
        "manifest_digest": sha256_file(manifest_path),
        "file_digests": file_digests,
        "components": components,
        "component_set_digest": sha256_bytes(canonical_json(component_set)),
        "approved_set_digest": set_digest(file_digests),
        "note": "Fictional publisher approval for guijuan desk drill. "
                "Digests, not filenames alone, authorize bytes.",
    }
    (pkg_dir / "approval.json").write_text(
        json.dumps(approval, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return pkg_dir


def build_all(base_dir: str | Path = DEFAULT_PACKAGES_DIR) -> dict[str, Path]:
    base = Path(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    return {variant: build_package(base, variant) for variant in VARIANTS}


if __name__ == "__main__":
    built = build_all()
    for variant, path in built.items():
        print("built %-14s -> %s" % (variant, path))
