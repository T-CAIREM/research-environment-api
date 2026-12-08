"""Format validators for model-file export.

Every check here works on raw bytes fetched with ranged reads. Nothing is ever
deserialised, imported, unpickled or executed: pickle streams are walked with
``pickletools.genops`` (an opcode parser that runs no code), zip files are
read from their central directory, and R serialisation is walked by a small
reader that only skips over the data.

Adding a format
---------------
Write a ``Validator`` subclass with ``name``, ``extensions`` and
``check_signature`` (and ``check_content`` if a content check makes sense),
then add an instance to ``VALIDATORS``. Whether an extension is accepted is
configuration (``MODEL_EXPORT_ALLOWED_EXTENSIONS``); only extensions that have
a validator here can be accepted.

Limits of the content checks (pickle, joblib, PyTorch, R, HDF5)
--------------------------------------------------------------
They are best effort and refuse only the obvious cases of "this is a data
table, not a model". They look at the first ``MODEL_EXPORT_CONTENT_SCAN_BYTES``
of the (decompressed) stream:
- pickle / joblib / PyTorch: refused when the top-level object is a data
  table or array type (pandas, polars, pyarrow, numpy arrays, scipy sparse
  matrices), when the stream references data-table classes and nothing else
  that could be a model, or when a fully scanned pickle references no classes
  at all (plain lists, dicts, numbers and strings). A model object that carries
  its training data as an attribute passes. Data wrapped in a user-defined
  class passes. Classes first referenced after the scan window are not seen.
  lz4-compressed joblib files are not read (content check inconclusive).
- R (.rds): refused when the top-level object is a data.frame, tibble,
  data.table, matrix or array (by its class/row.names/dim attributes when they
  lie within the scan window), or, when the window ends first, a classed list
  whose first elements are plain vectors of equal length (the shape of a data
  frame) or whose first element is a plain vector of at least LONG_COLUMN
  values. Only the binary XDR form (the R default) is walked; ASCII/native
  forms are inconclusive. A data frame whose first column alone fills the
  window and is shorter than LONG_COLUMN is inconclusive (allowed). The scan
  window is MODEL_EXPORT_CONTENT_SCAN_BYTES of compressed input and at most
  DECOMPRESSION_RATIO_CAP times that of decompressed output.
- HDF5 (.h5): refused when the scan window shows pandas HDFStore markers and no
  Keras markers. Other HDF5 content is allowed (inconclusive).
An inconclusive content check allows the export; the record says so.
"""

import bz2
import io
import json
import lzma
import pickletools
import struct
import zlib
from dataclasses import dataclass
from typing import Callable, Optional

from research_environment_api.modules.sharing_management.exceptions import (
    ContentRefusedError,
    SignatureMismatchError,
)

HEAD_BYTES = 64 * 1024
MAX_SAFETENSORS_HEADER = 64 * 1024 * 1024
MAX_ZIP_CENTRAL_DIRECTORY = 16 * 1024 * 1024
# Decompressed output may be at most this many times the compressed scan size.
DECOMPRESSION_RATIO_CAP = 8


class ContentCheck:
    PASSED = "passed"
    REFUSED = "refused"
    INCONCLUSIVE = "inconclusive"
    NOT_APPLICABLE = "not_applicable"


class ObjectReader:
    """Ranged reads of one object version. ``read_range`` is a callable
    ``(start, end_inclusive) -> bytes``; the first ``HEAD_BYTES`` are cached."""

    def __init__(self, size: int, read_range: Callable[[int, int], bytes]):
        self.size = size
        self._read_range = read_range
        self._head: Optional[bytes] = None

    @classmethod
    def from_bytes(cls, data: bytes) -> "ObjectReader":
        return cls(len(data), lambda start, end: data[start : end + 1])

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
        return self._read_range(start, start + length - 1)


@dataclass
class ValidationResult:
    format: str
    content_check: str
    detail: Optional[str] = None


class Validator:
    name: str = ""
    extensions: tuple[str, ...] = ()

    def check_signature(self, reader: ObjectReader) -> None:
        raise NotImplementedError

    def check_content(self, reader: ObjectReader, scan_bytes: int) -> str:
        return ContentCheck.NOT_APPLICABLE

    def validate(self, reader: ObjectReader, scan_bytes: int) -> ValidationResult:
        if reader.size <= 0:
            raise SignatureMismatchError("The file is empty.", detail="empty file")
        self.check_signature(reader)
        return ValidationResult(self.name, self.check_content(reader, scan_bytes))


def _mismatch(validator: Validator, detail: str) -> SignatureMismatchError:
    return SignatureMismatchError(
        f"The file is not a valid {validator.name} file.", detail=detail
    )


# --------------------------------------------------------------------------
# Zip (PyTorch, Keras)
# --------------------------------------------------------------------------

ZIP_LOCAL = b"PK\x03\x04"


@dataclass
class ZipEntry:
    name: str
    method: int
    compressed_size: int
    local_header_offset: int


def read_zip_entries(reader: ObjectReader) -> Optional[list[ZipEntry]]:
    """Entries from the central directory, or None if it cannot be read."""
    if not reader.head().startswith(ZIP_LOCAL):
        return None
    tail_len = min(reader.size, 65536 + 22)
    tail_start = reader.size - tail_len
    tail = reader.read(tail_start, tail_len)
    eocd = tail.rfind(b"PK\x05\x06")
    if eocd < 0 or len(tail) - eocd < 22:
        return None
    (_, _, _, entries, cd_size, cd_offset, _) = struct.unpack(
        "<HHHHIIH", tail[eocd + 4 : eocd + 22]
    )
    if entries == 0xFFFF or cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
        locator = eocd - 20
        if locator < 0 or tail[locator : locator + 4] != b"PK\x06\x07":
            return None
        (zip64_eocd_offset,) = struct.unpack("<Q", tail[locator + 8 : locator + 16])
        record = reader.read(zip64_eocd_offset, 56)
        if len(record) < 56 or record[:4] != b"PK\x06\x06":
            return None
        entries, cd_size, cd_offset = struct.unpack("<QQQ", record[32:56])
    if cd_size > MAX_ZIP_CENTRAL_DIRECTORY or cd_offset + cd_size > reader.size:
        return None
    directory = reader.read(cd_offset, cd_size)
    result = []
    pos = 0
    while pos + 46 <= len(directory) and len(result) < entries:
        if directory[pos : pos + 4] != b"PK\x01\x02":
            return None
        method = struct.unpack("<H", directory[pos + 10 : pos + 12])[0]
        comp_size, _uncomp = struct.unpack("<II", directory[pos + 20 : pos + 28])
        name_len, extra_len, comment_len = struct.unpack(
            "<HHH", directory[pos + 28 : pos + 34]
        )
        local_offset = struct.unpack("<I", directory[pos + 42 : pos + 46])[0]
        name = directory[pos + 46 : pos + 46 + name_len].decode("utf-8", "replace")
        extra = directory[pos + 46 + name_len : pos + 46 + name_len + extra_len]
        if 0xFFFFFFFF in (comp_size, _uncomp, local_offset):
            comp_size, local_offset = _zip64_extra(
                extra, _uncomp, comp_size, local_offset
            )
        result.append(ZipEntry(name, method, comp_size, local_offset))
        pos += 46 + name_len + extra_len + comment_len
    return result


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
                values.pop(0)
            if comp == 0xFFFFFFFF and values:
                comp = values.pop(0)
            if offset == 0xFFFFFFFF and values:
                offset = values.pop(0)
            break
        pos += 4 + size
    return comp, offset


def read_stored_zip_entry(
    reader: ObjectReader, entry: ZipEntry, limit: int
) -> Optional[bytes]:
    """Up to ``limit`` bytes of an uncompressed (stored) entry; None otherwise."""
    if entry.method != 0:
        return None
    header = reader.read(entry.local_header_offset, 30)
    if len(header) < 30 or header[:4] != ZIP_LOCAL:
        return None
    name_len, extra_len = struct.unpack("<HH", header[26:30])
    data_start = entry.local_header_offset + 30 + name_len + extra_len
    return reader.read(data_start, min(limit, entry.compressed_size))


# --------------------------------------------------------------------------
# Pickle content scan (no unpickling)
# --------------------------------------------------------------------------

PICKLE_PROTO = 0x80

DATA_TABLE_PREFIXES = (
    "pandas.",
    "polars.",
    "pyarrow.",
    "datatable.",
    "scipy.sparse.",
)
ARRAY_GLOBALS = frozenset(
    {
        "numpy.core.multiarray._reconstruct",
        "numpy._core.multiarray._reconstruct",
        "numpy.ndarray",
        "numpy.core.records.recarray",
        "numpy.rec.recarray",
        "joblib.numpy_pickle.NumpyArrayWrapper",
    }
)
# Classes that carry data but are neutral on their own: they appear inside
# models as often as inside data.
NEUTRAL_PREFIXES = (
    "numpy.",
    "builtins.",
    "collections.",
    "copyreg.",
    "datetime.",
    "decimal.",
    "_codecs.",
    "__builtin__.",
    "joblib.numpy_pickle.",
)

_STRING_OPS = frozenset(
    {
        "SHORT_BINUNICODE",
        "BINUNICODE",
        "BINUNICODE8",
        "UNICODE",
        "SHORT_BINSTRING",
        "BINSTRING",
        "STRING",
    }
)
_GET_OPS = frozenset({"GET", "BINGET", "LONG_BINGET"})
_PUT_OPS = frozenset({"PUT", "BINPUT", "LONG_BINPUT"})
_CONTAINER_OPS = frozenset(
    {
        "EMPTY_DICT",
        "EMPTY_LIST",
        "EMPTY_TUPLE",
        "EMPTY_SET",
        "MARK",
        "TUPLE1",
        "TUPLE2",
        "TUPLE3",
        "NONE",
        "NEWTRUE",
        "NEWFALSE",
        "BININT",
        "BININT1",
        "BININT2",
        "LONG1",
        "BINFLOAT",
        "BINBYTES",
        "SHORT_BINBYTES",
        "BINBYTES8",
        "BYTEARRAY8",
    }
)


@dataclass
class PickleScan:
    root_class: Optional[str]
    root_is_plain: bool
    globals_seen: list
    complete: bool


def scan_pickle(data: bytes) -> PickleScan:
    """Walk the opcodes of a pickle prefix and collect the classes it refers to.
    Nothing is unpickled."""
    memo: dict = {}
    last_values: list = []  # recent pushes; str for strings, None otherwise
    globals_seen: list = []
    root_class: Optional[str] = None
    root_is_plain = False
    root_decided = False
    complete = False

    def push(value):
        last_values.append(value)
        if len(last_values) > 4:
            del last_values[0]

    try:
        for opcode, arg, _pos in pickletools.genops(io.BytesIO(data)):
            name = opcode.name
            if name in ("PROTO", "FRAME"):
                continue
            if name in _STRING_OPS:
                push(arg if isinstance(arg, str) else None)
                continue
            if name == "MEMOIZE":
                memo[len(memo)] = last_values[-1] if last_values else None
                continue
            if name in _PUT_OPS:
                memo[arg] = last_values[-1] if last_values else None
                continue
            if name in _GET_OPS:
                push(memo.get(arg))
                continue
            qualified = None
            if name in ("GLOBAL", "INST"):
                qualified = str(arg).replace(" ", ".")
            elif name == "STACK_GLOBAL":
                if len(last_values) >= 2 and all(
                    isinstance(v, str) for v in last_values[-2:]
                ):
                    qualified = f"{last_values[-2]}.{last_values[-1]}"
                else:
                    qualified = "?"
            if qualified is not None:
                globals_seen.append(qualified)
                push(None)
                if not root_decided:
                    root_class = qualified
                    root_decided = True
                continue
            if not root_decided and name in _CONTAINER_OPS:
                root_is_plain = True
                root_decided = True
            if name == "STOP":
                complete = True
                break
            push(None)
    except Exception:
        # Truncated prefix or unknown opcode: keep what was seen.
        pass
    return PickleScan(root_class, root_is_plain, globals_seen, complete)


def _is_data_table(qualified: str) -> bool:
    return qualified in ARRAY_GLOBALS or qualified.startswith(DATA_TABLE_PREFIXES)


def judge_pickle(data: bytes) -> str:
    """Return ContentCheck.PASSED / INCONCLUSIVE, or raise ContentRefusedError."""
    scan = scan_pickle(data)
    if scan.root_class and _is_data_table(scan.root_class):
        raise ContentRefusedError(detail=f"top-level object is {scan.root_class}")
    if scan.complete and not scan.globals_seen:
        raise ContentRefusedError(detail="plain Python data (no classes referenced)")
    data_tables = [g for g in scan.globals_seen if _is_data_table(g)]
    others = [
        g
        for g in scan.globals_seen
        if not _is_data_table(g) and not g.startswith(NEUTRAL_PREFIXES)
    ]
    if data_tables and not others:
        raise ContentRefusedError(
            detail=f"only data-table classes referenced ({data_tables[0]})"
        )
    if not scan.complete and not scan.root_class and not scan.globals_seen:
        return ContentCheck.INCONCLUSIVE
    return ContentCheck.PASSED


def _decompress_prefix(data: bytes, kind: str, limit: int) -> Optional[bytes]:
    try:
        if kind == "zlib":
            return zlib.decompressobj().decompress(data, limit)
        if kind == "gzip":
            return zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(data, limit)
        if kind == "bz2":
            return bz2.BZ2Decompressor().decompress(data, limit)
        if kind in ("xz", "lzma"):
            return lzma.LZMADecompressor().decompress(data, limit)
    except Exception:
        return None
    return None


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


def _is_pickle_start(head: bytes) -> bool:
    return len(head) >= 2 and head[0] == PICKLE_PROTO and 2 <= head[1] <= 5


# --------------------------------------------------------------------------
# Validators
# --------------------------------------------------------------------------


class SafetensorsValidator(Validator):
    name = "safetensors"
    extensions = (".safetensors",)

    def check_signature(self, reader):
        head = reader.head()
        if len(head) < 10:
            raise _mismatch(self, "too short")
        (header_len,) = struct.unpack("<Q", head[:8])
        if header_len < 2 or header_len > min(reader.size - 8, MAX_SAFETENSORS_HEADER):
            raise _mismatch(self, "header length out of range")
        header = reader.read(8, header_len)
        if not header.lstrip().startswith(b"{"):
            raise _mismatch(self, "header is not a JSON object")
        try:
            parsed = json.loads(header.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise _mismatch(self, "header is not valid JSON")
        if not isinstance(parsed, dict):
            raise _mismatch(self, "header is not a JSON object")
        data_len = reader.size - 8 - header_len
        tensors = 0
        for key, value in parsed.items():
            if key == "__metadata__":
                continue
            if not (
                isinstance(value, dict)
                and isinstance(value.get("dtype"), str)
                and isinstance(value.get("shape"), list)
                and isinstance(value.get("data_offsets"), list)
                and len(value["data_offsets"]) == 2
                and all(isinstance(o, int) for o in value["data_offsets"])
            ):
                raise _mismatch(self, f"bad tensor entry {key!r}")
            start, end = value["data_offsets"]
            if not 0 <= start <= end <= data_len:
                raise _mismatch(self, f"tensor {key!r} outside the data")
            tensors += 1
        if tensors == 0:
            raise _mismatch(self, "no tensors")


class GgufValidator(Validator):
    name = "gguf"
    extensions = (".gguf",)

    def check_signature(self, reader):
        head = reader.head()
        if len(head) < 24 or head[:4] != b"GGUF":
            raise _mismatch(self, "missing GGUF magic")
        version, tensor_count, kv_count = struct.unpack("<IQQ", head[4:24])
        if version not in (1, 2, 3) or tensor_count > 2**32 or kv_count > 2**32:
            raise _mismatch(self, "unsupported GGUF header")


class OnnxValidator(Validator):
    """ONNX has no magic number: walk the top-level protobuf fields of
    ModelProto and require ir_version first and a graph."""

    name = "onnx"
    extensions = (".onnx",)
    # field number -> wire type (0 varint, 2 length-delimited)
    FIELDS = {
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
    MAX_FIELDS = 256

    @staticmethod
    def _varint(buf: bytes, pos: int):
        result = shift = 0
        while pos < len(buf) and shift < 64:
            byte = buf[pos]
            result |= (byte & 0x7F) << shift
            pos += 1
            if not byte & 0x80:
                return result, pos
            shift += 7
        return None, pos

    def check_signature(self, reader):
        offset = 0
        seen = []
        while offset < reader.size and len(seen) < self.MAX_FIELDS:
            chunk = reader.read(offset, 20)
            tag, pos = self._varint(chunk, 0)
            if tag is None:
                raise _mismatch(self, "truncated field")
            field, wire = tag >> 3, tag & 7
            if self.FIELDS.get(field) != wire:
                raise _mismatch(self, f"unexpected field {field}/{wire}")
            value, pos = self._varint(chunk, pos)
            if value is None:
                raise _mismatch(self, "truncated field")
            if not seen and (field != 1 or not 1 <= value <= 100):
                raise _mismatch(self, "does not start with an ONNX ir_version")
            seen.append(field)
            offset += pos + (value if wire == 2 else 0)
            if offset > reader.size:
                raise _mismatch(self, "field runs past the end of the file")
            if 7 in seen:
                return
        raise _mismatch(self, "no graph")


class TfliteValidator(Validator):
    name = "tflite"
    extensions = (".tflite",)

    def check_signature(self, reader):
        head = reader.head()
        if len(head) < 8 or head[4:8] != b"TFL3":
            raise _mismatch(self, "missing TFL3 identifier")
        (root,) = struct.unpack("<I", head[:4])
        if not 8 <= root < reader.size:
            raise _mismatch(self, "bad root offset")


HDF5_MAGIC = b"\x89HDF\r\n\x1a\n"


class Hdf5Validator(Validator):
    name = "hdf5"
    extensions = (".h5",)
    KERAS_MARKERS = (b"keras_version", b"model_config", b"layer_names")
    PANDAS_MARKERS = (b"pandas_type", b"pandas_version")

    def check_signature(self, reader):
        offset = 0
        while offset < min(reader.size, 1 << 20):
            if reader.read(offset, 8) == HDF5_MAGIC:
                return
            offset = 512 if offset == 0 else offset * 2
        raise _mismatch(self, "missing HDF5 signature")

    def check_content(self, reader, scan_bytes):
        window = reader.read(0, scan_bytes)
        keras = any(m in window for m in self.KERAS_MARKERS)
        pandas = any(m in window for m in self.PANDAS_MARKERS)
        if pandas and not keras:
            raise ContentRefusedError(detail="pandas HDFStore table")
        return ContentCheck.PASSED if keras else ContentCheck.INCONCLUSIVE


class KerasValidator(Validator):
    name = "keras"
    extensions = (".keras",)

    def check_signature(self, reader):
        entries = read_zip_entries(reader)
        if entries is None:
            raise _mismatch(self, "not a zip archive")
        names = {e.name for e in entries}
        if "config.json" not in names or not (
            "model.weights.h5" in names
            or "metadata.json" in names
            or "model.weights.npz" in names
        ):
            raise _mismatch(self, "no Keras config and weights")


TORCH_LEGACY_MAGIC = b"\x80\x02\x8a\x0a\x6c\xfc\x9c\x46\xf9\x20\x6a\xa8\x50\x19"


class PytorchValidator(Validator):
    name = "pytorch"
    extensions = (".pt", ".pth")

    def _data_pickle(self, entries):
        for entry in entries:
            if entry.name == "data.pkl" or entry.name.endswith("/data.pkl"):
                return entry
        return None

    def check_signature(self, reader):
        head = reader.head()
        if head.startswith(TORCH_LEGACY_MAGIC):
            return
        entries = read_zip_entries(reader)
        if entries is None:
            raise _mismatch(self, "not a PyTorch archive")
        names = [e.name for e in entries]
        torchscript = any(n.endswith("/constants.pkl") for n in names) and any(
            "/code/" in n for n in names
        )
        if not self._data_pickle(entries) and not torchscript:
            raise _mismatch(self, "no data.pkl in the archive")

    def check_content(self, reader, scan_bytes):
        head = reader.head()
        if head.startswith(TORCH_LEGACY_MAGIC):
            # Legacy format: the magic number, protocol and system info come
            # first; the object follows in the same stream.
            return judge_pickle_after_preamble(reader.read(0, scan_bytes))
        entries = read_zip_entries(reader) or []
        entry = self._data_pickle(entries)
        if entry is None:
            return ContentCheck.INCONCLUSIVE  # TorchScript archive
        data = read_stored_zip_entry(reader, entry, scan_bytes)
        if data is None:
            return ContentCheck.INCONCLUSIVE
        return judge_pickle(data)


def judge_pickle_after_preamble(data: bytes) -> str:
    """Legacy torch.save writes three small pickles (magic, protocol, sys
    info) before the object. Skip them and judge the fourth."""
    stream = io.BytesIO(data)
    try:
        for _ in range(3):
            for opcode, _arg, _pos in pickletools.genops(stream):
                if opcode.name == "STOP":
                    break
    except Exception:
        return ContentCheck.INCONCLUSIVE
    return judge_pickle(data[stream.tell() :])


class PickleValidator(Validator):
    name = "pickle"
    extensions = (".pkl",)

    def check_signature(self, reader):
        if not _is_pickle_start(reader.head()):
            raise _mismatch(self, "not a binary pickle (protocol 2 to 5)")

    def check_content(self, reader, scan_bytes):
        return judge_pickle(reader.read(0, scan_bytes))


class JoblibValidator(Validator):
    name = "joblib"
    extensions = (".joblib",)

    def check_signature(self, reader):
        head = reader.head()
        if _is_pickle_start(head):
            return
        kind = compression_of(head)
        if kind is None:
            raise _mismatch(self, "not a pickle or a compressed pickle")
        if kind == "lz4":
            return
        sample = _decompress_prefix(head, kind, 16)
        if not sample or not _is_pickle_start(sample):
            raise _mismatch(self, f"{kind} stream does not hold a pickle")

    def check_content(self, reader, scan_bytes):
        head = reader.head()
        if _is_pickle_start(head):
            return judge_pickle(reader.read(0, scan_bytes))
        kind = compression_of(head)
        if kind == "lz4":
            return ContentCheck.INCONCLUSIVE
        data = _decompress_prefix(
            reader.read(0, scan_bytes), kind, scan_bytes * DECOMPRESSION_RATIO_CAP
        )
        if not data:
            return ContentCheck.INCONCLUSIVE
        return judge_pickle(data)


# --------------------------------------------------------------------------
# R serialisation (.rds)
# --------------------------------------------------------------------------


class _Exhausted(Exception):
    pass


class _Unsupported(Exception):
    pass


class _XdrReader:
    """Skips over R's XDR serialisation without building any R objects. Keeps
    R's reference table (symbols, environments, ...) so that repeated symbols,
    which R writes as references, can still be named."""

    NILVALUE = 254
    REF = 255
    NO_PAYLOAD = {253, 252, 251, 250, 242, 241, 254}
    PAIRLIST_TYPES = {2, 3, 5, 6, 17, 239, 240}  # LIST, CLO, PROM, LANG, DOT, ATTR*
    ATOMIC_WIDTH = {10: 4, 13: 4, 14: 8, 15: 16, 24: 1}  # LGL, INT, REAL, CPLX, RAW
    ATOMIC_TYPES = {10, 13, 14, 15, 16, 24}

    def __init__(self, data: bytes, pos: int = 0):
        self.data = data
        self.pos = pos
        self.refs: list = []

    def take(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.data):
            raise _Exhausted
        chunk = self.data[self.pos : self.pos + n]
        self.pos += n
        return chunk

    def int(self) -> int:
        return struct.unpack(">i", self.take(4))[0]

    def length(self) -> int:
        n = self.int()
        if n == -1:
            upper, lower = struct.unpack(">II", self.take(8))
            n = (upper << 32) + lower
        return n

    def header(self):
        flags = self.int()
        return (
            flags & 0xFF,
            bool(flags & (1 << 8)),
            bool(flags & (1 << 9)),
            bool(flags & (1 << 10)),
            flags,
        )

    def charsxp(self) -> Optional[str]:
        self.int()  # CHARSXP flags
        n = self.int()
        if n < 0:
            return None
        return self.take(n).decode("utf-8", "replace")

    def ref(self, flags: int):
        index = flags >> 8
        if index == 0:
            index = self.int()
        if 1 <= index <= len(self.refs):
            return self.refs[index - 1]
        return None

    def string_vec(self):
        self.int()
        for _ in range(self.length()):
            self.item()

    def atomic_payload(self, sxp: int) -> int:
        n = self.length()
        if sxp == 16:
            for _ in range(n):
                self.item()
        else:
            self.take(n * self.ATOMIC_WIDTH[sxp])
        return n

    def item(self, depth: int = 0):
        """Skip one item; return (type, is_object, length or None)."""
        if depth > 500:
            raise _Unsupported
        sxp, is_obj, has_attr, has_tag, flags = self.header()
        if sxp in self.NO_PAYLOAD:
            return sxp, False, None
        if sxp == self.REF:
            self.ref(flags)
            return sxp, False, None
        if sxp in (247, 248, 249):  # PERSIST, NAMESPACE, PACKAGE
            self.string_vec()
            self.refs.append(None)
            return sxp, False, None
        if sxp == 1:  # SYMSXP
            self.refs.append(self.charsxp())
            return sxp, False, None
        if sxp == 4:  # ENVSXP
            self.refs.append(None)
            self.int()
            for _ in range(4):
                self.item(depth + 1)
            return sxp, is_obj, None
        if sxp in self.PAIRLIST_TYPES:
            # attributes, tag, car, then the cdr chain (walked iteratively)
            while True:
                if has_attr:
                    self.item(depth + 1)
                if has_tag:
                    self.item(depth + 1)
                self.item(depth + 1)
                next_sxp, _, has_attr, has_tag, _ = self.header()
                if next_sxp not in self.PAIRLIST_TYPES:
                    self.pos -= 4
                    self.item(depth + 1)
                    return sxp, is_obj, None
        if sxp in (7, 8):  # SPECIAL, BUILTIN
            self.take(self.int())
            return sxp, False, None
        if sxp == 9:  # CHARSXP
            n = self.int()
            if n > 0:
                self.take(n)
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
        else:  # bytecode, altrep and anything newer
            raise _Unsupported
        if has_attr:
            self.item(depth + 1)
        return sxp, is_obj, n

    def symbol_name(self) -> Optional[str]:
        sxp, _, _, _, flags = self.header()
        if sxp == 1:
            name = self.charsxp()
            self.refs.append(name)
            return name
        if sxp == self.REF:
            value = self.ref(flags)
            return value if isinstance(value, str) else None
        raise _Unsupported

    def string_values(self):
        start = self.pos
        sxp, _, has_attr, _, _ = self.header()
        if sxp != 16:
            self.pos = start
            self.item()
            return None
        values = [self.charsxp() for _ in range(self.length())]
        if has_attr:
            self.item()
        return values

    def attributes(self) -> dict:
        """Read an attribute pairlist: {tag: [strings]} for string values,
        {tag: None} for other values."""
        attrs = {}
        while True:
            sxp, _, has_attr, has_tag, _ = self.header()
            if sxp == self.NILVALUE:
                return attrs
            if sxp != 2:
                raise _Unsupported
            if has_attr:
                self.item()
            tag = self.symbol_name() if has_tag else None
            attrs[tag] = self.string_values()


DATA_FRAME_CLASSES = {"data.frame", "tbl_df", "tbl", "data.table", "matrix", "array"}
# A classed list whose first element is a plain vector this long, cut off by the
# scan window, is treated as a data frame.
LONG_COLUMN = 1_000_000


def _refuse_if_table(attrs: dict, what: str):
    classes = set(attrs.get("class") or [])
    table_classes = classes & DATA_FRAME_CLASSES
    if table_classes or "row.names" in attrs or "dim" in attrs:
        label = ", ".join(sorted(table_classes)) or (
            "matrix/array" if "dim" in attrs else "data frame"
        )
        raise ContentRefusedError(detail=f"top-level object is a {label} ({what})")


def judge_rds_stream(data: bytes) -> str:
    """Judge the decompressed prefix of an .rds stream."""
    if data[:2] in (b"A\n", b"B\n"):
        return ContentCheck.INCONCLUSIVE
    if data[:2] != b"X\n":
        return ContentCheck.INCONCLUSIVE
    reader = _XdrReader(data, pos=2)
    try:
        version = reader.int()
        reader.int()  # writer R version
        reader.int()  # minimal reader R version
        if version == 3:
            reader.take(reader.int())  # native encoding
        sxp, is_obj, has_attr, _has_tag, _ = reader.header()
        if sxp in reader.ATOMIC_TYPES:
            reader.atomic_payload(sxp)
            if has_attr:
                _refuse_if_table(reader.attributes(), "vector with attributes")
            return ContentCheck.PASSED
        if sxp != 19:
            return ContentCheck.PASSED
        length = reader.length()
        column_lengths = []
        plain_columns = True
        try:
            for _ in range(length):
                # Note each element's type and length before skipping it, so a
                # column cut off by the scan window still counts.
                start = reader.pos
                elem_type = reader.header()[0]
                if elem_type in reader.ATOMIC_TYPES:
                    column_lengths.append(reader.length())
                else:
                    plain_columns = False
                reader.pos = start
                reader.item()
        except _Exhausted:
            if is_obj and plain_columns and column_lengths:
                if len(column_lengths) >= 2 and len(set(column_lengths)) == 1:
                    raise ContentRefusedError(
                        detail="classed list of equal-length vectors (data frame shape)"
                    )
                if len(column_lengths) == 1 and column_lengths[0] >= LONG_COLUMN:
                    raise ContentRefusedError(
                        detail=f"classed list starting with a vector of {column_lengths[0]} values"
                    )
            return ContentCheck.INCONCLUSIVE
        if has_attr:
            _refuse_if_table(reader.attributes(), "list")
        return ContentCheck.PASSED
    except (_Exhausted, _Unsupported, struct.error):
        return ContentCheck.INCONCLUSIVE


class RdsValidator(Validator):
    name = "rds"
    extensions = (".rds",)

    def _stream_prefix(self, reader, limit: int) -> Optional[bytes]:
        head = reader.head()
        if head[:2] in (b"X\n", b"A\n", b"B\n"):
            return reader.read(0, limit)
        kind = compression_of(head)
        if kind not in ("gzip", "bz2", "xz"):
            return None
        return _decompress_prefix(
            reader.read(0, limit), kind, limit * DECOMPRESSION_RATIO_CAP
        )

    def check_signature(self, reader):
        sample = self._stream_prefix(reader, min(reader.size, HEAD_BYTES))
        if not sample or sample[:2] not in (b"X\n", b"A\n", b"B\n"):
            raise _mismatch(self, "no R serialisation header")
        if sample[:2] == b"X\n":
            if len(sample) < 6:
                raise _mismatch(self, "truncated header")
            (version,) = struct.unpack(">i", sample[2:6])
            if version not in (2, 3):
                raise _mismatch(self, "unsupported serialisation version")

    def check_content(self, reader, scan_bytes):
        data = self._stream_prefix(reader, scan_bytes)
        if not data:
            return ContentCheck.INCONCLUSIVE
        return judge_rds_stream(data)


VALIDATORS: tuple[Validator, ...] = (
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

REGISTRY: dict[str, Validator] = {
    extension: validator
    for validator in VALIDATORS
    for extension in validator.extensions
}


def validator_for(extension: str) -> Optional[Validator]:
    return REGISTRY.get(extension.lower())
