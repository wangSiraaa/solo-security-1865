"""在登记台进程内加载 codec 模块（副账编码、切回逐件核对、真实读回）。

与子进程探针使用同一个加载方式：按文件路径用 importlib 加载，
因此评估的就是“槽内确切装件”里的那份字节，而不是登记台自带的同名实现。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

# 同理：登记台进程内加载槽内/源目录 codec 时也不得写出 __pycache__ 污染装件。
sys.dont_write_bytecode = True

_CODEC_SOURCES = Path(__file__).resolve().parent / "codec_sources"


def load_codec_file(path: str | Path, *, tag: str = "codec") -> ModuleType:
    path = Path(path).resolve()
    spec = importlib.util.spec_from_file_location(f"guijuan_codec_{tag}_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载 codec: %s" % path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bundled_v6() -> ModuleType:
    return load_codec_file(_CODEC_SOURCES / "v6_codec.py", tag="bundled-v6")


def bundled_v5_full() -> ModuleType:
    """办法一副账的标准写入格式（与 gj-g5-full 包内字节同源）。"""
    return load_codec_file(_CODEC_SOURCES / "v5_codec.py", tag="bundled-v5-full")


def codec_sources_dir() -> Path:
    return _CODEC_SOURCES
