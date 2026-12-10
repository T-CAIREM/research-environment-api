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
FIXTURES = pathlib.Path(__file__).parents[2] / "fixtures" / "export_files"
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
# Text and payload rules
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "transform",
    [
        lambda t: t,
        lambda t: t.replace(b"\n", b"\r"),
        lambda t: t.replace(b"\n", b"\r\n"),
        lambda t: t.decode().encode("utf-16-le"),
        lambda t: t.decode().encode("utf-16-be"),
        lambda t: t.decode().encode("utf-32-le"),
        lambda t: __import__("base64").b64encode(t),
        lambda t: __import__("binascii").hexlify(t),
    ],
    ids=["lf", "cr", "crlf", "utf16le", "utf16be", "utf32", "base64", "hex"],
)
def test_text_like_payload(transform):
    assert v.is_text_like(transform(CSV)[:4096])


def test_numbers_are_not_text_like():
    import array

    floats = array.array("f", [rng.uniform(-1, 1) for _ in range(1024)]).tobytes()
    halves = array.array("f", [rng.uniform(0.9, 1.1) for _ in range(1024)]).tobytes()
    ints64 = array.array("q", range(512)).tobytes()
    for window in (floats, halves, ints64, noise(4096), bytes(range(256)) * 16):
        assert not v.is_text_like(window)


def test_rows_across_values_and_line_ends():
    rows = [r.decode() for r in CSV.splitlines()[1:40]]
    assert v.has_rows("\n".join(rows), 16)
    for sep in ("\r", "\r\n", "\x85", "\u2028", "\u2029", "\x0b"):
        assert v.has_rows(sep.join(rows), 16)
    names = [f"model.layers.{i}.self_attn.q_proj.weight" for i in range(200)]
    code = [f"x{i} = torch.linear(x, w{i}, b{i})" for i in range(200)]
    lists = [
        f"['__main__.Net', 'torch.nn.Linear', 'aten.linear.{i}']" for i in range(200)
    ]
    paths = [
        f"mobilenet_0.35_96/block_{i}_relu/Relu6;mobilenet_0.35_96/block_{i}/conv;1"
        for i in range(200)
    ]
    for genuine in (names, code, lists, paths):
        assert not v.has_rows("\n".join(genuine), 16)


def test_payload_windows_are_drawn_per_run():
    """Zeroing the windows one run checks does not hide text from the next."""
    size = 16 * 1024 * 1024
    body = (CSV * (size // len(CSV) + 1))[:size]
    tensors = {"t": {"dtype": "U8", "shape": [size], "data_offsets": [0, size]}}
    data = bytearray(safetensors_bytes(tensors, body))
    seen = []
    reader = v.ObjectReader(len(data), lambda s, e: bytes(data[s : e + 1]))
    original = v.Ledger._check_window

    def record(self, window, what):
        seen.append(window)

    v.Ledger._check_window = record
    try:
        v.validator_for(".safetensors").validate(reader, v.Limits())
    finally:
        v.Ledger._check_window = original
    first = {w for w in seen}
    seen.clear()
    reader = v.ObjectReader(len(data), lambda s, e: bytes(data[s : e + 1]))
    v.Ledger._check_window = record
    try:
        v.validator_for(".safetensors").validate(reader, v.Limits())
    finally:
        v.Ledger._check_window = original
    assert len(seen) >= v.Limits().min_windows
    assert first != {w for w in seen}


def test_extra_types_do_not_replace_built_ins():
    tensors = {"w": {"dtype": "F32", "shape": [4], "data_offsets": [0, 16]}}
    limits = v.Limits(extra_safetensors_dtypes=(("F32", 8),))
    assert validate(".safetensors", safetensors_bytes(tensors, noise(16)), limits)
    limits = v.Limits(extra_ggml_types=((0, 1, 1),))
    assert validate(".gguf", gguf_bytes(), limits)


@pytest.mark.parametrize(
    "extension, data, reason",
    [
        (".pkl", CSV, "not_a_model_layout"),
        (".joblib", gzip.compress(CSV), "not_a_model_layout"),
        (".safetensors", b"\x00" * 64, "not_a_model_layout"),
        (".pkl", pickle.dumps([[1, 2], [3, 4]], protocol=4), "data_not_model"),
    ],
)
def test_refusals_carry_a_reason(extension, data, reason):
    error = refused(extension, data)
    assert error.extra["reason"] == reason


def test_text_refusals_carry_their_reason():
    tensors = {"t": {"dtype": "U8", "shape": [4096], "data_offsets": [0, 4096]}}
    error = refused(".safetensors", safetensors_bytes(tensors, CSV[:4096]))
    assert error.extra["reason"] == "text_in_weights"
    lines = CSV.decode().splitlines()[:200]
    meta = {"w": {"dtype": "F32", "shape": [4], "data_offsets": [0, 16]}}
    meta["__metadata__"] = {"notes": "\n".join(lines)}
    error = refused(".safetensors", safetensors_bytes(meta, noise(16)))
    assert error.extra["reason"] == "rows_of_text"
    meta["__metadata__"] = {"notes": "x" * (LIMITS.text_budget("safetensors") + 1)}
    error = refused(".safetensors", safetensors_bytes(meta, noise(16)))
    assert error.extra["reason"] == "too_much_text"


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

    def test_metadata_is_text(self):
        tensors = {"w": {"dtype": "F32", "shape": [4], "data_offsets": [0, 16]}}
        budget = LIMITS.text_budget("safetensors")
        fits = {**tensors, "__metadata__": {"notes": "note " * (budget // 6)}}
        assert validate(".safetensors", safetensors_bytes(fits, noise(16)))
        big = {**tensors, "__metadata__": {"notes": "x" * (budget + 1)}}
        error = refused(
            ".safetensors", safetensors_bytes(big, noise(16)), ContentRefusedError
        )
        assert error.extra["detail"] == "too much text in the file (metadata)"
        lines = CSV[:2_000].decode().splitlines()
        for metadata in (
            {"notes": "\n".join(lines)},
            {"notes": "\r".join(lines)},
            {"notes": "\u2028".join(lines)},
            {f"k{i}": line for i, line in enumerate(lines)},
            {line: "1" for line in lines},
        ):
            data = safetensors_bytes({**tensors, "__metadata__": metadata}, noise(16))
            error = refused(".safetensors", data, ContentRefusedError)
            assert (
                error.extra["detail"] == "rows of values found in the text of the file"
            )

    def test_tensor_names_are_text(self):
        name = "n" * (LIMITS.text_budget("safetensors") + 1)
        tensors = {name: {"dtype": "F32", "shape": [0], "data_offsets": [0, 0]}}
        tensors["w"] = {"dtype": "F32", "shape": [4], "data_offsets": [0, 16]}
        refused(
            ".safetensors", safetensors_bytes(tensors, noise(16)), ContentRefusedError
        )

    def test_repeated_keys_and_whitespace(self):
        raw = b'{"w": {"dtype": "F32", "shape": [4], "data_offsets": [0, 16]}, "w": {}}'
        data = struct.pack("<Q", len(raw)) + raw + noise(16)
        refused(".safetensors", data, SignatureMismatchError)
        tensors = {"w": {"dtype": "F32", "shape": [4], "data_offsets": [0, 16]}}
        raw = json.dumps(tensors, indent=5000).encode()
        data = struct.pack("<Q", len(raw)) + raw + noise(16)
        refused(".safetensors", data, SignatureMismatchError)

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


class TestGgufText:
    def test_keys_names_and_tokens_are_text(self):
        budget = v.Limits().text_budget("gguf")
        key = gguf_string("k" * (budget + 1)) + struct.pack("<I", 4) + b"\x00" * 4
        data = b"GGUF" + struct.pack("<IQQ", 3, 1, 1) + key
        data += gguf_string("t") + struct.pack("<I", 1) + struct.pack("<Q", 16)
        data += struct.pack("<IQ", 0, 0)
        data += b"\x00" * (-len(data) % 32) + noise(64)
        error = refused(".gguf", data, ContentRefusedError)
        assert error.extra["detail"] == "too much text in the file (metadata keys)"
        rows = CSV.splitlines()[:300]
        tokens = gguf_string("tokenizer.ggml.tokens") + struct.pack(
            "<IIQ", 9, 8, len(rows)
        )
        tokens += b"".join(gguf_string(r.decode()) for r in rows)
        data = b"GGUF" + struct.pack("<IQQ", 3, 1, 1) + tokens
        data += gguf_string("t") + struct.pack("<I", 1) + struct.pack("<Q", 16)
        data += struct.pack("<IQ", 0, 0)
        data += b"\x00" * (-len(data) % 32) + noise(64)
        error = refused(".gguf", data, ContentRefusedError)
        assert error.extra["detail"] == "rows of values found in the text of the file"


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
        graph = field(2, b"g") + field(5, tensor(CSV[: len(CSV) // 4 * 4]))
        refused(".onnx", onnx_bytes(graph), ContentRefusedError)

    def test_data_must_match_the_shape(self):
        bad = b"\x08\x03" + b"\x10\x01" + field(8, b"w") + field(9, noise(16))
        refused(
            ".onnx", onnx_bytes(field(2, b"g") + field(5, bad)), SignatureMismatchError
        )

    def test_string_tensor_rows(self):
        rows = CSV.splitlines()[:2000]
        strings = b"".join(field(6, r) for r in rows)
        t = b"\x08" + varint(len(rows)) + b"\x10\x08" + field(8, b"labels") + strings
        error = refused(
            ".onnx", onnx_bytes(field(2, b"g") + field(5, t)), ContentRefusedError
        )
        assert error.extra["detail"] == "rows of values found in the text of the file"

    def test_every_field_is_walked(self):
        opset = field(1, CSV[:5000])
        data = (
            b"\x08\x08"
            + field(7, field(2, b"g"))
            + field(8, b"\x10\x11")
            + field(8, opset)
        )
        refused(".onnx", data, ContentRefusedError)
        packed = varint(7 << 3 | 2) + varint(len(CSV[:8192])) + CSV[:8192]
        node = field(
            1,
            field(1, b"x")
            + field(2, b"y")
            + field(4, b"Relu")
            + field(5, field(1, b"a") + packed),
        )
        refused(".onnx", onnx_bytes(node + field(2, b"g")), ContentRefusedError)

    def test_initializer_that_is_not_a_tensor(self):
        refused(
            ".onnx",
            onnx_bytes(field(2, b"g") + field(5, noise(256))),
            SignatureMismatchError,
        )

    def test_free_text_is_capped_and_checked(self):
        doc = field(6, b"x" * (LIMITS.text_budget("onnx") + 1))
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


def tflite_fixture():
    return (FIXTURES / "model" / "tfl_small.tflite").read_bytes()


def largest_tflite_buffer(data):
    """(start, length) of the largest buffer's data in a TFLite file."""
    found = []
    reader = v.ObjectReader.from_bytes(data)
    original = v.Ledger.payload_range

    def record(self, rdr, start, end):
        found.append((start, end - start))
        return original(self, rdr, start, end)

    v.Ledger.payload_range = record
    try:
        v.validator_for(".tflite").validate(reader)
    finally:
        v.Ledger.payload_range = original
    return max(found, key=lambda r: r[1])


class TestTflite:
    def test_valid(self):
        assert validate(".tflite", tflite_fixture()).format == "tflite"

    def test_version(self):
        data = bytearray(tflite_fixture())
        root = struct.unpack("<I", data[:4])[0]
        (soffset,) = struct.unpack("<i", data[root : root + 4])
        slot = struct.unpack("<H", data[root - soffset + 4 : root - soffset + 6])[0]
        struct.pack_into("<I", data, root + slot, 2)
        refused(".tflite", bytes(data), SignatureMismatchError)

    def test_header_then_text(self):
        refused(".tflite", struct.pack("<I", 8) + b"TFL3" + CSV)

    def test_text_in_a_buffer(self):
        data = bytearray(tflite_fixture())
        start, length = largest_tflite_buffer(bytes(data))
        data[start : start + length] = (CSV * 4)[:length]
        refused(".tflite", bytes(data), ContentRefusedError)

    def test_bytes_outside_the_tables_are_text(self):
        data = tflite_fixture() + b"\x00" * 64
        assert validate(".tflite", data)
        limits = v.Limits(text_budgets=(("tflite", 1024),))
        refused(".tflite", tflite_fixture() + CSV[:4096], ContentRefusedError, limits)


# --------------------------------------------------------------------------
# HDF5 and Keras
# --------------------------------------------------------------------------


def h5_fixture(name="k3.weights.h5"):
    return (FIXTURES / "model" / name).read_bytes()


class TestHdf5:
    @pytest.mark.parametrize("name", ["k3.weights.h5", "tfk2_weights_only.h5"])
    def test_keras_h5(self, name):
        assert validate(".h5", h5_fixture(name)).format == "hdf5"

    def test_signature_only_at_offset_zero(self):
        refused(".h5", CSV[:512] + h5_fixture(), SignatureMismatchError)

    def test_superblock_version(self):
        data = bytearray(h5_fixture())
        data[8] = 9
        refused(".h5", bytes(data), SignatureMismatchError)
        data[8] = 2
        refused(".h5", bytes(data), NotCheckableError)

    def test_length_must_match_superblock(self):
        refused(".h5", h5_fixture() + CSV, SignatureMismatchError)

    def test_pandas_store(self):
        data = h5_fixture("tfk2_weights_only.h5").replace(
            b"layer_names\x00", b"pandas_type\x00"
        )
        error = refused(".h5", data, ContentRefusedError)
        assert error.extra["detail"] == "pandas table store"

    def test_without_keras_markers(self):
        data = (FIXTURES / "data" / "h5_dataset.h5").read_bytes()
        error = refused(".h5", data, ContentRefusedError)
        assert error.extra["detail"] == "no Keras model found"

    def test_text_in_a_dataset(self):
        data = bytearray(h5_fixture())
        found = []
        original = v.Ledger.payload_range
        v.Ledger.payload_range = lambda self, r, a, b: found.append((a, b))
        try:
            validate(".h5", bytes(data))
        finally:
            v.Ledger.payload_range = original
        start, end = max(found, key=lambda r: r[1] - r[0])
        data[start:end] = (CSV * 2)[: end - start]
        refused(".h5", bytes(data), ContentRefusedError)

    def test_unparsed_bytes_are_text(self):
        data = bytearray(h5_fixture())
        at = data.rfind(b"\x00" * 256)
        data[at : at + 200] = CSV[:200]
        limits = v.Limits(text_budgets=(("hdf5", 2 * 1024),))
        refused(".h5", bytes(data), ContentRefusedError, limits)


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
        "model.weights.h5": zipfile.ZipFile(
            FIXTURES / "model" / "k3_textvec.keras"
        ).read("model.weights.h5"),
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


def state_dict_bytes():
    return (FIXTURES / "model" / "torch_state_dict.pt").read_bytes()


def local_header(data, name):
    at = data.index(
        b"PK\x03\x04"
        + data[data.index(b"PK\x03\x04") + 4 : data.index(b"PK\x03\x04") + 4][:0]
    )
    archive = zipfile.ZipFile(io.BytesIO(bytes(data)))
    info = next(i for i in archive.infolist() if i.filename.endswith(name))
    return info, info.header_offset


class TestZipMembers:
    def test_local_header_must_equal_the_directory(self):
        data = bytearray(state_dict_bytes())
        info, at = local_header(data, "version")
        struct.pack_into("<I", data, at + 22, info.file_size + 1)
        error = refused(".pt", bytes(data), SignatureMismatchError)
        assert "disagrees" in error.extra["detail"] or "zip64" in error.extra["detail"]

    def test_bytes_after_a_deflate_stream(self):
        payload = zlib.compress(b"3\n")[2:-4]
        entries = {}
        archive = zipfile.ZipFile(io.BytesIO(state_dict_bytes()))
        for i in archive.infolist():
            entries[i.filename] = archive.read(i)
        data = zip_bytes(entries, zipfile.ZIP_STORED)
        # Rebuild one small member as deflated, with text after its stream end.
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name, content in entries.items():
                if name.endswith("/version"):
                    raw = zlib.compressobj(9, zlib.DEFLATED, -15)
                    body = raw.compress(content) + raw.flush() + CSV[:2000]
                    zinfo = zipfile.ZipInfo(name)
                    zinfo.compress_type = zipfile.ZIP_DEFLATED
                    z.writestr(zinfo, content)
                else:
                    z.writestr(name, content)
        assert payload
        data = buf.getvalue()
        assert validate(".pt", data)
        start = data.index(b"version") + len(b"version")
        archive = zipfile.ZipFile(io.BytesIO(data))
        info = next(i for i in archive.infolist() if i.filename.endswith("/version"))
        member_start = (
            info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
        )
        tampered = (
            data[: member_start + info.compress_size]
            + CSV[:2000]
            + data[member_start + info.compress_size :]
        )
        assert start
        refused(".pt", tampered, SignatureMismatchError)

    def test_extra_fields_are_checked(self):
        entries = {}
        archive = zipfile.ZipFile(io.BytesIO(state_dict_bytes()))
        for i in archive.infolist():
            entries[i.filename] = archive.read(i)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name, content in entries.items():
                zinfo = zipfile.ZipInfo(name)
                if name.endswith("/version"):
                    zinfo.extra = struct.pack("<HH", 0x5455, 2000) + CSV[:2000]
                z.writestr(zinfo, content)
        error = refused(".pt", buf.getvalue(), SignatureMismatchError)
        assert error.extra["detail"] in (
            "unexpected zip extra field",
            "zip extra field too large",
        )

    def test_code_and_constants_are_walked(self, fake):
        entries = {}
        archive = zipfile.ZipFile(io.BytesIO(state_dict_bytes()))
        for i in archive.infolist():
            entries[i.filename] = archive.read(i)
        prefix = next(iter(entries)).split("/")[0]
        rows = [r.decode() for r in CSV.splitlines()[:300]]
        with_constants = dict(entries)
        with_constants[f"{prefix}/constants.pkl"] = pickle.dumps(
            tuple(rows), protocol=2
        )
        error = refused(".pt", zip_bytes(with_constants), ContentRefusedError)
        assert error.extra["detail"] == "rows of values found in the text of the file"
        with_code = dict(entries)
        with_code[f"{prefix}/code/__torch__/m.py"] = "".join(
            f'r{i} = "{r}"\n' for i, r in enumerate(rows)
        )
        error = refused(".pt", zip_bytes(with_code), ContentRefusedError)
        assert error.extra["detail"] == "rows of values found in the text of the file"
        with_extra = dict(entries)
        with_extra[f"{prefix}/extra/notes.txt"] = "\r".join(rows)
        refused(".pt", zip_bytes(with_extra), ContentRefusedError)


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
    def test_state_dict_archive(self):
        data = (FIXTURES / "model" / "torch_state_dict.pt").read_bytes()
        assert validate(".pt", data).format == "pytorch"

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

    def test_text_in_a_storage(self):
        data = bytearray((FIXTURES / "model" / "torch_state_dict.pt").read_bytes())
        archive = zipfile.ZipFile(io.BytesIO(bytes(data)))
        info = max(
            (i for i in archive.infolist() if "/data/" in i.filename),
            key=lambda i: i.file_size,
        )
        start = (
            info.header_offset
            + 30
            + len(info.filename.encode())
            + len(data[info.header_offset + 30 + len(info.filename.encode()) :][:0])
        )
        start = data.index(archive.read(info.filename))
        data[start : start + info.file_size] = (CSV * 2)[: info.file_size]
        refused(".pt", bytes(data), ContentRefusedError)

    def test_undeclared_storage(self):
        data = (FIXTURES / "model" / "torch_state_dict.pt").read_bytes()
        archive = zipfile.ZipFile(io.BytesIO(data))
        entries = {i.filename: archive.read(i) for i in archive.infolist()}
        prefix = next(iter(entries)).split("/")[0]
        entries[f"{prefix}/data/99"] = noise(1024)
        error = refused(".pt", zip_bytes(entries), SignatureMismatchError)
        assert error.extra["detail"] == "tensor data member not declared by any tensor"

    def test_legacy_format(self):
        data = (FIXTURES / "model" / "torch_legacy.pt").read_bytes()
        assert validate(".pt", data).format == "pytorch"
        refused(".pt", data + noise(16), SignatureMismatchError)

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
            b"}\x94\x8c\x04data\x94]\x94(K\x01K\x02esb."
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


class TestPickleContents:
    def test_string_rows_in_a_model(self, fake):
        rows = [r.decode() for r in CSV.splitlines()[:300]]
        error = refused(".pkl", model_pickle(fake, notes=rows), ContentRefusedError)
        assert error.extra["detail"] == "rows of values found in the text of the file"
        lines = "\n".join("leaf_value=" + r for r in rows)
        refused(
            ".pkl", model_pickle(fake, model_str="tree\n" + lines), ContentRefusedError
        )

    def test_lightgbm_text_must_be_its_model_format(self):
        data = (FIXTURES / "model" / "lgb.pkl").read_bytes()
        assert validate(".pkl", data)
        at = data.index(b"leaf_value=")
        tampered = data[:at] + b"leaf_value=1,1900-01-01,F" + data[at + 25 :]
        error = refused(".pkl", tampered, ContentRefusedError)
        assert error.extra["detail"] == "LightGBM model text does not parse"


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

    def test_lz4_with_many_blocks(self):
        data = (FIXTURES / "model" / "jl_l1_lr_lz4_multiblock.joblib").read_bytes()
        assert validate(".joblib", data).format == "joblib"

    def test_compressed_files_beyond_the_read_limits(self):
        data = (FIXTURES / "model" / "jl_rf_lz4.joblib").read_bytes()
        limits = v.Limits(lz4_max_bytes=len(data) - 1)
        error = refused(".joblib", data, NotCheckableError, limits)
        assert (
            error.extra["detail"]
            == "LZ4-compressed file larger than the checks can read"
        )
        big = type("Reader", (), {"size": 10**9})()
        with pytest.raises(NotCheckableError) as info:
            v._check_stream_size(big, "gzip", v.Limits(read_budget_bytes=10**9 - 1))
        assert info.value.extra["detail"] == (
            "compressed file larger than the checks can read"
        )

    def test_lz4_match_is_checked_before_output(self):
        block = bytes([0x0F]) + b"\x01\x00" + b"\xff" * 4000 + b"\x00"
        frame = b"\x04\x22\x4d\x18\x60\x70\x73" + struct.pack("<I", len(block)) + block
        decoder = v.Lz4FrameDecompressor()
        with pytest.raises(OSError):
            decoder.decompress(frame + b"\x00" * 4, 1 << 20)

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


# Byte code, written the way R's serialize.c writes it (WriteBC, WriteBC1,
# WriteBCLang). These streams are built from that source by hand: there is
# no R here to write one.

NIL = i32(254)
MISSING = i32(251)
BC_CELLS = {"lang": 6, "list": 2, "attrlang": 240, "attrlist": 239}


def sym(name):
    return i32(1) + chars(name)


def namespace(*names):
    return i32(249) + i32(0) + i32(len(names)) + b"".join(chars(n) for n in names)


def bc_cell(node):
    """One cell of the language skeleton inside byte code, written as a bare
    type number and then its parts. A cell is ``(kind, tag, car, cdr)``, or
    ``(kind, attributes, tag, car, cdr)`` for the two kinds that carry
    attributes. ``("item", raw)`` is the writer's pad and then a whole item;
    ``("repdef", index, cell)`` gives a cell its place in byte code's own
    reps table and ``("repref", index)`` names that cell again."""
    kind = node[0]
    if kind == "repref":
        return i32(243) + i32(node[1])
    if kind == "repdef":
        return i32(244) + i32(node[1]) + _bc_parts(node[2])
    if kind == "item":
        return i32(0) + node[1]
    return _bc_parts(node)


def _bc_parts(node):
    head = i32(BC_CELLS[node[0]])
    if node[0] in ("attrlang", "attrlist"):
        head += node[1]
        tag, car, cdr = node[2:]
    else:
        tag, car, cdr = node[1:]
    return head + tag + bc_cell(car) + bc_cell(cdr)


def bc_body(code, consts):
    """The code vector, the number of constants, then each constant: byte
    code of its own, a language cell, or a type number and a whole item."""
    out = ints(code) + i32(len(consts))
    for const in consts:
        if const[0] == "bcode":
            out += i32(21) + bc_body(const[1], const[2])
        elif const[0] == "const":
            out += i32(const[1]) + const[2]
        else:
            out += bc_cell(const)
    return out


def bcode(code, consts, reps=1):
    """A byte-compiled body: the size of the reps table, then the rest."""
    return i32(21) + i32(reps) + bc_body(code, consts)


def closure(body, formals=None, env=None):
    """A function: the environment is the tag, the formals the CAR and the
    body the CDR."""
    formals = i32(2 | TAG) + sym("mu") + MISSING + NIL if formals is None else formals
    return i32(3 | TAG) + (namespace("stats") if env is None else env) + formals + body


# log(mu), as a byte-code constant: a call whose CAR is a symbol and whose
# CDR is a one-element list.
LOG_MU = (
    "lang",
    NIL,
    ("item", sym("log")),
    ("list", NIL, ("item", sym("mu")), ("item", NIL)),
)
CODE = [12, 26, 1, 0, 23, 1, 4, 38, 2, 1]


def glm_like(body):
    """A glm-shaped object: a classed list whose family is a classed list
    holding a function with the given body."""
    family = (
        i32(19 | OBJ | ATTR)
        + i32(2)
        + strs(["binomial"])
        + closure(body)
        + attrs([("names", strs(["family", "linkfun"])), ("class", strs(["family"]))])
    )
    return (
        i32(19 | OBJ | ATTR)
        + i32(3)
        + reals([0.5, 1.5])
        + ints([2])
        + family
        + attrs(
            [
                ("names", strs(["coefficients", "rank", "family"])),
                ("class", strs(["glm", "lm"])),
            ]
        )
    )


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
        error = refused(
            ".rds", rds(i32(19) + i32(2) + lm_like() + ints([1])), ContentRefusedError
        )
        assert error.extra["detail"] == "top-level object has no class attribute"

    def test_data_frame_anywhere(self):
        inner = data_frame(rows=5)
        body = reals([0.5, 1.5]) + inner + ints([2])
        names = attrs(
            [
                ("names", strs(["coefficients", "data", "rank"])),
                ("class", strs(["glm", "lm"])),
            ]
        )
        root = i32(19 | OBJ | ATTR) + i32(3) + body + names
        error = refused(".rds", rds(root), ContentRefusedError)
        assert "butcher::butcher(fit)" in error.extra["detail"]
        assert error.extra["reason"] == "keeps_training_data"

    def test_equal_length_vectors_anywhere(self):
        n = v.Limits().r_table_rows
        table = i32(19) + i32(2) + ints(list(range(n))) + reals([0.5] * n)
        body = reals([0.5, 1.5]) + table + ints([2])
        names = attrs([("names", strs(["a", "b", "c"])), ("class", strs(["lm"]))])
        root = i32(19 | OBJ | ATTR) + i32(3) + body + names
        refused(".rds", rds(root), ContentRefusedError)

    def test_object_flag_without_a_class(self):
        root = i32(19 | OBJ) + i32(2) + strs(["a"] * 5) + ints([1, 2, 3])
        error = refused(".rds", rds(root), ContentRefusedError)
        assert error.extra["detail"] == "top-level object has no class attribute"

    def test_strings_are_text(self):
        rows = [r.decode() for r in CSV.splitlines()[:300]]
        body = strs(rows) + ints([1])
        names = attrs([("names", strs(["notes", "rank"])), ("class", strs(["lm"]))])
        root = i32(19 | OBJ | ATTR) + i32(2) + body + names
        error = refused(".rds", rds(root), ContentRefusedError)
        assert error.extra["detail"] == "rows of values found in the text of the file"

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

    @pytest.mark.parametrize("compress", [gzip.compress, bz2.compress, lambda b: b])
    def test_byte_compiled_function(self, compress):
        """A fitted model carries functions (its family, for one); in a
        byte-compiled package their bodies are byte code."""
        data = rds(glm_like(bcode(CODE, [LOG_MU, ("const", 16, strs(["logit"]))])))
        assert validate(".rds", data).format == "rds"

    def test_byte_code_constant_with_attributes(self):
        cell = (
            "attrlang",
            attrs([("srcref", ints([1, 2]))]),
            NIL,
            ("item", sym("log")),
            ("item", NIL),
        )
        data = rds(glm_like(bcode(CODE, [cell, ("const", 14, reals([1e-10]))])))
        assert validate(".rds", data).format == "rds"

    def test_byte_code_cell_written_once_and_named_again(self):
        body = bcode(CODE, [("repdef", 0, LOG_MU), ("repref", 0)], reps=2)
        assert validate(".rds", rds(glm_like(body))).format == "rds"

    def test_byte_code_inside_byte_code(self):
        inner = ("bcode", [12, 4, 1], [LOG_MU])
        body = bcode(CODE, [inner, ("const", 16, strs(["logit"]))])
        assert validate(".rds", rds(glm_like(body))).format == "rds"

    def test_data_frame_in_byte_code_constants(self):
        body = bcode(CODE, [("const", 19, data_frame(rows=5))])
        error = refused(".rds", rds(glm_like(body)), ContentRefusedError)
        assert error.extra["reason"] == "keeps_training_data"

    def test_data_frame_in_byte_code_constant_attributes(self):
        cell = (
            "attrlang",
            attrs([("model", data_frame(rows=5))]),
            NIL,
            ("item", sym("log")),
            ("item", NIL),
        )
        error = refused(".rds", rds(glm_like(bcode(CODE, [cell]))), ContentRefusedError)
        assert error.extra["reason"] == "keeps_training_data"

    def test_text_in_byte_code_constants(self):
        rows = [r.decode() for r in CSV.splitlines()[:300]]
        body = bcode(CODE, [("const", 16, strs(rows))])
        error = refused(".rds", rds(glm_like(body)), ContentRefusedError)
        assert error.extra["detail"] == "rows of values found in the text of the file"

    def test_reference_table_counts_symbols_inside_byte_code(self):
        """Whole items inside byte code extend the reference table, as they
        do in R's reader, so a symbol written there first can be named by
        index later. Here it is the class attribute's tag: a table out of
        step would resolve to another name and miss the data frame."""
        body = bcode(CODE, [("const", 1, sym("class"))])
        names = i32(2 | TAG) + sym("names") + strs(["a", "f"])
        # The table in the order R fills it: the function's namespace, its
        # formal "mu", then "class" from the constant pool.
        klass = i32(2 | TAG) + i32((3 << 8) | 255) + strs(["data.frame"])
        root = (
            i32(19 | OBJ | ATTR)
            + i32(2)
            + reals([1.0, 2.0])
            + closure(body)
            + names
            + klass
            + NIL
        )
        error = refused(".rds", rds(root), ContentRefusedError)
        assert error.extra["reason"] == "keeps_training_data"

    def test_byte_code_constant_count_is_bounded(self):
        """A constant pool that claims more constants than it holds is
        stopped by the item limit."""
        body = i32(21) + i32(1) + ints([12]) + i32(2**31 - 1) + NIL * 400
        error = refused(
            ".rds",
            rds(glm_like(body)),
            NotCheckableError,
            limits=v.Limits(max_items=200),
        )
        assert error.extra["detail"] == "too many R objects to check"

    def test_truncated_byte_code(self):
        """Byte code the walker cannot follow to its end is not checkable,
        wherever the stream stops; nothing else may be raised."""
        body = bcode(CODE, [LOG_MU, ("const", 16, strs(["logit"]))])
        whole = rds(glm_like(body), lambda b: b)
        start = whole.index(body)
        for cut in range(1, len(body)):
            refused(".rds", whole[: start + cut], NotCheckableError)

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
        size = 8 * 1024 * 1024
        tensors = {"w": {"dtype": "U8", "shape": [size], "data_offsets": [0, size]}}
        data = safetensors_bytes(tensors, noise(size))
        reader = v.ObjectReader(len(data), lambda s, e: data[s : e + 1])
        with pytest.raises(NotCheckableError) as info:
            v.validator_for(".safetensors").validate(reader, v.Limits(max_reads=3))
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
    """A 5 GiB safetensors object: only the header and windows of the tensor
    data are read, never the whole object."""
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
    assert reader.bytes_read < 8 * 1024 * 1024
    assert all(0 <= s <= e < size for s, e in reads)


def test_check_summary_says_what_was_not_read():
    small = safetensors_bytes()
    result = v.validator_for(".safetensors").validate(v.ObjectReader.from_bytes(small))
    assert result.summary["fully_checked"] is True
    assert result.summary["unchecked"] == []
    size = 16 * 1024 * 1024
    tensors = {"w": {"dtype": "U8", "shape": [size], "data_offsets": [0, size]}}
    data = safetensors_bytes(tensors, bytes(range(1, 256)) * (size // 255 + 1))[
        : 8 + len(json.dumps(tensors)) + size
    ]
    reader = v.ObjectReader(len(data), lambda s, e: data[s : e + 1])
    summary = v.validator_for(".safetensors").validate(reader).summary
    assert summary["fully_checked"] is False
    assert summary["payload_bytes"] == size
    assert 0 < summary["payload_checked_bytes"] < size
    assert summary["unchecked"][0]["code"] == "payload_partly_read"
    assert summary["unchecked"][0]["text"].startswith("numeric payload read in part")
    torch = (FIXTURES / "model" / "torch_state_dict.pt").read_bytes()
    summary = v.validator_for(".pt").validate(v.ObjectReader.from_bytes(torch)).summary
    assert {
        "code": "zip_crc_tensor_members",
        "text": "zip CRC of the tensor data members",
    } in summary["unchecked"]
    assert summary["fully_checked"] is False
