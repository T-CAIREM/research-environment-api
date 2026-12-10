"""Format checks for model-file export.

For each accepted extension a validator reads the object version being
exported with ranged reads and accounts for every byte of the file. Each byte
belongs to one of:

- structure the validator parsed and checked for its format (container
  directories, headers, tables, field tags, lengths, offsets, shapes, type
  codes, version members);
- numeric payload: tensor or array data of a declared numeric type whose
  extent matches its declared shape;
- text: every string the file carries (names, keys, metadata values, doc
  strings, code members, string tensors and arrays, token lists, assets);
- filler: alignment padding verified to hold only the format's filler bytes.

A file with bytes the validator cannot classify is refused. The rules that do
not depend on the format:

- all text in a file is charged to one per-file text budget
  (MODEL_EXPORT_TEXT_BUDGET_BYTES, per format), and all text values, in file
  order and one per line, are checked together for delimiter-separated rows;
  UTF-16 and UTF-32 text is decoded first and every line-end convention is a
  line end;
- numeric payload is checked for text: ASCII, UTF-8, UTF-16 or UTF-32
  printable text, the base64 or hex alphabet, or a long printable run is
  refused;
- pickles (.pkl, .joblib and the pickles inside PyTorch archives) and R data
  (.rds) are judged on what they hold: data tables anywhere, and top-level
  arrays and plain containers, are refused, and a pickle must reference a
  class from a recognised model library (MODEL_EXPORT_PICKLE_MODEL_MODULES).

Nothing is deserialised, imported, unpickled or executed: pickle streams are
walked opcode by opcode, zip archives are read from their central directory
and every member is matched against its local header, protobuf, FlatBuffer
and HDF5 files are walked structure by structure, and R serialisation is
walked item by item. Every walk is bounded (reads, bytes read, opcodes,
items, dimensions, decompressed output). In production the validators run in
a separate process with a memory limit and a wall-clock timeout
(export_runner.py). A check that cannot finish within its bounds refuses the
file as not_checkable.

These checks are a filter for mistakes and casual attempts. They do not
establish what a file contains. The record of every request, the retained
copy and the volume limits are the control.

Adding a format: write a ``Validator`` subclass (``name``, ``extensions``,
``check``) and add an instance to ``VALIDATORS``. Whether an extension is
accepted is configuration (MODEL_EXPORT_ALLOWED_EXTENSIONS).
"""

import bisect
import bz2
import json
import lzma
import os
import pickletools
import random
import re
import struct
import zlib
from dataclasses import dataclass, field
from typing import Callable, Optional

from research_environment_api.modules.sharing_management.exceptions import (
    ContentRefusedError,
    NotCheckableError,
    SignatureMismatchError,
)

HEAD_BYTES = 64 * 1024
CHUNK_BYTES = 1024 * 1024
MAX_ZIP_CENTRAL_DIRECTORY = 64 * 1024 * 1024
COALESCE_GAP = 64 * 1024
COALESCE_SPAN = 1024 * 1024

DEFAULT_MODEL_MODULES = (
    "sklearn",
    "xgboost",
    "lightgbm",
    "catboost",
    "torch",
    "tensorflow",
    "keras",
    "tf_keras",
    "statsmodels",
    "transformers",
    "sentence_transformers",
    "gensim",
    "prophet",
    "pmdarima",
    "imblearn",
    "lifelines",
    "sksurv",
    "hmmlearn",
)

# safetensors dtype -> bits per element. Extra entries (names not listed here):
# MODEL_EXPORT_SAFETENSORS_EXTRA_DTYPES="NAME:bits,...".
SAFETENSORS_DTYPE_BITS = {
    "BOOL": 8,
    "U8": 8,
    "I8": 8,
    "F8_E4M3": 8,
    "F8_E5M2": 8,
    "F8_E8M0": 8,
    "F8_E4M3FNUZ": 8,
    "F8_E5M2FNUZ": 8,
    "F4": 4,
    "F6_E2M3": 6,
    "F6_E3M2": 6,
    "U16": 16,
    "I16": 16,
    "F16": 16,
    "BF16": 16,
    "U32": 32,
    "I32": 32,
    "F32": 32,
    "U64": 64,
    "I64": 64,
    "F64": 64,
    "C64": 64,
}

# GGML tensor type -> (block size in elements, bytes per block). Extra entries
# (ids not listed here): MODEL_EXPORT_GGUF_EXTRA_TYPES="id:block:bytes,...".
GGML_TYPES = {
    0: (1, 4),
    1: (1, 2),
    2: (32, 18),
    3: (32, 20),
    6: (32, 22),
    7: (32, 24),
    8: (32, 34),
    9: (32, 36),
    10: (256, 84),
    11: (256, 110),
    12: (256, 144),
    13: (256, 176),
    14: (256, 210),
    15: (256, 292),
    16: (256, 66),
    17: (256, 74),
    18: (256, 98),
    19: (256, 50),
    20: (32, 18),
    21: (256, 110),
    22: (256, 82),
    23: (256, 136),
    24: (1, 1),
    25: (1, 2),
    26: (1, 4),
    27: (1, 8),
    28: (1, 8),
    29: (256, 56),
    30: (1, 2),
    34: (256, 54),
    35: (256, 66),
    39: (32, 17),
}

# Per-format text budgets in bytes: twice the most text found in any genuine
# file of the format in the test sets, rounded up to 16 KiB
# (MODEL_EXPORT_TEXT_BUDGETS overrides any of them; MODEL_EXPORT_TEXT_BUDGET_BYTES
# is the budget for formats not listed).
DEFAULT_TEXT_BUDGETS = (
    ("safetensors", 144 * 1024),
    ("gguf", 16 * 1024),
    ("onnx", 448 * 1024),
    ("tflite", 32 * 1024),
    ("hdf5", 304 * 1024),
    ("keras", 3 * 1024 * 1024),
    ("pytorch", 176 * 1024),
    ("pickle", 80 * 1024),
    ("joblib", 80 * 1024),
    ("rds", 80 * 1024),
)


class ContentCheck:
    """What the content checks did with the file (the record's
    ``content_check``). ``REFUSED`` only where they are enforced; ``FINDING``
    is an outcome that would have refused but did not (advisory);
    ``NOT_CHECKED`` is no check at all (off)."""

    PASSED = "passed"
    REFUSED = "refused"
    FINDING = "finding"
    NOT_CHECKED = "not_checked"


@dataclass(frozen=True)
class Limits:
    """Bounds for one validation."""

    scan_bytes: int = 8 * 1024 * 1024
    header_max_bytes: int = 4 * 1024 * 1024
    read_budget_bytes: int = 256 * 1024 * 1024
    max_reads: int = 20_000
    max_opcodes: int = 2_000_000
    max_memo_strings: int = 100_000
    max_items: int = 1_000_000
    max_tensors: int = 100_000
    max_dims: int = 16
    max_zip_entries: int = 100_000
    max_gguf_alignment: int = 1024 * 1024
    decompressed_max_bytes: int = 1024 * 1024 * 1024
    member_inflate_max_bytes: int = 256 * 1024 * 1024
    lz4_max_bytes: int = 32 * 1024 * 1024
    text_budget_bytes: int = 80 * 1024
    text_budgets: tuple = DEFAULT_TEXT_BUDGETS
    row_lines: int = 16
    window_bytes: int = 4096
    min_windows: int = 64
    max_windows: int = 1024
    window_interval_bytes: int = 256 * 1024
    read_all_payload_bytes: int = 4 * 1024 * 1024
    r_table_rows: int = 100
    model_modules: tuple = DEFAULT_MODEL_MODULES
    extra_safetensors_dtypes: tuple = ()
    extra_ggml_types: tuple = ()

    def text_budget(self, fmt: str) -> int:
        return dict(self.text_budgets).get(fmt, self.text_budget_bytes)


# Stable reasons sent with a refusal (REFUSAL_REASONS in exceptions.py).
KEEPS_TRAINING_DATA = "keeps_training_data"
DATA_NOT_MODEL = "data_not_model"
TOO_MUCH_TEXT = "too_much_text"
ROWS_OF_TEXT = "rows_of_text"
TEXT_IN_WEIGHTS = "text_in_weights"
NOT_A_MODEL_LAYOUT = "not_a_model_layout"
UNSUPPORTED_LAYOUT = "unsupported_layout"


def _mismatch(validator, detail: str) -> SignatureMismatchError:
    name = getattr(validator, "name", str(validator))
    return SignatureMismatchError(
        f"The file is not a valid {name} file.",
        detail=detail,
        reason=NOT_A_MODEL_LAYOUT,
    )


def _refuse(detail: str, reason: str) -> ContentRefusedError:
    return ContentRefusedError(detail=detail, reason=reason)


def _limit(detail: str) -> NotCheckableError:
    return NotCheckableError(detail=detail, reason=UNSUPPORTED_LAYOUT)


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------


class Truncated(Exception):
    """The data ended before the structure did."""


class ObjectReader:
    """Ranged reads of one object version. ``read_range`` is a callable
    ``(start, end_inclusive) -> bytes``; ``read_many`` (optional) takes a list
    of such ranges and returns their bytes, possibly fetched in parallel. The
    first ``HEAD_BYTES`` are cached. Reads beyond ``budget`` bytes or
    ``max_reads`` requests refuse the file as not_checkable."""

    def __init__(
        self,
        size: int,
        read_range: Callable[[int, int], bytes],
        budget: Optional[int] = None,
        read_many: Optional[Callable[[list], list]] = None,
        max_reads: Optional[int] = None,
    ):
        self.size = size
        self._read_range = read_range
        self._read_many = read_many
        self._head: Optional[bytes] = None
        self.budget = budget
        self.max_reads = max_reads
        self.bytes_read = 0
        self.reads = 0

    @classmethod
    def from_bytes(cls, data: bytes, budget: Optional[int] = None) -> "ObjectReader":
        reader = cls(len(data), lambda start, end: data[start : end + 1], budget)
        reader.memory = data
        return reader

    def head(self) -> bytes:
        if self._head is None:
            self._head = self._fetch(0, min(self.size, HEAD_BYTES))
        return self._head

    def read(self, start: int, length: int) -> bytes:
        if start < 0 or length <= 0 or start >= self.size:
            return b""
        length = min(length, self.size - start)
        if start + length <= HEAD_BYTES:
            return self.head()[start : start + length]
        return self._fetch(start, length)

    def read_exact(self, start: int, length: int) -> bytes:
        data = self.read(start, length)
        if len(data) != length:
            raise Truncated
        return data

    def read_many(self, ranges: list) -> list:
        """Bytes of each (start, length) range, in order."""
        wanted = []
        for start, length in ranges:
            length = max(0, min(length, self.size - start))
            wanted.append((start, length))
        todo = sorted(
            {(s, n) for s, n in wanted if n > 0 and not (s + n <= HEAD_BYTES)}
        )
        self._account(sum(n for _, n in todo), len(todo))
        fetched = {}
        if todo:
            if self._read_many is not None and len(todo) > 1:
                results = self._read_many([(s, s + n - 1) for s, n in todo])
            else:
                results = [self._read_range(s, s + n - 1) for s, n in todo]
            fetched = dict(zip(todo, results))
        out = []
        for s, n in wanted:
            if n <= 0:
                out.append(b"")
            elif s + n <= HEAD_BYTES:
                out.append(self.head()[s : s + n])
            else:
                out.append(fetched[(s, n)])
        return out

    def _account(self, length: int, count: int):
        if self.budget is not None and self.bytes_read + length > self.budget:
            raise _limit("read budget exceeded")
        if self.max_reads is not None and self.reads + count > self.max_reads:
            raise _limit("too many reads")
        self.bytes_read += length
        self.reads += count

    def _fetch(self, start: int, length: int) -> bytes:
        if length <= 0:
            return b""
        self._account(length, 1)
        return self._read_range(start, start + length - 1)


class SliceReader(ObjectReader):
    """An ObjectReader over [start, end) of another reader; reads are charged
    to the base reader. ``base`` and ``offset`` map positions back to it."""

    def __init__(self, base: ObjectReader, start: int, end: int):
        super().__init__(end - start, lambda s, e: base.read(start + s, e - s + 1))
        self.base = base
        self.offset = start
        self._read_many = lambda ranges: base.read_many(
            [(start + s, e - s + 1) for s, e in ranges]
        )

    def _account(self, length: int, count: int):
        pass


class BlockReader(ObjectReader):
    """An ObjectReader that serves reads from cached aligned blocks of another
    reader, for formats read by many small scattered reads."""

    BLOCK = 256 * 1024
    KEEP = 64

    def __init__(self, base: ObjectReader):
        super().__init__(base.size, None)
        self.base = base
        self._blocks: dict = {}
        self._order: list = []

    def head(self) -> bytes:
        return self.read(0, min(self.size, HEAD_BYTES))

    def _block(self, index: int) -> bytes:
        block = self._blocks.get(index)
        if block is None:
            block = self.base.read(index * self.BLOCK, self.BLOCK)
            self._blocks[index] = block
            self._order.append(index)
            if len(self._order) > self.KEEP:
                self._blocks.pop(self._order.pop(0), None)
        return block

    def read(self, start: int, length: int) -> bytes:
        if start < 0 or length <= 0 or start >= self.size:
            return b""
        length = min(length, self.size - start)
        if length > 4 * self.BLOCK:
            return self.base.read(start, length)
        out = bytearray()
        pos = start
        while pos < start + length:
            index, offset = divmod(pos, self.BLOCK)
            piece = self._block(index)[offset : offset + start + length - pos]
            if not piece:
                break
            out += piece
            pos += len(piece)
        return bytes(out)

    def read_many(self, ranges: list) -> list:
        return self.base.read_many(ranges)


def absolute(reader: ObjectReader, start: int):
    """(top-level reader, offset) for a position in a reader or slice."""
    while isinstance(reader, SliceReader):
        start += reader.offset
        reader = reader.base
    return reader, start


class Stream:
    """Sequential reads over a byte source with skips that do not read."""

    MIN_CHUNK = 64 * 1024
    MAX_CHUNK = 4 * 1024 * 1024

    def __init__(self, reader: ObjectReader, start: int = 0, end: Optional[int] = None):
        self.reader = reader
        self.pos = start
        self.end = reader.size if end is None else end
        self._buf = b""
        self._buf_start = start
        self._chunk = self.MIN_CHUNK

    def remaining(self) -> int:
        return self.end - self.pos

    def read(self, n: int) -> bytes:
        if n < 0 or self.pos + n > self.end:
            raise Truncated
        offset = self.pos - self._buf_start
        if offset < 0 or offset + n > len(self._buf):
            # Read ahead further while reads continue where the buffer ends.
            if 0 <= offset <= len(self._buf):
                self._chunk = min(self._chunk * 2, self.MAX_CHUNK)
            else:
                self._chunk = self.MIN_CHUNK
            want = max(n, self._chunk)
            self._buf = self.reader.read(self.pos, min(want, self.end - self.pos))
            self._buf_start = self.pos
            offset = 0
        data = self._buf[offset : offset + n]
        if len(data) != n:
            raise Truncated
        self.pos += n
        return data

    def skip(self, n: int):
        if n < 0 or self.pos + n > self.end:
            raise Truncated
        self.pos += n

    def readline(self, cap: int = 4096) -> bytes:
        line = b""
        while True:
            ch = self.read(1)
            line += ch
            if ch == b"\n":
                return line
            if len(line) > cap:
                raise Truncated

    def at_end(self) -> bool:
        return self.pos == self.end


# --------------------------------------------------------------------------
# Decompression (zlib, gzip, raw deflate, bzip2, xz/lzma, LZ4 frames)
# --------------------------------------------------------------------------


class Lz4FrameDecompressor:
    """LZ4 frame format decoder (pure Python), with the bz2/lzma decompressor
    interface: decompress(data, max_length), eof, needs_input, unused_data.
    Every literal run and match is checked against the block's declared
    maximum size before any output is produced."""

    MAGIC = b"\x04\x22\x4d\x18"
    BLOCK_SIZES = {4: 64 * 1024, 5: 256 * 1024, 6: 1024 * 1024, 7: 4 * 1024 * 1024}
    PENDING = 4 * 1024 * 1024

    def __init__(self):
        self._in = bytearray()
        self._pending = bytearray()
        self._window = b""
        self._header = None
        self.eof = False
        self.needs_input = True
        self.unused_data = b""

    def _parse_header(self) -> bool:
        if len(self._in) < 7:
            return False
        if bytes(self._in[:4]) != self.MAGIC:
            raise OSError("not an LZ4 frame")
        flg, bd = self._in[4], self._in[5]
        if flg >> 6 != 1 or flg & 0x02 or flg & 0x01:
            raise OSError("unsupported LZ4 frame flags")
        size = 7 + (8 if flg & 0x08 else 0)
        if len(self._in) < size:
            return False
        block_max = self.BLOCK_SIZES.get((bd >> 4) & 0x07)
        if block_max is None or bd & 0x8F:
            raise OSError("bad LZ4 block size")
        self._header = {
            "independent": bool(flg & 0x20),
            "block_checksum": bool(flg & 0x10),
            "content_checksum": bool(flg & 0x04),
            "block_max": block_max,
        }
        del self._in[:size]
        return True

    @staticmethod
    def _decode_block(src: bytes, history: bytes, limit: int) -> bytes:
        out = bytearray(history)
        base = len(out)
        i, n = 0, len(src)
        while i < n:
            token = src[i]
            i += 1
            literals = token >> 4
            if literals == 15:
                while True:
                    b = src[i]
                    i += 1
                    literals += b
                    if b != 255:
                        break
            if len(out) - base + literals > limit or i + literals > n:
                raise OSError("LZ4 literals run past the block")
            out += src[i : i + literals]
            i += literals
            if i >= n:
                break
            offset = src[i] | (src[i + 1] << 8)
            i += 2
            if offset == 0 or offset > len(out):
                raise OSError("bad LZ4 match offset")
            length = token & 15
            if length == 15:
                while True:
                    b = src[i]
                    i += 1
                    length += b
                    if b != 255:
                        break
                    if length > limit:
                        raise OSError("LZ4 match larger than the block")
            length += 4
            if len(out) - base + length > limit:
                raise OSError("LZ4 match larger than the block")
            start = len(out) - offset
            if offset >= length:
                out += out[start : start + length]
            else:
                chunk = bytes(out[start:])
                out += (chunk * (length // offset + 1))[:length]
        return bytes(out[base:])

    def _step(self) -> bool:
        if self._header is None:
            return self._parse_header()
        if len(self._in) < 4:
            return False
        (size,) = struct.unpack("<I", self._in[:4])
        if size == 0:
            tail = 4 + (4 if self._header["content_checksum"] else 0)
            if len(self._in) < tail:
                return False
            self.eof = True
            self.unused_data = bytes(self._in[tail:])
            self._in.clear()
            return False
        raw = bool(size & 0x80000000)
        size &= 0x7FFFFFFF
        if size > self._header["block_max"]:
            raise OSError("LZ4 block too large")
        total = 4 + size + (4 if self._header["block_checksum"] else 0)
        if len(self._in) < total:
            return False
        block = bytes(self._in[4 : 4 + size])
        del self._in[:total]
        if raw:
            data = block
        else:
            history = b"" if self._header["independent"] else self._window
            data = self._decode_block(block, history, self._header["block_max"])
        self._pending += data
        self._window = (self._window + data)[-65536:]
        return True

    def _can_step(self) -> bool:
        if self.eof:
            return False
        if self._header is None:
            return len(self._in) >= 7
        if len(self._in) < 4:
            return False
        (size,) = struct.unpack("<I", self._in[:4])
        if size == 0:
            return len(self._in) >= 4 + (4 if self._header["content_checksum"] else 0)
        size &= 0x7FFFFFFF
        return len(self._in) >= 4 + size + (4 if self._header["block_checksum"] else 0)

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if self.eof:
            self.unused_data += data
            return b""
        self._in += data
        while not self.eof and len(self._pending) < self.PENDING and self._step():
            pass
        if max_length < 0:
            out, self._pending = bytes(self._pending), bytearray()
        else:
            out = bytes(self._pending[:max_length])
            del self._pending[:max_length]
        self.needs_input = not self._pending and not self.eof and not self._can_step()
        return out


def _decompressor(kind: str):
    if kind == "zlib":
        return zlib.decompressobj()
    if kind == "gzip":
        return zlib.decompressobj(16 + zlib.MAX_WBITS)
    if kind == "deflate":
        return zlib.decompressobj(-zlib.MAX_WBITS)
    if kind == "bz2":
        return bz2.BZ2Decompressor()
    if kind in ("xz", "lzma"):
        return lzma.LZMADecompressor()
    if kind == "lz4":
        return Lz4FrameDecompressor()
    raise ValueError(kind)


DECOMPRESSION_ERRORS = (zlib.error, lzma.LZMAError, OSError, EOFError, IndexError)


def compression_of(head: bytes) -> Optional[str]:
    if head.startswith(b"\x1f\x8b"):
        return "gzip"
    if head.startswith(b"BZh"):
        return "bz2"
    if head.startswith(b"\xfd7zXZ\x00"):
        return "xz"
    if head.startswith(b"\x04\x22\x4d\x18"):
        return "lz4"
    if len(head) >= 2 and head[0] == 0x78 and (head[0] * 256 + head[1]) % 31 == 0:
        return "zlib"
    if len(head) >= 13 and head[0] == 0x5D and head[1:3] == b"\x00\x00":
        return "lzma"
    return None


class DecompressedStream:
    """Sequential reads of a compressed byte range's decompressed bytes, at
    most ``limit`` bytes of output in total and ``STEP`` per decompressor
    call. Exceeding the limit raises Truncated. ``crc`` (optional) is the
    running CRC-32 of the output."""

    STEP = 4 * 1024 * 1024

    def __init__(self, reader, kind, limit, crc: bool = False):
        self.source = Stream(reader)
        self.kind = kind
        self.limit = limit
        self.produced = 0
        self.pos = 0
        self._buf = b""
        self._off = 0
        self._decompressor = _decompressor(kind)
        self._input = b""
        self._done = False
        self.crc = 0 if crc else None

    def _available(self) -> int:
        return len(self._buf) - self._off

    def _more_input(self) -> bytes:
        if self._input:
            data, self._input = self._input, b""
            return data
        d = self._decompressor
        if self.kind not in ("zlib", "gzip", "deflate") and not getattr(
            d, "needs_input", True
        ):
            return b""
        want = min(CHUNK_BYTES, self.source.remaining())
        return self.source.read(want) if want > 0 else b""

    def _fill(self, n: int):
        if self._off and self._available() < n:
            self._buf, self._off = self._buf[self._off :], 0
        while self._available() < n and not self._done:
            room = self.limit - self.produced
            if room <= 0:
                raise Truncated
            data = self._more_input()
            d = self._decompressor
            if (
                not data
                and self.source.remaining() == 0
                and getattr(d, "needs_input", True)
                and not getattr(d, "unconsumed_tail", b"")
            ):
                if not d.eof:
                    raise Truncated
                self._done = True
                break
            out = d.decompress(data, min(room, self.STEP))
            if self.kind in ("zlib", "gzip", "deflate"):
                self._input = d.unconsumed_tail
            self.produced += len(out)
            if self.crc is not None:
                self.crc = zlib.crc32(out, self.crc)
            self._buf += out
            if d.eof:
                self._done = True

    def read(self, n: int) -> bytes:
        if n < 0:
            raise Truncated
        self._fill(n)
        if self._available() < n:
            raise Truncated
        data = self._buf[self._off : self._off + n]
        self._off += n
        self.pos += n
        return data

    def read_upto(self, n: int) -> bytes:
        try:
            self._fill(n)
        except Truncated:
            pass
        data = self._buf[self._off : self._off + n]
        self._off += len(data)
        self.pos += len(data)
        return data

    def skip(self, n: int):
        while n > 0:
            step = min(n, CHUNK_BYTES)
            self.read(step)
            n -= step

    def readline(self, cap: int = 4096) -> bytes:
        line = b""
        while True:
            ch = self.read(1)
            line += ch
            if ch == b"\n":
                return line
            if len(line) > cap:
                raise Truncated

    def at_end(self) -> bool:
        """True when the output is exhausted, the compressed stream ended and
        every input byte was consumed by it."""
        try:
            self._fill(1)
        except Truncated:
            return False
        d = self._decompressor
        return (
            not self._available()
            and d.eof
            and not getattr(d, "unused_data", b"")
            and not getattr(d, "unconsumed_tail", b"")
            and not self._input
            and self.source.remaining() == 0
        )

    def read_all(self) -> bytes:
        """The whole remaining output (bounded by ``limit``)."""
        chunks = []
        while True:
            piece = self.read_upto(CHUNK_BYTES)
            if not piece:
                break
            chunks.append(piece)
        if not self.at_end():
            raise Truncated
        return b"".join(chunks)


# --------------------------------------------------------------------------
# Text: decoding, rows of values, text in payload
# --------------------------------------------------------------------------

_PRINTABLE = bytes(range(0x20, 0x7F)) + b"\t\n\r\x0b\x0c"
_PRINTABLE_TABLE = bytes(1 if b in _PRINTABLE else 0 for b in range(256))
_UTF8_MULTI = re.compile(
    rb"[\xc2-\xdf][\x80-\xbf]|[\xe0-\xef][\x80-\xbf]{2}|[\xf0-\xf4][\x80-\xbf]{3}"
)
_PRINTABLE_RUN = re.compile(rb"[\t\n\r\x0b\x0c\x20-\x7e]{64,}")
_LINE_ENDS = re.compile("\r\n|[\r\x0b\x0c\x1c\x1d\x1e\x85  ]")
_DELIMITERS = (",", "\t", ";", "|")
MIN_WINDOW = 64


def decode_text(data: bytes) -> str:
    """Text of a byte string: UTF-32 and UTF-16 (by byte-order mark or by
    the pattern of zero bytes) are decoded as such, anything else as UTF-8."""
    if not data:
        return ""
    for bom, codec in (
        (b"\xff\xfe\x00\x00", "utf-32-le"),
        (b"\x00\x00\xfe\xff", "utf-32-be"),
        (b"\xff\xfe", "utf-16-le"),
        (b"\xfe\xff", "utf-16-be"),
    ):
        if data.startswith(bom):
            return data[len(bom) :].decode(codec, "replace")
    if len(data) >= 8:
        zeros = [data[i::4].count(0) for i in range(4)]
        quarter = len(data) / 4
        if zeros[1] >= 0.9 * quarter and zeros[2] >= 0.9 * quarter:
            codec = "utf-32-le" if zeros[3] >= 0.9 * quarter else None
            if codec:
                return data[: len(data) // 4 * 4].decode(codec, "replace")
        if (
            zeros[0] >= 0.9 * quarter
            and zeros[1] >= 0.9 * quarter
            and zeros[2] >= 0.9 * quarter
        ):
            return data[: len(data) // 4 * 4].decode("utf-32-be", "replace")
        odd, even = data[1::2].count(0), data[0::2].count(0)
        half = len(data) / 2
        if odd >= 0.9 * half and even < 0.5 * half:
            return data[: len(data) // 2 * 2].decode("utf-16-le", "replace")
        if even >= 0.9 * half and odd < 0.5 * half:
            return data[: len(data) // 2 * 2].decode("utf-16-be", "replace")
    return data.decode("utf-8", "replace")


def normalise_lines(text: str) -> str:
    return _LINE_ENDS.sub("\n", text)


_NUMERIC_FIELD = re.compile(r"^[-+]?[$€£]?\d[\d.,:/\-]*[%]?$")
_CODE_MARKS = ("=", "(", "[", "{")
_KEY_PREFIX = re.compile(r"^[A-Za-z_][\w.\-]*\s*[=:]\s*")


def row_signature_counts(text: str) -> dict:
    """For each (delimiter, count) pair, the number of lines of ``text`` that
    look like rows of values with exactly that many of that delimiter: two
    fields are numbers or dates, or one is and the others are short; and
    the line is not code or a literal (no "=", "(", "[" or "{" once a
    leading "key=" or "key:" is set aside). A trailing delimiter is not
    counted."""
    counts: dict = {}
    for line in normalise_lines(text).split("\n"):
        line = line.strip().rstrip(",;")
        key = _KEY_PREFIX.match(line)
        if key:
            line = line[key.end() :]
        if not line or any(mark in line for mark in _CODE_MARKS):
            continue
        for delimiter in _DELIMITERS:
            c = line.count(delimiter)
            if not c:
                continue
            fields = [f.strip().strip('"') for f in line.split(delimiter)]
            numeric = sum(1 for f in fields if _NUMERIC_FIELD.match(f))
            short = all(len(f) <= 32 for f in fields if not _NUMERIC_FIELD.match(f))
            if numeric >= 2 or numeric and short:
                key = (delimiter, c)
                counts[key] = counts.get(key, 0) + 1
    return counts


def has_rows(text: str, row_lines: int) -> bool:
    """Delimiter-separated rows: at least ``row_lines`` lines with the same
    number of the same delimiter."""
    counts = row_signature_counts(text)
    return bool(counts) and max(counts.values()) >= row_lines


def _unit_text_fraction(window: bytes, width: int, big: bool) -> float:
    units = len(window) // width
    if units == 0:
        return 0.0
    hits = 0
    for i in range(units):
        unit = window[i * width : (i + 1) * width]
        if big:
            unit = unit[::-1]
        if unit[1:] == b"\x00" * (width - 1) and _PRINTABLE_TABLE[unit[0]]:
            hits += 1
    return hits / units


_SEPARATORS = b" \t\n\r\x0b\x0c,;|"
_SEPARATOR_TABLE = bytes(1 if b in _SEPARATORS else 0 for b in range(256))
_BASE64_TABLE = bytes(
    1 if chr(b).isalnum() and b < 128 or b in b"+/=-_\r\n" else 0 for b in range(256)
)
_HEX_TABLE = bytes(1 if b in b"0123456789abcdefABCDEF\r\n" else 0 for b in range(256))
_SEPARATOR_RUN = re.compile(rb"([ \t\n\r,;|]).*\1.*\1", re.S)


def is_text_like(window: bytes) -> bool:
    """A payload window that reads as text: mostly printable ASCII or UTF-8
    with separators (spaces, line ends, commas, semicolons, tabs, bars),
    the base64 or hex alphabet, mostly printable UTF-16 or UTF-32 code
    units, or a long printable run of varied bytes with repeated
    separators."""
    n = len(window)
    if n < MIN_WINDOW:
        return False
    printable = sum(window.translate(_PRINTABLE_TABLE))
    multi = sum(len(m) for m in _UTF8_MULTI.findall(window))
    separators = sum(window.translate(_SEPARATOR_TABLE))
    if printable + multi >= 0.85 * n and separators >= 0.08 * n:
        return True
    distinct = len(set(window))
    if sum(window.translate(_BASE64_TABLE)) >= 0.97 * n and distinct >= 16:
        return True
    if sum(window.translate(_HEX_TABLE)) >= 0.97 * n and distinct >= 10:
        return True
    for run in _PRINTABLE_RUN.findall(window):
        if len(set(run)) >= 8 and _SEPARATOR_RUN.search(run):
            return True
    zeros = window.count(0)
    if zeros >= 0.3 * n:
        sample = window[:1024]
        for width in (2, 4):
            for big in (False, True):
                if _unit_text_fraction(sample, width, big) >= 0.75:
                    return True
    return False


# --------------------------------------------------------------------------
# The ledger: one text budget, one row check and payload windows per file
# --------------------------------------------------------------------------


class Ledger:
    """Accounts for the text and numeric payload of one file.

    ``text`` charges a value to the file's text budget and keeps it for the
    row check, which runs over all values joined one per line; a value is
    charged once however often it appears. ``payload_range`` records
    numeric payload in a reader; ``payload_bytes`` checks payload held in
    memory; ``payload_in_stream`` checks payload passing through a stream.
    ``finish`` runs the row check and the payload checks."""

    def __init__(self, limits: Limits, fmt: str):
        self.limits = limits
        self.fmt = fmt
        self.budget = limits.text_budget(fmt)
        self.text_bytes = 0
        self.values: list = []
        self.seen: set = set()
        self.ranges: list = []
        self.rng = random.Random(int.from_bytes(os.urandom(16), "little"))
        self.windows_checked = 0
        self.payload_total = 0
        self.payload_checked = 0
        self.unchecked: list = []

    # -- text ---------------------------------------------------------------

    def reserve(self, n: int, what: str):
        if self.text_bytes + n > self.budget:
            raise _refuse(f"too much text in the file ({what})", TOO_MUCH_TEXT)

    def text(self, value, what: str):
        """Charge a text value; a value already charged adds nothing."""
        key = value if isinstance(value, (str, bytes)) else bytes(value)
        if key in self.seen:
            return
        if isinstance(key, str):
            raw_len = len(key.encode("utf-8", "surrogatepass"))
            decoded = key
        else:
            raw_len = len(key)
            decoded = decode_text(key)
        self.reserve(raw_len, what)
        self.text_bytes += raw_len
        self.seen.add(key)
        if decoded:
            self.values.append(decoded)

    name = text

    def code(self, value: bytes, what: str):
        """Program text: charged whole; its string literals join the row
        check (code lines themselves carry commas and parentheses)."""
        self.reserve(len(value), what)
        self.text_bytes += len(value)
        text = decode_text(value)
        for literal in re.findall(
            r"'((?:[^'\\\n]|\\.)*)'|\"((?:[^\"\\\n]|\\.)*)\"", text
        ):
            piece = literal[0] or literal[1]
            if piece:
                self.values.append(piece.replace("\\n", "\n").replace("\\r", "\n"))

    def note_unchecked(self, code: str, text: str):
        """A part of the file the checks did not read, for the reviewer: a
        stable code and its description."""
        if all(entry["code"] != code for entry in self.unchecked):
            self.unchecked.append({"code": code, "text": text})

    def summary(self) -> dict:
        """What the checks found and what they covered, for a reviewer."""
        counts = row_signature_counts("\n".join(self.values)) if self.values else {}
        checked = min(self.payload_checked, self.payload_total)
        unchecked = list(self.unchecked)
        if checked < self.payload_total:
            unchecked.insert(
                0,
                {
                    "code": "payload_partly_read",
                    "text": f"numeric payload read in part: {checked} of "
                    f"{self.payload_total} bytes",
                },
            )
        return {
            "text_bytes": self.text_bytes,
            "text_budget": self.budget,
            "row_lines_max": max(counts.values()) if counts else 0,
            "payload_windows": self.windows_checked,
            "payload_result": "no text found",
            "payload_bytes": self.payload_total,
            "payload_checked_bytes": checked,
            "fully_checked": not unchecked,
            "unchecked": unchecked,
        }

    def check_rows(self):
        if not self.values:
            return
        if has_rows("\n".join(self.values), self.limits.row_lines):
            raise _refuse("rows of values found in the text of the file", ROWS_OF_TEXT)

    # -- numeric payload ----------------------------------------------------

    def payload_range(self, reader: ObjectReader, start: int, end: int):
        if end > start:
            if getattr(reader, "memory", None) is not None:
                self.payload_bytes(reader.memory[start:end], "payload")
                return
            top, offset = absolute(reader, start)
            self.ranges.append((top, offset, offset + end - start))

    def _window_count(self, total: int) -> int:
        lim = self.limits
        count = max(lim.min_windows, total // lim.window_interval_bytes)
        return min(lim.max_windows, count)

    def _check_window(self, window: bytes, what: str):
        self.windows_checked += 1
        self.payload_checked += len(window)
        if is_text_like(window):
            raise _refuse(f"text found in the {what}", TEXT_IN_WEIGHTS)

    def payload_bytes(self, data: bytes, what: str, count: bool = True):
        """Check payload held in memory for text."""
        n = len(data)
        if count:
            self.payload_total += n
        size = self.limits.window_bytes
        if n <= self.limits.read_all_payload_bytes:
            before = self.payload_checked
            for start in range(0, n, size):
                piece = data[start : start + size]
                if len(piece) < size and start:
                    piece = data[max(0, n - size) :]
                self._check_window(piece, what)
            self.payload_checked = before + n
            return
        for _ in range(self._window_count(n)):
            start = self.rng.randrange(0, n - size + 1)
            self._check_window(data[start : start + size], what)

    def payload_in_stream(self, stream, n: int, what: str):
        """Consume ``n`` payload bytes of a stream, checking them for text."""
        if n <= 0:
            return
        reader = getattr(stream, "reader", None)
        if isinstance(stream, Stream) and reader is not None:
            if getattr(reader, "memory", None) is None:
                self.payload_range(reader, stream.pos, stream.pos + n)
                stream.skip(n)
                return
            start = stream.pos
            stream.skip(n)
            self.payload_bytes(reader.memory[start : start + n], what)
            return
        size = self.limits.window_bytes
        self.payload_total += n
        if n <= self.limits.read_all_payload_bytes:
            remaining = n
            while remaining > 0:
                piece = stream.read(min(size, remaining))
                remaining -= len(piece)
                self._check_window(piece, what)
            return
        count = max(1, min(self._window_count(n), n // size))
        starts = sorted(self.rng.sample(range(0, n - size + 1, size), count))
        pos = 0
        for start in starts:
            stream.skip(start - pos)
            self._check_window(stream.read(size), what)
            pos = start + size
        stream.skip(n - pos)

    def _check_ranges(self):
        by_reader: dict = {}
        for reader, start, end in self.ranges:
            by_reader.setdefault(id(reader), (reader, []))[1].append((start, end))
        size = self.limits.window_bytes
        for reader, ranges in by_reader.values():
            ranges.sort()
            merged = []
            for start, end in ranges:
                if merged and start <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], end))
                else:
                    merged.append((start, end))
            total = sum(e - s for s, e in merged)
            if total <= 0:
                continue
            self.payload_total += total
            if total <= self.limits.read_all_payload_bytes:
                pieces = [(s, e - s) for s, e in merged]
                spans, where = coalesce(pieces)
                blobs = reader.read_many(spans)
                data = b"".join(
                    blobs[m][off : off + length]
                    for (m, off), (_, length) in zip(where, pieces)
                )
                self.payload_bytes(data, "payload", count=False)
                continue
            prefix = [0]
            for s, e in merged:
                prefix.append(prefix[-1] + e - s)
            wanted = []
            for _ in range(self._window_count(total)):
                point = self.rng.randrange(0, max(1, total - size + 1))
                index = bisect.bisect_right(prefix, point) - 1
                s, e = merged[index]
                offset = s + point - prefix[index]
                pieces = [(offset, min(size, e - offset))]
                need = size - pieces[0][1]
                j = index + 1
                while need > 0 and j < len(merged):
                    s2, e2 = merged[j]
                    take = min(need, e2 - s2)
                    pieces.append((s2, take))
                    need -= take
                    j += 1
                wanted.append(pieces)
            flat = [p for pieces in wanted for p in pieces]
            blobs = reader.read_many(flat)
            k = 0
            for pieces in wanted:
                window = b"".join(blobs[k : k + len(pieces)])
                k += len(pieces)
                self._check_window(window, "payload")

    def finish(self):
        self.check_rows()
        self._check_ranges()


def coalesce(ranges: list) -> tuple:
    """Merge (start, length) ranges that lie close together. Returns the
    merged ranges and, for each input range, (merged index, offset)."""
    order = sorted(range(len(ranges)), key=lambda i: ranges[i][0])
    merged, where = [], [None] * len(ranges)
    for i in order:
        start, length = ranges[i]
        if merged:
            m_start, m_len = merged[-1]
            if start - (m_start + m_len) <= COALESCE_GAP and (
                start + length - m_start <= COALESCE_SPAN
            ):
                merged[-1] = (m_start, max(m_len, start + length - m_start))
                where[i] = (len(merged) - 1, start - m_start)
                continue
        merged.append((start, length))
        where[i] = (len(merged) - 1, 0)
    return merged, where


def check_filler(reader: ObjectReader, gaps: list, validator, allowed=(b"\x00",)):
    """Every (start, length) gap holds only the allowed filler bytes."""
    gaps = [(s, n) for s, n in gaps if n > 0]
    if not gaps:
        return
    if sum(n for _, n in gaps) > 64 * 1024 * 1024:
        raise _limit("too much padding to check")
    spans, where = coalesce(gaps)
    blobs = reader.read_many(spans)
    for (m, off), (_, n) in zip(where, gaps):
        piece = blobs[m][off : off + n]
        if len(piece) != n or not any(not piece.strip(f) for f in allowed):
            raise _mismatch(validator, "padding holds data")


# --------------------------------------------------------------------------
# Pickle walk (no unpickling)
# --------------------------------------------------------------------------

_LENGTH_FORMATS = {
    pickletools.TAKEN_FROM_ARGUMENT1: ("<B", 1),
    pickletools.TAKEN_FROM_ARGUMENT4: ("<i", 4),
    pickletools.TAKEN_FROM_ARGUMENT4U: ("<I", 4),
    pickletools.TAKEN_FROM_ARGUMENT8U: ("<Q", 8),
}
_STRING_OPS = {
    "SHORT_BINUNICODE",
    "BINUNICODE",
    "BINUNICODE8",
    "UNICODE",
    "SHORT_BINSTRING",
    "BINSTRING",
    "STRING",
}
_BYTES_OPS = {"SHORT_BINBYTES", "BINBYTES", "BINBYTES8", "BYTEARRAY8"}
_INT_OPS = {"BININT", "BININT1", "BININT2", "LONG1"}
_TUPLE_OPS = {"TUPLE", "TUPLE1", "TUPLE2", "TUPLE3", "EMPTY_TUPLE"}
_CONTAINER_OPS = {
    "EMPTY_DICT": "dict",
    "EMPTY_LIST": "list",
    "EMPTY_SET": "set",
    "DICT": "dict",
    "LIST": "list",
    "FROZENSET": "set",
}
_STATE_SYMBOLS = (("dict",), ("list",), ("set",), ("mark",))
_RETURNS_FIRST = {"APPENDS", "APPEND", "SETITEMS", "SETITEM", "ADDITEMS", "BUILD"}
_REFUSED_OPS = {"NEXT_BUFFER", "READONLY_BUFFER", "EXT1", "EXT2", "EXT4", "PERSID"}
_QUALIFIED = re.compile(r"^[A-Za-z_][\w.]*\.[A-Za-z_][\w.]*$")
_MAX_KEPT_STRING = 256
_MAX_TUPLE_KEPT = 8

TABLE_PREFIXES = (
    "pandas.",
    "polars.",
    "pyarrow.",
    "datatable.",
    "scipy.sparse.",
    "numpy.",
    "joblib.numpy_pickle.",
)
# Data-table classes refused wherever they appear in a pickle.
TABLE_ANYWHERE_PREFIXES = (
    "pandas.core.frame.",
    "pandas.core.series.",
    "pandas.core.internals.",
    "pandas.DataFrame",
    "pandas.Series",
    "polars.",
    "pyarrow.lib.Table",
    "pyarrow.lib.RecordBatch",
    "pyarrow.Table",
    "datatable.",
)
# Data containers from model libraries: never counted as a model, and refused
# as the top-level object.
DATA_CONTAINER_PREFIXES = (
    "sklearn.utils._bunch.",
    "sklearn.utils.Bunch",
    "sklearn.datasets.",
    "torch.utils.data.",
    "tensorflow.python.data.",
    "keras.src.utils.dataset_utils.",
)
JOBLIB_ARRAY = "joblib.numpy_pickle.NumpyArrayWrapper"
TORCH_TENSOR_REBUILD = "torch._utils._rebuild_tensor"
NUMPY_DTYPES = (
    "numpy.dtype",
    "numpy.core.multiarray.dtype",
    "numpy._core.multiarray.dtype",
)
NUMPY_FROMBUFFER = ("numpy.core.numeric._frombuffer", "numpy._core.numeric._frombuffer")
LIGHTGBM_BOOSTER = "lightgbm.basic.Booster"
# A bare 2-D tensor at the top level with at most this many columns and at
# least TABLE_ROWS rows, in a storage type other than the ones weights use
# (data tables convert to 64-bit floats and integers), has the shape of a table.
WEIGHT_STORAGES = {"FloatStorage", "HalfStorage", "BFloat16Storage"}
TABLE_COLUMNS = 16
TABLE_ROWS = 1000

# Element sizes of the storage classes PyTorch names in persistent ids.
TORCH_STORAGE_BYTES = {
    "FloatStorage": 4,
    "DoubleStorage": 8,
    "HalfStorage": 2,
    "BFloat16Storage": 2,
    "LongStorage": 8,
    "IntStorage": 4,
    "ShortStorage": 2,
    "CharStorage": 1,
    "ByteStorage": 1,
    "BoolStorage": 1,
    "ComplexFloatStorage": 8,
    "ComplexDoubleStorage": 16,
    "ComplexHalfStorage": 4,
    "QInt8Storage": 1,
    "QUInt8Storage": 1,
    "QInt32Storage": 4,
    "QUInt4x2Storage": 1,
    "QUInt2x4Storage": 1,
    "UntypedStorage": 1,
    "Float8_e4m3fnStorage": 1,
    "Float8_e5m2Storage": 1,
    "Float8_e4m3fnuzStorage": 1,
    "Float8_e5m2fnuzStorage": 1,
    "UInt16Storage": 2,
    "UInt32Storage": 4,
    "UInt64Storage": 8,
}


@dataclass
class PickleWalk:
    root_class: Optional[str] = None
    root_plain: bool = False
    model_global: Optional[str] = None
    table_global: Optional[str] = None
    root_tensor_shape: Optional[tuple] = None
    root_tensor_storage: Optional[str] = None
    bundled_table: Optional[tuple] = None
    complete: bool = False
    arrays: int = 0
    opcodes: int = 0
    globals_seen: int = 0
    storages: dict = field(default_factory=dict)
    short_strings: list = field(default_factory=list)


def _is_model_global(qualified: str, modules) -> bool:
    if qualified.startswith(DATA_CONTAINER_PREFIXES):
        return False
    return qualified.split(".", 1)[0] in modules


_WRAPPER_KEYS = {
    "shape",
    "dtype",
    "order",
    "subclass",
    "allow_mmap",
    "numpy_array_alignment_bytes",
}
_DESCR = re.compile(r"^[<>|=]?([a-zA-Z?])(\d*)(\[\w+\])?$")


def _itemsize(descr: str) -> Optional[int]:
    match = _DESCR.match(descr or "")
    if not match:
        return None
    kind, size = match.group(1), int(match.group(2) or 0)
    if kind == "?":
        return 1
    if kind in "biufcSaV":
        return size or None
    if kind == "U":
        return 4 * size if size else None
    if kind in "Mm":
        return 8
    return None


def _descr_kind(descr) -> Optional[str]:
    match = _DESCR.match(descr or "") if isinstance(descr, str) else None
    return match.group(1) if match else None


def _string_array_text(data: bytes, descr: str) -> str:
    """The values of a NumPy fixed-width string array, one per line."""
    kind = _descr_kind(descr)
    itemsize = _itemsize(descr) or 1
    items = [data[i : i + itemsize] for i in range(0, len(data), itemsize)]
    if kind == "U":
        order = "utf-32-be" if descr.startswith(">") else "utf-32-le"
        return "\n".join(i.decode(order, "replace").rstrip("\x00") for i in items)
    return "\n".join(i.rstrip(b"\x00").decode("utf-8", "replace") for i in items)


# LightGBM model text: keys whose values are numbers.
_LGB_NUMERIC_KEYS = {
    "num_class",
    "num_tree_per_iteration",
    "label_index",
    "max_feature_idx",
    "tree_sizes",
    "Tree",
    "num_leaves",
    "num_cat",
    "split_feature",
    "split_gain",
    "threshold",
    "decision_type",
    "left_child",
    "right_child",
    "leaf_value",
    "leaf_weight",
    "leaf_count",
    "internal_value",
    "internal_weight",
    "internal_count",
    "is_linear",
    "shrinkage",
    "cat_boundaries",
    "cat_threshold",
    "leaf_features",
    "leaf_coeff",
    "leaf_const",
    "monotone_constraints",
}
_LGB_NUMBERS = re.compile(
    r"^(?:[-+]?(?:\d+\.?\d*(?:[eE][-+]?\d+)?|\.\d+(?:[eE][-+]?\d+)?|inf|nan)"
    r"(?: (?=.)|$))*$"
)


def charge_lightgbm_text(ledger: "Ledger", text: str):
    """A LightGBM booster's model text: numeric lines are structure; every
    other line is text. A numeric key whose value is not numbers refuses."""
    for line in text.split("\n"):
        key, sep, value = line.partition("=")
        if sep and key in _LGB_NUMERIC_KEYS:
            if not _LGB_NUMBERS.match(value):
                raise _refuse("LightGBM model text does not parse", NOT_A_MODEL_LAYOUT)
            continue
        if line:
            ledger.text(line, "model text")


class _Pending:
    """Bytes whose type is decided by an opcode that follows them."""

    def __init__(self, data: Optional[bytes], length: int, location=None):
        self.data = data
        self.length = length
        self.location = location


def walk_pickle(
    stream, limits: Limits, ledger: "Ledger", joblib_arrays: bool = False
) -> PickleWalk:
    """Walk one pickle up to STOP, simulating its stack with symbols (class
    references, short strings, dtype codes, small tuples) and never building
    objects. Every string is charged to the ledger as text; bytes objects are
    numeric payload unless the NumPy dtype they are built with is a string
    type, in which case they are text. With ``joblib_arrays``, the raw array
    data joblib writes after each NumpyArrayWrapper is classified by the
    wrapper's shape and dtype (object arrays are nested pickles, walked in
    turn). Persistent ids (PyTorch storages) are collected with their storage
    class and element count."""
    walk = PickleWalk()
    stack: list = []
    memo: dict = {}
    memo_next = 0
    recent: list = []
    wrapper = None  # the joblib array wrapper being read
    dtype_descr = None  # descr string of a numpy.dtype being built
    dtype_pending = False
    marks = 0  # MARK depth
    pending: Optional[_Pending] = None

    def push(value):
        recent.append(value)
        if len(recent) > 2:
            del recent[0]

    def remember(index, value):
        if (
            index is not None
            and isinstance(value, tuple)
            and value[0] in ("str", "int", "cls", "obj", "tuple")
            and len(memo) < limits.max_memo_strings
        ):
            memo[index] = value

    def on_global(qualified):
        nonlocal wrapper, dtype_pending, dtype_descr
        walk.globals_seen += 1
        if walk.model_global is None and _is_model_global(
            qualified, limits.model_modules
        ):
            walk.model_global = qualified
        if walk.table_global is None and qualified.startswith(TABLE_ANYWHERE_PREFIXES):
            walk.table_global = qualified
        if qualified == JOBLIB_ARRAY and joblib_arrays:
            wrapper = {"last": None, "dims": [], "shape": None, "base": marks}
        if qualified in NUMPY_DTYPES:
            dtype_pending, dtype_descr = True, None

    def builder():
        """The class of the nearest object whose state is being built (an
        object followed on the stack by a container or mark)."""
        for i in range(len(stack) - 2, -1, -1):
            symbol = stack[i]
            if (
                isinstance(symbol, tuple)
                and symbol[0] == "obj"
                and stack[i + 1] in _STATE_SYMBOLS
            ):
                return symbol[1]
        return None

    def note_array(shape, descr):
        """A table-shaped numeric array held by plain containers from the
        root (a data table bundled with a model)."""
        if (
            shape
            and len(shape) == 2
            and shape[1] <= TABLE_COLUMNS
            and shape[0] >= TABLE_ROWS
            and _descr_kind(descr) not in ("S", "U", "O", "V")
            and builder() is None
            and walk.bundled_table is None
        ):
            walk.bundled_table = tuple(shape)

    def frame_dtype():
        """The dtype in the current MARK frame or call arguments."""
        for symbol in reversed(stack):
            if symbol == ("mark",):
                break
            if (
                isinstance(symbol, tuple)
                and symbol[0] == "obj"
                and symbol[1] in NUMPY_DTYPES
            ):
                return symbol[2]
        return None

    def settle_pending(descr):
        nonlocal pending
        if pending is None:
            return
        if _descr_kind(descr) in ("S", "U"):
            data = pending.data
            if data is None and pending.location is not None:
                ledger.reserve(pending.length, "string array")
                source, start = pending.location
                data = source.read_exact(start, pending.length)
            if data is None:
                raise _refuse("too much text in the file (string array)", TOO_MUCH_TEXT)
            ledger.text(_string_array_text(data, descr), "string array")
        pending = None

    def pop():
        if not stack:
            raise _mismatch("pickle", "pickle stack underflow")
        return stack.pop()

    def pop_mark():
        items = []
        while True:
            symbol = pop()
            if symbol == ("mark",):
                return items[::-1]
            items.append(symbol)

    while True:
        code = stream.read(1)
        op = pickletools.code2op.get(code.decode("latin-1"))
        if op is None:
            raise _refuse("not a pickle stream", NOT_A_MODEL_LAYOUT)
        walk.opcodes += 1
        if walk.opcodes > limits.max_opcodes:
            raise _limit("too many pickle opcodes to check")
        if len(stack) > limits.max_items:
            raise _limit("pickle nested too deeply to check")
        name = op.name
        if name in _REFUSED_OPS:
            raise _refuse(
                f"pickle opcode {name} refers to data outside the file",
                NOT_A_MODEL_LAYOUT,
            )
        value = None
        symbol = None
        arg = op.arg
        if arg is not None:
            if name in ("GLOBAL", "INST"):
                module = stream.readline(512).rstrip(b"\n").decode("latin-1")
                qual = stream.readline(512).rstrip(b"\n").decode("latin-1")
                value = f"{module}.{qual}"
                if not _QUALIFIED.match(value):
                    raise _mismatch("pickle", "class reference is not a name")
                ledger.name(value, "class names")
            elif arg.n >= 0:
                raw = stream.read(arg.n)
                if name in ("BINGET", "BINPUT", "LONG_BINGET", "LONG_BINPUT"):
                    value = int.from_bytes(raw, "little")
                elif name == "BININT":
                    value = int.from_bytes(raw, "little", signed=True)
                elif name in ("BININT1", "BININT2"):
                    value = int.from_bytes(raw, "little")
            elif arg.n == pickletools.UP_TO_NEWLINE:
                line = stream.readline(1024 * 1024).rstrip(b"\n")
                if name in ("GET", "PUT"):
                    value = int(line) if line.isdigit() else None
                elif name in ("STRING", "UNICODE"):
                    ledger.text(line, "strings")
                    value = line.decode("latin-1")[:_MAX_KEPT_STRING]
            else:
                fmt, width = _LENGTH_FORMATS[arg.n]
                (length,) = struct.unpack(fmt, stream.read(width))
                if length < 0:
                    raise _refuse("negative pickle length", NOT_A_MODEL_LAYOUT)
                if name in _STRING_OPS:
                    owner = builder()
                    if (
                        owner
                        and owner.startswith("lightgbm.")
                        and length > 4096
                        and length <= limits.decompressed_max_bytes
                    ):
                        data = stream.read(length)
                        if data.startswith(b"tree\n"):
                            charge_lightgbm_text(
                                ledger, data.decode("utf-8", "replace")
                            )
                        else:
                            ledger.text(data, "strings")
                    else:
                        ledger.reserve(length, "strings")
                        data = stream.read(length)
                        ledger.text(data, "strings")
                        if length <= _MAX_KEPT_STRING:
                            value = data.decode("utf-8", "replace")
                elif name in _BYTES_OPS:
                    descr = frame_dtype()
                    source = getattr(stream, "reader", None)
                    if _descr_kind(descr) in ("S", "U"):
                        ledger.reserve(length, "string array")
                        ledger.text(
                            _string_array_text(stream.read(length), descr),
                            "string array",
                        )
                    elif source is not None and getattr(source, "memory", None) is None:
                        start = stream.pos
                        ledger.payload_in_stream(stream, length, "array data")
                        pending = _Pending(None, length, (source, start))
                    elif length <= ledger.budget - ledger.text_bytes:
                        data = stream.read(length)
                        ledger.payload_bytes(data, "array data")
                        pending = _Pending(data, length)
                    else:
                        ledger.payload_in_stream(stream, length, "array data")
                        pending = _Pending(None, length)
                    symbol = ("bytes", length)
                elif name == "LONG1" and length <= 8:
                    value = int.from_bytes(stream.read(length), "little", signed=True)
                else:
                    ledger.payload_in_stream(stream, length, "numbers")
        if name in ("GET", "BINGET", "LONG_BINGET"):
            symbol = memo.get(value)
            value = (
                symbol[1]
                if isinstance(symbol, tuple) and symbol[0] in ("str", "int")
                else (
                    ("g", symbol[1])
                    if isinstance(symbol, tuple) and symbol[0] == "cls"
                    else None
                )
            )
            if (
                isinstance(symbol, tuple)
                and symbol[0] == "obj"
                and symbol[1] in NUMPY_DTYPES
            ):
                value = ("dtype", symbol[2])
        if name == "MARK":
            marks += 1
        elif pickletools.markobject in op.stack_before:
            marks -= 1
        # Shape, dtype and alignment of a joblib array wrapper.
        if wrapper is not None:
            if isinstance(value, str) and value in _WRAPPER_KEYS:
                wrapper["last"] = value
            elif wrapper["last"] == "shape" and wrapper["shape"] is None:
                if name in _INT_OPS and isinstance(value, int):
                    wrapper["dims"].append(value)
                elif name in _TUPLE_OPS:
                    wrapper["shape"] = tuple(wrapper["dims"])
            elif wrapper["last"] == "numpy_array_alignment_bytes":
                if name in _INT_OPS:
                    wrapper["alignment"] = value
                elif name == "NONE":
                    wrapper["alignment"] = None
            elif (
                wrapper["last"] == "dtype"
                and isinstance(value, tuple)
                and value[0] == "dtype"
            ):
                wrapper.setdefault("descr", value[1])
            if name in ("SETITEMS", "SETITEM") and marks == wrapper["base"]:
                wrapper["items_set"] = True

        # Stack effects.
        if name in ("PROTO", "FRAME", "PUT", "BINPUT", "LONG_BINPUT", "MEMOIZE"):
            if name == "MEMOIZE":
                remember(memo_next, stack[-1] if stack else None)
                memo_next += 1
            elif name != "PROTO" and name != "FRAME":
                remember(value, stack[-1] if stack else None)
            continue
        if name == "STOP":
            root = pop()
            if stack:
                raise _mismatch("pickle", "pickle leaves items on its stack")
            settle_pending(None)
            if isinstance(root, tuple) and root[0] == "obj":
                walk.root_class = root[1]
                if root[1].startswith(TORCH_TENSOR_REBUILD) and isinstance(
                    root[2], tuple
                ):
                    walk.root_tensor_shape, walk.root_tensor_storage = root[2]
            else:
                walk.root_plain = True
            walk.complete = True
            return walk
        if name == "MARK":
            stack.append(("mark",))
            push(None)
            continue
        if name in _STRING_OPS:
            if dtype_pending and dtype_descr is None:
                dtype_descr = value
            if value is not None and len(walk.short_strings) < 100_000:
                walk.short_strings.append(value)
            stack.append(("str", value))
            push(value)
            continue
        if name in _INT_OPS:
            stack.append(("int", value))
            push(value)
            continue
        if name in ("GET", "BINGET", "LONG_BINGET"):
            if isinstance(value, tuple) and value[0] == "g":
                on_global(value[1])
            stack.append(symbol)
            push(value)
            continue
        if name in _BYTES_OPS:
            stack.append(symbol)
            push(None)
            continue
        if name in ("BINPERSID",):
            pid = pop()
            stack.append(("obj", "persistent", pid))
            _note_storage(walk, pid)
            push(None)
            continue

        before = op.stack_before
        if pickletools.markobject in before:
            sliced = pop_mark()
            below = [pop() for _ in range(before.index(pickletools.markobject))][::-1]
        else:
            below = [pop() for _ in before][::-1]
            sliced = []
        result = None
        if name in ("GLOBAL", "STACK_GLOBAL", "INST"):
            if name == "STACK_GLOBAL":
                parts = [
                    s[1] if isinstance(s, tuple) and s[0] == "str" else None
                    for s in below
                ]
                qualified = f"{parts[0]}.{parts[1]}" if None not in parts else "?"
            else:
                qualified = value
            on_global(qualified)
            push(("g", qualified))
            result = ("obj", qualified, None) if name == "INST" else ("cls", qualified)
            stack.append(result)
            continue
        if name in ("REDUCE", "NEWOBJ", "NEWOBJ_EX", "OBJ"):
            callable_ = below[0] if below else (sliced[0] if sliced else None)
            args = below[1] if len(below) > 1 else None
            qualified = (
                callable_[1]
                if isinstance(callable_, tuple) and callable_[0] == "cls"
                else "?"
            )
            extra = None
            if qualified in NUMPY_DTYPES:
                extra = dtype_descr
                if dtype_pending and dtype_descr is not None:
                    dtype_pending = False
                    if wrapper is not None and wrapper["last"] == "dtype":
                        wrapper.setdefault("descr", dtype_descr)
                push(("dtype", dtype_descr))
            else:
                push(None)
            if (
                qualified in NUMPY_FROMBUFFER
                and isinstance(args, tuple)
                and args[0] == "tuple"
            ):
                descr = None
                for item in args[1] or ():
                    if (
                        isinstance(item, tuple)
                        and item[0] == "obj"
                        and item[1] in NUMPY_DTYPES
                    ):
                        descr = item[2]
                settle_pending(descr)
                if args[1] and len(args[1]) >= 3:
                    note_array(_int_tuple(args[1][2]), descr)
            if qualified.startswith(TORCH_TENSOR_REBUILD) and isinstance(args, tuple):
                extra = _tensor_size(args)
            stack.append(("obj", qualified, extra))
            continue
        if name in _TUPLE_OPS:
            items = sliced if name == "TUPLE" else below
            if name == "EMPTY_TUPLE":
                items = []
            kept = tuple(items) if len(items) <= _MAX_TUPLE_KEPT else None
            stack.append(("tuple", kept))
            push(None)
            continue
        if name in _CONTAINER_OPS:
            stack.append((_CONTAINER_OPS[name],))
            push(None)
            continue
        if name in _RETURNS_FIRST:
            if name == "BUILD":
                if pending is not None:
                    descr = None
                    state = below[1] if len(below) > 1 else None
                    if isinstance(state, tuple) and state[0] == "tuple" and state[1]:
                        for item in state[1]:
                            if (
                                isinstance(item, tuple)
                                and item[0] == "obj"
                                and item[1] in NUMPY_DTYPES
                            ):
                                descr = item[2]
                    settle_pending(descr)
                state = below[1] if len(below) > 1 else None
                owner = below[0] if below else None
                if (
                    isinstance(owner, tuple)
                    and owner[0] == "obj"
                    and owner[1].endswith("._reconstruct")
                    and isinstance(state, tuple)
                    and state[0] == "tuple"
                    and state[1]
                    and len(state[1]) >= 3
                ):
                    dims = _int_tuple(state[1][1])
                    dtype = state[1][2]
                    descr = (
                        dtype[2]
                        if isinstance(dtype, tuple) and dtype[0] == "obj"
                        else None
                    )
                    note_array(dims, descr)
                if wrapper is not None and wrapper.get("items_set"):
                    # joblib writes the array's data right after the wrapper is built.
                    note_array(wrapper.get("shape"), wrapper.get("descr"))
                    _read_joblib_array(stream, wrapper, walk, limits, ledger)
                    wrapper = None
            stack.append(below[0])
            push(None)
            continue
        if name == "DUP":
            stack.extend(below * 2)
            push(None)
            continue
        if name in ("POP", "POP_MARK"):
            push(None)
            continue
        for _ in op.stack_after:
            stack.append(None)
        push(None)


def _int_tuple(symbol) -> Optional[tuple]:
    if isinstance(symbol, tuple) and symbol[0] == "tuple" and symbol[1] is not None:
        dims = [s[1] for s in symbol[1] if isinstance(s, tuple) and s[0] == "int"]
        if len(dims) == len(symbol[1]):
            return tuple(dims)
    return None


def _tensor_size(args) -> Optional[tuple]:
    """(dims, storage class name) of a tensor rebuild call."""
    if args[0] != "tuple" or not args[1] or len(args[1]) < 3:
        return None
    storage, size = args[1][0], args[1][2]
    cls = None
    if (
        isinstance(storage, tuple)
        and storage[0] == "obj"
        and storage[1] == "persistent"
    ):
        pid = storage[2]
        if isinstance(pid, tuple) and pid[0] == "tuple" and pid[1] and len(pid[1]) > 1:
            item = pid[1][1]
            if isinstance(item, tuple) and item[0] == "cls":
                cls = item[1].rsplit(".", 1)[-1]
    if isinstance(size, tuple) and size[0] == "tuple" and size[1] is not None:
        dims = [s[1] for s in size[1] if isinstance(s, tuple) and s[0] == "int"]
        if len(dims) == len(size[1]):
            return tuple(dims), cls
    return None


def _note_storage(walk: PickleWalk, pid):
    """A PyTorch storage persistent id: ('storage', class, key, location, numel)."""
    if not (
        isinstance(pid, tuple) and pid[0] == "tuple" and pid[1] and len(pid[1]) >= 5
    ):
        return
    items = pid[1]
    kind, cls, key, numel = items[0], items[1], items[2], items[4]
    if not (isinstance(kind, tuple) and kind[0] == "str" and kind[1] == "storage"):
        return
    cls_name = (
        cls[1].rsplit(".", 1)[-1]
        if isinstance(cls, tuple) and cls[0] == "cls"
        else None
    )
    key_name = key[1] if isinstance(key, tuple) and key[0] == "str" else None
    count = numel[1] if isinstance(numel, tuple) and numel[0] == "int" else None
    if key_name is None:
        return
    previous = walk.storages.get(key_name)
    entry = (cls_name, count)
    if previous is not None and previous != entry:
        raise _mismatch("pytorch", "storage described two ways")
    walk.storages[key_name] = entry


def _read_joblib_array(stream, wrapper, walk, limits, ledger):
    descr = wrapper.get("descr")
    shape = wrapper.get("shape")
    if descr is None or shape is None:
        raise _limit("joblib array could not be followed")
    if descr.lstrip("<>|=").startswith("O"):
        nested = walk_pickle(stream, limits, ledger, joblib_arrays=True)
        walk.model_global = walk.model_global or nested.model_global
        walk.table_global = walk.table_global or nested.table_global
        if not nested.complete:
            raise _limit("joblib object array could not be followed")
        return
    itemsize = _itemsize(descr)
    if itemsize is None:
        raise _limit("joblib array type cannot be checked")
    if wrapper.get("alignment") is not None:
        (padding,) = stream.read(1)
        if padding and stream.read(padding) != b"\xff" * padding:
            raise _refuse("joblib array padding holds data", NOT_A_MODEL_LAYOUT)
    count = 1
    for d in shape:
        count *= d
    nbytes = count * itemsize
    if _descr_kind(descr) in ("S", "U"):
        ledger.reserve(nbytes, "string array")
        ledger.text(_string_array_text(stream.read(nbytes), descr), "string array")
    else:
        ledger.payload_in_stream(stream, nbytes, "array data")
    walk.arrays += 1


def judge_pickle_walk(walk: PickleWalk, limits: Limits, require_complete: bool):
    """Refuse top-level tables, arrays and data containers, data tables
    anywhere, bare table-shaped tensors, and anything that does not reference a
    class from a recognised model library."""
    if walk.root_class and walk.root_class.startswith(
        TABLE_PREFIXES + DATA_CONTAINER_PREFIXES
    ):
        raise _refuse(f"top-level object is {walk.root_class}", DATA_NOT_MODEL)
    if walk.table_global:
        raise _refuse(f"holds a data table ({walk.table_global})", KEEPS_TRAINING_DATA)
    if walk.bundled_table:
        raise _refuse(
            f"holds a table-shaped array {list(walk.bundled_table)} beside the model",
            KEEPS_TRAINING_DATA,
        )
    shape = walk.root_tensor_shape
    if (
        shape is not None
        and len(shape) == 2
        and shape[1] <= TABLE_COLUMNS
        and shape[0] >= TABLE_ROWS
        and walk.root_tensor_storage not in WEIGHT_STORAGES
    ):
        raise _refuse(
            f"top-level tensor has the shape of a table {list(shape)}", DATA_NOT_MODEL
        )
    if walk.model_global is None:
        if walk.root_plain:
            raise _refuse("plain data (no model class referenced)", DATA_NOT_MODEL)
        raise _refuse("no class from a recognised model library", DATA_NOT_MODEL)
    if require_complete and not walk.complete:
        raise _limit("pickle could not be read to the end")
    return ContentCheck.PASSED


def _is_pickle_start(head: bytes) -> bool:
    return len(head) >= 2 and head[0] == 0x80 and 2 <= head[1] <= 5


def walk_pickle_bytes(
    data: bytes, limits: Limits, ledger, what: str, validator
) -> PickleWalk:
    """Walk a whole pickle held in memory; it must end exactly at its STOP."""
    stream = Stream(ObjectReader.from_bytes(data))
    try:
        walk = walk_pickle(stream, limits, ledger)
    except Truncated:
        raise _mismatch(validator, f"{what} does not parse")
    if not walk.complete or stream.pos != len(data):
        raise _mismatch(validator, f"{what} does not end at its STOP")
    return walk


# --------------------------------------------------------------------------
# Zip archives
# --------------------------------------------------------------------------

ZIP_LOCAL = b"PK\x03\x04"
ZIP_CENTRAL = b"PK\x01\x02"
ZIP_DESCRIPTOR = b"PK\x07\x08"
_ZIP64_EXTRA = 0x0001
_PADDING_EXTRA = 0x4246  # "FB": data alignment padding (PyTorch)
_TIMESTAMP_EXTRA = 0x5455  # "UT": extended timestamp
_UNIX_EXTRA = 0x7875  # "ux": Unix owner
_NTFS_EXTRA = 0x000A
MAX_LOCAL_EXTRA = 8192
MAX_CENTRAL_EXTRA = 64
LOCAL_FETCH = 30 + 4200


@dataclass
class ZipEntry:
    name: str
    method: int
    flags: int
    crc: int
    compressed_size: int
    uncompressed_size: int
    local_header_offset: int
    raw_name: bytes = b""
    version_needed: int = 0
    mod_time: int = 0
    data_start: int = 0
    descriptor: int = 0

    @property
    def data_end(self) -> int:
        return self.data_start + self.compressed_size

    @property
    def end(self) -> int:
        return self.data_end + self.descriptor


def _extra_records(extra: bytes, where: str, validator) -> dict:
    """Extra-field records by header id; only known ids, each once, each in
    its defined layout. Alignment padding (local only) must be zero or "Z"
    bytes."""
    records: dict = {}
    pos = 0
    while pos < len(extra):
        if pos + 4 > len(extra):
            raise _mismatch(validator, "bad zip extra field")
        header_id, size = struct.unpack("<HH", extra[pos : pos + 4])
        body = extra[pos + 4 : pos + 4 + size]
        if len(body) != size or header_id in records:
            raise _mismatch(validator, "bad zip extra field")
        if header_id == _ZIP64_EXTRA:
            ok = size % 8 == 0 and size <= 24 or size == 28
        elif header_id == _PADDING_EXTRA:
            if body.strip(b"\x00") and body.strip(b"Z"):
                raise _mismatch(validator, "zip padding holds data")
            ok = where == "local"
        elif header_id == _TIMESTAMP_EXTRA:
            flags = body[0] if body else 0
            times = bin(flags & 0x07).count("1")
            ok = (
                size >= 1
                and not flags & 0xF8
                and (size == 1 + 4 * times if where == "local" else size in (1, 5))
            )
        elif header_id == _UNIX_EXTRA:
            ok = (
                size >= 3
                and body[0] == 1
                and body[1] <= 8
                and size == 3 + body[1] + body[2 + body[1]]
                and body[2 + body[1]] <= 8
            ) or size == 0
        elif header_id == _NTFS_EXTRA:
            ok = (
                size == 32
                and body[:4] == b"\x00" * 4
                and body[4:8] == b"\x01\x00\x18\x00"
            )
        else:
            ok = False
        if not ok:
            raise _mismatch(validator, "unexpected zip extra field")
        records[header_id] = body
        pos += 4 + size
    return records


def _zip64_values(records: dict) -> list:
    body = records.get(_ZIP64_EXTRA, b"")
    return list(struct.unpack(f"<{len(body) // 8}Q", body[: len(body) // 8 * 8]))


def _end_records(reader: ObjectReader, validator, limits: Limits):
    """(entries, central directory offset, size) from the end records, which
    must close the file with no comment."""
    tail_len = min(reader.size, 22 + 20 + 56)
    tail = reader.read_exact(reader.size - tail_len, tail_len)
    if tail[-22:-18] != b"PK\x05\x06":
        raise _mismatch(validator, "zip end record is not at the end of the file")
    (
        disk,
        cd_disk,
        disk_entries,
        entries,
        cd_size,
        cd_offset,
        comment_len,
    ) = struct.unpack("<HHHHIIH", tail[-18:])
    if comment_len or disk not in (0, 0xFFFF) or cd_disk not in (0, 0xFFFF):
        raise _mismatch(validator, "zip end record holds more than the directory")
    if disk_entries != entries:
        raise _mismatch(validator, "zip end record disagrees with itself")
    cd_end = reader.size - 22
    if len(tail) >= 42 and tail[-42:-38] == b"PK\x06\x07":
        locator_disk, zip64_offset, disks = struct.unpack("<IQI", tail[-38:-22])
        if (
            locator_disk != 0
            or disks != 1
            or zip64_offset != reader.size - 22 - 20 - 56
        ):
            raise _mismatch(validator, "zip64 end record misplaced")
        record = tail[-98:-42]
        if record[:4] != b"PK\x06\x06" or struct.unpack("<Q", record[4:12])[0] != 44:
            raise _mismatch(validator, "zip64 end record missing")
        z_disk, z_cd_disk, z_disk_entries, z_entries, z_size, z_offset = struct.unpack(
            "<IIQQQQ", record[16:56]
        )
        if z_disk or z_cd_disk or z_disk_entries != z_entries:
            raise _mismatch(validator, "zip64 end record disagrees with itself")
        for classic, full, saturated in (
            (entries, z_entries, 0xFFFF),
            (cd_size, z_size, 0xFFFFFFFF),
            (cd_offset, z_offset, 0xFFFFFFFF),
        ):
            if classic not in (full, saturated):
                raise _mismatch(validator, "zip end records disagree")
        entries, cd_size, cd_offset = z_entries, z_size, z_offset
        cd_end = zip64_offset
    elif 0xFFFF == entries or 0xFFFFFFFF in (cd_size, cd_offset):
        raise _mismatch(validator, "zip64 end record missing")
    if entries > limits.max_zip_entries:
        raise _limit("too many archive members to check")
    if cd_size > MAX_ZIP_CENTRAL_DIRECTORY or cd_offset + cd_size != cd_end:
        raise _mismatch(validator, "zip central directory is not where it should be")
    return entries, cd_offset, cd_size


def read_zip(reader: ObjectReader, validator, limits: Limits) -> list:
    """The archive's members with their data ranges. Refuses unless: the end
    records close the file; the central directory sits right before them and
    holds exactly the declared entries; every local header equals its central
    entry (version, flags, method, time, CRC, sizes, name); every extra field
    is a known record in its defined layout; stored members have equal
    sizes; and the members, their local headers and data descriptors follow
    each other from byte 0 to the central directory with nothing between
    them."""
    if not reader.head().startswith(ZIP_LOCAL):
        raise _mismatch(validator, "not a zip archive")
    count, cd_offset, cd_size = _end_records(reader, validator, limits)
    directory = reader.read_exact(cd_offset, cd_size)
    result = []
    pos = 0
    while pos < len(directory):
        if directory[pos : pos + 4] != ZIP_CENTRAL or pos + 46 > len(directory):
            raise _mismatch(validator, "bad zip central directory entry")
        (version_needed, flags, method, mod_time, crc, comp, uncomp) = struct.unpack(
            "<HHHIIII", directory[pos + 6 : pos + 28]
        )
        name_len, extra_len, comment_len, disk = struct.unpack(
            "<HHHH", directory[pos + 28 : pos + 36]
        )
        (offset,) = struct.unpack("<I", directory[pos + 42 : pos + 46])
        raw_name = directory[pos + 46 : pos + 46 + name_len]
        extra = directory[pos + 46 + name_len : pos + 46 + name_len + extra_len]
        if len(raw_name) != name_len or len(extra) != extra_len:
            raise _mismatch(validator, "bad zip central directory entry")
        if comment_len or disk or flags & 0x01 or flags & ~0x080E:
            raise _mismatch(validator, "zip entry comment, encryption or unknown flags")
        if extra_len > MAX_CENTRAL_EXTRA:
            raise _mismatch(validator, "zip extra field too large")
        values = _zip64_values(_extra_records(extra, "central", validator))
        if uncomp == 0xFFFFFFFF:
            uncomp = values.pop(0) if values else -1
        if comp == 0xFFFFFFFF:
            comp = values.pop(0) if values else -1
        if offset == 0xFFFFFFFF:
            offset = values.pop(0) if values else -1
        if min(uncomp, comp, offset) < 0 or len(values) > 1:
            raise _mismatch(validator, "zip64 extra field does not match the entry")
        if method not in (0, 8):
            raise _mismatch(validator, "unsupported zip compression")
        if method == 0 and comp != uncomp:
            raise _mismatch(validator, "stored zip member sizes differ")
        try:
            name = raw_name.decode("utf-8")
        except UnicodeDecodeError:
            raise _mismatch(validator, "zip member name is not UTF-8")
        result.append(
            ZipEntry(
                name,
                method,
                flags,
                crc,
                comp,
                uncomp,
                offset,
                raw_name,
                version_needed,
                mod_time,
            )
        )
        pos += 46 + name_len + extra_len
    if len(result) != count or not result:
        raise _mismatch(validator, "zip entry count mismatch")
    if len({e.name for e in result}) != len(result):
        raise _mismatch(validator, "duplicate zip entry")
    ordered = sorted(result, key=lambda e: e.local_header_offset)
    if ordered[0].local_header_offset != 0:
        raise _mismatch(validator, "bytes before the first zip entry")
    _verify_local_headers(reader, ordered, cd_offset, validator)
    return result


def _verify_local_headers(reader, ordered, cd_offset, validator):
    ranges = []
    for entry, following in zip(ordered, ordered[1:] + [None]):
        next_start = following.local_header_offset if following else cd_offset
        want = min(
            next_start - entry.local_header_offset, LOCAL_FETCH + len(entry.raw_name)
        )
        if want < 30:
            raise _mismatch(validator, "bad zip local header")
        ranges.append((entry.local_header_offset, want))
    spans, where = coalesce(ranges)
    blobs = reader.read_many(spans)
    cursor = 0
    for index, entry in enumerate(ordered):
        if entry.local_header_offset != cursor:
            raise _mismatch(validator, "bytes between zip entries")
        m, off = where[index]
        piece = blobs[m][off : off + ranges[index][1]]
        header = piece[:30]
        if len(header) < 30 or header[:4] != ZIP_LOCAL:
            raise _mismatch(validator, "bad zip local header")
        (
            version_needed,
            flags,
            method,
            mod_time,
            crc,
            comp,
            uncomp,
            name_len,
            extra_len,
        ) = struct.unpack("<HHHIIIIHH", header[4:30])
        if extra_len > MAX_LOCAL_EXTRA:
            raise _mismatch(validator, "zip extra field too large")
        name = piece[30 : 30 + name_len]
        extra = piece[30 + name_len : 30 + name_len + extra_len]
        if len(name) != name_len or len(extra) != extra_len:
            more = reader.read_exact(
                entry.local_header_offset + 30, name_len + extra_len
            )
            name, extra = more[:name_len], more[name_len:]
        records = _extra_records(extra, "local", validator)
        values = _zip64_values(records)
        if (
            version_needed != entry.version_needed
            or flags != entry.flags
            or method != entry.method
            or mod_time != entry.mod_time
            or name != entry.raw_name
        ):
            raise _mismatch(validator, "zip local header disagrees with the directory")
        if uncomp == 0xFFFFFFFF or comp == 0xFFFFFFFF:
            if len(values) < 2:
                raise _mismatch(validator, "zip64 extra field does not match the entry")
            uncomp, comp = values[0], values[1]
        elif values and values[:2] not in (
            [entry.uncompressed_size, entry.compressed_size],
            [0, 0],
        ):
            raise _mismatch(validator, "zip64 extra field does not match the entry")
        described = flags & 0x08
        if described:
            if (crc, comp, uncomp) not in (
                (0, 0, 0),
                (entry.crc, entry.compressed_size, entry.uncompressed_size),
            ):
                raise _mismatch(
                    validator, "zip local header disagrees with the directory"
                )
        elif (crc, comp, uncomp) != (
            entry.crc,
            entry.compressed_size,
            entry.uncompressed_size,
        ):
            raise _mismatch(validator, "zip local header disagrees with the directory")
        entry.data_start = entry.local_header_offset + 30 + name_len + extra_len
        cursor = entry.data_end
        if described:
            entry.descriptor = _check_descriptor(reader, entry, bool(values), validator)
            cursor = entry.end
    if cursor != cd_offset:
        raise _mismatch(validator, "bytes between the last zip entry and the directory")


def _check_descriptor(reader, entry, zip64: bool, validator) -> int:
    """Length of the data descriptor after a member, which must repeat the
    member's CRC and sizes."""
    width = 8 if zip64 else 4
    data = reader.read(entry.data_end, 4 + 4 + 2 * width)
    for signed in (True, False):
        body = data[4:] if signed else data
        if signed and data[:4] != ZIP_DESCRIPTOR:
            continue
        size = 4 + 2 * width
        if len(body) < size:
            continue
        crc, comp, uncomp = struct.unpack(
            f"<I{'QQ' if width == 8 else 'II'}", body[:size]
        )
        if (crc, comp, uncomp) == (
            entry.crc,
            entry.compressed_size,
            entry.uncompressed_size,
        ):
            return size + (4 if signed else 0)
    raise _mismatch(validator, "bad zip data descriptor")


def member_bytes(reader, entry: ZipEntry, cap: int, validator) -> bytes:
    """A member's whole content. Stored members are read and their CRC
    checked; deflated members are inflated to the end of their stream, which
    must consume exactly the member's compressed bytes and produce exactly
    its size with its CRC."""
    if entry.uncompressed_size > cap:
        raise _limit(f"archive member {entry.name} too large to check")
    if entry.method == 0:
        data = reader.read_exact(entry.data_start, entry.compressed_size)
        if zlib.crc32(data) != entry.crc:
            raise _mismatch(validator, "zip member CRC does not match")
        return data
    stream = DecompressedStream(
        SliceReader(reader, entry.data_start, entry.data_end),
        "deflate",
        cap + 1,
        crc=True,
    )
    try:
        data = stream.read_all()
    except Truncated:
        raise _mismatch(validator, "zip member does not inflate to its end")
    if len(data) != entry.uncompressed_size or stream.crc != entry.crc:
        raise _mismatch(validator, "zip member size or CRC does not match")
    return data


def members_bytes(reader, entries: list, cap: int, validator) -> list:
    """Whole contents of several members; stored ones fetched together."""
    stored = [e for e in entries if e.method == 0]
    for e in stored:
        if e.uncompressed_size > cap:
            raise _limit(f"archive member {e.name} too large to check")
    spans, where = coalesce([(e.data_start, e.compressed_size) for e in stored])
    blobs = reader.read_many(spans)
    fetched = {}
    for (m, off), e in zip(where, stored):
        data = blobs[m][off : off + e.compressed_size]
        if len(data) != e.compressed_size or zlib.crc32(data) != e.crc:
            raise _mismatch(validator, "zip member CRC does not match")
        fetched[e.name] = data
    return [
        fetched[e.name] if e.method == 0 else member_bytes(reader, e, cap, validator)
        for e in entries
    ]


def member_reader(reader, entry: ZipEntry, limits: Limits, validator) -> ObjectReader:
    """Random access to a member: a slice of the archive when stored, the
    inflated bytes when deflated."""
    if entry.method == 0:
        return SliceReader(reader, entry.data_start, entry.data_end)
    data = member_bytes(reader, entry, limits.member_inflate_max_bytes, validator)
    return ObjectReader.from_bytes(data)


def charge_json(ledger, value, what: str, depth: int = 0):
    """Every key and string value of parsed JSON is text, one value per line."""
    if depth > 200:
        raise _limit("JSON nested too deeply to check")
    if isinstance(value, dict):
        for k, v in value.items():
            ledger.text(k, what)
            charge_json(ledger, v, what, depth + 1)
    elif isinstance(value, list):
        for v in value:
            charge_json(ledger, v, what, depth + 1)
    elif isinstance(value, str):
        ledger.text(value, what)


def parse_json(data: bytes, validator, what: str):
    """JSON with no repeated keys."""

    def pairs(items):
        keys = [k for k, _ in items]
        if len(set(keys)) != len(keys):
            raise _mismatch(validator, f"{what} repeats a key")
        return dict(items)

    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs)
    except (UnicodeDecodeError, ValueError):
        raise _mismatch(validator, f"{what} is not JSON")


# --------------------------------------------------------------------------
# Validators
# --------------------------------------------------------------------------


@dataclass
class ValidationResult:
    format: str
    content_check: str
    detail: Optional[str] = None
    summary: Optional[dict] = None


class Validator:
    name: str = ""
    extensions: tuple = ()

    def check(self, reader: ObjectReader, limits: Limits, ledger: Ledger) -> None:
        """Raise a refusal, or return."""
        raise NotImplementedError

    def validate(
        self, reader: ObjectReader, limits: Optional[Limits] = None
    ) -> ValidationResult:
        if limits is None:
            limits = Limits()
        elif not isinstance(limits, Limits):
            limits = Limits(scan_bytes=int(limits))
        if reader.size <= 0:
            raise SignatureMismatchError("The file is empty.", detail="empty file")
        if reader.budget is None:
            reader.budget = limits.read_budget_bytes
        if reader.max_reads is None:
            reader.max_reads = limits.max_reads
        ledger = Ledger(limits, self.name)
        try:
            self.check(reader, limits, ledger)
            ledger.finish()
        except Truncated:
            raise _mismatch(self, "structure runs past the end of the file")
        except RecursionError:
            raise _limit("structure nested too deeply to check")
        except (
            struct.error,
            UnicodeDecodeError,
            ValueError,
            OverflowError,
            IndexError,
            KeyError,
            TypeError,
            zlib.error,
            lzma.LZMAError,
            OSError,
            EOFError,
        ):
            raise _mismatch(self, "malformed structure")
        return ValidationResult(
            self.name, ContentCheck.PASSED, summary=ledger.summary()
        )


def _bounded_product(dims, ceiling: int) -> Optional[int]:
    """Product of non-negative ints, or None once it exceeds ``ceiling``."""
    product = 1
    for d in dims:
        product *= d
        if product > ceiling:
            return None
    return product


def _merge_extra(builtin: dict, extra) -> dict:
    """Built-in table plus configured entries for keys it does not have."""
    merged = dict(builtin)
    for key, value in extra:
        merged.setdefault(key, value)
    return merged


_JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"', re.S)


class SafetensorsValidator(Validator):
    """An 8-byte header length, a JSON header (tensor names, dtypes, shapes,
    offsets and an optional string-to-string metadata map) followed only by
    spaces, then tensor data covering the rest of the file exactly."""

    name = "safetensors"
    extensions = (".safetensors",)
    MAX_WHITESPACE = 4096

    def check(self, reader, limits, ledger):
        dtypes = _merge_extra(
            SAFETENSORS_DTYPE_BITS,
            [(str(k), int(b)) for k, b in limits.extra_safetensors_dtypes],
        )
        head = reader.head()
        if len(head) < 10:
            raise _mismatch(self, "too short")
        (header_len,) = struct.unpack("<Q", head[:8])
        if header_len < 2 or header_len > reader.size - 8:
            raise _mismatch(self, "header length out of range")
        if header_len > limits.header_max_bytes:
            raise _limit("header too large to check")
        header = reader.read_exact(8, header_len).decode("utf-8")
        body = header.rstrip(" ")
        if not body.startswith("{"):
            raise _mismatch(self, "header is not a JSON object")
        outside = _JSON_STRING.sub("", body)
        if sum(outside.count(c) for c in " \t\r\n") + len(header) - len(body) > (
            self.MAX_WHITESPACE
        ):
            raise _mismatch(self, "header holds more than its JSON")
        parsed = parse_json(body.encode(), self, "header")
        if not isinstance(parsed, dict):
            raise _mismatch(self, "header is not a JSON object")
        if len(parsed) > limits.max_tensors:
            raise _limit("too many tensors to check")
        data_start = 8 + header_len
        data_len = reader.size - data_start
        extents = []
        for key, value in parsed.items():
            if key == "__metadata__":
                if not isinstance(value, dict) or not all(
                    isinstance(k, str) and isinstance(v, str) for k, v in value.items()
                ):
                    raise _mismatch(self, "metadata is not a string map")
                for k, v in value.items():
                    ledger.text(k, "metadata")
                    ledger.text(v, "metadata")
                continue
            ledger.text(key, "tensor names")
            if not (
                isinstance(value, dict)
                and set(value) == {"dtype", "shape", "data_offsets"}
                and value["dtype"] in dtypes
                and isinstance(value["shape"], list)
                and len(value["shape"]) <= limits.max_dims
                and all(type(d) is int and d >= 0 for d in value["shape"])
                and isinstance(value["data_offsets"], list)
                and len(value["data_offsets"]) == 2
                and all(type(o) is int and o >= 0 for o in value["data_offsets"])
            ):
                raise _mismatch(self, "bad tensor entry")
            start, end = value["data_offsets"]
            elements = _bounded_product(value["shape"], data_len * 8)
            bits = dtypes[value["dtype"]]
            if (
                elements is None
                or (elements * bits) % 8
                or end - start != elements * bits // 8
            ):
                raise _mismatch(self, "tensor size does not match its shape")
            extents.append((start, end))
        if not extents:
            raise _mismatch(self, "no tensors")
        extents.sort()
        cursor = 0
        for start, end in extents:
            if start != cursor:
                raise _mismatch(self, "gap or overlap between tensors")
            cursor = end
        if cursor != data_len:
            raise _mismatch(self, "tensor data does not cover the file exactly")
        ledger.payload_range(reader, data_start, reader.size)


GGUF_SCALARS = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}


class GgufValidator(Validator):
    """The GGUF header, every metadata key and value (strings and string
    arrays are text, numeric arrays are payload), every tensor name, shape,
    type and offset, zero padding to the alignment, and tensor data ending
    the file."""

    name = "gguf"
    extensions = (".gguf",)

    def _string(self, stream, ledger, what):
        (length,) = struct.unpack("<Q", stream.read(8))
        if length > stream.remaining():
            raise Truncated
        ledger.reserve(length, what)
        data = stream.read(length)
        ledger.text(data, what)
        return data

    def _value(self, stream, kind, limits, ledger, counter, depth=0):
        counter[0] += 1
        if counter[0] > limits.max_items or depth > 4:
            raise _limit("too many metadata items to check")
        if kind in GGUF_SCALARS:
            value = stream.read(GGUF_SCALARS[kind])
            if kind == 7 and value not in (b"\x00", b"\x01"):
                raise _mismatch(self, "bad boolean")
            return value
        if kind == 8:
            self._string(stream, ledger, "metadata")
            return None
        if kind == 9:
            (item_kind,) = struct.unpack("<I", stream.read(4))
            (count,) = struct.unpack("<Q", stream.read(8))
            if item_kind in GGUF_SCALARS:
                nbytes = count * GGUF_SCALARS[item_kind]
                if nbytes > stream.remaining():
                    raise Truncated
                if item_kind == 7:
                    values = stream.read(nbytes)
                    if values.strip(b"\x00\x01"):
                        raise _mismatch(self, "bad boolean")
                else:
                    ledger.payload_in_stream(stream, nbytes, "metadata arrays")
                return None
            if item_kind not in (8, 9):
                raise _mismatch(self, "bad metadata array")
            if count > limits.max_items:
                raise _limit("too many metadata items to check")
            for _ in range(count):
                self._value(stream, item_kind, limits, ledger, counter, depth + 1)
            return None
        raise _mismatch(self, "unknown metadata type")

    def check(self, reader, limits, ledger):
        types = _merge_extra(
            GGML_TYPES,
            [(int(k), (int(b), int(s))) for k, b, s in limits.extra_ggml_types],
        )
        stream = Stream(reader)
        if stream.read(4) != b"GGUF":
            raise _mismatch(self, "missing GGUF magic")
        version, tensor_count, kv_count = struct.unpack("<IQQ", stream.read(20))
        if version not in (2, 3) or tensor_count == 0:
            raise _mismatch(self, "unsupported GGUF header")
        if tensor_count > limits.max_tensors or kv_count > limits.max_items:
            raise _limit("too many tensors or metadata entries to check")
        alignment = 32
        counter = [0]
        keys = set()
        for _ in range(kv_count):
            key = self._string(stream, ledger, "metadata keys")
            if key in keys:
                raise _mismatch(self, "repeated metadata key")
            keys.add(key)
            (kind,) = struct.unpack("<I", stream.read(4))
            value = self._value(stream, kind, limits, ledger, counter)
            if key == b"general.alignment":
                if kind != 4:
                    raise _mismatch(self, "bad alignment")
                (alignment,) = struct.unpack("<I", value)
                if (
                    alignment == 0
                    or alignment & (alignment - 1)
                    or alignment > limits.max_gguf_alignment
                ):
                    raise _mismatch(self, "bad alignment")
        tensors = []
        names = set()
        for _ in range(tensor_count):
            name = self._string(stream, ledger, "tensor names")
            if name in names:
                raise _mismatch(self, "repeated tensor name")
            names.add(name)
            (n_dims,) = struct.unpack("<I", stream.read(4))
            if not 1 <= n_dims <= 4:
                raise _mismatch(self, "bad tensor dimensions")
            dims = struct.unpack(f"<{n_dims}Q", stream.read(8 * n_dims))
            ggml_type, offset = struct.unpack("<IQ", stream.read(12))
            if ggml_type not in types:
                raise _mismatch(self, "unknown tensor type")
            block, type_size = types[ggml_type]
            elements = _bounded_product(dims, reader.size * 8)
            if elements is None or elements % block:
                raise _mismatch(self, "tensor size not a whole number of blocks")
            tensors.append((offset, elements // block * type_size))
        info_end = stream.pos
        data_start = -(-info_end // alignment) * alignment
        tensors.sort()
        padding = [(info_end, data_start - info_end)]
        cursor = 0
        for offset, nbytes in tensors:
            if offset % alignment or offset < cursor or offset - cursor >= alignment:
                raise _mismatch(self, "tensor data misplaced")
            padding.append((data_start + cursor, offset - cursor))
            if nbytes:
                ledger.payload_range(
                    reader, data_start + offset, data_start + offset + nbytes
                )
            cursor = offset + nbytes
        end = data_start + cursor
        padded = -(-end // alignment) * alignment
        if not end <= reader.size <= padded:
            raise _mismatch(self, "file length does not match the tensor data")
        padding.append((end, reader.size - end))
        check_filler(reader, padding, self)


# ONNX element sizes in bits by TensorProto.DataType.
ONNX_ELEMENT_BITS = {
    1: 32,
    2: 8,
    3: 8,
    4: 16,
    5: 16,
    6: 32,
    7: 64,
    9: 8,
    10: 16,
    11: 64,
    12: 32,
    13: 64,
    14: 64,
    15: 128,
    16: 16,
    17: 8,
    18: 8,
    19: 8,
    20: 8,
    21: 4,
    22: 4,
    23: 4,
    24: 8,
}
# Which typed data field holds each data type, and values per element.
ONNX_TYPED_FIELD = {
    1: (4, 1),
    14: (4, 2),
    6: (5, 1),
    2: (5, 1),
    3: (5, 1),
    4: (5, 1),
    5: (5, 1),
    9: (5, 1),
    10: (5, 1),
    16: (5, 1),
    17: (5, 1),
    18: (5, 1),
    19: (5, 1),
    20: (5, 1),
    24: (5, 1),
    7: (7, 1),
    11: (10, 1),
    15: (10, 2),
    12: (11, 1),
    13: (11, 1),
}
_VARINT_END = bytes(0 if b & 0x80 else 1 for b in range(256))


class OnnxValidator(Validator):
    """ONNX is a protobuf ModelProto. Every message is walked to its end with
    the fields ONNX defines and their wire types: names and strings are text
    (each distinct name charged once), tensor data must match the tensor's
    type and shape and is payload, packed numbers are payload, and nested
    graphs, functions and type descriptions are walked the same way."""

    name = "onnx"
    extensions = (".onnx",)
    VARINT, I64, LEN, I32 = 0, 1, 2, 5
    WIRE = {
        "varint": {0},
        "f32": {5},
        "text": {2},
        "name": {2},
        "msg": {2},
        "tensor": {2},
        "ints": {0, 2},
        "floats": {5, 2},
        "unsupported": {0, 1, 2, 5},
    }
    SCHEMA = {
        "Model": {
            1: ("varint",),
            8: ("msg", "OpsetId"),
            2: ("name",),
            3: ("name",),
            4: ("name",),
            5: ("varint",),
            6: ("text",),
            7: ("msg", "Graph"),
            14: ("msg", "StringEntry"),
            20: ("msg", "TrainingInfo"),
            25: ("msg", "Function"),
            26: ("msg", "DeviceConfig"),
        },
        "OpsetId": {1: ("name",), 2: ("varint",)},
        "StringEntry": {1: ("text",), 2: ("text",)},
        "Graph": {
            1: ("msg", "Node"),
            2: ("name",),
            5: ("tensor",),
            15: ("msg", "SparseTensor"),
            10: ("text",),
            11: ("msg", "ValueInfo"),
            12: ("msg", "ValueInfo"),
            13: ("msg", "ValueInfo"),
            14: ("msg", "TensorAnnotation"),
            16: ("msg", "StringEntry"),
        },
        "Node": {
            1: ("name",),
            2: ("name",),
            3: ("name",),
            4: ("name",),
            7: ("name",),
            8: ("name",),
            5: ("msg", "Attribute"),
            6: ("text",),
            9: ("msg", "StringEntry"),
            10: ("unsupported",),
        },
        "Attribute": {
            1: ("name",),
            21: ("name",),
            13: ("text",),
            20: ("varint",),
            2: ("f32",),
            3: ("varint",),
            4: ("text",),
            5: ("tensor",),
            6: ("msg", "Graph"),
            22: ("msg", "SparseTensor"),
            14: ("msg", "Type"),
            7: ("floats",),
            8: ("ints",),
            9: ("text",),
            10: ("tensor",),
            11: ("msg", "Graph"),
            23: ("msg", "SparseTensor"),
            15: ("msg", "Type"),
        },
        "ValueInfo": {
            1: ("name",),
            2: ("msg", "Type"),
            3: ("text",),
            4: ("msg", "StringEntry"),
        },
        "Type": {
            1: ("msg", "TypeTensor"),
            4: ("msg", "TypeSequence"),
            5: ("msg", "TypeMap"),
            9: ("msg", "TypeSequence"),
            8: ("msg", "TypeTensor"),
            6: ("name",),
            7: ("msg", "TypeOpaque"),
        },
        "TypeTensor": {1: ("varint",), 2: ("msg", "Shape")},
        "TypeSequence": {1: ("msg", "Type")},
        "TypeMap": {1: ("varint",), 2: ("msg", "Type")},
        "TypeOpaque": {1: ("name",), 2: ("name",)},
        "Shape": {1: ("msg", "Dim")},
        "Dim": {1: ("varint",), 2: ("name",), 3: ("name",)},
        "SparseTensor": {1: ("tensor",), 2: ("tensor",), 3: ("ints",)},
        "TensorAnnotation": {1: ("name",), 2: ("msg", "StringEntry")},
        "TrainingInfo": {
            1: ("msg", "Graph"),
            2: ("msg", "Graph"),
            3: ("msg", "StringEntry"),
            4: ("msg", "StringEntry"),
        },
        "Function": {
            1: ("name",),
            4: ("name",),
            5: ("name",),
            6: ("name",),
            11: ("msg", "Attribute"),
            7: ("msg", "Node"),
            8: ("text",),
            9: ("msg", "OpsetId"),
            10: ("name",),
            13: ("name",),
            12: ("msg", "ValueInfo"),
            14: ("msg", "StringEntry"),
        },
        "DeviceConfig": {1: ("name",), 2: ("varint",), 3: ("name",)},
        "Segment": {1: ("varint",), 2: ("varint",)},
    }
    TENSOR = {
        1: ("ints",),
        2: ("varint",),
        3: ("unsupported",),
        4: ("floats",),
        5: ("ints",),
        6: ("text",),
        7: ("ints",),
        8: ("name",),
        12: ("text",),
        9: ("raw",),
        13: ("msg", "StringEntry"),
        14: ("varint",),
        10: ("doubles",),
        11: ("ints",),
        16: ("msg", "StringEntry"),
    }
    TENSOR_WIRE = {"raw": {2}, "doubles": {1, 2}}

    @staticmethod
    def _varint(stream):
        result = shift = 0
        while shift < 64:
            byte = stream.read(1)[0]
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7
        raise ValueError("varint too long")

    def _fields(self, stream, end, schema, state, wires=None):
        """Yield (field, kind, wire, value, start) for each field up to
        ``end``; length-delimited fields not consumed by the caller are
        refused."""
        while stream.pos < end:
            state["items"] += 1
            if state["items"] > state["limits"].max_items:
                raise _limit("too many fields to check")
            tag = self._varint(stream)
            number, wire = tag >> 3, tag & 7
            spec = schema.get(number)
            allowed = (wires or {}).get(spec[0]) if spec else None
            if spec is None or wire not in (allowed or self.WIRE.get(spec[0], ())):
                raise _mismatch(self, "unexpected field")
            if spec[0] == "unsupported":
                raise _limit("ONNX field that cannot be checked")
            if wire == self.VARINT:
                yield number, spec, wire, self._varint(stream), stream.pos
            elif wire == self.I32:
                yield number, spec, wire, stream.read(4), stream.pos
            elif wire == self.I64:
                yield number, spec, wire, stream.read(8), stream.pos
            else:
                length = self._varint(stream)
                if stream.pos + length > end:
                    raise _mismatch(self, "field runs past its end")
                start = stream.pos
                yield number, spec, wire, length, start
                if stream.pos != start + length:
                    raise _mismatch(self, "field not accounted for")
        if stream.pos != end:
            raise _mismatch(self, "field runs past its end")

    def _message(self, stream, end, kind, state, depth):
        if depth > 64:
            raise _limit("ONNX messages nested too deeply")
        ledger = state["ledger"]
        for number, spec, wire, value, start in self._fields(
            stream, end, self.SCHEMA[kind], state
        ):
            what = spec[0]
            if what == "msg":
                self._message(stream, start + value, spec[1], state, depth + 1)
            elif what == "tensor":
                self._tensor(stream, start + value, state, depth + 1)
            elif what in ("text", "name"):
                ledger.reserve(value, "names and strings")
                data = stream.read(value)
                if what == "name":
                    ledger.name(data, "names")
                else:
                    ledger.text(data, "strings")
            elif what in ("ints", "floats") and wire == self.LEN:
                self._packed(stream, value, what, state)
            if kind == "Model":
                state["model_fields"].append((number, value))

    def _packed(self, stream, length, what, state):
        """Packed numbers: varints must parse to the end; all are payload."""
        if what == "ints":
            data = stream.read(length)
            if data and data[-1] & 0x80:
                raise _mismatch(self, "packed numbers do not parse")
            state["ledger"].payload_bytes(data, "numbers")
            return sum(data.translate(_VARINT_END))
        width = {"floats": 4, "doubles": 8}[what]
        if length % width:
            raise _mismatch(self, "packed numbers do not parse")
        state["ledger"].payload_range(stream.reader, stream.pos, stream.pos + length)
        stream.skip(length)
        return length // width

    def _tensor(self, stream, end, state, depth):
        ledger = state["ledger"]
        dims, data_type, location = [], 0, 0
        values = {}
        strings = 0
        raw = None
        for number, spec, wire, value, start in self._fields(
            stream, end, self.TENSOR, state, self.TENSOR_WIRE
        ):
            what = spec[0]
            if number == 1:
                if wire == self.LEN:
                    data = stream.read(value)
                    s = Stream(ObjectReader.from_bytes(data))
                    while not s.at_end():
                        dims.append(self._varint(s))
                else:
                    dims.append(value)
            elif number == 2:
                data_type = value
            elif number == 14:
                location = value
            elif what == "raw":
                raw = (start, value)
                stream.skip(value)
            elif number == 6:
                ledger.reserve(value, "string tensors")
                ledger.text(stream.read(value), "string tensors")
                strings += 1
            elif what in ("text", "name"):
                ledger.reserve(value, "names and strings")
                data = stream.read(value)
                (ledger.name if what == "name" else ledger.text)(data, "names")
            elif what == "msg":
                self._message(stream, start + value, spec[1], state, depth + 1)
            elif what in ("ints", "floats", "doubles"):
                if wire == self.LEN:
                    count = self._packed(stream, value, what, state)
                else:
                    count = 1
                values[number] = values.get(number, 0) + count
        if any(d < 0 for d in dims) or len(dims) > state["limits"].max_dims:
            raise _mismatch(self, "bad tensor dimensions")
        count = _bounded_product(dims, 1 << 62)
        if count is None:
            raise _mismatch(self, "bad tensor dimensions")
        present = (
            [n for n in values if values[n]]
            + (["raw"] if raw else [])
            + (["strings"] if strings else [])
        )
        if location == 1:
            if present:
                raise _mismatch(self, "external tensor also holds data")
            return
        if len(present) > 1:
            raise _mismatch(self, "tensor holds data in more than one field")
        if data_type == 8:
            if present and present != ["strings"] or strings != count:
                raise _mismatch(self, "string tensor does not match its shape")
            return
        if data_type not in ONNX_ELEMENT_BITS:
            raise _limit("ONNX tensor type that cannot be checked")
        if raw is not None:
            bits = ONNX_ELEMENT_BITS[data_type]
            if raw[1] != -(-count * bits // 8):
                raise _mismatch(self, "tensor data does not match its shape")
            ledger.payload_range(stream.reader, raw[0], raw[0] + raw[1])
            return
        if not present:
            if count:
                raise _mismatch(self, "tensor holds no data")
            return
        field_number, per_element = ONNX_TYPED_FIELD.get(data_type, (None, 1))
        if present != [field_number] or values[field_number] != count * per_element:
            raise _mismatch(self, "tensor data does not match its shape")

    def check(self, reader, limits, ledger):
        stream = Stream(reader)
        state = {"items": 0, "limits": limits, "ledger": ledger, "model_fields": []}
        self._message(stream, reader.size, "Model", state, 0)
        fields = state["model_fields"]
        if not fields or fields[0][0] != 1 or not 1 <= fields[0][1] <= 100:
            raise _mismatch(self, "does not start with an ONNX ir_version")
        if sum(1 for f, _ in fields if f == 7) != 1 or not any(
            f == 8 for f, _ in fields
        ):
            raise _mismatch(self, "no single graph and opset")


class Coverage:
    """Byte ranges of a file accounted for by a walk. ``finish`` checks the
    rest: zero bytes are filler; anything else is charged to the ledger as
    text."""

    def __init__(self, size: int):
        self.size = size
        self.ranges: list = []

    def add(self, start: int, end: int):
        if not 0 <= start <= end <= self.size:
            raise Truncated
        if end > start:
            self.ranges.append((start, end))

    def gaps(self) -> list:
        self.ranges.sort()
        gaps, cursor = [], 0
        for start, end in self.ranges:
            if start > cursor:
                gaps.append((cursor, start - cursor))
            cursor = max(cursor, end)
        if cursor < self.size:
            gaps.append((cursor, self.size - cursor))
        return gaps

    def finish(self, reader: ObjectReader, ledger: Ledger, what: str):
        gaps = self.gaps()
        total = sum(n for _, n in gaps)
        if total > 64 * 1024 * 1024:
            raise _limit("too many unaccounted bytes to check")
        if not gaps:
            return
        spans, where = coalesce(gaps)
        blobs = reader.read_many(spans)
        for (m, off), (_, n) in zip(where, gaps):
            piece = blobs[m][off : off + n]
            if piece.strip(b"\x00"):
                ledger.text(piece, what)


# TFLite tensor types -> bits per element.
TFLITE_TYPE_BITS = {
    0: 32,
    1: 16,
    2: 32,
    3: 8,
    4: 64,
    6: 8,
    7: 16,
    8: 64,
    9: 8,
    10: 64,
    11: 128,
    12: 64,
    15: 32,
    16: 16,
    17: 4,
    18: 16,
}
TFLITE_STRING = 5


class _FlatTable:
    def __init__(self, fb, pos):
        self.fb = fb
        self.pos = pos
        (soffset,) = struct.unpack("<i", fb.read(pos, 4))
        vtable = pos - soffset
        vt_size, size = struct.unpack("<HH", fb.read(vtable, 4))
        if vt_size < 4 or vt_size % 2 or vt_size > 4 + 2 * 256 or size < 4:
            raise _mismatch("tflite", "bad vtable")
        self.slots = struct.unpack(
            f"<{(vt_size - 4) // 2}H", fb.read(vtable + 4, vt_size - 4)
        )
        if any(s >= size for s in self.slots):
            raise _mismatch("tflite", "field outside its table")
        fb.cover.add(vtable, vtable + vt_size)
        fb.cover.add(pos, pos + size)

    def has(self, index):
        return index < len(self.slots) and self.slots[index] != 0

    def scalar(self, index, fmt, default=0):
        if not self.has(index):
            return default
        width = struct.calcsize(fmt)
        return struct.unpack(fmt, self.fb.read(self.pos + self.slots[index], width))[0]

    def target(self, index):
        if not self.has(index):
            return None
        at = self.pos + self.slots[index]
        return at + self.fb.u32(at)


class _FlatBuffer:
    def __init__(self, reader, cover, items_cap):
        self.reader = reader
        self.cover = cover
        self.items = 0
        self.items_cap = items_cap

    def read(self, pos, n):
        return self.reader.read_exact(pos, n)

    def u32(self, pos):
        return struct.unpack("<I", self.read(pos, 4))[0]

    def count(self, n=1):
        self.items += n
        if self.items > self.items_cap:
            raise _limit("too many FlatBuffer items to check")

    def table(self, pos):
        self.count()
        return _FlatTable(self, pos)

    def vector(self, table, index, width):
        """(start of elements, count) of a vector field, or (None, 0)."""
        at = table.target(index)
        if at is None:
            return None, 0
        n = self.u32(at)
        self.count(1)
        self.cover.add(at, at + 4 + n * width)
        return at + 4, n

    def tables(self, table, index):
        start, n = self.vector(table, index, 4)
        self.count(n)
        return [self.table(start + 4 * i + self.u32(start + 4 * i)) for i in range(n)]

    def ints(self, table, index, fmt="<i"):
        start, n = self.vector(table, index, struct.calcsize(fmt))
        if not n:
            return []
        return list(
            struct.unpack(f"<{n}{fmt[1:]}", self.read(start, n * struct.calcsize(fmt)))
        )

    def string(self, table, index):
        at = table.target(index)
        if at is None:
            return None
        n = self.u32(at)
        self.cover.add(at, at + 4 + n + 1)
        data = self.read(at + 4, n + 1)
        if data[-1:] != b"\x00":
            raise _mismatch("tflite", "string not terminated")
        return data[:-1]

    def bytes_vector(self, table, index):
        start, n = self.vector(table, index, 1)
        return (start, n) if start is not None else None


class TfliteValidator(Validator):
    """TFLite is a FlatBuffer. The model, its operator codes, subgraphs,
    tensors, operators, buffers, metadata and signatures are walked with the
    TFLite schema. Names, descriptions, custom options and metadata buffers
    are text; buffers of constant tensors must match the tensor's type and
    shape and are payload; string tensors are text. Bytes reached by no
    table, vector, string or buffer must be zero padding, or are text."""

    name = "tflite"
    extensions = (".tflite",)

    def check(self, reader, limits, ledger):
        head = reader.head()
        if len(head) < 8 or head[4:8] != b"TFL3":
            raise _mismatch(self, "missing TFL3 identifier")
        source = (
            reader
            if getattr(reader, "memory", None) is not None
            else BlockReader(reader)
        )
        cover = Coverage(reader.size)
        cover.add(0, 8)
        fb = _FlatBuffer(source, cover, limits.max_items)
        root = fb.u32(0)
        if not 8 <= root < reader.size:
            raise _mismatch(self, "bad root offset")
        model = fb.table(root)
        if model.scalar(0, "<I") != 3:
            raise _mismatch(self, "not schema version 3")
        if len(model.slots) > 8:
            raise _limit("TFLite model fields that cannot be checked")
        for code in fb.tables(model, 1):
            ledger.name(fb.string(code, 1) or b"", "operator codes")
        buffers = fb.tables(model, 4)
        if len(buffers) > limits.max_tensors:
            raise _limit("too many buffers to check")
        use = {}  # buffer index -> ("payload", bytes expected) | ("text",)
        for subgraph in fb.tables(model, 2):
            ledger.name(fb.string(subgraph, 4) or b"", "names")
            fb.ints(subgraph, 1)
            fb.ints(subgraph, 2)
            for tensor in fb.tables(subgraph, 0):
                self._tensor(fb, tensor, use, ledger, limits)
            for op in fb.tables(subgraph, 3):
                self._operator(fb, op, reader, ledger)
        description = fb.string(model, 3)
        if description:
            ledger.text(description, "description")
        fb.ints(model, 5)
        for meta in fb.tables(model, 6):
            ledger.name(fb.string(meta, 0) or b"", "metadata names")
            if meta.has(1):
                use[meta.scalar(1, "<I")] = ("text",)
        for signature in fb.tables(model, 7):
            for index in (0, 1):
                for item in fb.tables(signature, index):
                    ledger.name(fb.string(item, 0) or b"", "signature names")
            ledger.name(fb.string(signature, 2) or b"", "signature names")
            ledger.name(fb.string(signature, 3) or b"", "signature names")
        for index, buffer in enumerate(buffers):
            self._buffer(fb, buffer, use.get(index), reader, ledger)
        cover.finish(source, ledger, "unparsed bytes")

    def _tensor(self, fb, tensor, use, ledger, limits):
        if tensor.has(6):
            raise _limit("sparse TFLite tensors cannot be checked")
        shape = fb.ints(tensor, 0)
        fb.ints(tensor, 7)
        ledger.name(fb.string(tensor, 3) or b"", "tensor names")
        kind = tensor.scalar(1, "<b")
        quant = tensor.target(4)
        if quant is not None:
            q = fb.table(quant)
            for index, fmt in ((0, "<f"), (1, "<f"), (2, "<f"), (3, "<q")):
                fb.ints(q, index, fmt)
            if q.has(5):
                custom = fb.table(q.target(5))
                span = fb.bytes_vector(custom, 0)
                if span:
                    ledger.text(fb.read(*span), "custom quantization")
        for variant in fb.tables(tensor, 9):
            fb.ints(variant, 0)
        buffer = tensor.scalar(2, "<I")
        if buffer == 0:
            return
        if kind == TFLITE_STRING:
            use[buffer] = ("text",)
            return
        bits = TFLITE_TYPE_BITS.get(kind)
        count = _bounded_product([max(d, 0) for d in shape], 1 << 62)
        expected = -(-count * bits // 8) if bits and count is not None else None
        previous = use.get(buffer)
        if previous is None or previous == ("payload", expected):
            use[buffer] = ("payload", expected)
        else:
            use[buffer] = ("text",)

    def _operator(self, fb, op, reader, ledger):
        fb.ints(op, 1)
        fb.ints(op, 2)
        fb.ints(op, 8)
        start, n = fb.vector(op, 7, 1)
        for index in (4, 12):
            at = op.target(index)
            if at is not None:
                fb.table(at)
        span = fb.bytes_vector(op, 5)
        if span:
            ledger.text(fb.read(*span), "custom options")
        size = op.scalar(10, "<Q")
        if size:
            offset = op.scalar(9, "<Q")
            fb.cover.add(offset, offset + size)
            ledger.reserve(size, "custom options")
            ledger.text(reader.read_exact(offset, size), "custom options")

    def _buffer(self, fb, buffer, use, reader, ledger):
        span = fb.bytes_vector(buffer, 0)
        start, n = span if span else (None, 0)
        offset, size = buffer.scalar(1, "<Q"), buffer.scalar(2, "<Q")
        if offset > 1 and size:
            if n:
                raise _mismatch(self, "buffer has data twice")
            start, n = offset, size
            fb.cover.add(start, start + n)
        if not n:
            return
        if use is not None and use[0] == "payload" and use[1] == n:
            ledger.payload_range(reader, start, start + n)
            return
        ledger.reserve(n, "buffers")
        ledger.text(reader.read_exact(start, n), "buffers")


HDF5_MAGIC = b"\x89HDF\r\n\x1a\n"


class _Hdf5:
    """A walk of an HDF5 file written with the original file format
    (superblock version 0 or 1, version 1 object headers, symbol-table
    groups): every object reachable from the root group, its messages,
    attributes, B-tree nodes, symbol-table nodes, local and global heaps and
    dataset storage are parsed and their bytes recorded."""

    UNDEFINED = None

    def __init__(self, reader, limits, ledger, validator):
        self.reader = reader
        self.src = (
            reader
            if getattr(reader, "memory", None) is not None
            else BlockReader(reader)
        )
        self.limits = limits
        self.ledger = ledger
        self.validator = validator
        self.cover = Coverage(reader.size)
        self.items = 0
        self.seen_headers: set = set()
        self.heaps: dict = {}
        self.collections: dict = {}
        self.root_links: list = []
        self.root_attributes: list = []
        self.attribute_names: set = set()

    # -- primitives ---------------------------------------------------------

    def fail(self, detail):
        return _mismatch(self.validator, detail)

    def read(self, pos, n):
        return self.src.read_exact(pos, n)

    def count(self):
        self.items += 1
        if self.items > self.limits.max_items:
            raise _limit("too many HDF5 objects to check")

    def unpack_offset(self, data, at):
        value = int.from_bytes(data[at : at + self.O], "little")
        return None if value == (1 << (8 * self.O)) - 1 else value

    def unpack_length(self, data, at):
        return int.from_bytes(data[at : at + self.L], "little")

    # -- superblock ---------------------------------------------------------

    def superblock(self):
        head = self.read(0, min(self.reader.size, 256))
        if head[:8] != HDF5_MAGIC:
            raise self.fail("missing HDF5 signature at the start")
        version = head[8]
        if version in (2, 3):
            raise _limit("HDF5 superblock version that cannot be checked")
        if version not in (0, 1):
            raise self.fail("unknown superblock version")
        if head[9:12] != b"\x00\x00\x00" or head[12] != 0 or head[15] != 0:
            raise _limit("HDF5 format variant that cannot be checked")
        self.O, self.L = head[13], head[14]
        if self.O not in (4, 8) or self.L not in (4, 8):
            raise self.fail("bad superblock sizes")
        self.leaf_k, self.internal_k = struct.unpack("<HH", head[16:20])
        at = 24
        self.chunk_k = 32
        if version == 1:
            (self.chunk_k,) = struct.unpack("<H", head[24:26])
            at = 28
        if not self.leaf_k or not self.internal_k or not self.chunk_k:
            raise self.fail("bad B-tree sizes")
        base = self.unpack_offset(head, at)
        free_space = self.unpack_offset(head, at + self.O)
        eof = self.unpack_offset(head, at + 2 * self.O)
        driver = self.unpack_offset(head, at + 3 * self.O)
        if base != 0 or eof != self.reader.size:
            raise self.fail("file length does not match the superblock")
        if free_space is not None or driver is not None:
            raise _limit("HDF5 free-space or driver blocks cannot be checked")
        entry_at = at + 4 * self.O
        end = entry_at + 2 * self.O + 24
        self.cover.add(0, end)
        root_header = self.unpack_offset(head, entry_at + self.O)
        return root_header

    # -- objects ------------------------------------------------------------

    def object_header(self, address, path, depth=0):
        """Messages of the object header at ``address``: list of
        (type, data, absolute data offset)."""
        if address is None or address in self.seen_headers:
            raise self.fail("bad or repeated object header")
        if depth > 64:
            raise _limit("HDF5 groups nested too deeply")
        self.seen_headers.add(address)
        self.count()
        prefix = self.read(address, 16)
        version, _, n_messages, _, header_size = struct.unpack("<BBHII", prefix[:12])
        if version != 1:
            raise _limit("HDF5 object header version that cannot be checked")
        blocks = [(address + 16, header_size)]
        self.cover.add(address, address + 12)
        messages = []
        while blocks:
            start, size = blocks.pop(0)
            data = self.read(start, size)
            pos = 0
            while pos < size:
                if pos + 8 > size:
                    raise self.fail("object header message runs past its block")
                kind, length, flags = struct.unpack("<HHB", data[pos : pos + 5])
                if flags & 0x02:
                    raise _limit("HDF5 shared messages cannot be checked")
                body = data[pos + 8 : pos + 8 + length]
                if len(body) != length or length % 8:
                    raise self.fail("bad object header message")
                if data[pos + 5 : pos + 8].strip(b"\x00"):
                    raise self.fail("object header message reserved bytes hold data")
                self.cover.add(start + pos, start + pos + 8)
                if kind == 0x0010:
                    cont = self.unpack_offset(body, 0)
                    cont_len = self.unpack_length(body, self.O)
                    blocks.append((cont, cont_len))
                    self.cover.add(start + pos + 8, start + pos + 8 + length)
                elif kind != 0:
                    messages.append((kind, body, start + pos + 8, flags))
                pos += 8 + length
                if len(messages) > 4096:
                    raise _limit("too many HDF5 messages to check")
        return messages

    def mark(self, offset, length):
        self.cover.add(offset, offset + length)

    def slack(self, body, used, offset):
        """Bytes after a message's parsed content must be zero."""
        if body[used:].strip(b"\x00"):
            raise self.fail("object header message holds more than its content")
        self.mark(offset, len(body))

    # -- messages -----------------------------------------------------------

    def dataspace(self, body):
        version, rank, flags = body[0], body[1], body[2]
        if version == 1:
            at = 8
        elif version == 2:
            at = 4
            if body[3] == 2:
                return None, at
            if body[3] == 0:
                return [], at
        else:
            raise _limit("HDF5 dataspace version that cannot be checked")
        if rank > self.limits.max_dims or flags & ~0x01:
            raise self.fail("bad dataspace")
        dims = [self.unpack_length(body, at + i * self.L) for i in range(rank)]
        at += rank * self.L
        if flags & 1:
            at += rank * self.L
        return dims, at

    def datatype(self, body, at=0):
        """(class, size, used length, base type for variable length)."""
        cls_version = body[at]
        cls, version = cls_version & 0x0F, cls_version >> 4
        (size,) = struct.unpack("<I", body[at + 4 : at + 8])
        if version not in (1, 2, 3):
            raise self.fail("bad datatype")
        if cls in (0, 4):
            return cls, size, 12, None
        if cls == 1:
            return cls, size, 20, None
        if cls == 3:
            return cls, size, 8, None
        if cls == 9:
            base = self.datatype(body, at + 8)
            if not body[at + 1] & 0x0F == 1 or base[0] != 0 or base[1] != 1:
                raise _limit("HDF5 variable-length type that cannot be checked")
            return cls, size, 8 + base[2], base
        raise _limit("HDF5 datatype that cannot be checked")

    def element_payload(self, cls, data, what):
        if cls == 3:
            self.ledger.text(b"\n".join(data.split(b"\x00")), what)
        else:
            self.ledger.payload_bytes(data, what)

    def vlen_strings(self, data, count):
        """Variable-length strings: each element names a global heap object."""
        width = 4 + self.O + 4
        if len(data) < count * width:
            raise self.fail("bad variable-length data")
        for i in range(count):
            element = data[i * width : (i + 1) * width]
            (length,) = struct.unpack("<I", element[:4])
            collection = self.unpack_offset(element, 4)
            (index,) = struct.unpack("<I", element[4 + self.O :])
            if collection is None and length == 0:
                continue
            value = self.global_object(collection, index)
            if len(value) != length:
                raise self.fail("bad variable-length string")
            self.ledger.text(value, "strings")

    def attribute(self, body, offset):
        version = body[0]
        name_size, type_size, space_size = struct.unpack("<HHH", body[2:8])
        if version == 1:
            pad = lambda n: -(-n // 8) * 8  # noqa: E731
            at = 8
        elif version in (2, 3):
            pad = lambda n: n  # noqa: E731
            at = 8 + (1 if version == 3 else 0)
        else:
            raise _limit("HDF5 attribute version that cannot be checked")
        name = body[at : at + name_size]
        if not name.endswith(b"\x00"):
            raise self.fail("bad attribute name")
        self.ledger.name(name[:-1], "attribute names")
        self.attribute_names.add(name[:-1])
        at += pad(name_size)
        cls, size, used, base = self.datatype(body, at)
        if used > type_size:
            raise self.fail("bad attribute datatype")
        at += pad(type_size)
        dims, _ = self.dataspace(body[at : at + space_size])
        at += pad(space_size)
        count = 0 if dims is None else (_bounded_product(dims, 1 << 40) or 0)
        nbytes = count * size
        data = body[at : at + nbytes]
        if len(data) != nbytes:
            raise self.fail("attribute data does not match its shape")
        if cls == 9:
            self.vlen_strings(data, count)
        else:
            self.element_payload(cls, data, "attributes")
        self.slack(body, at + nbytes, offset)
        return name[:-1]

    def filters(self, body):
        version, n = body[0], body[1]
        at = 8 if version == 1 else 2
        ids = []
        for _ in range(n):
            (fid,) = struct.unpack("<H", body[at : at + 2])
            if version == 1 or fid >= 256:
                (name_len,) = struct.unpack("<H", body[at + 2 : at + 4])
                _, n_values = struct.unpack("<HH", body[at + 4 : at + 8])
                at += 8 + (-(-name_len // 8) * 8 if version == 1 else name_len)
            else:
                _, n_values = struct.unpack("<HH", body[at + 2 : at + 6])
                at += 6
            at += 4 * n_values
            if version == 1 and n_values % 2:
                at += 4
            ids.append(fid)
        if any(f not in (1, 2, 3) for f in ids):
            raise _limit("HDF5 filter that cannot be checked")
        return ids, at

    # -- groups -------------------------------------------------------------

    def local_heap(self, address):
        if address in self.heaps:
            return self.heaps[address]
        head = self.read(address, 8 + 2 * self.L + self.O)
        if head[:4] != b"HEAP" or head[4] != 0:
            raise self.fail("bad local heap")
        size = self.unpack_length(head, 8)
        free = self.unpack_length(head, 8 + self.L)
        data_at = self.unpack_offset(head, 8 + 2 * self.L)
        self.mark(address, len(head))
        data = self.read(data_at, size)
        undefined = (1 << (8 * self.L)) - 1
        while free not in (undefined, 1):
            if free + 2 * self.L > size:
                raise self.fail("bad local heap free list")
            self.mark(data_at + free, 2 * self.L)
            nxt = self.unpack_length(data, free)
            if nxt not in (undefined, 1) and nxt <= free:
                raise self.fail("bad local heap free list")
            free = nxt
        self.heaps[address] = (data_at, data)
        return self.heaps[address]

    def heap_name(self, heap, offset):
        data_at, data = heap
        end = data.find(b"\x00", offset)
        if end < 0:
            raise self.fail("bad link name")
        self.mark(data_at + offset, -(-(end + 1 - offset) // 8) * 8)
        return data[offset:end]

    def group_btree(self, address, heap, links, depth=0):
        if depth > 32:
            raise self.fail("B-tree too deep")
        self.count()
        head = self.read(address, 8 + 2 * self.O)
        if head[:4] != b"TREE" or head[4] != 0:
            raise self.fail("bad group B-tree node")
        level, used = head[5], struct.unpack("<H", head[6:8])[0]
        if used > 2 * self.internal_k:
            raise self.fail("bad group B-tree node")
        body_len = (used + 1) * self.L + used * self.O
        entries = self.read(address + len(head), body_len)
        self.mark(address, len(head) + body_len)
        for i in range(used):
            child = self.unpack_offset(entries, (i + 1) * self.L + i * self.O)
            if level:
                self.group_btree(child, heap, links, depth + 1)
            else:
                self.symbol_node(child, heap, links)

    def symbol_node(self, address, heap, links):
        self.count()
        head = self.read(address, 8)
        if head[:4] != b"SNOD" or head[4] != 1:
            raise self.fail("bad symbol table node")
        (n,) = struct.unpack("<H", head[6:8])
        if n > 2 * self.leaf_k:
            raise self.fail("bad symbol table node")
        width = 2 * self.O + 24
        entries = self.read(address + 8, n * width)
        self.mark(address, 8 + n * width)
        for i in range(n):
            entry = entries[i * width : (i + 1) * width]
            name = self.heap_name(heap, self.unpack_offset(entry, 0))
            self.ledger.name(name, "link names")
            links.append((name, self.unpack_offset(entry, self.O)))

    def group_links(self, messages):
        links = []
        for kind, body, offset, _ in messages:
            if kind == 0x0011:
                btree = self.unpack_offset(body, 0)
                heap = self.local_heap(self.unpack_offset(body, self.O))
                self.slack(body, 2 * self.O, offset)
                self.group_btree(btree, heap, links)
            elif kind == 0x0006:
                links.append(self.link_message(body, offset))
            elif kind == 0x0002:
                heap = self.unpack_offset(body, 2 + (8 if body[1] & 1 else 0))
                if heap is not None:
                    raise _limit("HDF5 dense link storage cannot be checked")
                self.mark(offset, len(body))
        return links

    def link_message(self, body, offset):
        version, flags = body[0], body[1]
        if version != 1 or flags & 0x08 and body[2] != 0:
            raise _limit("HDF5 link that cannot be checked")
        at = (
            2
            + (1 if flags & 0x08 else 0)
            + (8 if flags & 0x04 else 0)
            + (1 if flags & 0x10 else 0)
        )
        width = 1 << (flags & 0x03)
        n = int.from_bytes(body[at : at + width], "little")
        at += width
        name = body[at : at + n]
        self.ledger.name(name, "link names")
        at += n
        target = self.unpack_offset(body, at)
        self.slack(body, at + self.O, offset)
        return name, target

    # -- datasets -----------------------------------------------------------

    def dataset(self, messages, path):
        space = dtype = layout = None
        filter_ids = []
        for kind, body, offset, _ in messages:
            if kind == 0x0001:
                space, used = self.dataspace(body)
                self.slack(body, used, offset)
            elif kind == 0x0003:
                dtype = self.datatype(body)
                self.slack(body, dtype[2], offset)
            elif kind == 0x0008:
                layout = (body, offset)
            elif kind == 0x000B:
                filter_ids, used = self.filters(body)
                self.slack(body, used, offset)
        if space is None or dtype is None or layout is None:
            raise self.fail("dataset without dataspace, datatype or layout")
        cls, size, _, _ = dtype
        if cls == 9:
            raise _limit("HDF5 variable-length datasets cannot be checked")
        count = _bounded_product(space, 1 << 50)
        if count is None:
            raise self.fail("bad dataset shape")
        nbytes = count * size
        body, offset = layout
        if body[0] != 3:
            raise _limit("HDF5 layout version that cannot be checked")
        layout_class = body[1]
        if layout_class == 0:
            (n,) = struct.unpack("<H", body[2:4])
            if n != nbytes:
                raise self.fail("dataset data does not match its shape")
            self.element_payload(cls, body[4 : 4 + n], "dataset")
            self.slack(body, 4 + n, offset)
        elif layout_class == 1:
            address = self.unpack_offset(body, 2)
            length = self.unpack_length(body, 2 + self.O)
            self.slack(body, 2 + self.O + self.L, offset)
            if filter_ids:
                raise self.fail("filters on contiguous data")
            if address is None:
                if length not in (0, nbytes):
                    raise self.fail("dataset data does not match its shape")
                return
            if length != nbytes:
                raise self.fail("dataset data does not match its shape")
            self.mark(address, length)
            if cls == 3:
                self.ledger.reserve(length, "string datasets")
                self.element_payload(
                    cls, self.reader.read_exact(address, length), "dataset"
                )
            else:
                self.ledger.payload_range(self.reader, address, address + length)
        elif layout_class == 2:
            rank = body[2]
            address = self.unpack_offset(body, 3)
            dims = struct.unpack(f"<{rank}I", body[3 + self.O : 3 + self.O + 4 * rank])
            self.slack(body, 3 + self.O + 4 * rank, offset)
            if not dims or dims[-1] != size or rank != len(space) + 1:
                raise self.fail("bad chunk layout")
            if cls == 3:
                self.ledger.reserve(nbytes, "string datasets")
            if address is not None:
                self.chunk_btree(address, rank, filter_ids, cls, dims)
        else:
            raise _limit("HDF5 layout that cannot be checked")

    def chunk_btree(self, address, rank, filter_ids, cls, dims, depth=0):
        if depth > 32:
            raise self.fail("B-tree too deep")
        self.count()
        head = self.read(address, 8 + 2 * self.O)
        if head[:4] != b"TREE" or head[4] != 1:
            raise self.fail("bad chunk B-tree node")
        level, used = head[5], struct.unpack("<H", head[6:8])[0]
        if used > 2 * self.chunk_k:
            raise self.fail("bad chunk B-tree node")
        key = 8 + 8 * rank
        body_len = (used + 1) * key + used * self.O
        entries = self.read(address + len(head), body_len)
        self.mark(address, len(head) + body_len)
        chunk_bytes = _bounded_product(dims, 1 << 40)
        for i in range(used):
            k = i * (key + self.O)
            size, mask = struct.unpack("<II", entries[k : k + 8])
            child = self.unpack_offset(entries, k + key)
            if level:
                self.chunk_btree(child, rank, filter_ids, cls, dims, depth + 1)
                continue
            self.mark(child, size)
            if not filter_ids or mask:
                if size != chunk_bytes or mask:
                    raise self.fail("chunk does not match its shape")
                if cls == 3:
                    self.element_payload(
                        cls, self.reader.read_exact(child, size), "dataset"
                    )
                else:
                    self.ledger.payload_range(self.reader, child, child + size)
                continue
            data = self.reader.read_exact(child, size)
            if 3 in filter_ids:
                data = data[:-4]
            if 1 in filter_ids:
                inflater = zlib.decompressobj()
                data = inflater.decompress(data, chunk_bytes + 1)
                if not inflater.eof or inflater.unused_data or len(data) != chunk_bytes:
                    raise self.fail("chunk does not inflate to its shape")
            if 2 in filter_ids:
                width = dims[-1]
                planes = [
                    data[j * (len(data) // width) : (j + 1) * (len(data) // width)]
                    for j in range(width)
                ]
                data = bytes(b for group in zip(*planes) for b in group)
            self.element_payload(cls, data, "dataset")

    # -- global heap --------------------------------------------------------

    def global_object(self, address, index):
        if address not in self.collections:
            head = self.read(address, 8 + self.L)
            if head[:4] != b"GCOL" or head[4] != 1:
                raise self.fail("bad global heap")
            size = self.unpack_length(head, 8)
            data = self.read(address, size)
            objects = {}
            at = 8 + self.L
            at = -(-at // 8) * 8
            while at + 8 + self.L <= size:
                obj_index, _ = struct.unpack("<HH", data[at : at + 4])
                length = self.unpack_length(data, at + 8)
                if obj_index == 0:
                    break
                objects[obj_index] = (
                    address + at,
                    8 + self.L + -(-length // 8) * 8,
                    data[at + 8 + self.L : at + 8 + self.L + length],
                )
                at += 8 + self.L + -(-length // 8) * 8
            self.mark(address, 8 + self.L)
            self.collections[address] = objects
        objects = self.collections[address]
        if index not in objects:
            raise self.fail("bad global heap reference")
        start, length, value = objects[index]
        self.mark(start, length)
        return value

    # -- walk ---------------------------------------------------------------

    def walk(self):
        root = self.superblock()
        queue = [(root, b"", 0)]
        while queue:
            address, path, depth = queue.pop(0)
            messages = self.object_header(address, path, depth)
            kinds = {kind for kind, _, _, _ in messages}
            attributes = []
            for kind, body, offset, _ in messages:
                if kind == 0x000C:
                    attributes.append(self.attribute(body, offset))
                elif kind == 0x000D:
                    self.ledger.text(body.rstrip(b"\x00"), "comments")
                    self.mark(offset, len(body))
                elif kind == 0x0015:
                    if (
                        self.unpack_offset(body, 2 + (2 if body[1] & 1 else 0))
                        is not None
                    ):
                        raise _limit("HDF5 dense attribute storage cannot be checked")
                    self.mark(offset, len(body))
                elif kind in (0x0012, 0x000E, 0x0005, 0x0004, 0x0016, 0x000A):
                    self.mark(offset, len(body))
                elif kind not in (
                    0x0001,
                    0x0003,
                    0x0008,
                    0x000B,
                    0x0011,
                    0x0006,
                    0x0002,
                ):
                    raise _limit("HDF5 message that cannot be checked")
            if path == b"":
                self.root_attributes = attributes
            if 0x0008 in kinds:
                self.dataset(messages, path)
                continue
            links = self.group_links(messages)
            if path == b"":
                self.root_links = [name for name, _ in links]
            for name, target in links:
                if target in self.seen_headers:
                    raise _limit("HDF5 hard links to one object cannot be checked")
                queue.append((target, path + b"/" + name, depth + 1))
        self.cover.finish(self.src, self.ledger, "unparsed bytes")


class Hdf5Validator(Validator):
    """HDF5 in the original file format, walked from the root group: every
    group, link, attribute and dataset with its storage. Link names and
    attribute names are text; string attributes and string datasets are
    text; numeric datasets must match their type and shape and are payload.
    The file must be a Keras model: Keras 3 weights ("layers" and "vars"
    links in the root group) or a Keras 2 saved model or weights file
    ("keras_version", "model_config" or "layer_names" attributes on the root
    group). Other HDF5 files are refused."""

    name = "hdf5"
    extensions = (".h5",)
    KERAS_ATTRIBUTES = {b"keras_version", b"model_config", b"layer_names"}
    KERAS3_LINKS = {b"layers", b"vars"}
    PANDAS_ATTRIBUTES = {b"pandas_type", b"pandas_version"}

    def check(self, reader, limits, ledger):
        walk = _Hdf5(reader, limits, ledger, self)
        walk.walk()
        names = set(walk.root_attributes)
        if walk.attribute_names & self.PANDAS_ATTRIBUTES:
            raise _refuse("pandas table store", DATA_NOT_MODEL)
        if not (names & self.KERAS_ATTRIBUTES) and not self.KERAS3_LINKS <= set(
            walk.root_links
        ):
            raise _refuse("no Keras model found", DATA_NOT_MODEL)


class KerasValidator(Validator):
    """A .keras archive: metadata.json and config.json (every key and string
    is text), the HDF5 weights member (walked in full; Keras 3 layout) and,
    optionally, assets (text)."""

    name = "keras"
    extensions = (".keras",)
    MEMBERS = {"metadata.json", "config.json"}
    WEIGHTS = "model.weights.h5"

    def check(self, reader, limits, ledger):
        entries = read_zip(reader, self, limits)
        by_name = {e.name: e for e in entries}
        assets = [e for e in entries if e.name.startswith("assets/")]
        others = set(by_name) - self.MEMBERS - {self.WEIGHTS} - {e.name for e in assets}
        if "model.weights.npz" in others:
            raise _limit("NumPy weights archives cannot be checked")
        if others or not self.MEMBERS <= set(by_name) or self.WEIGHTS not in by_name:
            raise _mismatch(self, "archive members are not exactly a Keras model")
        for entry in sorted(entries, key=lambda e: e.local_header_offset):
            ledger.name(entry.raw_name, "member names")
            if entry.name in self.MEMBERS:
                data = member_bytes(reader, entry, limits.header_max_bytes * 4, self)
                parsed = parse_json(data, self, entry.name)
                key = "class_name" if entry.name == "config.json" else "keras_version"
                if not isinstance(parsed, dict) or key not in parsed:
                    raise _mismatch(
                        self, f"{entry.name} is not Keras {entry.name[:-5]}"
                    )
                charge_json(ledger, parsed, entry.name)
            elif entry.name == self.WEIGHTS:
                if entry.method == 0:
                    ledger.note_unchecked(
                        "zip_crc_weights_member", "zip CRC of the weights member"
                    )
                weights = _Hdf5(
                    member_reader(reader, entry, limits, self), limits, ledger, self
                )
                weights.walk()
                if not Hdf5Validator.KERAS3_LINKS <= set(weights.root_links):
                    raise _mismatch(self, "weights member is not Keras weights")
            else:
                ledger.reserve(entry.uncompressed_size, "assets")
                ledger.text(
                    member_bytes(reader, entry, limits.header_max_bytes, self), "assets"
                )


TORCH_LEGACY_MAGIC = b"\x80\x02\x8a\x0a\x6c\xfc\x9c\x46\xf9\x20\x6a\xa8\x50\x19"
_TORCH_SMALL = re.compile(
    r"^(version|byteorder|\.format_version|\.storage_alignment|\.data/version"
    r"|\.data/serialization_id)$"
)
_TORCH_STORAGE = re.compile(r"^(data|constants|traced_inputs)/(\d+)$")
_TORCH_PICKLES = {
    "data.pkl": "data",
    "constants.pkl": "constants",
    "traced_inputs.pkl": "traced_inputs",
}
_TORCH_CODE = re.compile(r"^code/[\w./-]+\.py$")
_TORCH_CODE_PICKLE = re.compile(r"^code/[\w./-]+\.(debug_pkl|pkl)$")
_TORCH_EXTRA = re.compile(r"^extra/[\w./-]+$")


def _storage_bytes(declared, validator) -> int:
    cls, numel = declared
    size = TORCH_STORAGE_BYTES.get(cls or "")
    if size is None or numel is None or numel < 0:
        raise _limit("PyTorch storage type that cannot be checked")
    return size * numel


class PytorchValidator(Validator):
    """torch.save and TorchScript archives (zip, one top-level folder), and
    the legacy pickle-stream format. Every pickle in the archive (data,
    constants, traced inputs and code debug pickles) is walked; code and
    extra files are text; every tensor data member must be declared by a
    persistent id with its storage type and element count, and is
    payload."""

    name = "pytorch"
    extensions = (".pt", ".pth")

    def check(self, reader, limits, ledger):
        if reader.head().startswith(TORCH_LEGACY_MAGIC):
            return self._check_legacy(reader, limits, ledger)
        entries = sorted(
            read_zip(reader, self, limits), key=lambda e: e.local_header_offset
        )
        prefixes = {e.name.split("/", 1)[0] for e in entries}
        if len(prefixes) != 1 or any("/" not in e.name for e in entries):
            raise _mismatch(self, "archive has more than one top-level folder")
        prefix = prefixes.pop() + "/"
        ledger.name(prefix, "member names")
        pickles, small, storages, text = {}, [], {}, []
        for entry in entries:
            rest = entry.name[len(prefix) :]
            ledger.name(rest, "member names")
            storage = _TORCH_STORAGE.match(rest)
            if rest in _TORCH_PICKLES or _TORCH_CODE_PICKLE.match(rest):
                pickles[rest] = entry
            elif _TORCH_SMALL.match(rest):
                small.append(entry)
            elif storage:
                if entry.method != 0:
                    raise _mismatch(self, "tensor data member is compressed")
                storages[(storage.group(1), storage.group(2))] = entry
            elif _TORCH_CODE.match(rest) or _TORCH_EXTRA.match(rest):
                text.append(entry)
            else:
                raise _mismatch(self, "archive member not part of a PyTorch file")
        if "data.pkl" not in pickles:
            raise _mismatch(self, "no data.pkl in the archive")
        for entry in small:
            if entry.uncompressed_size > 64:
                raise _mismatch(self, "version file too large")
        for content in members_bytes(reader, small, 64, self):
            if not re.fullmatch(rb"[\w.\-]*\n?", content):
                raise _mismatch(self, "version file is not a version")
        for entry in text:
            ledger.reserve(entry.uncompressed_size, "code and extra files")
        for entry, content in zip(
            text, members_bytes(reader, text, limits.scan_bytes, self)
        ):
            if entry.name.endswith(".py"):
                ledger.code(content, "code")
            else:
                ledger.text(content, "extra files")
        declared = {}
        for rest, entry in pickles.items():
            data = member_bytes(reader, entry, limits.scan_bytes, self)
            walk = walk_pickle_bytes(data, limits, ledger, rest, self)
            if rest == "data.pkl":
                judge_pickle_walk(walk, limits, require_complete=True)
            elif walk.table_global:
                raise _refuse(
                    f"holds a data table ({walk.table_global})", KEEPS_TRAINING_DATA
                )
            folder = _TORCH_PICKLES.get(rest)
            for key, value in walk.storages.items():
                if folder:
                    declared.setdefault((folder, key), value)
        for (folder, key), entry in storages.items():
            if (folder, key) not in declared:
                raise _mismatch(self, "tensor data member not declared by any tensor")
            if entry.uncompressed_size and entry.uncompressed_size != _storage_bytes(
                declared[(folder, key)], self
            ):
                raise _mismatch(self, "tensor data member does not match its storage")
            ledger.payload_range(reader, entry.data_start, entry.data_end)
        if storages:
            ledger.note_unchecked(
                "zip_crc_tensor_members", "zip CRC of the tensor data members"
            )

    def _check_legacy(self, reader, limits, ledger):
        stream = Stream(reader)
        try:
            for _ in range(3):
                if not walk_pickle(stream, limits, ledger).complete:
                    raise _mismatch(self, "legacy preamble does not parse")
            walk = walk_pickle(stream, limits, ledger)
            judge_pickle_walk(walk, limits, require_complete=True)
            keys = walk_pickle(stream, limits, ledger)
            if not keys.complete:
                raise _mismatch(self, "legacy storage list does not parse")
            names = keys.short_strings
            if sorted(names) != sorted(walk.storages) or len(set(names)) != len(names):
                raise _mismatch(self, "legacy storages do not match the tensors")
            for key in names:
                (numel,) = struct.unpack("<q", stream.read(8))
                expected = _storage_bytes(walk.storages[key], self)
                cls_size = TORCH_STORAGE_BYTES[walk.storages[key][0]]
                if numel * cls_size != expected:
                    raise _mismatch(self, "legacy storage does not match its tensor")
                ledger.payload_in_stream(stream, expected, "tensor data")
        except Truncated:
            raise _mismatch(self, "legacy pickles do not parse")
        if not stream.at_end():
            raise _mismatch(self, "bytes after the legacy storages")


class PickleValidator(Validator):
    """A binary pickle (protocol 2 to 5) walked to its STOP, which must end
    the file."""

    name = "pickle"
    extensions = (".pkl",)

    def check(self, reader, limits, ledger):
        if not _is_pickle_start(reader.head()):
            raise _mismatch(self, "not a binary pickle (protocol 2 to 5)")
        stream = Stream(reader)
        walk = walk_pickle(stream, limits, ledger)
        judge_pickle_walk(walk, limits, require_complete=True)
        if stream.pos != reader.size:
            raise _mismatch(self, "bytes after the end of the pickle")


def _check_stream_size(reader, kind: str, limits: Limits):
    """A compressed file is read and decompressed whole: one larger than the
    read budget (or, for the pure-Python LZ4 decoder, than lz4_max_bytes)
    cannot be checked within the limits."""
    if reader.size > limits.read_budget_bytes:
        raise _limit("compressed file larger than the checks can read")
    if kind == "lz4" and reader.size > limits.lz4_max_bytes:
        raise _limit("LZ4-compressed file larger than the checks can read")


class JoblibValidator(Validator):
    """joblib files are pickles, optionally compressed (zlib, gzip, bz2, xz,
    lzma, lz4), with NumPy array data written raw between pickle opcodes. The
    whole stream is walked; each array's data is classified by its wrapper's
    shape and dtype, and the compressed stream must end with the file."""

    name = "joblib"
    extensions = (".joblib",)

    def check(self, reader, limits, ledger):
        head = reader.head()
        if _is_pickle_start(head):
            stream = Stream(reader)
            compressed = False
        else:
            kind = compression_of(head)
            if kind is None:
                raise _mismatch(self, "not a pickle or a compressed pickle")
            _check_stream_size(reader, kind, limits)
            try:
                start = DecompressedStream(reader, kind, 64).read(2)
            except (Truncated,) + DECOMPRESSION_ERRORS:
                raise _mismatch(self, "compressed stream does not hold a pickle")
            if not _is_pickle_start(start):
                raise _mismatch(self, "compressed stream does not hold a pickle")
            stream = DecompressedStream(reader, kind, limits.decompressed_max_bytes)
            compressed = True
        try:
            walk = walk_pickle(stream, limits, ledger, joblib_arrays=True)
            judge_pickle_walk(walk, limits, require_complete=True)
            at_end = stream.at_end() if compressed else stream.pos == reader.size
            if not at_end:
                raise _mismatch(self, "bytes after the end of the pickle")
        except Truncated:
            raise _limit("pickle could not be read to the end")


# --------------------------------------------------------------------------
# R serialisation (.rds)
# --------------------------------------------------------------------------


class _Unsupported(Exception):
    pass


DATA_FRAME_CLASSES = {"data.frame", "tbl_df", "tbl", "data.table"}
R_STRIP_HINT = (
    "fitted R models commonly keep their training data; remove it before "
    "export with butcher::butcher(fit), or by removing the components that "
    "hold it (fit$model, fit$data, fit$y, fit$residuals, fit$fitted.values, "
    "fit$effects, fit$qr$qr)"
)


class _XdrWalker:
    """Walks R's XDR serialisation item by item. Every string (CHARSXP) is
    text; atomic vector data is payload; R's reference table keeps short
    symbol names so that symbols written as references can be named. Every
    object's attributes are read: a data frame anywhere, or a list holding
    two or more equal-length vectors of at least ``limits.r_table_rows``
    elements anywhere, refuses the file. Byte-compiled function bodies are
    walked through, so the constants they carry are checked by the same
    rules. A header read ahead is handed back with ``flags=``."""

    NILVALUE = 254
    REF = 255
    ALTREP = 238
    BYTECODE = 21
    BCREPDEF = 244
    BCREPREF = 243
    ATTRLANG = 240
    ATTRLIST = 239
    NO_PAYLOAD = {253, 252, 251, 250, 242, 241, 254}
    PAIRLIST_TYPES = {2, 3, 5, 6, 17, 239, 240}
    # Inside byte code a language cell is written as a bare type number
    # rather than flags; these are the numbers that mark one.
    BC_LANG_TYPES = {2, 6, ATTRLIST, ATTRLANG, BCREPREF, BCREPDEF}
    ATOMIC_WIDTH = {10: 4, 13: 4, 14: 8, 15: 16, 24: 1}
    ATOMIC_TYPES = {10, 13, 14, 15, 16, 24}
    MAX_REFS_KEPT = 100_000
    MAX_DEPTH = 500

    def __init__(self, stream, limits: Limits, ledger: Ledger):
        self.stream = stream
        self.limits = limits
        self.ledger = ledger
        self.refs: list = []
        self.items = 0

    def int(self) -> int:
        return struct.unpack(">i", self.stream.read(4))[0]

    def length(self) -> int:
        n = self.int()
        if n == -1:
            upper, lower = struct.unpack(">II", self.stream.read(8))
            n = (upper << 32) + lower
        if n < 0:
            raise _Unsupported
        return n

    @staticmethod
    def parse(flags: int):
        return (
            flags & 0xFF,
            bool(flags & (1 << 8)),
            bool(flags & (1 << 9)),
            bool(flags & (1 << 10)),
        )

    def _count(self):
        self.items += 1
        if self.items > self.limits.max_items:
            raise _limit("too many R objects to check")

    def _ref_add(self, value):
        self.refs.append(value if len(self.refs) < self.MAX_REFS_KEPT else None)

    def charsxp_body(self) -> Optional[str]:
        n = self.int()
        if n < 0:
            return None
        self.ledger.reserve(n, "strings")
        data = self.stream.read(n)
        self.ledger.text(data, "strings")
        return data.decode("utf-8", "replace") if n <= 256 else None

    def ref(self, flags: int):
        index = flags >> 8
        if index == 0:
            index = self.int()
        return self.refs[index - 1] if 1 <= index <= len(self.refs) else None

    def atomic_payload(self, sxp: int) -> int:
        n = self.length()
        if sxp == 16:
            for _ in range(n):
                self.item()
        else:
            self.ledger.payload_in_stream(
                self.stream, n * self.ATOMIC_WIDTH[sxp], "vectors"
            )
        return n

    def item(self, depth: int = 0, flags: Optional[int] = None):
        """Read one item; return (type, attributes or None, length or None)."""
        if depth > self.MAX_DEPTH:
            raise _Unsupported
        self._count()
        if flags is None:
            flags = self.int()
        sxp, is_obj, has_attr, has_tag = self.parse(flags)
        if sxp in self.NO_PAYLOAD:
            return sxp, None, None
        if sxp == self.REF:
            self.ref(flags)
            return sxp, None, None
        if sxp in (247, 248, 249):
            self.int()
            for _ in range(self.length()):
                self.item(depth + 1)
            self._ref_add(None)
            return sxp, None, None
        if sxp == 1:
            self.int()
            self._ref_add(self.charsxp_body())
            return sxp, None, None
        if sxp == 4:
            self._ref_add(None)
            self.int()
            attrs = None
            for i in range(4):
                if i == 3:
                    attrs = self.attributes(depth + 1)
                else:
                    self.item(depth + 1)
            return sxp, attrs, None
        if sxp == self.ALTREP:
            return self.altrep(depth)
        if sxp in self.PAIRLIST_TYPES:
            while True:
                if has_attr:
                    self.item(depth + 1)
                if has_tag:
                    self.item(depth + 1)
                self.item(depth + 1)
                next_flags = self.int()
                next_sxp, _, has_attr, has_tag = self.parse(next_flags)
                if next_sxp not in self.PAIRLIST_TYPES:
                    self.item(depth + 1, flags=next_flags)
                    return sxp, None, None
                self._count()
        if sxp in (7, 8):
            self.ledger.payload_in_stream(self.stream, self.int(), "byte code")
            return sxp, None, None
        if sxp == 9:
            self.charsxp_body()
            return sxp, None, None
        n = None
        lengths = []
        if sxp in self.ATOMIC_TYPES:
            n = self.atomic_payload(sxp)
        elif sxp in (19, 20):
            n = self.length()
            for _ in range(n):
                child_type, child_attrs, child_n = self.item(depth + 1)
                if child_type in self.ATOMIC_TYPES and child_n is not None:
                    if not (child_attrs and "dim" in child_attrs):
                        lengths.append(child_n)
        elif sxp == 22:
            self._ref_add(None)
            self.item(depth + 1)
            self.item(depth + 1)
        elif sxp == 23:
            self._ref_add(None)
        elif sxp == self.BYTECODE:
            self.bytecode(depth + 1)
        elif sxp == 25:
            pass
        else:
            raise _Unsupported
        attrs = self.attributes(depth + 1) if has_attr else None
        if attrs is not None:
            _refuse_if_data_frame(attrs)
        if len(lengths) >= 2:
            longest = max(lengths)
            if longest >= self.limits.r_table_rows and lengths.count(longest) >= 2:
                raise _refuse(
                    "a list of equal-length vectors (data frame shape); "
                    + R_STRIP_HINT,
                    KEEPS_TRAINING_DATA,
                )
        return sxp, attrs, n

    def bytecode(self, depth):
        """A byte-compiled body (BCODESXP): the size of its own reps table,
        then the code and its constants. The reps table belongs to the byte
        code alone and is kept apart from the reference table, exactly as
        R's reader keeps them apart; whole items inside byte code are read
        by ``item`` and so do extend the reference table, in R's order."""
        if depth > self.MAX_DEPTH:
            raise _Unsupported
        self.int()
        self.bytecode_body(depth)

    def bytecode_body(self, depth):
        """The code vector, then the constant pool. A constant is a whole
        item unless its type marks byte code of its own or a language cell."""
        if depth > self.MAX_DEPTH:
            raise _Unsupported
        self.item(depth + 1)
        count = self.int()
        if count < 0:
            raise _Unsupported
        for _ in range(count):
            self._count()
            kind = self.int()
            if kind == self.BYTECODE:
                self.bytecode_body(depth + 1)
            elif kind in self.BC_LANG_TYPES:
                self.bytecode_lang(kind, depth + 1)
            else:
                self.item(depth + 1)

    def bytecode_lang(self, kind, depth):
        """A language cell of a byte-code constant: ``kind`` is a bare type
        number, not flags. ``BCREPREF`` names a cell written already and
        carries only its index; ``BCREPDEF`` carries the index this cell
        takes in the reps table and then its real type; ``ATTRLANG`` and
        ``ATTRLIST`` are a call or a list whose attributes follow. The tag
        is always a whole item, and so is anything that is not a cell. The
        CDR is a cell again, so the chain is followed in a loop."""
        if depth > self.MAX_DEPTH:
            raise _Unsupported
        while True:
            self._count()
            if kind == self.BCREPREF:
                self.int()
                return
            if kind not in self.BC_LANG_TYPES:
                self.item(depth + 1)
                return
            if kind == self.BCREPDEF:
                self.int()
                kind = self.int()
            if kind in (self.ATTRLANG, self.ATTRLIST):
                self.item(depth + 1)
            self.item(depth + 1)
            self.bytecode_lang(self.int(), depth + 1)
            kind = self.int()

    def altrep(self, depth):
        names = self._altrep_info(depth)
        class_name = names[0] if names else None
        length, values = self._altrep_state(class_name, depth)
        self.item(depth + 1)
        if class_name in ("compact_intseq", "compact_realseq") and values:
            return (13 if class_name == "compact_intseq" else 14), None, int(values[0])
        wrapped = {
            "wrap_integer": 13,
            "wrap_real": 14,
            "wrap_string": 16,
            "wrap_logical": 10,
        }
        if class_name in wrapped and length is not None:
            return wrapped[class_name], None, length
        return 13, None, None

    def _altrep_info(self, depth):
        flags = self.int()
        sxp, _, has_attr, has_tag = self.parse(flags)
        if sxp == self.REF:
            value = self.ref(flags)
            return value if isinstance(value, list) else []
        if sxp != 2:
            raise _Unsupported
        names = []
        while True:
            if has_attr:
                self.item(depth + 1)
            if has_tag:
                self.item(depth + 1)
            car_flags = self.int()
            car_sxp = car_flags & 0xFF
            if car_sxp == 1:
                self.int()
                name = self.charsxp_body()
                self._ref_add(name)
                names.append(name)
            elif car_sxp == self.REF:
                value = self.ref(car_flags)
                names.append(value if isinstance(value, str) else None)
            else:
                self.item(depth + 1, flags=car_flags)
            next_flags = self.int()
            next_sxp, _, has_attr, has_tag = self.parse(next_flags)
            if next_sxp == self.NILVALUE:
                return names
            if next_sxp != 2:
                raise _Unsupported

    def _altrep_state(self, class_name, depth):
        flags = self.int()
        sxp, _, has_attr, _ = self.parse(flags)
        if sxp == 14 and class_name in ("compact_intseq", "compact_realseq"):
            n = self.length()
            if n > 8:
                raise _Unsupported
            values = struct.unpack(f">{n}d", self.stream.read(8 * n))
            if has_attr:
                self.item(depth + 1)
            return n, values
        if class_name and class_name.startswith("wrap_") and sxp == 19:
            n = self.length()
            inner = None
            for i in range(n):
                _t, _a, length = self.item(depth + 1)
                if i == 0:
                    inner = length
            if has_attr:
                self.attributes(depth + 1)
            return inner, None
        self.item(depth + 1, flags=flags)
        return None, None

    def symbol_name(self) -> Optional[str]:
        flags = self.int()
        sxp = flags & 0xFF
        if sxp == 1:
            self.int()
            name = self.charsxp_body()
            self._ref_add(name)
            return name
        if sxp == self.REF:
            value = self.ref(flags)
            return value if isinstance(value, str) else None
        raise _Unsupported

    def string_values(self, depth):
        flags = self.int()
        sxp, _, has_attr, _ = self.parse(flags)
        if sxp != 16:
            _t, attrs, n = self.item(depth, flags=flags)
            return (attrs, n)
        values = []
        for _ in range(self.length()):
            self.int()
            values.append(self.charsxp_body())
        if has_attr:
            self.attributes(depth + 1)
        return values

    def attributes(self, depth=0) -> dict:
        attrs = {}
        while True:
            flags = self.int()
            sxp, _, has_attr, has_tag = self.parse(flags)
            if sxp == self.NILVALUE:
                return attrs
            if sxp != 2:
                raise _Unsupported
            if has_attr:
                self.item(depth + 1)
            tag = self.symbol_name() if has_tag else None
            attrs[tag] = self.string_values(depth + 1)


def _classes(attrs: dict) -> set:
    value = attrs.get("class")
    return {c for c in value if c} if isinstance(value, list) else set()


def _refuse_if_data_frame(attrs: dict):
    classes = _classes(attrs) & DATA_FRAME_CLASSES
    if classes or "row.names" in attrs:
        label = ", ".join(sorted(classes)) or "data frame"
        raise _refuse(f"holds a {label}; " + R_STRIP_HINT, KEEPS_TRAINING_DATA)


def judge_rds(stream, limits: Limits, ledger: Ledger):
    """Walk the whole R serialisation stream; refuse data frames anywhere,
    and a top-level object that is a vector, a matrix or has no class."""
    try:
        if stream.read(2) != b"X\n":
            raise _limit("only the binary R serialisation format can be checked")
        walker = _XdrWalker(stream, limits, ledger)
        version = walker.int()
        walker.int()
        walker.int()
        if version == 3:
            n = walker.int()
            if n < 0 or n > 64:
                raise _Unsupported
            ledger.text(stream.read(n), "encoding")
        elif version != 2:
            raise _Unsupported
        flags = walker.int()
        sxp, _, has_attr, _ = walker.parse(flags)
        if sxp in walker.ATOMIC_TYPES or sxp == walker.ALTREP:
            raise _refuse("top-level object is a plain vector", DATA_NOT_MODEL)
        _type, attrs, _n = walker.item(flags=flags)
        attrs = attrs or {}
        if "dim" in attrs:
            raise _refuse("top-level object is a matrix or array", DATA_NOT_MODEL)
        if not _classes(attrs):
            raise _refuse("top-level object has no class attribute", DATA_NOT_MODEL)
        if not stream.at_end():
            raise _refuse("bytes after the end of the R object", NOT_A_MODEL_LAYOUT)
    except Truncated:
        raise _limit("R object could not be read to the end")
    except _Unsupported:
        raise _limit("R object uses a form that cannot be checked")
    except DECOMPRESSION_ERRORS:
        raise _refuse("compressed stream is damaged", NOT_A_MODEL_LAYOUT)
    return ContentCheck.PASSED


class RdsValidator(Validator):
    """R data: binary XDR serialisation, uncompressed or gzip/bzip2/xz
    compressed. The whole stream is walked and must end with the file."""

    name = "rds"
    extensions = (".rds",)

    def check(self, reader, limits, ledger):
        head = reader.head()
        if head[:2] in (b"X\n", b"A\n", b"B\n"):
            judge_rds(Stream(reader), limits, ledger)
            return
        kind = compression_of(head)
        if kind not in ("gzip", "bz2", "xz"):
            raise _mismatch(self, "no R serialisation header")
        _check_stream_size(reader, kind, limits)
        try:
            start = DecompressedStream(reader, kind, 64).read(2)
        except (Truncated,) + DECOMPRESSION_ERRORS:
            raise _mismatch(self, "no R serialisation header")
        if start not in (b"X\n", b"A\n", b"B\n"):
            raise _mismatch(self, "no R serialisation header")
        stream = DecompressedStream(reader, kind, limits.decompressed_max_bytes)
        judge_rds(stream, limits, ledger)


VALIDATORS: tuple = (
    PytorchValidator(),
    SafetensorsValidator(),
    OnnxValidator(),
    GgufValidator(),
    Hdf5Validator(),
    KerasValidator(),
    TfliteValidator(),
    PickleValidator(),
    JoblibValidator(),
    RdsValidator(),
)

REGISTRY: dict = {
    extension: validator
    for validator in VALIDATORS
    for extension in validator.extensions
}


def validator_for(extension: str) -> Optional[Validator]:
    return REGISTRY.get(extension.lower())
