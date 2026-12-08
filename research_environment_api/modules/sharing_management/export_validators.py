"""Format checks for model-file export.

For each accepted extension a validator checks, with ranged reads of the
object version being exported:

- the file's structure for its format, from the first byte to the last where
  the format defines it (container directories, headers, tensor and member
  extents, top-level fields), with no unexplained bytes before, between or
  after the parts the format defines;
- for pickle-based formats (.pkl, .joblib, PyTorch archives) and R data
  (.rds), what the top-level object is: data tables, arrays and plain
  containers are refused, and a pickle must reference a class from a
  recognised model library (MODEL_EXPORT_PICKLE_MODEL_MODULES);
- a sample of windows spread across the object's data, refused when a window
  is mostly printable text with line structure.

Nothing is deserialised, imported, unpickled or executed: pickle streams are
walked opcode by opcode, zip archives are read from their central directory,
and R serialisation is walked by a reader that skips over the data. Every
walk is bounded (bytes read, opcodes, items, decompressed output), and in
production the validators run in a separate process with a memory limit and
a wall-clock timeout (export_runner.py). A check that cannot reach a decision
within its bounds refuses the file.

These checks are a filter for mistakes and casual attempts. They do not
establish what a file contains. The record of every request, the retained
copy and the volume limits are the control.

Adding a format: write a ``Validator`` subclass (``name``, ``extensions``,
``check``) and add an instance to ``VALIDATORS``. Whether an extension is
accepted is configuration (MODEL_EXPORT_ALLOWED_EXTENSIONS).
"""

import bz2
import io
import json
import lzma
import math
import pickletools
import re
import struct
import zlib
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from research_environment_api.modules.sharing_management.exceptions import (
    ContentRefusedError,
    SignatureMismatchError,
)

HEAD_BYTES = 64 * 1024
CHUNK_BYTES = 1024 * 1024
MAX_ZIP_CENTRAL_DIRECTORY = 16 * 1024 * 1024
MAX_SMALL_MEMBER = 64 * 1024
MAX_TORCHSCRIPT_CODE_BYTES = 16 * 1024 * 1024
# Gap allowed between consecutive zip entries for local-header extra fields
# and data descriptors (alignment padding, zip64 sizes).
MAX_ZIP_ENTRY_GAP = 128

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


class ContentCheck:
    PASSED = "passed"
    REFUSED = "refused"


@dataclass(frozen=True)
class Limits:
    """Bounds for one validation. ``scan_bytes`` bounds the bytes read for the
    content walk and the decompressed output; ``read_budget_bytes`` bounds all
    reads of one validation."""

    scan_bytes: int = 8 * 1024 * 1024
    header_max_bytes: int = 4 * 1024 * 1024
    read_budget_bytes: int = 256 * 1024 * 1024
    max_opcodes: int = 2_000_000
    max_memo_strings: int = 100_000
    max_items: int = 1_000_000
    text_windows: int = 32
    text_window_bytes: int = 4096
    model_modules: tuple = DEFAULT_MODEL_MODULES


def _mismatch(validator, detail: str) -> SignatureMismatchError:
    return SignatureMismatchError(
        f"The file is not a valid {validator.name} file.", detail=detail
    )


def _refuse(detail: str) -> ContentRefusedError:
    return ContentRefusedError(detail=detail)


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------


class Truncated(Exception):
    """The data ended before the structure did."""


class ObjectReader:
    """Ranged reads of one object version. ``read_range`` is a callable
    ``(start, end_inclusive) -> bytes``. The first ``HEAD_BYTES`` are cached;
    reads beyond ``budget`` bytes in total refuse the file."""

    def __init__(
        self,
        size: int,
        read_range: Callable[[int, int], bytes],
        budget: Optional[int] = None,
    ):
        self.size = size
        self._read_range = read_range
        self._head: Optional[bytes] = None
        self.budget = budget
        self.bytes_read = 0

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

    def _fetch(self, start: int, length: int) -> bytes:
        if length <= 0:
            return b""
        if self.budget is not None and self.bytes_read + length > self.budget:
            raise _refuse("read budget exceeded")
        self.bytes_read += length
        return self._read_range(start, start + length - 1)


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


class DecompressedStream:
    """Sequential reads of a compressed object's decompressed bytes, at most
    ``limit`` bytes of output in total and at most ``STEP`` per decompressor
    call. Exceeding the limit raises Truncated. With ``limits`` given, windows
    of the output are checked for text as it is produced."""

    STEP = 4 * 1024 * 1024

    def __init__(
        self, reader: ObjectReader, kind: str, limit: int, limits=None, what="data"
    ):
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
        if limits is not None:
            self._interval = max(
                limits.text_window_bytes, limit // max(1, limits.text_windows)
            )
            self._next_sample = 0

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

    def _available(self) -> int:
        return len(self._buf) - self._off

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
            if len(piece) >= 256 and is_text_window(piece):
                raise _refuse(f"text found in the {self._what}")
            self._next_sample += self._interval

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
        """Up to ``n`` bytes: fewer when the stream or the limit ends first."""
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
        """True when the decompressed stream has ended and nothing follows the
        compressed data."""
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
    raise ValueError(kind)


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


# --------------------------------------------------------------------------
# Text sampler
# --------------------------------------------------------------------------

_PRINTABLE = bytes(range(0x20, 0x7F)) + b"\t\n\r"
_PRINTABLE_TABLE = bytes(1 if b in _PRINTABLE else 0 for b in range(256))


def is_text_window(window: bytes) -> bool:
    """Mostly printable text with line structure."""
    if len(window) < 256:
        return False
    printable = sum(window.translate(_PRINTABLE_TABLE))
    return printable >= 0.9 * len(window) and window.count(b"\n") >= 4


def sample_text(
    reader: ObjectReader,
    ranges: Iterable[tuple[int, int]],
    limits: Limits,
    what: str = "data",
):
    """Read ``limits.text_windows`` windows spread evenly across ``ranges``
    (absolute [start, end) byte ranges) and refuse if any is text."""
    ranges = [(s, e) for s, e in ranges if e > s]
    total = sum(e - s for s, e in ranges)
    if total <= 0:
        return
    window = limits.text_window_bytes
    count = min(limits.text_windows, max(1, total // window))
    for i in range(count):
        point = int(total * (i + 0.5) / count)
        for start, end in ranges:
            if point < end - start:
                offset = max(start, min(start + point - window // 2, end - window))
                data = reader.read(offset, min(window, end - offset))
                if is_text_window(data):
                    raise _refuse(f"text found in the {what}")
                break
            point -= end - start


def sample_text_bytes(data: bytes, limits: Limits, what: str):
    window = limits.text_window_bytes
    if len(data) < window:
        if is_text_window(data):
            raise _refuse(f"text found in the {what}")
        return
    count = min(limits.text_windows, max(1, len(data) // window))
    for i in range(count):
        offset = int((len(data) - window) * i / max(1, count - 1)) if count > 1 else 0
        if is_text_window(data[offset : offset + window]):
            raise _refuse(f"text found in the {what}")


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

JOBLIB_ARRAY = "joblib.numpy_pickle.NumpyArrayWrapper"


@dataclass
class PickleWalk:
    root_class: Optional[str] = None
    root_plain: bool = False
    model_global: Optional[str] = None
    complete: bool = False
    stopped_at_array: bool = False
    opcodes: int = 0
    globals_seen: int = 0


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


def _is_model_global(qualified: str, modules) -> bool:
    if qualified.startswith(DATA_CONTAINER_PREFIXES):
        return False
    top = qualified.split(".", 1)[0]
    return top in modules


def walk_pickle(
    stream, limits: Limits, stop_at_joblib_array: bool = False
) -> PickleWalk:
    """Walk one pickle up to STOP. Long arguments are skipped, not read. Only
    short strings are kept, and only those memoised, up to
    ``limits.max_memo_strings``: enough to name the classes referenced."""
    walk = PickleWalk()
    memo: dict = {}
    memo_next = 0
    recent: list = []
    decided_root = False
    joblib_wrapper_seen = False

    def push(value):
        recent.append(value)
        if len(recent) > 2:
            del recent[0]

    def remember(index, value):
        if (
            isinstance(value, str)
            and index is not None
            and len(memo) < limits.max_memo_strings
        ):
            memo[index] = value

    while True:
        code = stream.read(1)
        op = pickletools.code2op.get(code.decode("latin-1"))
        if op is None:
            raise _refuse("not a pickle stream")
        walk.opcodes += 1
        if walk.opcodes > limits.max_opcodes:
            raise _refuse("too many pickle opcodes to check")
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
                else:
                    stream.skip(length)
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
            push(memo.get(value))
            continue
        if name in _STRING_OPS:
            # Strings do not decide the top-level object: the first ones are
            # usually a class's module and name for STACK_GLOBAL.
            push(value)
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
            walk.globals_seen += 1
            push(None)
            if not decided_root:
                walk.root_class = qualified
                decided_root = True
            if walk.model_global is None and _is_model_global(
                qualified, limits.model_modules
            ):
                walk.model_global = qualified
            if qualified == JOBLIB_ARRAY:
                joblib_wrapper_seen = True
            continue
        if not decided_root and name in _PLAIN_ROOT_OPS:
            walk.root_plain = True
            decided_root = True
        if name == "BUILD" and joblib_wrapper_seen and stop_at_joblib_array:
            # joblib writes the array's raw bytes after the wrapper is built.
            walk.stopped_at_array = True
            return walk
        push(None)


TABLE_PREFIXES = (
    "pandas.",
    "polars.",
    "pyarrow.",
    "datatable.",
    "scipy.sparse.",
    "numpy.",
    "joblib.numpy_pickle.",
)


def judge_pickle_walk(walk: PickleWalk, limits: Limits, require_complete: bool):
    """Refuse a top-level table or array, and anything that does not reference
    a class from a recognised model library."""
    if walk.root_class and walk.root_class.startswith(
        TABLE_PREFIXES + DATA_CONTAINER_PREFIXES
    ):
        raise _refuse(f"top-level object is {walk.root_class}")
    if walk.model_global is None:
        if walk.root_plain:
            raise _refuse("plain data (no model class referenced)")
        raise _refuse("no class from a recognised model library")
    if require_complete and not walk.complete:
        raise _refuse("pickle could not be read to the end")
    return ContentCheck.PASSED


# --------------------------------------------------------------------------
# Zip archives
# --------------------------------------------------------------------------

ZIP_LOCAL = b"PK\x03\x04"


@dataclass
class ZipEntry:
    name: str
    method: int
    flags: int
    compressed_size: int
    uncompressed_size: int
    local_header_offset: int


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


def read_zip(reader: ObjectReader, validator) -> list:
    """The archive's entries. Refuses unless the archive starts at byte 0,
    the end record closes the file with no comment, the central directory sits
    right before it, and the entries follow each other with no room for
    anything else between them."""
    if not reader.head().startswith(ZIP_LOCAL):
        raise _mismatch(validator, "not a zip archive")
    tail_len = min(reader.size, 22 + 20 + 56)
    tail = reader.read(reader.size - tail_len, tail_len)
    if tail[-22:-18] != b"PK\x05\x06":
        raise _mismatch(validator, "zip end record is not at the end of the file")
    eocd = tail[-22:]
    (_, _, _, entries, cd_size, cd_offset, comment_len) = struct.unpack(
        "<HHHHIIH", eocd[4:22]
    )
    if comment_len:
        raise _mismatch(validator, "zip comment present")
    cd_end = reader.size - 22
    if entries == 0xFFFF or cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
        locator = tail[-42:-22]
        if locator[:4] != b"PK\x06\x07":
            raise _mismatch(validator, "zip64 locator missing")
        (zip64_offset,) = struct.unpack("<Q", locator[8:16])
        if zip64_offset != reader.size - 22 - 20 - 56:
            raise _mismatch(validator, "zip64 end record misplaced")
        record = reader.read(zip64_offset, 56)
        if record[:4] != b"PK\x06\x06":
            raise _mismatch(validator, "zip64 end record missing")
        entries, cd_size, cd_offset = struct.unpack("<QQQ", record[32:56])
        cd_end = zip64_offset
    if cd_size > MAX_ZIP_CENTRAL_DIRECTORY or cd_offset + cd_size != cd_end:
        raise _mismatch(validator, "zip central directory is not where it should be")
    directory = reader.read(cd_offset, cd_size)
    result = []
    pos = 0
    while pos < len(directory):
        if directory[pos : pos + 4] != b"PK\x01\x02" or pos + 46 > len(directory):
            raise _mismatch(validator, "bad zip central directory entry")
        flags, method = struct.unpack("<HH", directory[pos + 8 : pos + 12])
        comp, uncomp = struct.unpack("<II", directory[pos + 20 : pos + 28])
        name_len, extra_len, comment_len = struct.unpack(
            "<HHH", directory[pos + 28 : pos + 34]
        )
        offset = struct.unpack("<I", directory[pos + 42 : pos + 46])[0]
        name = directory[pos + 46 : pos + 46 + name_len].decode("utf-8", "replace")
        extra = directory[pos + 46 + name_len : pos + 46 + name_len + extra_len]
        if 0xFFFFFFFF in (comp, uncomp, offset):
            uncomp, comp, offset = _zip64_extra(extra, uncomp, comp, offset)
        if comment_len:
            raise _mismatch(validator, "zip entry comment present")
        result.append(ZipEntry(name, method, flags, comp, uncomp, offset))
        pos += 46 + name_len + extra_len + comment_len
    if len(result) != entries or not result:
        raise _mismatch(validator, "zip entry count mismatch")
    ordered = sorted(result, key=lambda e: e.local_header_offset)
    if ordered[0].local_header_offset != 0:
        raise _mismatch(validator, "bytes before the first zip entry")
    names = set()
    for entry, following in zip(ordered, ordered[1:] + [None]):
        if entry.name in names:
            raise _mismatch(validator, "duplicate zip entry")
        names.add(entry.name)
        if entry.method not in (0, 8):
            raise _mismatch(validator, "unsupported zip compression")
        next_start = following.local_header_offset if following else cd_offset
        minimum = (
            entry.local_header_offset
            + 30
            + len(entry.name.encode())
            + entry.compressed_size
        )
        gap = next_start - minimum
        if gap < 0 or gap > MAX_ZIP_ENTRY_GAP:
            raise _mismatch(validator, "bytes between zip entries")
    return result


def zip_entry_data_range(reader: ObjectReader, entry: ZipEntry, validator):
    header = reader.read(entry.local_header_offset, 30)
    if len(header) < 30 or header[:4] != ZIP_LOCAL:
        raise _mismatch(validator, "bad zip local header")
    name_len, extra_len = struct.unpack("<HH", header[26:30])
    start = entry.local_header_offset + 30 + name_len + extra_len
    return start, start + entry.compressed_size


def read_zip_member(reader, entry, limit, validator) -> bytes:
    """Up to ``limit`` bytes of a member's content (inflated if deflated)."""
    start, end = zip_entry_data_range(reader, entry, validator)
    if entry.method == 0:
        return reader.read(start, min(limit, end - start))
    stream = DecompressedStream(_SliceReader(reader, start, end), "deflate", limit)
    return stream.read_upto(limit)


class _SliceReader(ObjectReader):
    """An ObjectReader over [start, end) of another reader."""

    def __init__(self, base: ObjectReader, start: int, end: int):
        super().__init__(end - start, lambda s, e: base.read(start + s, e - s + 1))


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
        """Raise SignatureMismatchError or ContentRefusedError, or return."""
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


SAFETENSORS_DTYPES = {
    "BOOL": 1,
    "U8": 1,
    "I8": 1,
    "F8_E4M3": 1,
    "F8_E5M2": 1,
    "F8_E8M0": 1,
    "U16": 2,
    "I16": 2,
    "F16": 2,
    "BF16": 2,
    "U32": 4,
    "I32": 4,
    "F32": 4,
    "U64": 8,
    "I64": 8,
    "F64": 8,
}


class SafetensorsValidator(Validator):
    name = "safetensors"
    extensions = (".safetensors",)

    def check(self, reader, limits):
        head = reader.head()
        if len(head) < 10:
            raise _mismatch(self, "too short")
        (header_len,) = struct.unpack("<Q", head[:8])
        if header_len < 2 or header_len > min(reader.size - 8, limits.header_max_bytes):
            raise _mismatch(self, "header length out of range")
        header = reader.read(8, header_len)
        if not header.lstrip().startswith(b"{"):
            raise _mismatch(self, "header is not a JSON object")
        parsed = json.loads(header.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise _mismatch(self, "header is not a JSON object")
        data_start = 8 + header_len
        data_len = reader.size - data_start
        extents = []
        for key, value in parsed.items():
            if key == "__metadata__":
                if not isinstance(value, dict) or not all(
                    isinstance(k, str) and isinstance(v, str) for k, v in value.items()
                ):
                    raise _mismatch(self, "metadata is not a string map")
                continue
            if not (
                isinstance(value, dict)
                and set(value) == {"dtype", "shape", "data_offsets"}
                and value["dtype"] in SAFETENSORS_DTYPES
                and isinstance(value["shape"], list)
                and all(isinstance(d, int) and d >= 0 for d in value["shape"])
                and isinstance(value["data_offsets"], list)
                and len(value["data_offsets"]) == 2
                and all(isinstance(o, int) for o in value["data_offsets"])
            ):
                raise _mismatch(self, "bad tensor entry")
            start, end = value["data_offsets"]
            expected = math.prod(value["shape"]) * SAFETENSORS_DTYPES[value["dtype"]]
            if end - start != expected:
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
# GGUF metadata value types -> fixed size (strings and arrays handled apart)
GGUF_SCALARS = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}


class GgufValidator(Validator):
    name = "gguf"
    extensions = (".gguf",)

    def _string(self, stream, keep=False):
        (length,) = struct.unpack("<Q", stream.read(8))
        if length > stream.remaining():
            raise Truncated
        if keep and length <= 256:
            return stream.read(length).decode("utf-8", "replace")
        stream.skip(length)
        return None

    def _value(self, stream, kind, limits, counter):
        counter[0] += 1
        if counter[0] > limits.max_items:
            raise _refuse("too many metadata items to check")
        if kind in GGUF_SCALARS:
            return stream.read(GGUF_SCALARS[kind])
        if kind == 8:
            self._string(stream)
            return None
        if kind == 9:
            (item_kind,) = struct.unpack("<I", stream.read(4))
            (count,) = struct.unpack("<Q", stream.read(8))
            if item_kind in GGUF_SCALARS:
                stream.skip(count * GGUF_SCALARS[item_kind])
                return None
            if item_kind not in (8, 9) or count > limits.max_items:
                raise _mismatch(self, "bad metadata array")
            for _ in range(count):
                self._value(stream, item_kind, limits, counter)
            return None
        raise _mismatch(self, "unknown metadata type")

    def check(self, reader, limits):
        stream = Stream(reader)
        if stream.read(4) != b"GGUF":
            raise _mismatch(self, "missing GGUF magic")
        version, tensor_count, kv_count = struct.unpack("<IQQ", stream.read(20))
        if (
            version not in (2, 3)
            or tensor_count == 0
            or tensor_count > limits.max_items
        ):
            raise _mismatch(self, "unsupported GGUF header")
        if kv_count > limits.max_items:
            raise _mismatch(self, "too many metadata entries")
        alignment = 32
        counter = [0]
        for _ in range(kv_count):
            key = self._string(stream, keep=True)
            (kind,) = struct.unpack("<I", stream.read(4))
            value = self._value(stream, kind, limits, counter)
            if key == "general.alignment" and kind == 4:
                (alignment,) = struct.unpack("<I", value)
                if alignment == 0 or alignment & (alignment - 1):
                    raise _mismatch(self, "bad alignment")
        tensors = []
        for _ in range(tensor_count):
            self._string(stream)
            (n_dims,) = struct.unpack("<I", stream.read(4))
            if not 1 <= n_dims <= 4:
                raise _mismatch(self, "bad tensor dimensions")
            dims = struct.unpack(f"<{n_dims}Q", stream.read(8 * n_dims))
            ggml_type, offset = struct.unpack("<IQ", stream.read(12))
            if ggml_type not in GGML_TYPES:
                raise _mismatch(self, "unknown tensor type")
            block, type_size = GGML_TYPES[ggml_type]
            elements = math.prod(dims)
            if elements % block:
                raise _mismatch(self, "tensor size not a whole number of blocks")
            tensors.append((offset, elements // block * type_size))
        data_start = -(-stream.pos // alignment) * alignment
        tensors.sort()
        cursor = 0
        for offset, nbytes in tensors:
            if offset % alignment or offset < cursor or offset - cursor >= alignment:
                raise _mismatch(self, "tensor data misplaced")
            cursor = offset + nbytes
        end = data_start + cursor
        padded = -(-end // alignment) * alignment
        if not end <= reader.size <= padded:
            raise _mismatch(self, "file length does not match the tensor data")
        sample_text(reader, [(data_start, reader.size)], limits, "tensor data")


class OnnxValidator(Validator):
    """ONNX is a protobuf ModelProto: walk its top-level fields and the
    graph's top-level fields to their ends."""

    name = "onnx"
    extensions = (".onnx",)
    MODEL_FIELDS = {
        1: 0,
        2: 2,
        3: 2,
        4: 2,
        5: 0,
        6: 2,
        7: 2,
        8: 2,
        14: 2,
        20: 2,
        25: 2,
        26: 2,
    }
    GRAPH_FIELDS = {1: 2, 2: 2, 5: 2, 10: 2, 11: 2, 12: 2, 13: 2, 14: 2, 15: 2, 16: 2}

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

    def _walk(self, stream, end, fields, limits, counter):
        seen = []
        while stream.pos < end:
            counter[0] += 1
            if counter[0] > limits.max_items:
                raise _refuse("too many fields to check")
            tag = self._varint(stream)
            field_number, wire = tag >> 3, tag & 7
            if fields.get(field_number) != wire:
                raise _mismatch(self, "unexpected field")
            value = self._varint(stream)
            start = stream.pos
            if wire == 2:
                if stream.pos + value > end:
                    raise _mismatch(self, "field runs past its end")
                stream.skip(value)
            seen.append((field_number, value, start))
        if stream.pos != end:
            raise _mismatch(self, "field runs past its end")
        return seen

    def check(self, reader, limits):
        stream = Stream(reader)
        counter = [0]
        fields = self._walk(stream, reader.size, self.MODEL_FIELDS, limits, counter)
        if not fields or fields[0][0] != 1 or not 1 <= fields[0][1] <= 100:
            raise _mismatch(self, "does not start with an ONNX ir_version")
        graphs = [f for f in fields if f[0] == 7]
        if len(graphs) != 1 or not any(f[0] == 8 for f in fields):
            raise _mismatch(self, "no single graph and opset")
        _, length, start = graphs[0]
        graph_stream = Stream(reader, start, start + length)
        self._walk(graph_stream, start + length, self.GRAPH_FIELDS, limits, counter)
        sample_text(reader, [(start, start + length)], limits, "graph")


class TfliteValidator(Validator):
    """TFLite is a FlatBuffer: check the root table, its vtable, the schema
    version and that every buffer lies inside the file without overlap."""

    name = "tflite"
    extensions = (".tflite",)

    def _u32(self, reader, offset):
        data = reader.read(offset, 4)
        if len(data) != 4:
            raise Truncated
        return struct.unpack("<I", data)[0]

    def _table(self, reader, offset):
        (soffset,) = struct.unpack("<i", reader.read(offset, 4))
        vtable = offset - soffset
        if not 0 <= vtable < reader.size:
            raise _mismatch(self, "vtable outside the file")
        vt_size, _table_size = struct.unpack("<HH", reader.read(vtable, 4))
        if vt_size < 4 or vt_size % 2 or vt_size > 4 + 2 * 64:
            raise _mismatch(self, "bad vtable")
        slots = struct.unpack(
            f"<{(vt_size - 4) // 2}H", reader.read(vtable + 4, vt_size - 4)
        )
        return slots

    def _field(self, slots, index):
        return slots[index] if index < len(slots) else 0

    def _vector(self, reader, at):
        target = at + self._u32(reader, at)
        length = self._u32(reader, target)
        return target + 4, length

    def check(self, reader, limits):
        head = reader.head()
        if len(head) < 8 or head[4:8] != b"TFL3":
            raise _mismatch(self, "missing TFL3 identifier")
        root = struct.unpack("<I", head[:4])[0]
        if not 8 <= root < reader.size:
            raise _mismatch(self, "bad root offset")
        slots = self._table(reader, root)
        version_at = self._field(slots, 0)
        if not version_at or self._u32(reader, root + version_at) != 3:
            raise _mismatch(self, "not schema version 3")
        if not self._field(slots, 2) or not self._field(slots, 4):
            raise _mismatch(self, "no subgraphs or buffers")
        sub_start, sub_count = self._vector(reader, root + self._field(slots, 2))
        if sub_count == 0 or sub_start + 4 * sub_count > reader.size:
            raise _mismatch(self, "bad subgraphs")
        buf_start, buf_count = self._vector(reader, root + self._field(slots, 4))
        if buf_count > limits.max_items or buf_start + 4 * buf_count > reader.size:
            raise _mismatch(self, "bad buffers")
        extents = []
        for i in range(buf_count):
            at = buf_start + 4 * i
            table = at + self._u32(reader, at)
            bslots = self._table(reader, table)
            data_at = self._field(bslots, 0)
            if data_at:
                start, length = self._vector(reader, table + data_at)
                extents.append((start, start + length))
            offset_at, size_at = self._field(bslots, 1), self._field(bslots, 2)
            if offset_at and size_at:
                (offset,) = struct.unpack("<Q", reader.read(table + offset_at, 8))
                (size,) = struct.unpack("<Q", reader.read(table + size_at, 8))
                if offset > 1:
                    extents.append((offset, offset + size))
        extents.sort()
        cursor = 0
        for start, end in extents:
            if start < cursor or end > reader.size:
                raise _mismatch(self, "buffers overlap or run past the file")
            cursor = end
        sample_text(reader, extents or [(0, reader.size)], limits, "buffers")
        sample_text(reader, [(0, reader.size)], limits, "file")


HDF5_MAGIC = b"\x89HDF\r\n\x1a\n"


class Hdf5Validator(Validator):
    """HDF5 with the superblock at byte 0, its end-of-file address equal to
    the file length, and Keras markers near the start of the file."""

    name = "hdf5"
    extensions = (".h5",)
    KERAS_MARKERS = (
        b"keras_version",
        b"model_config",
        b"layer_names",
        b"_layer_checkpoint_dependencies",
    )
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
        if not any(m in window for m in self.KERAS_MARKERS):
            raise _refuse("no Keras model found")
        sample_text(reader, [(0, reader.size)], limits, "file")


class KerasValidator(Validator):
    name = "keras"
    extensions = (".keras",)
    MEMBERS = {"metadata.json", "config.json"}
    WEIGHTS = {"model.weights.h5", "model.weights.npz"}

    def check(self, reader, limits):
        entries = {e.name: e for e in read_zip(reader, self)}
        weights = set(entries) & self.WEIGHTS
        if (
            set(entries) - self.MEMBERS - self.WEIGHTS
            or not self.MEMBERS <= set(entries)
            or len(weights) != 1
        ):
            raise _mismatch(self, "archive members are not exactly a Keras model")
        config = json.loads(
            read_zip_member(
                reader, entries["config.json"], limits.header_max_bytes, self
            )
        )
        metadata = json.loads(
            read_zip_member(reader, entries["metadata.json"], MAX_SMALL_MEMBER, self)
        )
        if not isinstance(config, dict) or "class_name" not in config:
            raise _mismatch(self, "config.json is not a Keras config")
        if not isinstance(metadata, dict) or "keras_version" not in metadata:
            raise _mismatch(self, "metadata.json is not Keras metadata")
        weights_entry = entries[weights.pop()]
        start, end = zip_entry_data_range(reader, weights_entry, self)
        if weights_entry.method == 0:
            magic = reader.read(start, 8)
            sample_text(reader, [(start, end)], limits, "weights")
        else:
            data = read_zip_member(reader, weights_entry, limits.scan_bytes, self)
            magic = data[:8]
            sample_text_bytes(data, limits, "weights")
        if magic != HDF5_MAGIC and not magic.startswith(b"PK\x03\x04"):
            raise _mismatch(self, "weights member is not HDF5 or NumPy")


TORCH_LEGACY_MAGIC = b"\x80\x02\x8a\x0a\x6c\xfc\x9c\x46\xf9\x20\x6a\xa8\x50\x19"
_TORCH_SMALL = re.compile(
    r"^(version|byteorder|\.format_version|\.storage_alignment|\.data/version|\.data/serialization_id)$"
)
_TORCH_DATA = re.compile(r"^(data|constants)/\d+$")
_TORCH_CODE = re.compile(r"^code/[\w./-]+\.(py|debug_pkl|pkl)$")


class PytorchValidator(Validator):
    name = "pytorch"
    extensions = (".pt", ".pth")

    def check(self, reader, limits):
        if reader.head().startswith(TORCH_LEGACY_MAGIC):
            return self._check_legacy(reader, limits)
        entries = read_zip(reader, self)
        prefixes = {e.name.split("/", 1)[0] for e in entries}
        if len(prefixes) != 1:
            raise _mismatch(self, "archive has more than one top-level folder")
        prefix = prefixes.pop() + "/"
        by_name = {}
        code_bytes = 0
        data_members = []
        for entry in entries:
            rest = entry.name[len(prefix) :]
            if rest in ("data.pkl", "constants.pkl"):
                by_name[rest] = entry
            elif _TORCH_SMALL.match(rest):
                if entry.uncompressed_size > 64:
                    raise _mismatch(self, "version file too large")
            elif _TORCH_DATA.match(rest):
                data_members.append(entry)
            elif _TORCH_CODE.match(rest):
                code_bytes += entry.uncompressed_size
            else:
                raise _mismatch(self, "archive member not part of a PyTorch file")
        if code_bytes > MAX_TORCHSCRIPT_CODE_BYTES:
            raise _mismatch(self, "TorchScript code too large")
        if "data.pkl" not in by_name:
            raise _mismatch(self, "no data.pkl in the archive")
        data = read_zip_member(reader, by_name["data.pkl"], limits.scan_bytes, self)
        if len(data) < by_name["data.pkl"].uncompressed_size:
            raise _refuse("data.pkl too large to check")
        pickle_stream = Stream(ObjectReader.from_bytes(data))
        walk = walk_pickle(pickle_stream, limits)
        judge_pickle_walk(walk, limits, require_complete=True)
        if pickle_stream.pos != len(data):
            raise _mismatch(self, "bytes after the end of data.pkl")
        ranges = []
        for entry in sorted(
            data_members, key=lambda e: e.compressed_size, reverse=True
        ):
            if entry.method == 0:
                ranges.append(zip_entry_data_range(reader, entry, self))
            else:
                sample_text_bytes(
                    read_zip_member(reader, entry, limits.text_window_bytes * 4, self),
                    limits,
                    "tensor data",
                )
        sample_text(reader, ranges[:8], limits, "tensor data")
        sample_text(reader, ranges, limits, "tensor data")

    def _check_legacy(self, reader, limits):
        stream = Stream(reader)
        for _ in range(3):
            walk = walk_pickle(stream, limits)
            if not walk.complete:
                raise _mismatch(self, "legacy preamble does not parse")
        walk = walk_pickle(stream, limits)
        judge_pickle_walk(walk, limits, require_complete=True)
        keys = walk_pickle(stream, limits)
        if not keys.complete:
            raise _mismatch(self, "legacy storage list does not parse")
        sample_text(reader, [(stream.pos, reader.size)], limits, "tensor data")


def _is_pickle_start(head: bytes) -> bool:
    return len(head) >= 2 and head[0] == 0x80 and 2 <= head[1] <= 5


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
        sample_text(reader, [(0, reader.size)], limits, "file")


class JoblibValidator(Validator):
    """joblib files are pickles, optionally compressed, with NumPy array data
    written raw between pickle opcodes. The walk stops at the first array, so
    the model class must appear before it; without arrays the whole pickle is
    walked."""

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
            if kind == "lz4":
                raise _refuse("lz4-compressed files cannot be checked")
            try:
                start = DecompressedStream(reader, kind, 64).read(2)
            except (Truncated, zlib.error, lzma.LZMAError, OSError, EOFError):
                raise _mismatch(self, "compressed stream does not hold a pickle")
            if not _is_pickle_start(start):
                raise _mismatch(self, "compressed stream does not hold a pickle")
            stream = DecompressedStream(
                reader, kind, limits.scan_bytes, limits, "decompressed data"
            )
            compressed = True
        try:
            walk = walk_pickle(stream, limits, stop_at_joblib_array=True)
            judge_pickle_walk(walk, limits, require_complete=not walk.stopped_at_array)
            if not walk.stopped_at_array:
                at_end = stream.at_end() if compressed else stream.pos == reader.size
                if not at_end:
                    raise _mismatch(self, "bytes after the end of the pickle")
        except Truncated:
            raise _refuse("pickle could not be read to a decision")
        if not compressed:
            sample_text(reader, [(0, reader.size)], limits, "file")


# --------------------------------------------------------------------------
# R serialisation (.rds)
# --------------------------------------------------------------------------


class _Unsupported(Exception):
    pass


class _XdrWalker:
    """Walks R's XDR serialisation, skipping data, keeping R's reference table
    so that symbols written as references can still be named. A header read
    ahead is handed back with ``flags=``."""

    NILVALUE = 254
    REF = 255
    ALTREP = 238
    NO_PAYLOAD = {253, 252, 251, 250, 242, 241, 254}
    PAIRLIST_TYPES = {2, 3, 5, 6, 17, 239, 240}
    ATOMIC_WIDTH = {10: 4, 13: 4, 14: 8, 15: 16, 24: 1}
    ATOMIC_TYPES = {10, 13, 14, 15, 16, 24}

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
            raise _refuse("too many R objects to check")

    def charsxp_body(self) -> Optional[str]:
        n = self.int()
        if n < 0:
            return None
        if n <= 256:
            return self.stream.read(n).decode("utf-8", "replace")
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
        if sxp in (247, 248, 249):  # PERSIST, NAMESPACE, PACKAGE
            self.int()
            for _ in range(self.length()):
                self.item(depth + 1)
            self.refs.append(None)
            return sxp, False, None
        if sxp == 1:  # SYMSXP
            self.int()
            self.refs.append(self.charsxp_body())
            return sxp, False, None
        if sxp == 4:  # ENVSXP
            self.refs.append(None)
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
        if sxp in (7, 8):  # SPECIAL, BUILTIN
            self.stream.skip(self.int())
            return sxp, False, None
        if sxp == 9:  # CHARSXP
            self.charsxp_body()
            return sxp, False, None
        n = None
        if sxp in self.ATOMIC_TYPES:
            n = self.atomic_payload(sxp)
        elif sxp in (19, 20):  # VEC, EXPR
            n = self.length()
            for _ in range(n):
                self.item(depth + 1)
        elif sxp == 22:  # EXTPTR
            self.refs.append(None)
            self.item(depth + 1)
            self.item(depth + 1)
        elif sxp == 23:  # WEAKREF
            self.refs.append(None)
        elif sxp == 25:  # S4
            pass
        else:  # bytecode and anything newer
            raise _Unsupported
        if has_attr:
            self.item(depth + 1)
        return sxp, is_obj, n

    def altrep(self, depth):
        """ALTREP: info pairlist (class, package, type), state, attributes.
        Returns the type and length it represents for compact sequences and
        wrappers, else an unknown length."""
        names = self._altrep_info(depth)
        class_name = names[0] if names else None
        length, values = self._altrep_state(class_name, depth)
        self.item(depth + 1)  # attributes (or NILVALUE)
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
                self.refs.append(name)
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
            self.refs.append(name)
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
            raise _refuse("only the binary R serialisation format can be checked")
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
        raise _refuse("R object could not be read to the end")
    except _Unsupported:
        raise _refuse("R object could not be checked")
    except (zlib.error, lzma.LZMAError, OSError, EOFError):
        raise _refuse("compressed stream is damaged")
    return ContentCheck.PASSED


class _RawStream(Stream):
    def at_end(self) -> bool:
        return self.pos == self.end


class RdsValidator(Validator):
    """R data: binary XDR serialisation, uncompressed or gzip/bzip2/xz
    compressed. The whole stream is walked."""

    name = "rds"
    extensions = (".rds",)

    def check(self, reader, limits):
        head = reader.head()
        if head[:2] in (b"X\n", b"A\n", b"B\n"):
            judge_rds(_RawStream(reader), limits)
            sample_text(reader, [(0, reader.size)], limits, "file")
            return
        kind = compression_of(head)
        if kind not in ("gzip", "bz2", "xz"):
            raise _mismatch(self, "no R serialisation header")
        try:
            start = DecompressedStream(reader, kind, 64).read(2)
        except (Truncated, zlib.error, lzma.LZMAError, OSError, EOFError):
            raise _mismatch(self, "no R serialisation header")
        if start not in (b"X\n", b"A\n", b"B\n"):
            raise _mismatch(self, "no R serialisation header")
        stream = DecompressedStream(
            reader, kind, limits.read_budget_bytes * 4, limits, "decompressed data"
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
