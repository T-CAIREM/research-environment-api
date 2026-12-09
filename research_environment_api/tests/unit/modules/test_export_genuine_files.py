"""Export validators against genuine files written by the real libraries.

Tier 1: the committed fixtures in tests/fixtures/export_files (model files
must be accepted, data files refused), written by PyTorch, safetensors, GGUF,
ONNX (torch, skl2onnx, onnx.helper), Keras/TensorFlow, TFLite, scikit-learn,
joblib (every compression), LightGBM, pandas and h5py.

Tier 2: scripts/generate_export_fixtures.py writes a wider set with whatever
libraries are installed; each generator is skipped when its library is
absent."""

import importlib.util
import os
import pathlib
import struct

import pytest

from research_environment_api.modules.sharing_management import (
    export_runner,
    export_validators as v,
)
from research_environment_api.modules.sharing_management.exceptions import (
    ContentRefusedError,
    SharingError,
    SignatureMismatchError,
)

FIXTURES = pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "export_files"
SCRIPT = (
    pathlib.Path(__file__).resolve().parents[4]
    / "scripts"
    / "generate_export_fixtures.py"
)


def files(kind):
    folder = FIXTURES / kind
    return sorted(p for p in folder.iterdir() if v.validator_for(p.suffix))


def counted_reader(data):
    calls = {"reads": 0}

    def read_range(start, end):
        calls["reads"] += 1
        return data[start : end + 1]

    return v.ObjectReader(len(data), read_range), calls


@pytest.mark.parametrize("path", files("model"), ids=lambda p: p.name)
def test_genuine_model_files_are_accepted(path):
    data = path.read_bytes()
    reader, calls = counted_reader(data)
    result = v.validator_for(path.suffix).validate(reader, v.Limits())
    assert result.content_check == v.ContentCheck.PASSED
    assert calls["reads"] <= 100


@pytest.mark.parametrize("path", files("data"), ids=lambda p: p.name)
def test_genuine_data_files_are_refused(path):
    data = path.read_bytes()
    with pytest.raises((ContentRefusedError, SignatureMismatchError)):
        v.validator_for(path.suffix).validate(
            v.ObjectReader.from_bytes(data), v.Limits()
        )


def test_torch_fixtures_use_zip64_end_records():
    """PyTorch writes zip64 end records even for small archives."""
    data = (FIXTURES / "model" / "torch_state_dict.pt").read_bytes()
    assert data[-98:-94] == b"PK\x06\x06" and data[-42:-38] == b"PK\x06\x07"
    assert (
        struct.unpack("<H", data[-12:-10])[0] != 0xFFFF
    )  # classic fields not saturated


def test_torch_padding_and_alignment():
    """Storage alignment of 4096 bytes is written as "Z" padding in the local
    extra field; it is accepted only while it is padding."""
    path = FIXTURES / "model" / "torch_align4096.pt"
    data = bytearray(path.read_bytes())
    assert v.validator_for(".pt").validate(v.ObjectReader.from_bytes(bytes(data)))
    at = data.find(b"ZZZZZZZZ")
    data[at : at + 64] = b"id,age\n" * 9 + b"x"
    with pytest.raises(SignatureMismatchError) as info:
        v.validator_for(".pt").validate(v.ObjectReader.from_bytes(bytes(data)))
    assert info.value.extra["detail"] == "zip padding holds data"


@pytest.mark.parametrize(
    "name",
    ["torch_traced.pt", "lgb.joblib", "jl_rf_lz4.joblib", "onnx_torch_dynamo.onnx"],
)
def test_isolated_run_matches(name):
    data = (FIXTURES / "model" / name).read_bytes()
    result = export_runner.run_validator(
        os.path.splitext(name)[1],
        len(data),
        lambda s, e: data[s : e + 1],
        v.Limits(),
        768 * 1024**2,
        60,
    )
    assert result.content_check == v.ContentCheck.PASSED


def test_isolated_run_keeps_the_reason():
    data = (FIXTURES / "data" / "model_plus_df.joblib").read_bytes()
    with pytest.raises(SharingError) as refusal:
        export_runner.run_validator(
            ".joblib",
            len(data),
            lambda s, e: data[s : e + 1],
            v.Limits(),
            768 * 1024**2,
            60,
        )
    assert refusal.value.extra["reason"] == "keeps_training_data"


# --------------------------------------------------------------------------
# Tier 2: generated with the libraries that are installed
# --------------------------------------------------------------------------


def _generators():
    spec = importlib.util.spec_from_file_location("generate_export_fixtures", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The files a generator writes with its own library alone, which the script
# does not wrap in a handler. Asserting them keeps this job from passing on a
# generator that wrote nothing: the script turns a failed export or conversion
# of an optional file into a skip, and without this the test would simply
# validate the empty folder. Files that need a second, optional library
# (the boosting models, the TFLite and dynamo-exported ones) cannot be
# required here, so a generator that writes only those has no minimum.
REQUIRED_FILES = {
    "torch_files": ("model/torch_state_dict.pt", "model/torch_scripted.pt"),
    "safetensors_files": ("model/st_numpy.safetensors",),
    "sklearn_files": ("model/skl_lr_p2.pkl", "model/jl_rf.joblib", "data/arr.pkl"),
    "boosting_files": (),
    "onnx_files": ("model/onnx_helper.onnx",),
    "keras_files": ("model/k3_model.keras", "model/k3.weights.h5"),
    "gguf_files": ("model/gguf_f32.gguf",),
}


@pytest.mark.parametrize("generator", sorted(REQUIRED_FILES))
def test_generated_files(generator, tmp_path):
    module = _generators()
    try:
        getattr(module, generator)(str(tmp_path))
    except ImportError as error:
        pytest.skip(f"{error.name} not installed")
    written = []
    for kind in ("model", "data"):
        folder = tmp_path / kind
        for path in sorted(folder.iterdir()) if folder.exists() else ():
            validator = v.validator_for(path.suffix)
            if validator is None:
                continue
            written.append(f"{kind}/{path.name}")
            reader = v.ObjectReader.from_bytes(path.read_bytes())
            if kind == "model":
                assert validator.validate(reader, v.Limits()), path.name
            else:
                with pytest.raises(SharingError) as refusal:
                    validator.validate(reader, v.Limits())
                # Refused as a finding about the file, by its code.
                assert refusal.value.code in (
                    "content_refused",
                    "signature_mismatch",
                    "format_not_allowed",
                ), (path.name, refusal.value.code)
    # Names the job's log would otherwise not show.
    print(f"{generator} wrote: {', '.join(written) or '(nothing)'}")
    missing = [name for name in REQUIRED_FILES[generator] if name not in written]
    assert not missing, missing
