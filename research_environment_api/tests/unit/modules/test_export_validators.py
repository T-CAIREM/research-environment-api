"""Export format validators: signatures and best-effort content checks.

The pickles below are built by the standard library against stand-in modules
(registered in sys.modules for the test only), so no third-party package is
needed and nothing is ever unpickled by the code under test."""

import bz2
import collections
import gzip
import io
import json
import pickle
import struct
import sys
import types
import zipfile
import zlib

import pytest

from research_environment_api.modules.sharing_management import export_validators as v
from research_environment_api.modules.sharing_management.exceptions import (
    ContentRefusedError,
    SignatureMismatchError,
)

SCAN = 1024 * 1024


def reader(data: bytes) -> v.ObjectReader:
    return v.ObjectReader.from_bytes(data)


def validate(extension: str, data: bytes, scan: int = SCAN):
    return v.validator_for(extension).validate(reader(data), scan)


# --------------------------------------------------------------------------
# Stand-in classes for pickles
# --------------------------------------------------------------------------


@pytest.fixture
def fake_modules():
    created = {}

    def module(name, **classes):
        mod = types.ModuleType(name)
        for class_name, cls in classes.items():
            cls.__module__ = name
            cls.__qualname__ = class_name
            setattr(mod, class_name, cls)
        created[name] = mod
        sys.modules[name] = mod
        return mod

    DataFrame = type("DataFrame", (), {})
    LogisticRegression = type("LogisticRegression", (), {})
    for parent in ("pandas", "pandas.core", "sklearn"):
        module(parent)
    pandas = module("pandas.core.frame", DataFrame=DataFrame)
    sklearn = module("sklearn.linear_model", LogisticRegression=LogisticRegression)
    yield types.SimpleNamespace(
        DataFrame=pandas.DataFrame, LogisticRegression=sklearn.LogisticRegression
    )
    for name in created:
        sys.modules.pop(name, None)


def model_pickle(fake_modules, protocol=4):
    model = fake_modules.LogisticRegression()
    model.coef_ = [[0.1, 0.2]]
    return pickle.dumps(model, protocol=protocol)


def frame_pickle(fake_modules, protocol=4):
    frame = fake_modules.DataFrame()
    frame.columns = ["a", "b"]
    frame.values = [[1, 2]] * 100
    return pickle.dumps(frame, protocol=protocol)


# --------------------------------------------------------------------------
# Registry and configuration
# --------------------------------------------------------------------------


def test_registry_covers_the_decided_formats():
    decided = ".pt .pth .safetensors .onnx .gguf .h5 .keras .tflite .pkl .joblib .rds"
    assert set(decided.split()) == set(v.REGISTRY)


def test_empty_file_is_a_signature_mismatch():
    with pytest.raises(SignatureMismatchError):
        validate(".pkl", b"")


def test_renamed_csv_is_refused_for_every_format():
    csv = b"id,age,diagnosis\n" + b"1,42,I10\n" * 1000
    for extension in v.REGISTRY:
        with pytest.raises(SignatureMismatchError):
            validate(extension, csv)


# --------------------------------------------------------------------------
# Signatures
# --------------------------------------------------------------------------


def safetensors_bytes(header=None, data=b"\x00" * 16):
    header = header or {
        "weight": {"dtype": "F32", "shape": [2, 2], "data_offsets": [0, 16]},
        "__metadata__": {"format": "pt"},
    }
    raw = json.dumps(header).encode()
    return struct.pack("<Q", len(raw)) + raw + data


class TestSafetensors:
    def test_valid(self):
        assert validate(".safetensors", safetensors_bytes()).format == "safetensors"

    def test_header_length_past_end(self):
        with pytest.raises(SignatureMismatchError):
            validate(".safetensors", struct.pack("<Q", 10**9) + b"{}" + b"\x00" * 16)

    def test_offsets_outside_data(self):
        header = {"w": {"dtype": "F32", "shape": [4], "data_offsets": [0, 64]}}
        with pytest.raises(SignatureMismatchError):
            validate(".safetensors", safetensors_bytes(header))

    def test_no_tensors(self):
        with pytest.raises(SignatureMismatchError):
            validate(".safetensors", safetensors_bytes({"__metadata__": {}}))


def test_gguf():
    good = b"GGUF" + struct.pack("<IQQ", 3, 10, 5) + b"\x00" * 64
    assert validate(".gguf", good).format == "gguf"
    with pytest.raises(SignatureMismatchError):
        validate(".gguf", b"GGUF" + struct.pack("<IQQ", 99, 10, 5) + b"\x00" * 64)


def _varint(n):
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def onnx_bytes(doc_string=b""):
    out = b"\x08\x08"  # ir_version = 8
    out += b"\x12" + _varint(7) + b"pytorch"
    if doc_string:
        out += b"\x32" + _varint(len(doc_string)) + doc_string
    graph = b"\x0a\x04node" * 10
    out += b"\x3a" + _varint(len(graph)) + graph
    out += b"\x42\x02\x10\x11"  # opset_import
    return out


class TestOnnx:
    def test_valid(self):
        assert validate(".onnx", onnx_bytes()).format == "onnx"

    def test_graph_after_a_large_doc_string(self):
        assert validate(".onnx", onnx_bytes(b"x" * 200_000)).format == "onnx"

    def test_must_start_with_ir_version(self):
        with pytest.raises(SignatureMismatchError):
            validate(".onnx", onnx_bytes()[2:])

    def test_random_bytes(self):
        with pytest.raises(SignatureMismatchError):
            validate(".onnx", bytes(range(256)) * 10)


def test_tflite():
    good = struct.pack("<I", 28) + b"TFL3" + b"\x00" * 100
    assert validate(".tflite", good).format == "tflite"
    with pytest.raises(SignatureMismatchError):
        validate(".tflite", struct.pack("<I", 28) + b"TFL2" + b"\x00" * 100)


class TestHdf5:
    def test_keras_h5(self):
        data = v.HDF5_MAGIC + b"\x00" * 100 + b"keras_version" + b"\x00" * 100
        result = validate(".h5", data)
        assert (result.format, result.content_check) == ("hdf5", v.ContentCheck.PASSED)

    def test_signature_after_user_block(self):
        data = b"\x00" * 512 + v.HDF5_MAGIC + b"\x00" * 100
        assert validate(".h5", data).content_check == v.ContentCheck.INCONCLUSIVE

    def test_pandas_store_is_refused(self):
        data = v.HDF5_MAGIC + b"\x00" * 100 + b"pandas_type" + b"frame_table"
        with pytest.raises(ContentRefusedError):
            validate(".h5", data)


def zip_bytes(entries: dict, compression=zipfile.ZIP_STORED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as archive:
        for name, payload in entries.items():
            archive.writestr(name, payload)
    return buf.getvalue()


class TestKeras:
    def test_valid(self):
        data = zip_bytes(
            {"metadata.json": "{}", "config.json": "{}", "model.weights.h5": "x"},
            zipfile.ZIP_DEFLATED,
        )
        assert validate(".keras", data).format == "keras"

    def test_zip_without_keras_content(self):
        with pytest.raises(SignatureMismatchError):
            validate(".keras", zip_bytes({"data.csv": "a,b\n1,2\n"}))


class TestPytorch:
    def test_state_dict_archive(self):
        payload = pickle.dumps(collections.OrderedDict(weight=[1.0, 2.0]), protocol=2)
        data = zip_bytes({"archive/data.pkl": payload, "archive/version": "3\n"})
        result = validate(".pt", data)
        assert (result.format, result.content_check) == (
            "pytorch",
            v.ContentCheck.PASSED,
        )

    def test_archive_holding_a_data_frame_is_refused(self, fake_modules):
        data = zip_bytes(
            {"archive/data.pkl": frame_pickle(fake_modules), "archive/version": "3\n"}
        )
        with pytest.raises(ContentRefusedError):
            validate(".pth", data)

    def test_torchscript_archive(self):
        data = zip_bytes(
            {
                "m/constants.pkl": pickle.dumps(()),
                "m/code/__torch__.py": "x",
                "m/version": "3",
            }
        )
        assert validate(".pt", data).content_check == v.ContentCheck.INCONCLUSIVE

    def test_legacy_format(self, fake_modules):
        data = (
            v.TORCH_LEGACY_MAGIC
            + b"."
            + pickle.dumps(1001, protocol=2)
            + pickle.dumps({"little_endian": True}, protocol=2)
            + model_pickle(fake_modules, protocol=2)
        )
        assert validate(".pt", data).content_check == v.ContentCheck.PASSED

    def test_zip_without_data_pickle(self):
        with pytest.raises(SignatureMismatchError):
            validate(".pt", zip_bytes({"readme.txt": "hello"}))

    def test_zip64_archive(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            with archive.open("archive/data.pkl", "w", force_zip64=True) as entry:
                entry.write(pickle.dumps(collections.OrderedDict(w=[1.0]), protocol=2))
        assert validate(".pt", buf.getvalue()).format == "pytorch"


# --------------------------------------------------------------------------
# Pickle, joblib: content checks
# --------------------------------------------------------------------------


class TestPickle:
    @pytest.mark.parametrize("protocol", [2, 3, 4, 5])
    def test_model_passes(self, fake_modules, protocol):
        result = validate(".pkl", model_pickle(fake_modules, protocol))
        assert result.content_check == v.ContentCheck.PASSED

    @pytest.mark.parametrize("protocol", [2, 4, 5])
    def test_data_frame_is_refused(self, fake_modules, protocol):
        with pytest.raises(ContentRefusedError) as error:
            validate(".pkl", frame_pickle(fake_modules, protocol))
        assert "pandas.core.frame.DataFrame" in error.value.extra["detail"]

    def test_plain_python_data_is_refused(self):
        rows = [{"id": i, "age": 40 + i} for i in range(100)]
        with pytest.raises(ContentRefusedError):
            validate(".pkl", pickle.dumps(rows, protocol=4))

    def test_container_of_only_data_tables_is_refused(self, fake_modules):
        data = pickle.dumps(
            {"train": fake_modules.DataFrame(), "test": fake_modules.DataFrame()},
            protocol=4,
        )
        with pytest.raises(ContentRefusedError):
            validate(".pkl", data)

    def test_container_with_a_model_passes(self, fake_modules):
        data = pickle.dumps(
            {
                "model": fake_modules.LogisticRegression(),
                "sample": fake_modules.DataFrame(),
            },
            protocol=4,
        )
        assert validate(".pkl", data).content_check == v.ContentCheck.PASSED

    def test_text_protocol_pickle_is_a_mismatch(self):
        with pytest.raises(SignatureMismatchError):
            validate(".pkl", pickle.dumps([1, 2, 3], protocol=0))

    def test_truncated_scan_is_judged_on_what_was_seen(self, fake_modules):
        model = fake_modules.LogisticRegression()
        model.blob = b"x" * 100_000
        data = pickle.dumps(model, protocol=4)
        assert validate(".pkl", data, scan=4096).content_check == v.ContentCheck.PASSED

    def test_no_code_runs(self, fake_modules):
        """A pickle whose loading would call os.system is only parsed."""
        payload = (
            b"\x80\x04\x95\x1f\x00\x00\x00\x00\x00\x00\x00\x8c\x02os\x94\x8c\x06system"
            b"\x94\x93\x94\x8c\x04true\x94\x85\x94R\x94."
        )
        result = validate(".pkl", payload)
        assert result.content_check == v.ContentCheck.PASSED  # judged, never run


class TestJoblib:
    def test_raw_pickle(self, fake_modules):
        assert validate(".joblib", model_pickle(fake_modules)).format == "joblib"

    @pytest.mark.parametrize(
        "compress",
        [zlib.compress, gzip.compress, bz2.compress],
        ids=["zlib", "gzip", "bz2"],
    )
    def test_compressed_model_passes(self, fake_modules, compress):
        result = validate(".joblib", compress(model_pickle(fake_modules)))
        assert result.content_check == v.ContentCheck.PASSED

    def test_compressed_data_frame_is_refused(self, fake_modules):
        with pytest.raises(ContentRefusedError):
            validate(".joblib", zlib.compress(frame_pickle(fake_modules)))

    def test_lz4_is_inconclusive(self):
        result = validate(".joblib", b"\x04\x22\x4d\x18" + b"\x00" * 100)
        assert result.content_check == v.ContentCheck.INCONCLUSIVE

    def test_compressed_non_pickle_is_a_mismatch(self):
        with pytest.raises(SignatureMismatchError):
            validate(".joblib", gzip.compress(b"id,age\n1,2\n"))


# --------------------------------------------------------------------------
# R (.rds)
# --------------------------------------------------------------------------

OBJ, ATTR, TAG = 1 << 8, 1 << 9, 1 << 10


def i32(n):
    return struct.pack(">i", n)


def charsxp(text):
    raw = text.encode()
    return i32(0x00040009) + i32(len(raw)) + raw


def strsxp(values):
    return i32(16) + i32(len(values)) + b"".join(charsxp(s) for s in values)


def realsxp(values):
    return i32(14) + i32(len(values)) + b"".join(struct.pack(">d", x) for x in values)


def intsxp(values):
    return i32(13) + i32(len(values)) + b"".join(i32(x) for x in values)


def attributes(pairs):
    out = b""
    for tag, value in pairs:
        out += i32(2 | TAG) + i32(1) + charsxp(tag) + value
    return out + i32(254)


def rds(root: bytes, compress=gzip.compress):
    header = b"X\n" + i32(3) + i32(0x040300) + i32(0x030500) + i32(5) + b"UTF-8"
    return compress(header + root)


def data_frame(rows=3):
    columns = realsxp([1.0] * rows) + intsxp([1] * rows)
    attrs = attributes(
        [
            ("names", strsxp(["x", "y"])),
            ("class", strsxp(["data.frame"])),
            ("row.names", intsxp([-(2**31), -rows])),
        ]
    )
    return i32(19 | OBJ | ATTR) + i32(2) + columns + attrs


def lm_like():
    elements = realsxp([0.5, 1.5]) + realsxp([0.1] * 10) + intsxp([2])
    attrs = attributes(
        [
            ("names", strsxp(["coefficients", "residuals", "rank"])),
            ("class", strsxp(["lm"])),
        ]
    )
    return i32(19 | OBJ | ATTR) + i32(3) + elements + attrs


class TestRds:
    def test_model_passes(self):
        result = validate(".rds", rds(lm_like()))
        assert (result.format, result.content_check) == ("rds", v.ContentCheck.PASSED)

    @pytest.mark.parametrize("compress", [gzip.compress, bz2.compress, lambda b: b])
    def test_data_frame_is_refused(self, compress):
        with pytest.raises(ContentRefusedError):
            validate(".rds", rds(data_frame(), compress))

    def test_large_data_frame_refused_from_its_shape(self):
        # The scan window (16 KiB compressed, at most 128 KiB decompressed)
        # ends inside the second column, before the class attribute.
        data = rds(data_frame(rows=12_000))
        with pytest.raises(ContentRefusedError) as error:
            validate(".rds", data, scan=16 * 1024)
        assert "equal-length" in error.value.extra["detail"]

    def test_very_long_first_column_is_refused(self):
        data = rds(data_frame(rows=1_200_000))
        with pytest.raises(ContentRefusedError) as error:
            validate(".rds", data, scan=16 * 1024)
        assert "1200000 values" in error.value.extra["detail"]

    def test_long_first_column_below_the_threshold_is_inconclusive(self):
        data = rds(data_frame(rows=50_000))
        result = validate(".rds", data, scan=16 * 1024)
        assert result.content_check == v.ContentCheck.INCONCLUSIVE

    def test_matrix_is_refused(self):
        root = (
            i32(14 | ATTR)
            + i32(4)
            + b"\x00" * 32
            + attributes([("dim", intsxp([2, 2]))])
        )
        with pytest.raises(ContentRefusedError):
            validate(".rds", rds(root))

    def test_class_symbol_written_as_reference(self):
        """Factor columns define the "class" symbol first; the data frame's own
        attributes then refer to it by reference."""
        factor = (
            i32(13 | OBJ | ATTR)
            + i32(3)
            + i32(1) * 3
            + attributes([("levels", strsxp(["a"])), ("class", strsxp(["factor"]))])
        )
        # Reference table so far: 1 = levels, 2 = class
        attrs = (
            i32(2 | TAG)
            + i32(1)
            + charsxp("names")
            + strsxp(["f", "g"])
            + i32(2 | TAG)
            + i32((2 << 8) | 255)
            + strsxp(["data.frame"])
            + i32(254)
        )
        root = i32(19 | OBJ | ATTR) + i32(2) + factor + realsxp([1.0, 2.0]) + attrs
        with pytest.raises(ContentRefusedError):
            validate(".rds", rds(root))

    def test_not_r_data(self):
        with pytest.raises(SignatureMismatchError):
            validate(".rds", gzip.compress(b"id,age\n1,2\n"))

    def test_ascii_format_is_inconclusive(self):
        assert (
            validate(".rds", gzip.compress(b"A\n3\n263168\n197888\n")).content_check
            == v.ContentCheck.INCONCLUSIVE
        )


def test_reader_reads_ranges_lazily():
    calls = []
    data = bytes(range(256)) * 1024  # 256 KiB

    def read_range(start, end):
        calls.append((start, end))
        return data[start : end + 1]

    r = v.ObjectReader(len(data), read_range)
    assert r.read(10, 5) == data[10:15]
    assert r.read(20, 5) == data[20:25]
    assert len(calls) == 1  # both served from the cached head
    assert r.read(200_000, 4) == data[200_000:200_004]
    assert calls[-1] == (200_000, 200_003)
