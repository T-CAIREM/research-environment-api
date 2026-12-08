"""Export format validators: structure, content and resource bounds.

Pickles are built by the standard library against stand-in modules registered
in sys.modules for the test only; nothing is ever unpickled by the code under
test."""

import bz2
import collections
import gzip
import io
import json
import os
import pathlib
import pickle
import random
import struct
import sys
import time
import types
import zipfile
import zlib

import pytest

from research_environment_api.modules.sharing_management import export_validators as v
from research_environment_api.modules.sharing_management.exceptions import (
    ContentRefusedError,
    NotCheckableError,
    SharingError,
    SignatureMismatchError,
)

LIMITS = v.Limits(scan_bytes=1024 * 1024)
CSV = b"patient_id,dob,sex,diagnosis\n" + b"".join(
    f"{i},19{i % 100:02d}-01-01,F,E11.{i % 10}\n".encode() for i in range(4000)
)
rng = random.Random(7)


def noise(n):
    return bytes(rng.getrandbits(8) for _ in range(n))


def validate(extension, data, limits=LIMITS):
    return v.validator_for(extension).validate(v.ObjectReader.from_bytes(data), limits)


def refused(extension, data, error=SharingError, limits=LIMITS):
    with pytest.raises(error) as info:
        validate(extension, data, limits)
    return info.value


# --------------------------------------------------------------------------
# Stand-in modules
# --------------------------------------------------------------------------


@pytest.fixture
def fake():
    created = []

    def module(name, **members):
        mod = types.ModuleType(name)
        for attr, member in members.items():
            member.__module__ = name
            member.__qualname__ = attr
            setattr(mod, attr, member)
        sys.modules[name] = mod
        created.append(name)
        return mod

    for parent in ("pandas", "pandas.core", "sklearn", "torch"):
        module(parent)
    frame = module("pandas.core.frame", DataFrame=type("DataFrame", (), {}))
    sk = module(
        "sklearn.linear_model", LogisticRegression=type("LogisticRegression", (), {})
    )

    def _rebuild_tensor_v2(*args):
        return args

    tu = module("torch._utils", _rebuild_tensor_v2=_rebuild_tensor_v2)

    class Tensor:
        def __reduce__(self):
            return (tu._rebuild_tensor_v2, ("storage", 0, (2,), (1,)))

    yield types.SimpleNamespace(
        DataFrame=frame.DataFrame, Model=sk.LogisticRegression, Tensor=Tensor
    )
    for name in created:
        sys.modules.pop(name, None)


def model_pickle(fake, protocol=4, **attrs):
    model = fake.Model()
    model.coef_ = [0.1, 0.2]
    model.__dict__.update(attrs)
    return pickle.dumps(model, protocol=protocol)


def frame_pickle(fake, protocol=4):
    frame = fake.DataFrame()
    frame.values = [[1, 2]] * 100
    return pickle.dumps(frame, protocol=protocol)


def test_registry_covers_the_decided_formats():
    decided = ".pt .pth .safetensors .onnx .gguf .h5 .keras .tflite .pkl .joblib .rds"
    assert set(decided.split()) == set(v.REGISTRY)


def test_renamed_csv_is_refused_for_every_format():
    for extension in v.REGISTRY:
        refused(extension, CSV)


def test_empty_file():
    refused(".pkl", b"", SignatureMismatchError)


# --------------------------------------------------------------------------
# safetensors
# --------------------------------------------------------------------------


def safetensors_bytes(tensors=None, data=None, pad=b""):
    if tensors is None:
        data = noise(64)
        tensors = {"w": {"dtype": "F32", "shape": [4, 4], "data_offsets": [0, 64]}}
    raw = json.dumps(tensors).encode() + pad
    return struct.pack("<Q", len(raw)) + raw + data


class TestSafetensors:
    def test_valid(self):
        assert validate(".safetensors", safetensors_bytes()).format == "safetensors"

    def test_header_padding_is_allowed(self):
        tensors = {"w": {"dtype": "F32", "shape": [4], "data_offsets": [0, 16]}}
        assert validate(".safetensors", safetensors_bytes(tensors, noise(16), b"   "))

    @pytest.mark.parametrize(
        "tensors, data",
        [
            ({"w": {"dtype": "F32", "shape": [4], "data_offsets": [0, 16]}}, noise(20)),
            ({"w": {"dtype": "F32", "shape": [4], "data_offsets": [4, 20]}}, noise(20)),
            ({"w": {"dtype": "F32", "shape": [5], "data_offsets": [0, 16]}}, noise(16)),
            ({"w": {"dtype": "X9", "shape": [16], "data_offsets": [0, 16]}}, noise(16)),
            ({"__metadata__": {"a": "b"}}, b""),
        ],
        ids=["trailing", "gap", "shape", "dtype", "no-tensors"],
    )
    def test_structure(self, tensors, data):
        refused(
            ".safetensors", safetensors_bytes(tensors, data), SignatureMismatchError
        )

    def test_text_in_a_tensor(self):
        tensors = {
            "t": {"dtype": "U8", "shape": [len(CSV)], "data_offsets": [0, len(CSV)]}
        }
        refused(".safetensors", safetensors_bytes(tensors, CSV), ContentRefusedError)

    def test_header_cap(self):
        big = {"__metadata__": {"x": "y" * (LIMITS.header_max_bytes + 10)}}
        error = refused(".safetensors", safetensors_bytes(big, b""), NotCheckableError)
        assert error.extra["detail"] == "header too large to check"

    def test_metadata_is_capped_and_checked(self):
        tensors = {"w": {"dtype": "F32", "shape": [4], "data_offsets": [0, 16]}}
        big = {
            **tensors,
            "__metadata__": {"notes": "x" * (LIMITS.metadata_text_max_bytes + 1)},
        }
        error = refused(
            ".safetensors", safetensors_bytes(big, noise(16)), ContentRefusedError
        )
        assert error.extra["detail"] == "metadata too large"
        rows = {**tensors, "__metadata__": {"notes": CSV[:20_000].decode()}}
        error = refused(
            ".safetensors", safetensors_bytes(rows, noise(16)), ContentRefusedError
        )
        assert "rows of values" in error.extra["detail"]

    def test_newer_dtypes_and_extra_dtypes(self):
        f4 = {"w": {"dtype": "F4", "shape": [8, 16], "data_offsets": [0, 64]}}
        assert validate(".safetensors", safetensors_bytes(f4, noise(64)))
        custom = {"w": {"dtype": "X12", "shape": [4], "data_offsets": [0, 6]}}
        refused(
            ".safetensors", safetensors_bytes(custom, noise(6)), SignatureMismatchError
        )
        limits = v.Limits(extra_safetensors_dtypes=(("X12", 12),))
        assert validate(".safetensors", safetensors_bytes(custom, noise(6)), limits)


# --------------------------------------------------------------------------
# GGUF
# --------------------------------------------------------------------------


def gguf_string(text):
    raw = text.encode()
    return struct.pack("<Q", len(raw)) + raw


def gguf_bytes(tensor_data=None, ggml_type=0, dims=(16,), tensors=1, trailing=b""):
    tensor_data = noise(64) if tensor_data is None else tensor_data
    out = b"GGUF" + struct.pack("<IQQ", 3, tensors, 2)
    out += gguf_string("general.alignment") + struct.pack("<II", 4, 32)
    out += gguf_string("tokenizer.tokens") + struct.pack("<IIQ", 9, 8, 2)
    out += gguf_string("a") + gguf_string("b")
    for i in range(tensors):
        out += gguf_string(f"t{i}") + struct.pack("<I", len(dims))
        out += struct.pack(f"<{len(dims)}Q", *dims) + struct.pack("<IQ", ggml_type, 0)
    out += b"\x00" * (-len(out) % 32)
    data = tensor_data + b"\x00" * (-len(tensor_data) % 32)
    return out + data + trailing


class TestGguf:
    def test_valid(self):
        assert validate(".gguf", gguf_bytes()).format == "gguf"

    def test_trailing_bytes(self):
        refused(".gguf", gguf_bytes(trailing=CSV), SignatureMismatchError)

    def test_zero_tensors_with_appended_data(self):
        data = b"GGUF" + struct.pack("<IQQ", 3, 0, 0) + CSV
        refused(".gguf", data, SignatureMismatchError)

    def test_unknown_tensor_type(self):
        refused(".gguf", gguf_bytes(ggml_type=99), SignatureMismatchError)

    def test_text_in_tensor_data(self):
        data = CSV[: len(CSV) // 32 * 32]
        refused(
            ".gguf",
            gguf_bytes(data, ggml_type=24, dims=(len(data),)),
            ContentRefusedError,
        )


# --------------------------------------------------------------------------
# ONNX
# --------------------------------------------------------------------------


def varint(n):
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def field(number, payload):
    return varint(number << 3 | 2) + varint(len(payload)) + payload


def tensor(payload, name=b"w"):
    """A TensorProto: dims, data_type FLOAT, name, raw_data."""
    return (
        b"\x08"
        + varint(len(payload) // 4)
        + b"\x10\x01"
        + field(8, name)
        + field(9, payload)
    )


def onnx_bytes(graph=None, trailing=b""):
    if graph is None:
        graph = (
            field(1, field(1, b"x") + field(2, b"y") + field(4, b"Relu"))
            + field(2, b"g")
            + field(5, tensor(noise(256)))
        )
    out = b"\x08\x08" + field(2, b"pytorch") + field(7, graph) + field(8, b"\x10\x11")
    return out + trailing


class TestOnnx:
    def test_valid(self):
        assert validate(".onnx", onnx_bytes()).format == "onnx"

    def test_graph_holding_text(self):
        refused(
            ".onnx",
            b"\x08\x07" + field(7, CSV) + field(8, b"\x10\x11"),
            SignatureMismatchError,
        )

    def test_trailing_bytes(self):
        refused(".onnx", onnx_bytes(trailing=b"\x00\x00"), SignatureMismatchError)

    def test_needs_opset(self):
        data = b"\x08\x08" + field(7, field(2, b"g"))
        refused(".onnx", data, SignatureMismatchError)

    def test_text_in_an_initializer(self):
        graph = field(2, b"g") + field(5, tensor(CSV))
        refused(".onnx", onnx_bytes(graph), ContentRefusedError)

    def test_initializer_that_is_not_a_tensor(self):
        refused(
            ".onnx",
            onnx_bytes(field(2, b"g") + field(5, noise(256))),
            SignatureMismatchError,
        )

    def test_free_text_is_capped_and_checked(self):
        doc = field(6, b"x" * (LIMITS.metadata_text_max_bytes + 1))
        refused(
            ".onnx",
            b"\x08\x08" + doc + field(7, field(2, b"g")) + field(8, b"\x10\x11"),
            ContentRefusedError,
        )
        rows = field(6, CSV[:20_000])
        error = refused(
            ".onnx",
            b"\x08\x08" + rows + field(7, field(2, b"g")) + field(8, b"\x10\x11"),
            ContentRefusedError,
        )
        assert "rows of values" in error.extra["detail"]


# --------------------------------------------------------------------------
# TFLite
# --------------------------------------------------------------------------


def tflite_bytes(buffer_data=None, version=3):
    buffer_data = noise(4096) if buffer_data is None else buffer_data
    out = bytearray(100)
    struct.pack_into("<I", out, 0, 24)  # root table
    out[4:8] = b"TFL3"
    struct.pack_into("<HHHHHHH", out, 8, 14, 16, 4, 0, 8, 0, 12)  # model vtable
    struct.pack_into("<iIII", out, 24, 16, version, 8, 28)  # root table
    struct.pack_into("<II", out, 40, 1, 12)  # subgraphs vector -> 56
    struct.pack_into("<II", out, 64, 1, 12)  # buffers vector -> 80
    struct.pack_into("<HHH", out, 72, 6, 8, 4)  # buffer vtable
    struct.pack_into("<iI", out, 80, 8, 12)  # buffer table, data -> 96
    struct.pack_into("<I", out, 96, len(buffer_data))
    return bytes(out) + buffer_data


class TestTflite:
    def test_valid(self):
        assert validate(".tflite", tflite_bytes()).format == "tflite"

    def test_version(self):
        refused(".tflite", tflite_bytes(version=2), SignatureMismatchError)

    def test_header_then_text(self):
        refused(".tflite", struct.pack("<I", 8) + b"TFL3" + CSV)

    def test_text_in_a_buffer(self):
        refused(".tflite", tflite_bytes(CSV), ContentRefusedError)


# --------------------------------------------------------------------------
# HDF5 and Keras
# --------------------------------------------------------------------------


def h5_bytes(body=b"keras_version\x00model_config\x00", size_delta=0):
    superblock = (
        v.HDF5_MAGIC + bytes([0, 0, 0, 0, 0, 8, 8, 0]) + struct.pack("<HHI", 4, 16, 0)
    )
    total = len(superblock) + 32 + len(body) + 1024
    superblock += struct.pack("<QQQQ", 0, 2**64 - 1, total + size_delta, 2**64 - 1)
    return superblock + body + noise(1024)


class TestHdf5:
    def test_keras_h5(self):
        assert validate(".h5", h5_bytes()).format == "hdf5"

    def test_signature_only_at_offset_zero(self):
        refused(".h5", CSV[:512] + h5_bytes(), SignatureMismatchError)

    def test_length_must_match_superblock(self):
        refused(".h5", h5_bytes() + CSV, SignatureMismatchError)

    def test_pandas_store(self):
        refused(".h5", h5_bytes(b"pandas_type\x00layer_names"), ContentRefusedError)

    def test_without_keras_markers(self):
        refused(".h5", h5_bytes(b"\x00" * 64), ContentRefusedError)


def zip_bytes(entries, compression=zipfile.ZIP_STORED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as archive:
        for name, payload in entries.items():
            archive.writestr(name, payload)
    return buf.getvalue()


def keras_entries(**extra):
    return {
        "metadata.json": json.dumps({"keras_version": "3.5.0"}),
        "config.json": json.dumps({"class_name": "Sequential", "config": {}}),
        "model.weights.h5": h5_bytes(),
        **extra,
    }


class TestKeras:
    @pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
    def test_valid(self, compression):
        assert (
            validate(".keras", zip_bytes(keras_entries(), compression)).format
            == "keras"
        )

    def test_extra_member(self):
        data = zip_bytes(keras_entries(**{"data.csv": CSV}))
        refused(".keras", data, SignatureMismatchError)

    def test_bytes_before_or_after(self):
        data = zip_bytes(keras_entries())
        refused(".keras", b"x" * 100 + data, SignatureMismatchError)
        refused(".keras", data + b"x" * 100, SignatureMismatchError)

    def test_weights_must_be_hdf5(self):
        refused(".keras", zip_bytes(keras_entries(**{"model.weights.h5": CSV})))

    def test_config_must_be_keras(self):
        entries = keras_entries(**{"config.json": "[]"})
        refused(".keras", zip_bytes(entries), SignatureMismatchError)


# --------------------------------------------------------------------------
# PyTorch
# --------------------------------------------------------------------------


def torch_zip(fake, data_pkl=None, extra=None, compression=zipfile.ZIP_STORED):
    if data_pkl is None:
        data_pkl = pickle.dumps(collections.OrderedDict(w=fake.Tensor()), protocol=2)
    entries = {
        "archive/data.pkl": data_pkl,
        "archive/version": "3\n",
        "archive/byteorder": "little",
        "archive/data/0": noise(2048),
        **(extra or {}),
    }
    return zip_bytes(entries, compression)


class TestPytorch:
    def test_state_dict_archive(self, fake):
        assert validate(".pt", torch_zip(fake)).format == "pytorch"

    def test_compressed_tensor_data_is_refused(self, fake):
        """PyTorch stores tensor data uncompressed; a compressed data member is
        not what it writes."""
        error = refused(
            ".pth",
            torch_zip(fake, compression=zipfile.ZIP_DEFLATED),
            SignatureMismatchError,
        )
        assert error.extra["detail"] == "tensor data member is compressed"

    def test_extra_member(self, fake):
        refused(
            ".pt",
            torch_zip(fake, extra={"archive/data.csv": CSV}),
            SignatureMismatchError,
        )

    def test_plain_rows_in_data_pkl(self, fake):
        data = torch_zip(fake, pickle.dumps([["1", "1990-01-01"]] * 10, protocol=2))
        refused(".pt", data, ContentRefusedError)

    def test_one_incidental_class_is_not_a_model(self, fake):
        import fractions

        payload = pickle.dumps(
            {"x": fractions.Fraction(1, 2), "rows": ["a"] * 5}, protocol=2
        )
        refused(".pt", torch_zip(fake, payload), ContentRefusedError)

    def test_text_in_a_storage(self, fake):
        refused(
            ".pt", torch_zip(fake, extra={"archive/data/1": CSV}), ContentRefusedError
        )

    def test_legacy_format(self, fake):
        data = (
            v.TORCH_LEGACY_MAGIC
            + b"."
            + pickle.dumps(1001, protocol=2)
            + pickle.dumps({"little_endian": True}, protocol=2)
            + pickle.dumps(collections.OrderedDict(w=fake.Tensor()), protocol=2)
            + pickle.dumps(["0"], protocol=2)
            + noise(256)
        )
        assert validate(".pt", data).format == "pytorch"

    def test_legacy_magic_then_text(self):
        refused(".pt", v.TORCH_LEGACY_MAGIC + CSV)


# --------------------------------------------------------------------------
# Pickle and joblib
# --------------------------------------------------------------------------


class TestPickle:
    @pytest.mark.parametrize("protocol", [2, 3, 4, 5])
    def test_model_passes(self, fake, protocol):
        assert validate(".pkl", model_pickle(fake, protocol)).format == "pickle"

    @pytest.mark.parametrize("protocol", [2, 4, 5])
    def test_data_frame(self, fake, protocol):
        error = refused(".pkl", frame_pickle(fake, protocol), ContentRefusedError)
        assert "pandas.core.frame.DataFrame" in error.extra["detail"]

    def test_plain_rows_of_any_size(self):
        rows = [f"{i},1990-01-01,F" for i in range(200_000)]
        refused(".pkl", pickle.dumps(rows, protocol=4), ContentRefusedError)

    def test_one_incidental_class_is_not_a_model(self):
        import fractions

        payload = pickle.dumps(
            {"rows": ["a,b"] * 100, "f": fractions.Fraction(1, 3)}, protocol=4
        )
        refused(".pkl", payload, ContentRefusedError)

    def test_library_data_container_is_not_a_model(self):
        bunch = (
            b"\x80\x04\x8c\x14sklearn.utils._bunch\x94\x8c\x05Bunch\x94\x93\x94)\x81\x94"
            b"}\x94\x8c\x04data\x94]\x94(K\x01K\x02eb."
        )
        error = refused(".pkl", bunch, ContentRefusedError)
        assert "Bunch" in error.extra["detail"]

    def test_model_wrapping_text(self, fake):
        refused(".pkl", model_pickle(fake, notes=CSV.decode()), ContentRefusedError)

    def test_trailing_bytes(self, fake):
        refused(".pkl", model_pickle(fake) + b"extra", SignatureMismatchError)

    def test_text_protocol(self):
        refused(".pkl", pickle.dumps([1, 2, 3], protocol=0), SignatureMismatchError)

    def test_nothing_runs(self):
        payload = (
            b"\x80\x04\x95\x1f\x00\x00\x00\x00\x00\x00\x00\x8c\x02os\x94\x8c\x06system"
            b"\x94\x93\x94\x8c\x04true\x94\x85\x94R\x94."
        )
        refused(".pkl", payload, ContentRefusedError)  # judged, never run


GENUINE = (
    pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "export_files" / "model"
)


class TestJoblib:
    def test_raw_pickle(self, fake):
        assert validate(".joblib", model_pickle(fake)).format == "joblib"

    @pytest.mark.parametrize("compress", [zlib.compress, gzip.compress, bz2.compress])
    def test_compressed(self, fake, compress):
        assert validate(".joblib", compress(model_pickle(fake)))

    def test_arrays_are_followed_to_the_end(self):
        """Raw array data is skipped by shape and dtype and the walk goes on to
        STOP; data written after an array is still judged."""
        data = (GENUINE / "jl_rf_true.joblib").read_bytes()
        assert validate(".joblib", data)
        refused(".joblib", data + b"\x00", SignatureMismatchError)

    def test_array_padding_must_be_padding(self):
        data = bytearray((GENUINE / "jl_lr.joblib").read_bytes())
        at = data.find(b"\xff" * 8)
        data[at : at + 8] = b"1,2,3\n4,"
        refused(".joblib", bytes(data))

    def test_compressed_data_frame(self, fake):
        refused(".joblib", zlib.compress(frame_pickle(fake)), ContentRefusedError)

    def test_compressed_plain_rows(self):
        rows = [f"{i},1990-01-01,F" for i in range(200_000)]
        refused(
            ".joblib",
            zlib.compress(pickle.dumps(rows, protocol=4)),
            ContentRefusedError,
        )

    def test_lz4(self):
        assert validate(".joblib", (GENUINE / "jl_rf_lz4.joblib").read_bytes())
        refused(".joblib", b"\x04\x22\x4d\x18" + b"\x00" * 100, SignatureMismatchError)

    def test_compressed_text(self):
        refused(".joblib", gzip.compress(b"id,age\n1,2\n"), SignatureMismatchError)


# --------------------------------------------------------------------------
# R (.rds)
# --------------------------------------------------------------------------

OBJ, ATTR, TAG = 1 << 8, 1 << 9, 1 << 10


def i32(n):
    return struct.pack(">i", n)


def chars(text):
    raw = text.encode()
    return i32(0x00040009) + i32(len(raw)) + raw


def strs(values):
    return i32(16) + i32(len(values)) + b"".join(chars(s) for s in values)


def reals(values):
    return i32(14) + i32(len(values)) + b"".join(struct.pack(">d", x) for x in values)


def ints(values):
    return i32(13) + i32(len(values)) + b"".join(i32(x) for x in values)


def attrs(pairs):
    return b"".join(
        i32(2 | TAG) + i32(1) + chars(t) + value for t, value in pairs
    ) + i32(254)


def rds(root, compress=gzip.compress, trailing=b""):
    header = b"X\n" + i32(3) + i32(0x040300) + i32(0x030500) + i32(5) + b"UTF-8"
    return compress(header + root + trailing)


def data_frame(rows=3, first=None):
    first = ints(list(range(rows))) if first is None else first
    body = first + reals([0.5] * rows)
    names = attrs(
        [
            ("names", strs(["id", "x"])),
            ("class", strs(["data.frame"])),
            ("row.names", ints([-(2**31), -rows])),
        ]
    )
    return i32(19 | OBJ | ATTR) + i32(2) + body + names


def lm_like():
    body = reals([0.5, 1.5]) + reals([0.1] * 10) + ints([2])
    names = attrs(
        [
            ("names", strs(["coefficients", "residuals", "rank"])),
            ("class", strs(["lm"])),
        ]
    )
    return i32(19 | OBJ | ATTR) + i32(3) + body + names


class TestRds:
    @pytest.mark.parametrize("compress", [gzip.compress, bz2.compress, lambda b: b])
    def test_model(self, compress):
        assert validate(".rds", rds(lm_like(), compress)).format == "rds"

    @pytest.mark.parametrize("compress", [gzip.compress, bz2.compress, lambda b: b])
    def test_data_frame(self, compress):
        refused(".rds", rds(data_frame(), compress), ContentRefusedError)

    def test_large_data_frame(self):
        refused(".rds", rds(data_frame(rows=50_000)), ContentRefusedError)

    def test_compact_sequence_column(self):
        n = 1000
        info = (
            i32(2)
            + i32(1)
            + chars("compact_intseq")
            + i32(2)
            + i32(1)
            + chars("base")
            + i32(2)
            + ints([13])
            + i32(254)
        )
        column = i32(238) + info + reals([float(n), 1.0, 1.0]) + i32(254)
        refused(".rds", rds(data_frame(n, column)), ContentRefusedError)

    def test_unclassed_list_of_equal_vectors(self):
        root = i32(19) + i32(3) + strs(["a"] * 50) + strs(["b"] * 50) + strs(["c"] * 50)
        refused(".rds", rds(root), ContentRefusedError)

    def test_unclassed_plain_list(self):
        root = i32(19) + i32(2) + strs(["a"] * 5) + ints([1, 2])
        refused(".rds", rds(root), ContentRefusedError)

    def test_unclassed_list_holding_a_model(self):
        assert validate(".rds", rds(i32(19) + i32(2) + lm_like() + ints([1])))

    def test_matrix(self):
        root = i32(14 | ATTR) + i32(4) + b"\x00" * 32 + attrs([("dim", ints([2, 2]))])
        refused(".rds", rds(root), ContentRefusedError)

    def test_trailing_bytes(self):
        refused(".rds", rds(lm_like(), trailing=b"\x00" * 8), ContentRefusedError)
        refused(
            ".rds",
            rds(lm_like(), lambda b: b, trailing=b"\x00" * 8),
            ContentRefusedError,
        )

    def test_class_symbol_written_as_reference(self):
        factor = (
            i32(13 | OBJ | ATTR)
            + i32(3)
            + i32(1) * 3
            + attrs([("levels", strs(["a"])), ("class", strs(["factor"]))])
        )
        names = (
            i32(2 | TAG)
            + i32(1)
            + chars("names")
            + strs(["f", "g"])
            + i32(2 | TAG)
            + i32((2 << 8) | 255)
            + strs(["data.frame"])
            + i32(254)
        )
        root = i32(19 | OBJ | ATTR) + i32(2) + factor + reals([1.0, 2.0]) + names
        refused(".rds", rds(root), ContentRefusedError)

    def test_ascii_format(self):
        refused(".rds", gzip.compress(b"A\n3\n263168\n197888\n"), NotCheckableError)

    def test_text_late_in_a_compressed_stream(self):
        """A long string after other data is sampled in the decompressed stream
        and checked where it starts."""
        doubles = i32(14) + i32(512) + noise(4096)
        root = (
            i32(19 | OBJ | ATTR)
            + i32(2)
            + doubles
            + strs([CSV.decode()])
            + attrs([("class", strs(["lm"]))])
        )
        refused(".rds", rds(root), ContentRefusedError)
        refused(".rds", rds(root, lambda b: b), ContentRefusedError)

    def test_not_r(self):
        refused(".rds", gzip.compress(b"id,age\n1,2\n"), SignatureMismatchError)


# --------------------------------------------------------------------------
# Bounds
# --------------------------------------------------------------------------


def bounded(extension, data, limits=v.Limits(), detail=None):
    """Seconds taken to refuse; with ``detail``, the refusal must be that
    bound (not an earlier check)."""
    start = time.monotonic()
    with pytest.raises(SharingError) as info:
        validate(extension, data, limits)
    if detail is not None:
        assert info.value.extra["detail"] == detail
    return time.monotonic() - start


class TestBounds:
    def test_memo_flood(self):
        data = b"\x80\x04" + b"\x94" * (3 * 1024 * 1024)
        assert bounded(".pkl", data, detail="too many pickle opcodes to check") < 10

    def test_compressed_memo_flood(self):
        data = zlib.compress(b"\x80\x04" + b"\x94" * (64 * 1024 * 1024), 9)
        assert bounded(".joblib", data, detail="too many pickle opcodes to check") < 10

    def test_rds_item_flood(self):
        n = 2_000_000
        body = b"X\n" + struct.pack(">iiii", 3, 0x040300, 0x030500, 5) + b"UTF-8"
        body += struct.pack(">ii", 19, n) + struct.pack(">i", 254) * n
        assert (
            bounded(
                ".rds", gzip.compress(body, 9), detail="too many R objects to check"
            )
            < 15
        )

    def test_safetensors_header_cap(self):
        hdr = b"[" + b"[]," * (3 * 1024 * 1024) + b"[]]"
        data = struct.pack("<Q", len(hdr)) + hdr + b"\x00"
        assert bounded(".safetensors", data, detail="header too large to check") < 2

    def test_read_budget(self):
        data = safetensors_bytes(
            {"w": {"dtype": "U8", "shape": [len(CSV)], "data_offsets": [0, len(CSV)]}},
            CSV,
        )
        with pytest.raises(NotCheckableError) as info:
            validate(".safetensors", data, v.Limits(read_budget_bytes=100))
        assert info.value.extra["detail"] == "read budget exceeded"

    def test_read_count(self):
        size = 1024 * 1024
        tensors = {"w": {"dtype": "U8", "shape": [size], "data_offsets": [0, size]}}
        data = safetensors_bytes(tensors, noise(size))
        with pytest.raises(NotCheckableError) as info:
            validate(".safetensors", data, v.Limits(max_reads=3))
        assert info.value.extra["detail"] == "too many reads"

    def test_shape_product_exits_early(self):
        n = 190_000
        hdr = json.dumps(
            {"w": {"dtype": "U8", "shape": [2**62] * 16, "data_offsets": [0, 1]}}
        ).encode()
        started = time.monotonic()
        refused(
            ".safetensors",
            struct.pack("<Q", len(hdr)) + hdr + b"\x00",
            SignatureMismatchError,
        )
        hdr = json.dumps(
            {"w": {"dtype": "U8", "shape": [2] * n, "data_offsets": [0, 1]}}
        ).encode()
        refused(
            ".safetensors",
            struct.pack("<Q", len(hdr)) + hdr + b"\x00",
            SignatureMismatchError,
        )
        assert time.monotonic() - started < 2

    def test_many_gguf_tensors(self):
        data = b"GGUF" + struct.pack("<IQQ", 3, 1_000_000, 0) + b"\x00" * 64
        error = refused(".gguf", data, NotCheckableError)
        assert "too many tensors" in error.extra["detail"]

    def test_many_zip_members(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for i in range(30):
                z.writestr(f"a/data/{i}", b"\x00" * 8)
        error = refused(
            ".pt", buf.getvalue(), NotCheckableError, v.Limits(max_zip_entries=10)
        )
        assert error.extra["detail"] == "too many archive members to check"


def test_ranged_reads_on_a_large_sparse_object():
    """A 5 GiB safetensors object: only the header and the sampled windows are
    read, never the whole object."""
    size = 5 * 1024**3
    header = json.dumps(
        {"w": {"dtype": "F32", "shape": [0], "data_offsets": [0, 0]}}
    ).encode()
    n = (size - 8 - len(header) - 64) // 4
    header = json.dumps(
        {"w": {"dtype": "F32", "shape": [n], "data_offsets": [0, n * 4]}}
    ).encode()
    header += b" " * (size - 8 - n * 4 - len(header))
    prefix = struct.pack("<Q", len(header)) + header
    assert len(prefix) + n * 4 == size
    reads = []

    def read_range(start, end):
        reads.append((start, end))
        out = bytearray()
        if start < len(prefix):
            out += prefix[start : end + 1]
        rest = end + 1 - start - len(out)
        if rest > 0:
            out += bytes(
                ((start + len(out) + i) * 2654435761) & 0xFF for i in range(rest)
            )
        return bytes(out)

    reader = v.ObjectReader(size, read_range)
    assert (
        v.validator_for(".safetensors").validate(reader, v.Limits()).format
        == "safetensors"
    )
    assert reader.bytes_read < 2 * 1024 * 1024
    assert all(0 <= s <= e < size for s, e in reads)
