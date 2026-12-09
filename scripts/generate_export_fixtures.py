#!/usr/bin/env python3
"""Generate genuine model and data files with the real libraries, for the
export validator tests.

Each generator writes files into a folder: model files under ``model/`` (must
be accepted for export) and data files under ``data/`` (must be refused).
Generators whose library is not installed are skipped.

    python scripts/generate_export_fixtures.py OUT_DIR [--small]

``--small`` writes only files of at most 64 KiB; that set is committed under
research_environment_api/tests/fixtures/export_files/. The unit tests also call
the generators directly when the libraries are installed.
"""

import argparse
import os
import pickle
import sys

SMALL = 64 * 1024


def _skipped(name, error):
    """A file an optional library or conversion did not produce. Printed so a
    missing file is visible in the output of a run."""
    print(f"skipped {name}: {type(error).__name__}: {error}", file=sys.stderr)


def _out(root, kind, name):
    folder = os.path.join(root, kind)
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, name)


def torch_files(root):
    import numpy as np
    import torch
    import torch.nn as nn

    class Small(nn.Module):
        def __init__(self):
            super().__init__()
            self.fc1 = nn.Linear(8, 16)
            self.fc2 = nn.Linear(16, 2)

        def forward(self, x):
            return self.fc2(torch.relu(self.fc1(x)))

    torch.manual_seed(0)
    m = Small()
    torch.save(m.state_dict(), _out(root, "model", "torch_state_dict.pt"))
    torch.save(m.state_dict(), _out(root, "model", "torch_state_dict.pth"))
    # A whole module is saved by reference to its class, so this one is built
    # from the library's own classes.
    torch.save(
        nn.Sequential(nn.Linear(8, 16), nn.ReLU(), nn.Linear(16, 2)),
        _out(root, "model", "torch_full_module.pt"),
    )
    torch.save(
        {
            "epoch": 1,
            "model": m.state_dict(),
            "opt": torch.optim.Adam(m.parameters()).state_dict(),
        },
        _out(root, "model", "torch_checkpoint.pt"),
    )
    torch.save(
        m.state_dict(),
        _out(root, "model", "torch_legacy.pt"),
        _use_new_zipfile_serialization=False,
    )
    torch.save(
        m.state_dict(), _out(root, "model", "torch_protocol4.pt"), pickle_protocol=4
    )
    torch.jit.script(m).save(_out(root, "model", "torch_scripted.pt"))
    torch.jit.trace(m, torch.randn(1, 8)).save(_out(root, "model", "torch_traced.pt"))
    torch.jit.save(
        torch.jit.script(m),
        _out(root, "model", "torch_scripted_extra.pt"),
        _extra_files={"meta.txt": "trained for testing"},
    )
    torch.save(torch.randn(10, 10), _out(root, "model", "torch_tensor_only.pt"))
    torch.save(
        {f"layer{i}.weight": torch.randn(2, 2) for i in range(300)},
        _out(root, "model", "torch_many_tensors.pt"),
    )
    # A table turned into a tensor keeps NumPy's 64-bit type.
    table = torch.from_numpy(np.random.rand(2000, 3))
    torch.save(table, _out(root, "data", "torch_tensor_of_rows.pt"))


def safetensors_files(root):
    import numpy as np
    from safetensors.numpy import save_file

    save_file(
        {"w": np.random.rand(8, 8).astype(np.float32), "b": np.zeros(8, np.float32)},
        _out(root, "model", "st_numpy.safetensors"),
        metadata={"format": "np"},
    )
    try:
        import torch
        from safetensors.torch import save_file as save_torch

        for name, dtype in [
            ("bf16", torch.bfloat16),
            ("f8_e4m3fn", getattr(torch, "float8_e4m3fn", None)),
            ("f8_e4m3fnuz", getattr(torch, "float8_e4m3fnuz", None)),
            ("f8_e5m2fnuz", getattr(torch, "float8_e5m2fnuz", None)),
            ("complex64", torch.complex64),
            ("uint16", getattr(torch, "uint16", None)),
        ]:
            if dtype is None:
                continue
            save_torch(
                {"w": torch.zeros(4, 4, dtype=dtype)},
                _out(root, "model", f"st_{name}.safetensors"),
            )
        if hasattr(torch, "float4_e2m1fn_x2"):
            t = torch.zeros(4, 8, dtype=torch.uint8).view(torch.float4_e2m1fn_x2)
            save_torch({"w": t}, _out(root, "model", "st_f4.safetensors"))
    except ImportError:
        pass


def sklearn_files(root):
    import joblib
    import numpy as np
    from sklearn.datasets import load_iris
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    X, y = load_iris(return_X_y=True)
    lr = LogisticRegression(max_iter=300).fit(X, y)
    rf = RandomForestClassifier(n_estimators=3, max_depth=3, random_state=0).fit(X, y)
    pipe = make_pipeline(StandardScaler(), LogisticRegression(max_iter=300)).fit(X, y)
    for protocol in (2, 5):
        with open(_out(root, "model", f"skl_lr_p{protocol}.pkl"), "wb") as f:
            pickle.dump(lr, f, protocol=protocol)
    with open(_out(root, "model", "skl_rf.pkl"), "wb") as f:
        pickle.dump(rf, f)
    with open(_out(root, "model", "skl_pipe.pkl"), "wb") as f:
        pickle.dump(pipe, f)
    joblib.dump(rf, _out(root, "model", "jl_rf.joblib"))
    joblib.dump(pipe, _out(root, "model", "jl_pipe.joblib"))
    for method in ("zlib", "gzip", "bz2", "xz", "lzma"):
        joblib.dump(
            rf, _out(root, "model", f"jl_rf_{method}.joblib"), compress=(method, 3)
        )
    try:
        import lz4  # noqa: F401

        joblib.dump(rf, _out(root, "model", "jl_rf_lz4.joblib"), compress=("lz4", 3))
    except ImportError:
        pass
    with open(_out(root, "data", "arr.pkl"), "wb") as f:
        pickle.dump(np.random.rand(50, 4), f)
    joblib.dump(np.random.rand(50, 4), _out(root, "data", "arr.joblib"))
    with open(_out(root, "data", "bunch.pkl"), "wb") as f:
        pickle.dump(load_iris(), f)
    try:
        import pandas as pd

        df = pd.DataFrame({"id": range(200), "age": np.random.randint(20, 90, 200)})
        with open(_out(root, "data", "df.pkl"), "wb") as f:
            pickle.dump(df, f)
        joblib.dump(df, _out(root, "data", "df.joblib"))
        joblib.dump(df, _out(root, "data", "df_zlib.joblib"), compress=3)
        with open(_out(root, "data", "model_plus_df.pkl"), "wb") as f:
            pickle.dump({"model": lr, "train": df}, f)
        joblib.dump(
            {"model": lr, "train": df}, _out(root, "data", "model_plus_df.joblib")
        )
    except ImportError:
        pass


def boosting_files(root):
    import joblib
    from sklearn.datasets import load_iris

    X, y = load_iris(return_X_y=True)
    try:
        import lightgbm as lgb

        lg = lgb.LGBMClassifier(n_estimators=3, num_leaves=4, verbose=-1).fit(X, y)
        with open(_out(root, "model", "lgb.pkl"), "wb") as f:
            pickle.dump(lg, f)
        joblib.dump(lg, _out(root, "model", "lgb.joblib"))
    except ImportError:
        pass
    try:
        import xgboost as xgb

        xg = xgb.XGBClassifier(n_estimators=3, max_depth=2).fit(X, y)
        with open(_out(root, "model", "xgb.pkl"), "wb") as f:
            pickle.dump(xg, f)
        joblib.dump(xg, _out(root, "model", "xgb.joblib"))
    except ImportError:
        pass


def onnx_files(root):
    import numpy as np
    import onnx
    from onnx import TensorProto, helper, numpy_helper

    w = numpy_helper.from_array(np.random.rand(4, 3).astype(np.float32), "w")
    graph = helper.make_graph(
        [helper.make_node("MatMul", ["x", "w"], ["y"])],
        "g",
        [helper.make_tensor_value_info("x", TensorProto.FLOAT, [1, 4])],
        [helper.make_tensor_value_info("y", TensorProto.FLOAT, [1, 3])],
        [w],
    )
    onnx.save(helper.make_model(graph), _out(root, "model", "onnx_helper.onnx"))
    try:
        import torch

        class Tiny(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.fc = torch.nn.Linear(4, 2)

            def forward(self, x):
                return self.fc(x)

        torch.onnx.export(
            Tiny(),
            torch.randn(1, 4),
            _out(root, "model", "onnx_torch_legacy.onnx"),
            dynamo=False,
        )
        try:
            torch.onnx.export(
                Tiny(),
                (torch.randn(1, 4),),
                _out(root, "model", "onnx_torch_dynamo.onnx"),
                dynamo=True,
                external_data=False,
            )
        except Exception as error:
            # Optional: the dynamo exporter needs onnxscript and does not
            # support every build. Say so instead of leaving the file out
            # silently.
            _skipped("onnx_torch_dynamo.onnx", error)
    except ImportError:
        pass
    try:
        from skl2onnx import to_onnx
        from sklearn.datasets import load_iris
        from sklearn.linear_model import LogisticRegression

        X, y = load_iris(return_X_y=True)
        model = to_onnx(
            LogisticRegression(max_iter=300).fit(X, y), X[:1].astype(np.float32)
        )
        with open(_out(root, "model", "onnx_skl_lr.onnx"), "wb") as f:
            f.write(model.SerializeToString())
    except ImportError:
        pass


def keras_files(root):
    os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
    import keras
    import numpy as np

    m = keras.Sequential(
        [keras.Input((4,)), keras.layers.Dense(3), keras.layers.Dense(2)]
    )
    m.compile(loss="mse")
    m.save(_out(root, "model", "k3_model.keras"))
    m.save(_out(root, "model", "k3_model_legacy.h5"))
    m.save_weights(_out(root, "model", "k3.weights.h5"))
    tv = keras.layers.TextVectorization(max_tokens=20)
    tv.adapt(np.array(["the quick brown fox", "jumps over the lazy dog"]))
    t = keras.Sequential([keras.Input((1,), dtype="string"), tv])
    t.save(_out(root, "model", "k3_textvec.keras"))
    try:
        import tensorflow as tf

        converter = tf.lite.TFLiteConverter.from_keras_model(m)
        with open(_out(root, "model", "tfl_small.tflite"), "wb") as f:
            f.write(converter.convert())
    except Exception as error:
        # Optional: the conversion needs TensorFlow and fails on some
        # versions. Say so instead of leaving the file out silently.
        _skipped("tfl_small.tflite", error)
    try:
        import h5py

        with h5py.File(_out(root, "data", "h5_dataset.h5"), "w") as f:
            f.create_dataset("rows", data=np.random.rand(100, 4))
    except ImportError:
        pass


def gguf_files(root):
    import gguf
    import numpy as np

    path = _out(root, "model", "gguf_f32.gguf")
    writer = gguf.GGUFWriter(path, "llama")
    writer.add_block_count(1)
    writer.add_tensor("w", np.random.rand(4, 32).astype(np.float32))
    writer.add_tensor("h", np.random.rand(32).astype(np.float16))
    writer.write_header_to_file()
    writer.write_kv_data_to_file()
    writer.write_tensors_to_file()
    writer.close()


GENERATORS = (
    torch_files,
    safetensors_files,
    sklearn_files,
    boosting_files,
    onnx_files,
    keras_files,
    gguf_files,
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out")
    parser.add_argument("--small", action="store_true")
    args = parser.parse_args(argv)
    for generator in GENERATORS:
        try:
            generator(args.out)
            print(f"{generator.__name__}: ok", file=sys.stderr)
        except ImportError as error:
            print(
                f"{generator.__name__}: skipped ({error.name} not installed)",
                file=sys.stderr,
            )
    if args.small:
        for kind in ("model", "data"):
            folder = os.path.join(args.out, kind)
            for name in os.listdir(folder) if os.path.isdir(folder) else ():
                if os.path.getsize(os.path.join(folder, name)) > SMALL:
                    os.remove(os.path.join(folder, name))


if __name__ == "__main__":
    main()
