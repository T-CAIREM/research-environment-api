"""Format checks for model-file export.

For each accepted extension a validator checks, with ranged reads of the
object version being exported:

- the file's structure for its format, from the first byte to the last where
  the format defines it (container directories, headers, tensor and member
  extents, top-level fields, padding), with no unexplained bytes before,
  between or after the parts the format defines;
- for pickle-based formats (.pkl, .joblib, PyTorch archives) and R data
  (.rds), what the top-level object is: data tables, arrays and plain
  containers are refused, and a pickle must reference a class from a
  recognised model library (MODEL_EXPORT_PICKLE_MODEL_MODULES);
- weight payloads, sampled in windows spread across them, for mostly
  printable text with line structure; free-text fields (metadata, doc
  strings, code and asset members) are capped in size and checked for
  delimiter-separated rows.

Nothing is deserialised, imported, unpickled or executed: pickle streams are
walked opcode by opcode, zip archives are read from their central directory,
protobuf and FlatBuffer files are walked field by field, and R serialisation
is walked by a reader that skips over the data. Every walk is bounded (reads,
bytes read, opcodes, items, dimensions, decompressed output). In production
the validators run in a separate process with a memory limit and a wall-clock
timeout (export_runner.py). A check that cannot finish within its bounds
refuses the file as not_checkable.

These checks are a filter for mistakes and casual attempts. They do not
establish what a file contains. The record of every request, the retained
copy and the volume limits are the control.

Adding a format: write a ``Validator`` subclass (``name``, ``extensions``,
``check``) and add an instance to ``VALIDATORS``. Whether an extension is
accepted is configuration (MODEL_EXPORT_ALLOWED_EXTENSIONS).
"""

import bz2
import json
import lzma
import pickletools
import re
import struct
import zlib
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from research_environment_api.modules.sharing_management.exceptions import (
    ContentRefusedError,
    NotCheckableError,
    SignatureMismatchError,
)

HEAD_BYTES = 64 * 1024
CHUNK_BYTES = 1024 * 1024
MAX_ZIP_CENTRAL_DIRECTORY = 64 * 1024 * 1024
MAX_SMALL_MEMBER = 64 * 1024
COALESCE_GAP = 64 * 1024
COALESCE_SPAN = 1024 * 1024
MAX_LOCAL_EXTRA = 4096 + 64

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

# safetensors dtype -> bits per element. Extra entries:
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

# GGML tensor type -> (block size in elements, bytes per block). Extra entries:
# MODEL_EXPORT_GGUF_EXTRA_TYPES="id:block:bytes,...".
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


class ContentCheck:
    PASSED = "passed"
    REFUSED = "refused"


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
    text_windows: int = 32
    text_window_bytes: int = 4096
    sample_interval_bytes: int = 256 * 1024
    metadata_text_max_bytes: int = 64 * 1024
    node_text_max_bytes: int = 16 * 1024 * 1024
    keras_assets_max_bytes: int = 1024 * 1024
    torch_extra_max_bytes: int = 64 * 1024
    torch_code_max_bytes: int = 16 * 1024 * 1024
    model_modules: tuple = DEFAULT_MODEL_MODULES
    extra_safetensors_dtypes: tuple = ()
    extra_ggml_types: tuple = ()


def _mismatch(validator, detail: str) -> SignatureMismatchError:
    return SignatureMismatchError(
        f"The file is not a valid {validator.name} file.", detail=detail
    )


def _refuse(detail: str) -> ContentRefusedError:
    return ContentRefusedError(detail=detail)


def _limit(detail: str) -> NotCheckableError:
    return NotCheckableError(detail=detail)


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
        return cls(len(data), lambda start, end: data[start : end + 1], budget)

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

    def read_many(self, ranges: list) -> list:
        """Bytes of each (start, length) range, in order."""
        wanted = []
        for start, length in ranges:
            length = max(0, min(length, self.size - start))
            wanted.append((start, length))
        todo = [(s, n) for s, n in wanted if n > 0 and not (s + n <= HEAD_BYTES)]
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


class _SliceReader(ObjectReader):
    """An ObjectReader over [start, end) of another reader."""

    def __init__(self, base: ObjectReader, start: int, end: int):
        super().__init__(end - start, lambda s, e: base.read(start + s, e - s + 1))


class Stream:
    """Sequential reads over a byte source with skips that do not read."""

    def __init__(self, reader: ObjectReader, start: int = 0, end: Optional[int] = None):
        self.reader = reader
        self.pos = start
        self.end = reader.size if end is None else end
        self._buf = b""
        self._buf_start = start

    def remaining(self) -> int:
        return self.end - self.pos

    def read(self, n: int) -> bytes:
        if n < 0 or self.pos + n > self.end:
            raise Truncated
        offset = self.pos - self._buf_start
        if offset < 0 or offset + n > len(self._buf):
            want = max(n, CHUNK_BYTES)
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
    Decodes one block at a time; at most one block of output is pending."""

    MAGIC = b"\x04\x22\x4d\x18"
    BLOCK_SIZES = {4: 64 * 1024, 5: 256 * 1024, 6: 1024 * 1024, 7: 4 * 1024 * 1024}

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
        if block_max is None:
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
            length += 4
            start = len(out) - offset
            if offset >= length:
                out += out[start : start + length]
            else:
                chunk = bytes(out[start:])
                out += (chunk * (length // offset + 1))[:length]
            if len(out) - base > limit:
                raise OSError("LZ4 block larger than declared")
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

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if self.eof:
            self.unused_data += data
            return b""
        self._in += data
        while not self.eof and len(self._pending) < 4 * 1024 * 1024 and self._step():
            pass
        if max_length < 0:
            out, self._pending = bytes(self._pending), bytearray()
        else:
            out = bytes(self._pending[:max_length])
            del self._pending[:max_length]
        self.needs_input = not self._pending and not self.eof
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
    call. Exceeding the limit raises Truncated. With ``limits`` given, a
    window of the output is checked for text every
    ``limits.sample_interval_bytes``."""

    STEP = 4 * 1024 * 1024

    def __init__(self, reader, kind, limit, limits=None, what="data", allow=None):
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
        self._limits = limits
        self._what = what
        self._allow = allow
        self._next_sample = 0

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
            self._sample(out)
            self._buf += out
            if d.eof:
                self._done = True

    def _sample(self, out: bytes):
        if self._limits is None or not out:
            return
        window = self._limits.text_window_bytes
        base = self.produced - len(out)
        while self._next_sample < self.produced:
            offset = max(0, self._next_sample - base)
            piece = out[offset : offset + window]
            if is_text_window(piece) and not (self._allow and self._allow(piece)):
                raise _refuse(f"text found in the {self._what}")
            self._next_sample += self._limits.sample_interval_bytes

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
        try:
            self._fill(1)
        except Truncated:
            return False
        d = self._decompressor
        return (
            not self._available()
            and d.eof
            and not getattr(d, "unused_data", b"")
            and not self._input
            and self.source.remaining() == 0
        )


# --------------------------------------------------------------------------
# Text detection
# --------------------------------------------------------------------------

_PRINTABLE = bytes(range(0x20, 0x7F)) + b"\t\n\r"
_PRINTABLE_TABLE = bytes(1 if b in _PRINTABLE else 0 for b in range(256))
_DELIMITERS = (b",", b"\t", b";", b"|")


def is_text_window(window: bytes) -> bool:
    """Mostly printable text with line structure."""
    if len(window) < 256:
        return False
    printable = sum(window.translate(_PRINTABLE_TABLE))
    return printable >= 0.9 * len(window) and window.count(b"\n") >= 4


def is_tabular_text(data: bytes) -> bool:
    """Rows of delimiter-separated values: at least 4 complete lines, most of
    them with the same non-zero number of the same delimiter and no "=" or "("
    (which mark code and key=value text rather than data rows)."""
    lines = [line for line in data.split(b"\n")[1:-1] if line.strip()]
    if len(lines) < 4:
        return False
    rows = [line for line in lines if b"=" not in line and b"(" not in line]
    for delimiter in _DELIMITERS:
        counts = {}
        for line in rows:
            c = line.count(delimiter)
            if c:
                counts[c] = counts.get(c, 0) + 1
        if counts and max(counts.values()) >= 0.8 * len(lines):
            return True
    return False


_LGB_KEYS = (
    "tree|version|num_class|num_tree_per_iteration|label_index|max_feature_idx|"
    "objective|feature_names|feature_infos|tree_sizes|Tree|num_leaves|num_cat|"
    "split_feature|split_gain|threshold|decision_type|left_child|right_child|"
    "leaf_value|leaf_weight|leaf_count|internal_value|internal_weight|"
    "internal_count|is_linear|shrinkage|cat_boundaries|cat_threshold|"
    "leaf_features|leaf_coeff|leaf_const|num_features|average_output|"
    "monotone_constraints|pandas_categorical"
)
_LGB_LINE = re.compile(
    rb"^(?:(?:" + _LGB_KEYS.encode() + rb")(?:=.*|:.*)?"
    rb"|end of trees|end of parameters|parameters:|feature_importances:"
    rb"|\[[a-z_]+: [^\]]*\]|[A-Za-z0-9_]+=\d+)$"
)


def is_lightgbm_text(window: bytes) -> bool:
    """A LightGBM model text window (the booster's own model format)."""
    lines = [line for line in window.split(b"\n")[1:-1] if line.strip()]
    if len(lines) < 4:
        return False
    return sum(1 for line in lines if _LGB_LINE.match(line)) >= 0.9 * len(lines)


def _window_ranges(ranges, limits: Limits):
    ranges = [(s, e) for s, e in ranges if e > s]
    total = sum(e - s for s, e in ranges)
    if total <= 0:
        return []
    window = limits.text_window_bytes
    count = min(limits.text_windows, max(1, total // window))
    out = []
    for i in range(count):
        point = int(total * (i + 0.5) / count)
        for start, end in ranges:
            if point < end - start:
                offset = max(start, min(start + point - window // 2, end - window))
                out.append((offset, min(window, end - offset)))
                break
            point -= end - start
    return out


def sample_text(reader: ObjectReader, ranges, limits: Limits, what="data", allow=None):
    """Read windows spread evenly across ``ranges`` (absolute [start, end))
    and refuse if any is text (unless ``allow`` accepts it)."""
    windows = _window_ranges(ranges, limits)
    for data in reader.read_many(windows):
        if is_text_window(data) and not (allow and allow(data)):
            raise _refuse(f"text found in the {what}")


def sample_text_bytes(data: bytes, limits: Limits, what: str, allow=None):
    windows = _window_ranges([(0, len(data))], limits)
    for start, length in windows:
        piece = data[start : start + length]
        if is_text_window(piece) and not (allow and allow(piece)):
            raise _refuse(f"text found in the {what}")


def check_free_text(data: bytes, what: str):
    """Free text (metadata, doc strings, code, assets) is refused when it holds
    delimiter-separated rows."""
    step = 64 * 1024
    for start in range(0, max(1, len(data)), step):
        if is_tabular_text(data[max(0, start - 1024) : start + step]):
            raise _refuse(f"rows of values found in the {what}")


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
_INT_OPS = {"BININT", "BININT1", "BININT2", "LONG1"}
_TUPLE_OPS = {"TUPLE", "TUPLE1", "TUPLE2", "TUPLE3", "EMPTY_TUPLE"}
_PLAIN_ROOT_OPS = {
    "EMPTY_DICT",
    "EMPTY_LIST",
    "EMPTY_TUPLE",
    "EMPTY_SET",
    "MARK",
    "NONE",
    "NEWTRUE",
    "NEWFALSE",
    "BININT",
    "BININT1",
    "BININT2",
    "LONG1",
    "LONG4",
    "BINFLOAT",
    "BINBYTES",
    "SHORT_BINBYTES",
    "BINBYTES8",
    "BYTEARRAY8",
    "INT",
    "LONG",
    "FLOAT",
}
_MAX_KEPT_STRING = 256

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
# A bare 2-D tensor at the top level with at most this many columns and at
# least TABLE_ROWS rows has the shape of a table.
TABLE_COLUMNS = 16
TABLE_ROWS = 1000


@dataclass
class PickleWalk:
    root_class: Optional[str] = None
    root_plain: bool = False
    model_global: Optional[str] = None
    table_global: Optional[str] = None
    root_tensor_shape: Optional[tuple] = None
    complete: bool = False
    arrays: int = 0
    opcodes: int = 0
    globals_seen: int = 0


def _is_model_global(qualified: str, modules) -> bool:
    if qualified.startswith(DATA_CONTAINER_PREFIXES):
        return False
    return qualified.split(".", 1)[0] in modules


def walk_pickle(stream, limits: Limits, joblib_arrays: bool = False) -> PickleWalk:
    """Walk one pickle up to STOP. Long arguments are skipped, not read. Only
    short strings, class references and dtype codes are remembered (to name
    the classes referenced), up to ``limits.max_memo_strings``. For a bare
    tensor at the top level, the dimensions passed to the tensor rebuild are
    noted. With ``joblib_arrays``, the raw array data joblib writes after each
    NumpyArrayWrapper is skipped using the wrapper's shape and dtype (object
    arrays are nested pickles, walked in turn)."""
    walk = PickleWalk()
    memo: dict = {}
    memo_next = 0
    recent: list = []
    decided_root = False
    shape_state = None  # None, "offset", "dims", "done"
    shape: list = []
    wrapper = None  # the joblib array wrapper being read
    dtype_descr = None  # descr string of a numpy.dtype being built
    dtype_pending = False
    marks = 0  # MARK depth

    def push(value):
        recent.append(value)
        if len(recent) > 2:
            del recent[0]

    def remember(index, value):
        if (
            value is not None
            and index is not None
            and len(memo) < limits.max_memo_strings
        ):
            memo[index] = value

    def on_global(qualified):
        nonlocal decided_root, wrapper, dtype_pending, dtype_descr
        walk.globals_seen += 1
        if not decided_root:
            walk.root_class = qualified
            decided_root = True
        if walk.model_global is None and _is_model_global(
            qualified, limits.model_modules
        ):
            walk.model_global = qualified
        if walk.table_global is None and qualified.startswith(TABLE_ANYWHERE_PREFIXES):
            walk.table_global = qualified
        if qualified == JOBLIB_ARRAY and joblib_arrays:
            wrapper = {"last": None, "dims": [], "shape": None, "base": marks}
        if qualified in ("numpy.dtype", "numpy.core.multiarray.dtype"):
            dtype_pending, dtype_descr = True, None

    while True:
        code = stream.read(1)
        op = pickletools.code2op.get(code.decode("latin-1"))
        if op is None:
            raise _refuse("not a pickle stream")
        walk.opcodes += 1
        if walk.opcodes > limits.max_opcodes:
            raise _limit("too many pickle opcodes to check")
        name = op.name
        value = None
        arg = op.arg
        if arg is not None:
            if name in ("GLOBAL", "INST"):
                module = stream.readline(512).rstrip(b"\n")
                qual = stream.readline(512).rstrip(b"\n")
                value = f"{module.decode('latin-1')}.{qual.decode('latin-1')}"
            elif arg.n >= 0:
                raw = stream.read(arg.n)
                if name in ("BINGET", "BINPUT", "LONG_BINGET", "LONG_BINPUT"):
                    value = int.from_bytes(raw, "little")
                elif name == "BININT":
                    value = int.from_bytes(raw, "little", signed=True)
                elif name in ("BININT1", "BININT2"):
                    value = int.from_bytes(raw, "little")
            elif arg.n == pickletools.UP_TO_NEWLINE:
                line = stream.readline(4096).rstrip(b"\n")
                if name in ("GET", "PUT"):
                    value = int(line) if line.isdigit() else None
                elif name in ("STRING", "UNICODE"):
                    value = line.decode("latin-1")[:_MAX_KEPT_STRING]
            else:
                fmt, width = _LENGTH_FORMATS[arg.n]
                (length,) = struct.unpack(fmt, stream.read(width))
                if length < 0:
                    raise _refuse("negative pickle length")
                if name in _STRING_OPS and length <= _MAX_KEPT_STRING:
                    value = stream.read(length).decode("utf-8", "replace")
                elif name == "LONG1" and length <= 8:
                    value = int.from_bytes(stream.read(length), "little", signed=True)
                else:
                    stream.skip(length)
        if name in ("GET", "BINGET", "LONG_BINGET"):
            value = memo.get(value)
        if name == "MARK":
            marks += 1
        elif pickletools.markobject in op.stack_before:
            marks -= 1
        # Shape of a bare tensor at the top level (torch).
        if shape_state == "offset" and name in _INT_OPS:
            shape_state = "dims"
        elif shape_state == "dims":
            if name in _INT_OPS and isinstance(value, int):
                shape.append(value)
            elif name in _TUPLE_OPS:
                walk.root_tensor_shape = tuple(shape)
                shape_state = "done"
            elif name != "MARK":
                shape_state = "done"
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
                # The wrapper's own state dict is complete (nested dicts, such
                # as a structured dtype's fields, close at a deeper level).
                wrapper["items_set"] = True
        if name in ("PROTO", "FRAME"):
            continue
        if name == "STOP":
            walk.complete = True
            return walk
        if name == "MEMOIZE":
            remember(memo_next, recent[-1] if recent else None)
            memo_next += 1
            continue
        if name in ("PUT", "BINPUT", "LONG_BINPUT"):
            remember(value, recent[-1] if recent else None)
            continue
        if name in ("GET", "BINGET", "LONG_BINGET"):
            if isinstance(value, tuple) and value[0] == "g":
                on_global(value[1])
            push(value)
            continue
        if name in _STRING_OPS:
            if dtype_pending and dtype_descr is None:
                dtype_descr = value
            push(value)
            continue
        if name in ("BINPERSID", "PERSID"):
            if (
                shape_state is None
                and walk.root_class
                and walk.root_class.startswith(TORCH_TENSOR_REBUILD)
            ):
                shape_state = "offset"
            push(None)
            continue
        qualified = None
        if name in ("GLOBAL", "INST"):
            qualified = value
        elif name == "STACK_GLOBAL":
            if len(recent) == 2 and all(isinstance(v, str) for v in recent):
                qualified = f"{recent[0]}.{recent[1]}"
            else:
                qualified = "?"
        if qualified is not None:
            on_global(qualified)
            push(("g", qualified))
            continue
        if not decided_root and name in _PLAIN_ROOT_OPS:
            walk.root_plain = True
            decided_root = True
        if name == "REDUCE" and dtype_pending and dtype_descr is not None:
            dtype_pending = False
            if wrapper is not None and wrapper["last"] == "dtype":
                wrapper.setdefault("descr", dtype_descr)
            push(("dtype", dtype_descr))
            continue
        if name == "BUILD" and wrapper is not None and wrapper.get("items_set"):
            # joblib writes the array's data right after the wrapper is built.
            _skip_joblib_array(stream, wrapper, walk, limits)
            wrapper = None
        push(None)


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


def _skip_joblib_array(stream, wrapper, walk, limits):
    descr = wrapper.get("descr")
    shape = wrapper.get("shape")
    if descr is None or shape is None:
        raise _limit("joblib array could not be followed")
    if descr.lstrip("<>|=").startswith("O"):
        nested = walk_pickle(stream, limits, joblib_arrays=True)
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
            raise _refuse("joblib array padding holds data")
    count = 1
    for d in shape:
        count *= d
    stream.skip(count * itemsize)
    walk.arrays += 1


def judge_pickle_walk(walk: PickleWalk, limits: Limits, require_complete: bool):
    """Refuse top-level tables, arrays and data containers, data tables
    anywhere, bare table-shaped tensors, and anything that does not reference a
    class from a recognised model library."""
    if walk.root_class and walk.root_class.startswith(
        TABLE_PREFIXES + DATA_CONTAINER_PREFIXES
    ):
        raise _refuse(f"top-level object is {walk.root_class}")
    if walk.table_global:
        raise _refuse(f"holds a data table ({walk.table_global})")
    shape = walk.root_tensor_shape
    if (
        shape is not None
        and len(shape) == 2
        and shape[1] <= TABLE_COLUMNS
        and shape[0] >= TABLE_ROWS
    ):
        raise _refuse(f"top-level tensor has the shape of a table {list(shape)}")
    if walk.model_global is None:
        if walk.root_plain:
            raise _refuse("plain data (no model class referenced)")
        raise _refuse("no class from a recognised model library")
    if require_complete and not walk.complete:
        raise _limit("pickle could not be read to the end")
    return ContentCheck.PASSED


def _is_pickle_start(head: bytes) -> bool:
    return len(head) >= 2 and head[0] == 0x80 and 2 <= head[1] <= 5


def _walk_pickle_bytes(data: bytes, limits: Limits, what: str, validator) -> PickleWalk:
    """Walk a whole pickle held in memory; it must end exactly at STOP."""
    stream = Stream(ObjectReader.from_bytes(data))
    try:
        walk = walk_pickle(stream, limits)
    except Truncated:
        raise _mismatch(validator, f"{what} does not parse")
    if not walk.complete or stream.pos != len(data):
        raise _mismatch(validator, f"{what} does not end at its STOP")
    return walk


# --------------------------------------------------------------------------
# Zip archives
# --------------------------------------------------------------------------

ZIP_LOCAL = b"PK\x03\x04"
ZIP_DESCRIPTOR = b"PK\x07\x08"
# Local extra fields allowed, by header id: zip64 sizes, padding (filled with
# zero bytes or "Z" bytes) and common timestamp/owner fields.
_PADDING_EXTRA = 0x4246  # "FB": data alignment padding
_ALLOWED_EXTRA = {0x0001, _PADDING_EXTRA, 0x5455, 0x7875, 0x000A}


@dataclass
class ZipEntry:
    name: str
    method: int
    flags: int
    crc: int
    compressed_size: int
    uncompressed_size: int
    local_header_offset: int
    data_start: int = 0

    @property
    def data_end(self) -> int:
        return self.data_start + self.compressed_size


def _zip64_extra(extra: bytes, uncomp: int, comp: int, offset: int):
    pos = 0
    while pos + 4 <= len(extra):
        header_id, size = struct.unpack("<HH", extra[pos : pos + 4])
        body = extra[pos + 4 : pos + 4 + size]
        if header_id == 0x0001:
            values = list(
                struct.unpack(f"<{len(body) // 8}Q", body[: len(body) // 8 * 8])
            )
            if uncomp == 0xFFFFFFFF and values:
                uncomp = values.pop(0)
            if comp == 0xFFFFFFFF and values:
                comp = values.pop(0)
            if offset == 0xFFFFFFFF and values:
                offset = values.pop(0)
            break
        pos += 4 + size
    return uncomp, comp, offset


def _check_local_extra(extra: bytes, validator):
    pos = 0
    while pos < len(extra):
        if pos + 4 > len(extra):
            raise _mismatch(validator, "bad zip extra field")
        header_id, size = struct.unpack("<HH", extra[pos : pos + 4])
        body = extra[pos + 4 : pos + 4 + size]
        if len(body) != size or header_id not in _ALLOWED_EXTRA:
            raise _mismatch(validator, "unexpected zip extra field")
        if header_id == _PADDING_EXTRA and body.strip(b"\x00") and body.strip(b"Z"):
            raise _mismatch(validator, "zip padding holds data")
        pos += 4 + size


def _coalesce(ranges: list) -> tuple:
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


def read_zip(reader: ObjectReader, validator, limits: Limits) -> list:
    """The archive's entries, with their data ranges. Refuses unless the
    archive starts at byte 0, the end records (zip64 when present) close the
    file with no comment, the central directory sits right before them, every
    local header matches its central entry, and entries follow each other with
    nothing between them but allowed padding (zero or "Z" bytes) and data
    descriptors."""
    if not reader.head().startswith(ZIP_LOCAL):
        raise _mismatch(validator, "not a zip archive")
    tail_len = min(reader.size, 22 + 20 + 56)
    tail = reader.read(reader.size - tail_len, tail_len)
    if tail[-22:-18] != b"PK\x05\x06":
        raise _mismatch(validator, "zip end record is not at the end of the file")
    (_, _, _, entries, cd_size, cd_offset, comment_len) = struct.unpack(
        "<HHHHIIH", tail[-18:]
    )
    if comment_len:
        raise _mismatch(validator, "zip comment present")
    cd_end = reader.size - 22
    if len(tail) >= 42 and tail[-42:-38] == b"PK\x06\x07":
        (zip64_offset,) = struct.unpack("<Q", tail[-34:-26])
        if zip64_offset != reader.size - 22 - 20 - 56:
            raise _mismatch(validator, "zip64 end record misplaced")
        record = tail[-98:-42]
        if record[:4] != b"PK\x06\x06" or struct.unpack("<Q", record[4:12])[0] != 44:
            raise _mismatch(validator, "zip64 end record missing")
        z_entries, z_size, z_offset = struct.unpack("<QQQ", record[32:56])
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
    directory = reader.read(cd_offset, cd_size)
    result = []
    pos = 0
    while pos < len(directory):
        if directory[pos : pos + 4] != b"PK\x01\x02" or pos + 46 > len(directory):
            raise _mismatch(validator, "bad zip central directory entry")
        flags, method = struct.unpack("<HH", directory[pos + 8 : pos + 12])
        crc, comp, uncomp = struct.unpack("<III", directory[pos + 16 : pos + 28])
        name_len, extra_len, comment_len = struct.unpack(
            "<HHH", directory[pos + 28 : pos + 34]
        )
        offset = struct.unpack("<I", directory[pos + 42 : pos + 46])[0]
        name = directory[pos + 46 : pos + 46 + name_len].decode("utf-8", "replace")
        extra = directory[pos + 46 + name_len : pos + 46 + name_len + extra_len]
        if 0xFFFFFFFF in (comp, uncomp, offset):
            uncomp, comp, offset = _zip64_extra(extra, uncomp, comp, offset)
        if comment_len or flags & 0x01:
            raise _mismatch(validator, "zip entry comment or encryption")
        if method not in (0, 8):
            raise _mismatch(validator, "unsupported zip compression")
        result.append(ZipEntry(name, method, flags, crc, comp, uncomp, offset))
        pos += 46 + name_len + extra_len + comment_len
    if len(result) != entries or not result:
        raise _mismatch(validator, "zip entry count mismatch")
    if len({e.name for e in result}) != len(result):
        raise _mismatch(validator, "duplicate zip entry")
    ordered = sorted(result, key=lambda e: e.local_header_offset)
    if ordered[0].local_header_offset != 0:
        raise _mismatch(validator, "bytes before the first zip entry")
    _verify_local_headers(reader, ordered, cd_offset, validator)
    return result


def _verify_local_headers(reader, ordered, cd_offset, validator):
    # One coalesced read covers each local header with room for its extra
    # field and the previous entry's data descriptor.
    ranges = []
    for entry, following in zip(ordered, ordered[1:] + [None]):
        next_start = following.local_header_offset if following else cd_offset
        name_len = len(entry.name.encode())
        want = min(
            next_start - entry.local_header_offset, 30 + name_len + MAX_LOCAL_EXTRA
        )
        ranges.append((max(0, entry.local_header_offset - 24), want + 24))
    merged, where = _coalesce(ranges)
    blobs = reader.read_many(merged)
    for index, (entry, following) in enumerate(zip(ordered, ordered[1:] + [None])):
        m, offset = where[index]
        piece = blobs[m][offset : offset + ranges[index][1]]
        lead = entry.local_header_offset - ranges[index][0]
        header = piece[lead : lead + 30]
        if len(header) < 30 or header[:4] != ZIP_LOCAL:
            raise _mismatch(validator, "bad zip local header")
        flags, method = struct.unpack("<HH", header[6:10])
        name_len, extra_len = struct.unpack("<HH", header[26:30])
        if method != entry.method or (flags & ~0x0808) != (entry.flags & ~0x0808):
            raise _mismatch(validator, "zip local header disagrees with the directory")
        name = piece[lead + 30 : lead + 30 + name_len]
        if name.decode("utf-8", "replace") != entry.name:
            raise _mismatch(validator, "zip local header disagrees with the directory")
        extra = piece[lead + 30 + name_len : lead + 30 + name_len + extra_len]
        if len(extra) != extra_len:
            extra = reader.read(entry.local_header_offset + 30 + name_len, extra_len)
        _check_local_extra(extra, validator)
        entry.data_start = entry.local_header_offset + 30 + name_len + extra_len
        next_start = following.local_header_offset if following else None
        if next_start is None:
            continue
        gap = next_start - entry.data_end
        if gap == 0:
            continue
        if not entry.flags & 0x08 or gap not in (12, 16, 20, 24):
            raise _mismatch(validator, "bytes between zip entries")
        # The data descriptor sits right before the next local header.
        n_m, n_off = where[index + 1]
        n_piece = blobs[n_m][n_off : n_off + ranges[index + 1][1]]
        n_lead = following.local_header_offset - ranges[index + 1][0]
        descriptor = n_piece[n_lead - gap : n_lead]
        if gap in (16, 24) and descriptor[:4] != ZIP_DESCRIPTOR:
            raise _mismatch(validator, "bad zip data descriptor")
        body = descriptor[4:] if gap in (16, 24) else descriptor
        if struct.unpack("<I", body[:4])[0] != entry.crc:
            raise _mismatch(validator, "bad zip data descriptor")
    last = ordered[-1]
    if last.data_end != cd_offset and not (
        last.flags & 0x08 and cd_offset - last.data_end in (12, 16, 20, 24)
    ):
        raise _mismatch(validator, "bytes between zip entries")


def read_zip_member(
    reader, entry: ZipEntry, limit: int, limits=None, what="member"
) -> bytes:
    """Up to ``limit`` bytes of a member's content (inflated if deflated)."""
    if entry.method == 0:
        return reader.read(entry.data_start, min(limit, entry.compressed_size))
    stream = DecompressedStream(
        _SliceReader(reader, entry.data_start, entry.data_end),
        "deflate",
        limit,
        limits,
        what,
    )
    return stream.read_upto(limit)


def _member_contents(reader, entries, cap: int, limits, what: str) -> list:
    """Whole contents of small members, stored ones fetched together."""
    stored = [e for e in entries if e.method == 0]
    blobs = dict(
        zip(
            [e.name for e in stored],
            reader.read_many([(e.data_start, e.compressed_size) for e in stored]),
        )
    )
    out = []
    for entry in entries:
        if entry.method == 0:
            out.append(blobs[entry.name])
        else:
            # Free-text members are checked whole by the caller, not sampled.
            data = read_zip_member(reader, entry, cap + 1)
            if len(data) > cap:
                raise _refuse(f"{what} too large")
            out.append(data)
    return out


# --------------------------------------------------------------------------
# Validators
# --------------------------------------------------------------------------


@dataclass
class ValidationResult:
    format: str
    content_check: str
    detail: Optional[str] = None


class Validator:
    name: str = ""
    extensions: tuple = ()

    def check(self, reader: ObjectReader, limits: Limits) -> None:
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
        try:
            self.check(reader, limits)
        except Truncated:
            raise _mismatch(self, "structure runs past the end of the file")
        except (
            struct.error,
            UnicodeDecodeError,
            ValueError,
            OverflowError,
            IndexError,
            KeyError,
            zlib.error,
            lzma.LZMAError,
            OSError,
            EOFError,
        ):
            raise _mismatch(self, "malformed structure")
        return ValidationResult(self.name, ContentCheck.PASSED)


def _bounded_product(dims, ceiling: int) -> Optional[int]:
    """Product of non-negative ints, or None once it exceeds ``ceiling``."""
    product = 1
    for d in dims:
        product *= d
        if product > ceiling:
            return None
    return product


class SafetensorsValidator(Validator):
    name = "safetensors"
    extensions = (".safetensors",)

    def check(self, reader, limits):
        dtypes = dict(SAFETENSORS_DTYPE_BITS)
        dtypes.update(dict(limits.extra_safetensors_dtypes))
        head = reader.head()
        if len(head) < 10:
            raise _mismatch(self, "too short")
        (header_len,) = struct.unpack("<Q", head[:8])
        if header_len < 2 or header_len > reader.size - 8:
            raise _mismatch(self, "header length out of range")
        if header_len > limits.header_max_bytes:
            raise _limit("header too large to check")
        header = reader.read(8, header_len)
        if not header.lstrip().startswith(b"{"):
            raise _mismatch(self, "header is not a JSON object")
        parsed = json.loads(header.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise _mismatch(self, "header is not a JSON object")
        if len(parsed) > limits.max_tensors:
            raise _limit("too many tensors to check")
        data_start = 8 + header_len
        data_len = reader.size - data_start
        extents = []
        for key, value in parsed.items():
            if key == "__metadata__":
                self._check_metadata(value, limits)
                continue
            if not (
                isinstance(value, dict)
                and set(value) == {"dtype", "shape", "data_offsets"}
                and value["dtype"] in dtypes
                and isinstance(value["shape"], list)
                and len(value["shape"]) <= limits.max_dims
                and all(isinstance(d, int) and d >= 0 for d in value["shape"])
                and isinstance(value["data_offsets"], list)
                and len(value["data_offsets"]) == 2
                and all(isinstance(o, int) for o in value["data_offsets"])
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
        ranges = [(data_start + s, data_start + e) for s, e in extents]
        largest = sorted(ranges, key=lambda r: r[1] - r[0], reverse=True)[:4]
        sample_text(reader, [(data_start, reader.size)], limits, "tensor data")
        sample_text(reader, largest, limits, "tensor data")

    def _check_metadata(self, value, limits):
        if not isinstance(value, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in value.items()
        ):
            raise _mismatch(self, "metadata is not a string map")
        text = "\n".join(f"{k}={v}" for k, v in value.items()).encode()
        if len(text) > limits.metadata_text_max_bytes:
            raise _refuse("metadata too large")
        check_free_text(text, "metadata")
        for v in value.values():
            if is_text_window(v.encode()):
                raise _refuse("text found in the metadata")


GGUF_SCALARS = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}


class GgufValidator(Validator):
    name = "gguf"
    extensions = (".gguf",)

    def _string(self, stream, keep=False, check=False):
        (length,) = struct.unpack("<Q", stream.read(8))
        if length > stream.remaining():
            raise Truncated
        if keep and length <= 256:
            return stream.read(length).decode("utf-8", "replace")
        if check and length >= 1024:
            value = stream.read(length) if length <= 1024 * 1024 else None
            if value is None:
                raise _refuse("metadata string too large")
            check_free_text(value, "metadata")
            return None
        stream.skip(length)
        return None

    def _value(self, stream, kind, limits, counter):
        counter[0] += 1
        if counter[0] > limits.max_items:
            raise _limit("too many metadata items to check")
        if kind in GGUF_SCALARS:
            return stream.read(GGUF_SCALARS[kind])
        if kind == 8:
            self._string(stream, check=True)
            return None
        if kind == 9:
            (item_kind,) = struct.unpack("<I", stream.read(4))
            (count,) = struct.unpack("<Q", stream.read(8))
            if item_kind in GGUF_SCALARS:
                stream.skip(count * GGUF_SCALARS[item_kind])
                return None
            if item_kind not in (8, 9):
                raise _mismatch(self, "bad metadata array")
            if count > limits.max_items:
                raise _limit("too many metadata items to check")
            for _ in range(count):
                self._value(stream, item_kind, limits, counter)
            return None
        raise _mismatch(self, "unknown metadata type")

    def check(self, reader, limits):
        types = dict(GGML_TYPES)
        types.update({int(k): (int(b), int(s)) for k, b, s in limits.extra_ggml_types})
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
        for _ in range(kv_count):
            key = self._string(stream, keep=True)
            (kind,) = struct.unpack("<I", stream.read(4))
            value = self._value(stream, kind, limits, counter)
            if key == "general.alignment" and kind == 4:
                (alignment,) = struct.unpack("<I", value)
                if (
                    alignment == 0
                    or alignment & (alignment - 1)
                    or alignment > limits.max_gguf_alignment
                ):
                    raise _mismatch(self, "bad alignment")
        tensors = []
        for _ in range(tensor_count):
            self._string(stream)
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
            cursor = offset + nbytes
        end = data_start + cursor
        padded = -(-end // alignment) * alignment
        if not end <= reader.size <= padded:
            raise _mismatch(self, "file length does not match the tensor data")
        padding.append((end, reader.size - end))
        padding = [(s, n) for s, n in padding if n > 0]
        merged, _ = _coalesce(padding)
        for blob, (start, length) in zip(reader.read_many(merged), merged):
            for s, n in padding:
                if start <= s < start + length and blob[
                    s - start : s - start + n
                ].strip(b"\x00"):
                    raise _mismatch(self, "padding holds data")
        sample_text(reader, [(data_start, reader.size)], limits, "tensor data")


class OnnxValidator(Validator):
    """ONNX is a protobuf ModelProto. Its top-level fields, the graph's
    fields, every node and every tensor are walked to their ends with known
    field numbers and wire types only. Tensor payloads are sampled for text;
    names, doc strings, metadata and string attributes are capped in size
    and checked for rows of values."""

    name = "onnx"
    extensions = (".onnx",)
    VARINT, I64, LEN, I32 = 0, 1, 2, 5
    # field number -> accepted wire types (repeated scalars may be packed)
    MODEL_FIELDS = {
        1: {0},
        2: {2},
        3: {2},
        4: {2},
        5: {0},
        6: {2},
        7: {2},
        8: {2},
        14: {2},
        20: {2},
        25: {2},
        26: {2},
    }
    MODEL_TEXT = {2, 3, 4, 6, 14, 20, 25, 26}
    GRAPH_FIELDS = {
        1: {2},
        2: {2},
        5: {2},
        10: {2},
        11: {2},
        12: {2},
        13: {2},
        14: {2},
        15: {2},
        16: {2},
    }
    GRAPH_TEXT = {2, 10, 11, 12, 13, 14, 16}
    NODE_FIELDS = {
        1: {2},
        2: {2},
        3: {2},
        4: {2},
        5: {2},
        6: {2},
        7: {2},
        8: {2},
        9: {2},
        10: {2},
    }
    NODE_TEXT = {1, 2, 3, 4, 6, 7, 8, 9, 10}
    ATTRIBUTE_FIELDS = {
        1: {2},
        2: {5},
        3: {0},
        4: {2},
        5: {2},
        6: {2},
        7: {5, 2},
        8: {0, 2},
        9: {2},
        10: {2},
        11: {2},
        13: {2},
        14: {2},
        15: {2},
        20: {0},
        21: {2},
        22: {2},
        23: {2},
    }
    ATTRIBUTE_TEXT = {1, 4, 9, 13, 14, 15, 21}
    TENSOR_FIELDS = {
        1: {0, 2},
        2: {0},
        3: {2},
        4: {2, 5},
        5: {2, 0},
        6: {2},
        7: {2, 0},
        8: {2},
        9: {2},
        10: {2, 1},
        11: {2, 0},
        12: {2},
        13: {2},
        14: {0},
        16: {2},
    }
    TENSOR_PAYLOAD = {4, 5, 7, 9, 10, 11}
    TENSOR_TEXT = {6, 8, 12, 13, 16}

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

    def _fields(self, stream, end, known, state):
        """Yield (field, wire, value, start) for each field up to ``end``;
        length-delimited fields are skipped by the caller or here."""
        while stream.pos < end:
            state["items"] += 1
            if state["items"] > state["limits"].max_items:
                raise _limit("too many fields to check")
            tag = self._varint(stream)
            field_number, wire = tag >> 3, tag & 7
            if wire not in known.get(field_number, ()):
                raise _mismatch(self, "unexpected field")
            if wire == self.VARINT:
                value = self._varint(stream)
                yield field_number, wire, value, stream.pos
            elif wire == self.I32:
                stream.skip(4)
                yield field_number, wire, None, stream.pos
            elif wire == self.I64:
                stream.skip(8)
                yield field_number, wire, None, stream.pos
            else:
                length = self._varint(stream)
                if stream.pos + length > end:
                    raise _mismatch(self, "field runs past its end")
                start = stream.pos
                yield field_number, wire, length, start
                if stream.pos == start:
                    stream.skip(length)
                elif stream.pos != start + length:
                    raise _mismatch(self, "field runs past its end")
        if stream.pos != end:
            raise _mismatch(self, "field runs past its end")

    def _text(self, stream, length, state, budget):
        state[budget] += length
        if state[budget] > state["caps"][budget]:
            raise _refuse("too much free text")
        if length >= 256:
            data = stream.read(length)
            check_free_text(data, "text fields")

    def _tensor(self, stream, end, state):
        for field, wire, value, start in self._fields(
            stream, end, self.TENSOR_FIELDS, state
        ):
            if field in self.TENSOR_PAYLOAD and wire == self.LEN:
                state["payload"].append((start, start + value))
            elif field in self.TENSOR_TEXT:
                self._text(stream, value, state, "node_text")

    def _attribute(self, stream, end, state, depth):
        for field, wire, value, start in self._fields(
            stream, end, self.ATTRIBUTE_FIELDS, state
        ):
            if field in (5, 10):
                self._tensor(stream, start + value, state)
            elif field in (6, 11):
                self._graph(stream, start + value, state, depth + 1)
            elif field in self.ATTRIBUTE_TEXT:
                self._text(stream, value, state, "node_text")

    def _node(self, stream, end, state, depth):
        for field, wire, value, start in self._fields(
            stream, end, self.NODE_FIELDS, state
        ):
            if field == 5:
                self._attribute(stream, start + value, state, depth)
            elif field in self.NODE_TEXT:
                self._text(stream, value, state, "node_text")

    def _graph(self, stream, end, state, depth):
        if depth > 8:
            raise _limit("graphs nested too deeply")
        for field, wire, value, start in self._fields(
            stream, end, self.GRAPH_FIELDS, state
        ):
            if field == 1:
                self._node(stream, start + value, state, depth)
            elif field == 5:
                self._tensor(stream, start + value, state)
            elif field == 15:
                state["payload"].append((start, start + value))
            elif field in self.GRAPH_TEXT:
                self._text(
                    stream, value, state, "model_text" if depth == 0 else "node_text"
                )

    def check(self, reader, limits):
        stream = Stream(reader)
        state = {
            "items": 0,
            "limits": limits,
            "payload": [],
            "model_text": 0,
            "node_text": 0,
            "caps": {
                "model_text": limits.metadata_text_max_bytes,
                "node_text": limits.node_text_max_bytes,
            },
        }
        fields = []
        for field, wire, value, start in self._fields(
            stream, reader.size, self.MODEL_FIELDS, state
        ):
            fields.append((field, value))
            if field == 7:
                self._graph(stream, start + value, state, 0)
            elif field in self.MODEL_TEXT:
                self._text(stream, value, state, "model_text")
        if not fields or fields[0][0] != 1 or not 1 <= fields[0][1] <= 100:
            raise _mismatch(self, "does not start with an ONNX ir_version")
        if sum(1 for f, _ in fields if f == 7) != 1 or not any(
            f == 8 for f, _ in fields
        ):
            raise _mismatch(self, "no single graph and opset")
        payload = state["payload"]
        largest = sorted(payload, key=lambda r: r[1] - r[0], reverse=True)[:4]
        sample_text(reader, payload, limits, "weights")
        sample_text(reader, largest, limits, "weights")


class TfliteValidator(Validator):
    """TFLite is a FlatBuffer: the root table, its vtable, schema version 3,
    the subgraphs and every buffer inside the file without overlap. A
    FlatBuffer has no defined end, so bytes outside the tables and buffers
    are sampled rather than accounted for."""

    name = "tflite"
    extensions = (".tflite",)
    WHOLE_FILE = 64 * 1024 * 1024

    def check(self, reader, limits):
        head = reader.head()
        if len(head) < 8 or head[4:8] != b"TFL3":
            raise _mismatch(self, "missing TFL3 identifier")
        source = reader
        if reader.size <= self.WHOLE_FILE:
            source = ObjectReader.from_bytes(reader.read(0, reader.size))

        def u32(offset):
            data = source.read(offset, 4)
            if len(data) != 4:
                raise Truncated
            return struct.unpack("<I", data)[0]

        def table(offset):
            (soffset,) = struct.unpack("<i", source.read(offset, 4))
            vtable = offset - soffset
            if not 0 <= vtable < reader.size:
                raise _mismatch(self, "vtable outside the file")
            vt_size, _ = struct.unpack("<HH", source.read(vtable, 4))
            if vt_size < 4 or vt_size % 2 or vt_size > 4 + 2 * 64:
                raise _mismatch(self, "bad vtable")
            return struct.unpack(
                f"<{(vt_size - 4) // 2}H", source.read(vtable + 4, vt_size - 4)
            )

        def field(slots, index):
            return slots[index] if index < len(slots) else 0

        def vector(at):
            target = at + u32(at)
            return target + 4, u32(target)

        root = struct.unpack("<I", head[:4])[0]
        if not 8 <= root < reader.size:
            raise _mismatch(self, "bad root offset")
        slots = table(root)
        if not field(slots, 0) or u32(root + field(slots, 0)) != 3:
            raise _mismatch(self, "not schema version 3")
        if not field(slots, 2) or not field(slots, 4):
            raise _mismatch(self, "no subgraphs or buffers")
        sub_start, sub_count = vector(root + field(slots, 2))
        if sub_count == 0 or sub_start + 4 * sub_count > reader.size:
            raise _mismatch(self, "bad subgraphs")
        buf_start, buf_count = vector(root + field(slots, 4))
        if buf_count > limits.max_tensors:
            raise _limit("too many buffers to check")
        if buf_start + 4 * buf_count > reader.size:
            raise _mismatch(self, "bad buffers")
        extents = []
        for i in range(buf_count):
            at = buf_start + 4 * i
            bslots = table(at + u32(at))
            tbl = at + u32(at)
            if field(bslots, 0):
                start, length = vector(tbl + field(bslots, 0))
                extents.append((start, start + length))
            if field(bslots, 1) and field(bslots, 2):
                (offset,) = struct.unpack("<Q", source.read(tbl + field(bslots, 1), 8))
                (size,) = struct.unpack("<Q", source.read(tbl + field(bslots, 2), 8))
                if offset > 1:
                    extents.append((offset, offset + size))
        extents.sort()
        cursor = 0
        for start, end in extents:
            if start < cursor or end > reader.size:
                raise _mismatch(self, "buffers overlap or run past the file")
            cursor = end
        sample_text(source, extents or [(0, reader.size)], limits, "buffers")
        sample_text(source, [(0, reader.size)], limits, "file")


HDF5_MAGIC = b"\x89HDF\r\n\x1a\n"


class Hdf5Validator(Validator):
    """HDF5 with the superblock at byte 0, its end-of-file address equal to the
    file length, and the layout of a Keras file near the start: a saved model
    (keras_version / model_config / layer_names attributes) or a Keras 3
    weights file ("layers" and "vars" groups). Other HDF5 files are refused."""

    name = "hdf5"
    extensions = (".h5",)
    KERAS_MARKERS = (
        b"keras_version",
        b"model_config",
        b"layer_names",
        b"_layer_checkpoint_dependencies",
    )
    KERAS3_WEIGHTS = (b"layers", b"vars")
    PANDAS_MARKERS = (b"pandas_type", b"pandas_version")

    def check(self, reader, limits):
        head = reader.head()
        if head[:8] != HDF5_MAGIC:
            raise _mismatch(self, "missing HDF5 signature at the start")
        version = head[8]
        if version in (0, 1):
            offsets, lengths = head[13], head[14]
            base = 24 + (4 if version == 1 else 0)
        elif version in (2, 3):
            offsets, lengths = head[9], head[10]
            base = 12
        else:
            raise _mismatch(self, "unknown superblock version")
        if offsets not in (4, 8) or lengths not in (4, 8):
            raise _mismatch(self, "bad superblock sizes")
        fmt = "<Q" if offsets == 8 else "<I"
        (base_address,) = struct.unpack(fmt, head[base : base + offsets])
        eof_at = base + offsets * 2
        (eof_address,) = struct.unpack(fmt, head[eof_at : eof_at + offsets])
        if base_address != 0 or eof_address != reader.size:
            raise _mismatch(self, "file length does not match the superblock")
        window = reader.read(0, min(reader.size, limits.scan_bytes))
        if any(m in window for m in self.PANDAS_MARKERS):
            raise _refuse("pandas table store")
        if not any(m in window for m in self.KERAS_MARKERS) and not all(
            m in window for m in self.KERAS3_WEIGHTS
        ):
            raise _refuse("no Keras model found")
        sample_text(reader, [(0, reader.size)], limits, "file")


class KerasValidator(Validator):
    """A .keras archive: metadata.json, config.json, the weights member and,
    optionally, assets (e.g. vocabularies) up to a size cap."""

    name = "keras"
    extensions = (".keras",)
    MEMBERS = {"metadata.json", "config.json"}
    WEIGHTS = {"model.weights.h5", "model.weights.npz"}

    def check(self, reader, limits):
        entries = {e.name: e for e in read_zip(reader, self, limits)}
        assets = [e for name, e in entries.items() if name.startswith("assets/")]
        others = set(entries) - self.MEMBERS - self.WEIGHTS - {e.name for e in assets}
        weights = set(entries) & self.WEIGHTS
        if others or not self.MEMBERS <= set(entries) or len(weights) != 1:
            raise _mismatch(self, "archive members are not exactly a Keras model")
        config = json.loads(
            read_zip_member(reader, entries["config.json"], limits.header_max_bytes)
        )
        metadata = json.loads(
            read_zip_member(reader, entries["metadata.json"], MAX_SMALL_MEMBER)
        )
        if not isinstance(config, dict) or "class_name" not in config:
            raise _mismatch(self, "config.json is not a Keras config")
        if not isinstance(metadata, dict) or "keras_version" not in metadata:
            raise _mismatch(self, "metadata.json is not Keras metadata")
        if sum(e.uncompressed_size for e in assets) > limits.keras_assets_max_bytes:
            raise _refuse("assets too large")
        for content in _member_contents(
            reader, assets, limits.keras_assets_max_bytes, limits, "assets"
        ):
            check_free_text(content, "assets")
        weights_entry = entries[weights.pop()]
        if weights_entry.method == 0:
            magic = reader.read(weights_entry.data_start, 8)
            sample_text(
                reader,
                [(weights_entry.data_start, weights_entry.data_end)],
                limits,
                "weights",
            )
        else:
            stream = DecompressedStream(
                _SliceReader(reader, weights_entry.data_start, weights_entry.data_end),
                "deflate",
                limits.read_budget_bytes,
                limits,
                "weights",
            )
            magic = stream.read_upto(8)
            stream.skip(max(0, weights_entry.uncompressed_size - 8))
        if magic != HDF5_MAGIC and not magic.startswith(b"PK\x03\x04"):
            raise _mismatch(self, "weights member is not HDF5 or NumPy")


TORCH_LEGACY_MAGIC = b"\x80\x02\x8a\x0a\x6c\xfc\x9c\x46\xf9\x20\x6a\xa8\x50\x19"
_TORCH_SMALL = re.compile(
    r"^(version|byteorder|\.format_version|\.storage_alignment|\.data/version"
    r"|\.data/serialization_id)$"
)
_TORCH_STORAGE = re.compile(r"^(data|constants|traced_inputs)/\d+$")
_TORCH_PICKLES = {"data.pkl", "constants.pkl", "traced_inputs.pkl"}
_TORCH_CODE = re.compile(r"^code/[\w./-]+\.(py|debug_pkl|pkl)$")
_TORCH_EXTRA = re.compile(r"^extra/[\w./-]+$")


class PytorchValidator(Validator):
    """torch.save and TorchScript archives (zip, one top-level folder), and
    the legacy pickle-stream format."""

    name = "pytorch"
    extensions = (".pt", ".pth")

    def check(self, reader, limits):
        if reader.head().startswith(TORCH_LEGACY_MAGIC):
            return self._check_legacy(reader, limits)
        entries = read_zip(reader, self, limits)
        prefixes = {e.name.split("/", 1)[0] for e in entries}
        if len(prefixes) != 1 or any("/" not in e.name for e in entries):
            raise _mismatch(self, "archive has more than one top-level folder")
        prefix = prefixes.pop() + "/"
        pickles, small, storages, code, extra = {}, [], [], [], []
        for entry in entries:
            rest = entry.name[len(prefix) :]
            if rest in _TORCH_PICKLES:
                pickles[rest] = entry
            elif _TORCH_SMALL.match(rest):
                small.append(entry)
            elif _TORCH_STORAGE.match(rest):
                if entry.method != 0:
                    raise _mismatch(self, "tensor data member is compressed")
                storages.append(entry)
            elif _TORCH_CODE.match(rest):
                code.append(entry)
            elif _TORCH_EXTRA.match(rest):
                extra.append(entry)
            else:
                raise _mismatch(self, "archive member not part of a PyTorch file")
        if "data.pkl" not in pickles:
            raise _mismatch(self, "no data.pkl in the archive")
        for entry in small:
            if entry.uncompressed_size > 64:
                raise _mismatch(self, "version file too large")
        for content in _member_contents(reader, small, 64, limits, "version files"):
            if not re.fullmatch(rb"[\w.\-\n]*", content):
                raise _mismatch(self, "version file is not a version")
        if sum(e.uncompressed_size for e in code) > limits.torch_code_max_bytes:
            raise _refuse("TorchScript code too large")
        for content in _member_contents(
            reader, code, limits.torch_code_max_bytes, limits, "code"
        ):
            check_free_text(content, "code")
        if sum(e.uncompressed_size for e in extra) > limits.torch_extra_max_bytes:
            raise _refuse("extra files too large")
        for content in _member_contents(
            reader, extra, limits.torch_extra_max_bytes, limits, "extra files"
        ):
            check_free_text(content, "extra files")
            sample_text_bytes(content, limits, "extra files")
        for name, entry in pickles.items():
            if entry.uncompressed_size > limits.scan_bytes:
                raise _limit(f"{name} too large to check")
            data = read_zip_member(reader, entry, limits.scan_bytes, limits, name)
            walk = _walk_pickle_bytes(data, limits, name, self)
            if name == "data.pkl":
                judge_pickle_walk(walk, limits, require_complete=True)
            elif walk.table_global:
                raise _refuse(f"holds a data table ({walk.table_global})")
            sample_text_bytes(data, limits, name)
        ranges = [(e.data_start, e.data_end) for e in storages]
        largest = sorted(ranges, key=lambda r: r[1] - r[0], reverse=True)[:8]
        sample_text(reader, ranges, limits, "tensor data")
        sample_text(reader, largest, limits, "tensor data")

    def _check_legacy(self, reader, limits):
        stream = Stream(reader)
        try:
            for _ in range(3):
                if not walk_pickle(stream, limits).complete:
                    raise _mismatch(self, "legacy preamble does not parse")
            walk = walk_pickle(stream, limits)
            judge_pickle_walk(walk, limits, require_complete=True)
            if not walk_pickle(stream, limits).complete:
                raise _mismatch(self, "legacy storage list does not parse")
        except Truncated:
            raise _mismatch(self, "legacy pickles do not parse")
        sample_text(reader, [(stream.pos, reader.size)], limits, "tensor data")


class PickleValidator(Validator):
    name = "pickle"
    extensions = (".pkl",)

    def check(self, reader, limits):
        if not _is_pickle_start(reader.head()):
            raise _mismatch(self, "not a binary pickle (protocol 2 to 5)")
        stream = Stream(reader)
        walk = walk_pickle(stream, limits)
        judge_pickle_walk(walk, limits, require_complete=True)
        if stream.pos != reader.size:
            raise _mismatch(self, "bytes after the end of the pickle")
        sample_text(reader, [(0, reader.size)], limits, "file", allow=is_lightgbm_text)


class JoblibValidator(Validator):
    """joblib files are pickles, optionally compressed (zlib, gzip, bz2, xz,
    lzma, lz4), with NumPy array data written raw between pickle opcodes. The
    whole stream is walked; array data is skipped using each array wrapper's
    shape and dtype."""

    name = "joblib"
    extensions = (".joblib",)

    def check(self, reader, limits):
        head = reader.head()
        if _is_pickle_start(head):
            stream = Stream(reader)
            compressed = False
        else:
            kind = compression_of(head)
            if kind is None:
                raise _mismatch(self, "not a pickle or a compressed pickle")
            try:
                start = DecompressedStream(reader, kind, 64).read(2)
            except (Truncated,) + DECOMPRESSION_ERRORS:
                raise _mismatch(self, "compressed stream does not hold a pickle")
            if not _is_pickle_start(start):
                raise _mismatch(self, "compressed stream does not hold a pickle")
            stream = DecompressedStream(
                reader,
                kind,
                limits.decompressed_max_bytes,
                limits,
                "decompressed data",
                is_lightgbm_text,
            )
            compressed = True
        try:
            walk = walk_pickle(stream, limits, joblib_arrays=True)
            judge_pickle_walk(walk, limits, require_complete=True)
            at_end = stream.at_end() if compressed else stream.pos == reader.size
            if not at_end:
                raise _mismatch(self, "bytes after the end of the pickle")
        except Truncated:
            raise _limit("pickle could not be read to the end")
        if not compressed:
            sample_text(
                reader, [(0, reader.size)], limits, "file", allow=is_lightgbm_text
            )


# --------------------------------------------------------------------------
# R serialisation (.rds)
# --------------------------------------------------------------------------


class _Unsupported(Exception):
    pass


class _XdrWalker:
    """Walks R's XDR serialisation, skipping data, keeping R's reference table
    (only short symbol names, up to a cap) so that symbols written as
    references can still be named. Long strings are checked for text. A
    header read ahead is handed back with ``flags=``."""

    NILVALUE = 254
    REF = 255
    ALTREP = 238
    NO_PAYLOAD = {253, 252, 251, 250, 242, 241, 254}
    PAIRLIST_TYPES = {2, 3, 5, 6, 17, 239, 240}
    ATOMIC_WIDTH = {10: 4, 13: 4, 14: 8, 15: 16, 24: 1}
    ATOMIC_TYPES = {10, 13, 14, 15, 16, 24}
    MAX_REFS_KEPT = 100_000

    def __init__(self, stream, limits: Limits):
        self.stream = stream
        self.limits = limits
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
        if n <= 256:
            return self.stream.read(n).decode("utf-8", "replace")
        if n >= 1024:
            window = self.stream.read(min(n, self.limits.text_window_bytes))
            if is_text_window(window) or is_tabular_text(window):
                raise _refuse("text found in a string")
            self.stream.skip(n - len(window))
            return None
        self.stream.skip(n)
        return None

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
            self.stream.skip(n * self.ATOMIC_WIDTH[sxp])
        return n

    def item(self, depth: int = 0, flags: Optional[int] = None):
        """Skip one item; return (type, is_object, length or None)."""
        if depth > 500:
            raise _Unsupported
        self._count()
        if flags is None:
            flags = self.int()
        sxp, is_obj, has_attr, has_tag = self.parse(flags)
        if sxp in self.NO_PAYLOAD:
            return sxp, False, None
        if sxp == self.REF:
            self.ref(flags)
            return sxp, False, None
        if sxp in (247, 248, 249):
            self.int()
            for _ in range(self.length()):
                self.item(depth + 1)
            self._ref_add(None)
            return sxp, False, None
        if sxp == 1:
            self.int()
            self._ref_add(self.charsxp_body())
            return sxp, False, None
        if sxp == 4:
            self._ref_add(None)
            self.int()
            for _ in range(4):
                self.item(depth + 1)
            return sxp, is_obj, None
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
                    return sxp, is_obj, None
                self._count()
        if sxp in (7, 8):
            self.stream.skip(self.int())
            return sxp, False, None
        if sxp == 9:
            self.charsxp_body()
            return sxp, False, None
        n = None
        if sxp in self.ATOMIC_TYPES:
            n = self.atomic_payload(sxp)
        elif sxp in (19, 20):
            n = self.length()
            for _ in range(n):
                self.item(depth + 1)
        elif sxp == 22:
            self._ref_add(None)
            self.item(depth + 1)
            self.item(depth + 1)
        elif sxp == 23:
            self._ref_add(None)
        elif sxp == 25:
            pass
        else:
            raise _Unsupported
        if has_attr:
            self.item(depth + 1)
        return sxp, is_obj, n

    def altrep(self, depth):
        names = self._altrep_info(depth)
        class_name = names[0] if names else None
        length, values = self._altrep_state(class_name, depth)
        self.item(depth + 1)
        if class_name in ("compact_intseq", "compact_realseq") and values:
            return (13 if class_name == "compact_intseq" else 14), False, int(values[0])
        wrapped = {
            "wrap_integer": 13,
            "wrap_real": 14,
            "wrap_string": 16,
            "wrap_logical": 10,
        }
        if class_name in wrapped and length is not None:
            return wrapped[class_name], False, length
        return 13, False, None

    def _altrep_info(self, depth):
        flags = self.int()
        sxp, _, has_attr, has_tag = self.parse(flags)
        if sxp == self.REF:
            self.ref(flags)
            return []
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
        if sxp == 19 and class_name and class_name.startswith("wrap_"):
            n = self.length()
            inner = None
            for i in range(n):
                _t, _o, length = self.item(depth + 1)
                if i == 0:
                    inner = length
            if has_attr:
                self.item(depth + 1)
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

    def string_values(self):
        flags = self.int()
        sxp, _, has_attr, _ = self.parse(flags)
        if sxp != 16:
            self.item(flags=flags)
            return None
        values = []
        for _ in range(self.length()):
            self.int()
            values.append(self.charsxp_body())
        if has_attr:
            self.item()
        return values

    def attributes(self) -> dict:
        attrs = {}
        while True:
            flags = self.int()
            sxp, _, has_attr, has_tag = self.parse(flags)
            if sxp == self.NILVALUE:
                return attrs
            if sxp != 2:
                raise _Unsupported
            if has_attr:
                self.item()
            tag = self.symbol_name() if has_tag else None
            attrs[tag] = self.string_values()


DATA_FRAME_CLASSES = {"data.frame", "tbl_df", "tbl", "data.table", "matrix", "array"}


def _refuse_if_table(attrs: dict, what: str):
    classes = set(attrs.get("class") or []) - {None}
    table_classes = classes & DATA_FRAME_CLASSES
    if table_classes or "row.names" in attrs or "dim" in attrs:
        label = ", ".join(sorted(table_classes)) or (
            "matrix/array" if "dim" in attrs else "data frame"
        )
        raise _refuse(f"top-level object is a {label} ({what})")


def judge_rds(stream, limits: Limits):
    """Walk the whole R serialisation stream and judge its top-level object."""
    try:
        if stream.read(2) != b"X\n":
            raise _limit("only the binary R serialisation format can be checked")
        walker = _XdrWalker(stream, limits)
        version = walker.int()
        walker.int()
        walker.int()
        if version == 3:
            stream.skip(walker.int())
        elif version != 2:
            raise _Unsupported
        flags = walker.int()
        sxp, is_obj, has_attr, _ = walker.parse(flags)
        if sxp in walker.ATOMIC_TYPES or sxp == walker.ALTREP:
            raise _refuse("top-level object is a plain vector")
        if sxp == 19:
            length = walker.length()
            lengths = []
            plain = True
            classed_child = False
            for _ in range(length):
                child_type, child_obj, n = walker.item(1)
                classed_child = classed_child or child_obj
                if child_type in walker.ATOMIC_TYPES and not child_obj:
                    if n is not None:
                        lengths.append(n)
                else:
                    plain = False
            attrs = walker.attributes() if has_attr else {}
            _refuse_if_table(attrs, "list")
            if plain and len(lengths) >= 2 and len(set(lengths)) == 1:
                raise _refuse("list of equal-length vectors (data frame shape)")
            if not is_obj and not classed_child:
                raise _refuse("top-level object is a plain list")
        else:
            walker.item(flags=flags)
        if not stream.at_end():
            raise _refuse("bytes after the end of the R object")
    except Truncated:
        raise _limit("R object could not be read to the end")
    except _Unsupported:
        raise _limit("R object uses a form that cannot be checked")
    except DECOMPRESSION_ERRORS:
        raise _refuse("compressed stream is damaged")
    return ContentCheck.PASSED


class RdsValidator(Validator):
    """R data: binary XDR serialisation, uncompressed or gzip/bzip2/xz
    compressed. The whole stream is walked."""

    name = "rds"
    extensions = (".rds",)

    def check(self, reader, limits):
        head = reader.head()
        if head[:2] in (b"X\n", b"A\n", b"B\n"):
            judge_rds(Stream(reader), limits)
            sample_text(reader, [(0, reader.size)], limits, "file")
            return
        kind = compression_of(head)
        if kind not in ("gzip", "bz2", "xz"):
            raise _mismatch(self, "no R serialisation header")
        try:
            start = DecompressedStream(reader, kind, 64).read(2)
        except (Truncated,) + DECOMPRESSION_ERRORS:
            raise _mismatch(self, "no R serialisation header")
        if start not in (b"X\n", b"A\n", b"B\n"):
            raise _mismatch(self, "no R serialisation header")
        stream = DecompressedStream(
            reader, kind, limits.decompressed_max_bytes, limits, "decompressed data"
        )
        judge_rds(stream, limits)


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
