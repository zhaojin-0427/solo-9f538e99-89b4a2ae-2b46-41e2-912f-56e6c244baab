"""64 MiB 校准表的块格式与确定性样表。

整张表由 ``TABLE_BLOCKS`` 个 ``BLOCK_SIZE``(4096) 字节的块组成，块号 ``b``
的逻辑偏移恒为 ``b * 4096``。每个块自带可识别头，便于 strace 之后做
“读回字节”定位：

偏移   长度  字段
0      8     magic = b"CALBLK01"
8      4     block_id (uint32 LE)
12     4     format_version (uint32 LE, 当前 1)
16     8     record_seq (uint64 LE；原始样表块为 0，更正块为提交方序号)
24     16    tag（ASCII，NUL 填充，例如 ORIGINAL / BAD-A / FIX-D）
40     4     body_crc32（对 [64, 4096) 的 CRC32）
44     20    保留零
64     4032  body：由 (block_id, record_seq, tag) 派生的 SHAKE-256 字节流

样表内容完全确定：任何人用同一版本代码重新生成，64 MiB 字节逐字节相同，
因此演练脚本可以在不接触服务端文件的情况下独立重建“应有字节”做比对。
"""
from __future__ import annotations

import hashlib
import struct
import zlib
from pathlib import Path
from typing import Iterator

from .config import BLOCK_SIZE, TABLE_BLOCKS

MAGIC = b"CALBLK01"
HEADER_SIZE = 64
TAG_LEN = 16
FORMAT_VERSION = 1

#: 原始样表块的统一标签
ORIGINAL_TAG = "ORIGINAL"


def _body(seed: bytes, length: int) -> bytes:
    """由种子派生确定性伪随机字节（SHAKE-256，C 实现，64 MiB 秒级生成）。"""
    return hashlib.shake_256(seed).digest(length)


def make_block(
    block_id: int,
    tag: str = ORIGINAL_TAG,
    seq: int = 0,
    block_size: int = BLOCK_SIZE,
    format_version: int = FORMAT_VERSION,
) -> bytes:
    """构造一个完整的 4 KiB 块。

    ``tag`` 超过 16 字符会被截断（多字节字符按 UTF-8 字节截断到 16）。
    """
    if not (0 <= block_id < TABLE_BLOCKS):
        raise ValueError(f"block_id out of range: {block_id}")
    if block_size < HEADER_SIZE:
        raise ValueError("block_size too small")
    tag_bytes = tag.encode("utf-8")[:TAG_LEN].ljust(TAG_LEN, b"\x00")
    body_len = block_size - HEADER_SIZE
    seed = (
        b"calib-block-v1|"
        + struct.pack("<I", block_id & 0xFFFFFFFF)
        + struct.pack("<Q", seq & 0xFFFFFFFFFFFFFFFF)
        + tag_bytes
    )
    body = _body(seed, body_len)
    crc = zlib.crc32(body) & 0xFFFFFFFF
    header = bytearray(HEADER_SIZE)
    header[0:8] = MAGIC
    struct.pack_into("<I", header, 8, block_id & 0xFFFFFFFF)
    struct.pack_into("<I", header, 12, format_version)
    struct.pack_into("<Q", header, 16, seq & 0xFFFFFFFFFFFFFFFF)
    header[24:40] = tag_bytes
    struct.pack_into("<I", header, 40, crc)
    # 44..63 保留为零
    return bytes(header) + body


def sample_block(block_id: int, block_size: int = BLOCK_SIZE) -> bytes:
    """原始 64 MiB 样表中第 ``block_id`` 块的标准字节。"""
    return make_block(block_id, ORIGINAL_TAG, 0, block_size)


def parse_block(buf: bytes) -> dict:
    """解析块头并校验 CRC。对任意 4 KiB 读回字节都安全。"""
    info: dict = {
        "magic_ok": False,
        "magic": None,
        "block_id": None,
        "format_version": None,
        "record_seq": None,
        "tag": None,
        "crc_stored": None,
        "crc_calc": None,
        "crc_ok": False,
        "length": len(buf),
    }
    if len(buf) < HEADER_SIZE:
        return info
    info["magic"] = buf[0:8]
    info["magic_ok"] = buf[0:8] == MAGIC
    block_id, version = struct.unpack_from("<II", buf, 8)
    (seq,) = struct.unpack_from("<Q", buf, 16)
    tag_raw = bytes(buf[24:40])
    info["block_id"] = block_id
    info["format_version"] = version
    info["record_seq"] = seq
    info["tag"] = tag_raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    (crc_stored,) = struct.unpack_from("<I", buf, 40)
    body = buf[HEADER_SIZE:]
    crc_calc = zlib.crc32(body) & 0xFFFFFFFF
    info["crc_stored"] = crc_stored
    info["crc_calc"] = crc_calc
    info["crc_ok"] = crc_stored == crc_calc
    return info


def iter_sample_blocks(
    blocks: int = TABLE_BLOCKS, block_size: int = BLOCK_SIZE
) -> Iterator[bytes]:
    for b in range(blocks):
        yield sample_block(b, block_size)


def write_sample_table(
    path: str | Path,
    blocks: int = TABLE_BLOCKS,
    block_size: int = BLOCK_SIZE,
) -> str:
    """把确定性 64 MiB 样表直接写入 ``path``（``wb`` 截断语义）。

    返回整表 SHA-256。调用方负责目录存在；为避免在同卷留下第二份 64 MiB，
    重置时也直接在原路径截断重写，而不是临时文件 + rename。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    total = 0
    with open(path, "wb") as f:
        for b in range(blocks):
            block = sample_block(b, block_size)
            f.write(block)
            digest.update(block)
            total += len(block)
        f.flush()
        import os

        os.fsync(f.fileno())
    if total != blocks * block_size:
        raise OSError(f"short write while building sample table: {total}")
    return digest.hexdigest()


def hash_sample_table(blocks: int = TABLE_BLOCKS, block_size: int = BLOCK_SIZE) -> str:
    """不落地重建整张样表并求 SHA-256（演练脚本独立比对用）。"""
    digest = hashlib.sha256()
    for block in iter_sample_blocks(blocks, block_size):
        digest.update(block)
    return digest.hexdigest()
