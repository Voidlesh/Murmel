"""The int8 copy of the speech model: same layout as CTranslate2 writes, created once, never a half-written one."""
import struct
from pathlib import Path

import numpy as np
import pytest

from engine import config, modelcache


def write_model(path: Path, variables: list[tuple[str, np.ndarray]], version: int = 6) -> None:
    with open(path, "wb") as f:
        f.write(struct.pack("<I", version))
        modelcache._write_string(f, "WhisperSpec")
        f.write(struct.pack("<II", 3, len(variables)))
        for name, value in variables:
            modelcache._write_variable(f, name, value.shape, value.dtype.name, value.tobytes())
        f.write(struct.pack("<I", 1))
        modelcache._write_string(f, "decoder/projection/weight")
        modelcache._write_string(f, "decoder/embeddings/weight")


def read_model(path: Path) -> tuple[dict[str, np.ndarray], bytes]:
    with open(path, "rb") as f:
        assert modelcache._unpack(f, "<I") == 6
        assert modelcache._read_string(f) == "WhisperSpec"
        assert modelcache._unpack(f, "<I") == 3
        found = [modelcache._read_variable(f) for _ in range(modelcache._unpack(f, "<I"))]
        rest = f.read()
        values = {}
        for v in found:
            f.seek(v.offset)
            values[v.name] = np.frombuffer(f.read(v.size), v.type_name).reshape(v.shape)
    return values, rest


WEIGHT = np.array([[0.5, -1.0, 0.25], [0.0, 0.0, 0.0], [2.0, 4.0, -3.0]], dtype=np.float16)
MODEL = [
    ("encoder/layer_0/linear_0/weight", WEIGHT),
    ("encoder/layer_0/linear_0/bias", np.array([1.0, 2.0], dtype=np.float16)),
    ("encoder/conv1/weight", np.ones((2, 2, 3), dtype=np.float16)),
    ("encoder/position_encodings/encodings", np.ones((2, 2), dtype=np.float16)),
    ("decoder/alignment_layer", np.array(4, dtype=np.int16)),
]


@pytest.fixture
def original(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    folder = tmp_path / "original"
    folder.mkdir()
    write_model(folder / "model.bin", MODEL)
    (folder / "config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(modelcache, "_downloaded", lambda _name: folder)
    return folder


def test_only_the_matrices_become_int8_and_the_rest_stays_untouched(tmp_path):
    write_model(tmp_path / "in.bin", MODEL)

    assert modelcache.quantize(tmp_path / "in.bin", tmp_path / "out.bin")

    values, aliases = read_model(tmp_path / "out.bin")
    weights, scale = values["encoder/layer_0/linear_0/weight"], values["encoder/layer_0/linear_0/weight_scale"]
    assert weights.dtype == np.int8 and scale.dtype == np.float32
    assert weights.tolist() == [[64, -127, 32], [0, 0, 0], [64, 127, -95]]  # each row's largest value is 127
    assert np.allclose(weights / scale[:, None], WEIGHT, atol=0.02)
    for name, value in MODEL[1:]:
        assert values[name].dtype == value.dtype and np.array_equal(values[name], value)
    assert aliases.endswith(b"decoder/embeddings/weight\0")


def test_an_unknown_layout_or_a_model_without_float_weights_is_left_alone(tmp_path):
    write_model(tmp_path / "new.bin", MODEL, version=7)
    assert not modelcache.quantize(tmp_path / "new.bin", tmp_path / "out.bin")
    write_model(tmp_path / "int8.bin", [("a/weight", np.ones((2, 2), dtype=np.int8))])
    assert not modelcache.quantize(tmp_path / "int8.bin", tmp_path / "out.bin")
    assert not (tmp_path / "out.bin").exists()


def test_the_copy_is_created_once_and_then_reused(original, monkeypatch):
    copy = modelcache.prepared_model("large-v3-turbo")
    assert copy is not None and (copy / "config.json").exists()

    monkeypatch.setattr(modelcache, "_downloaded", lambda _name: pytest.fail("must not look for the original again"))
    assert modelcache.prepared_model("large-v3-turbo") == copy


def test_an_interrupted_conversion_leaves_no_copy_behind(original, monkeypatch):
    def fail(_source, target):
        target.write_bytes(b"half a model")
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(modelcache, "quantize", fail)
        assert modelcache.prepared_model("small") is None
    assert list((config.DATA_DIR / "models").iterdir()) == []
    assert modelcache.prepared_model("small") is not None  # the next start succeeds


def test_no_copy_when_the_disk_is_nearly_full(original, monkeypatch):
    monkeypatch.setattr(modelcache.shutil, "disk_usage", lambda _path: type("Usage", (), {"free": 10}))
    assert modelcache.prepared_model("small") is None


def test_a_damaged_copy_is_replaced_by_the_original_and_removed(original, monkeypatch):
    from engine import stt

    copy = modelcache.prepared_model("small")
    opened = []

    def fake_model(path, **_kwargs):
        opened.append(path)
        if path == str(copy):
            raise RuntimeError("model.bin is damaged")
        return "original model"

    monkeypatch.setattr(stt, "FittedWhisper", fake_model)
    assert stt.Transcriber._open("small", "cpu", "int8") == "original model"
    assert opened == [str(copy), "small"]
    assert not copy.exists()


def test_the_copy_stays_when_the_original_does_not_load_either(original, monkeypatch):
    from engine import stt

    copy = modelcache.prepared_model("small")

    def no_gpu(_path, **_kwargs):
        raise RuntimeError("CUDA out of memory")

    monkeypatch.setattr(stt, "FittedWhisper", no_gpu)
    with pytest.raises(RuntimeError, match="out of memory"):
        stt.Transcriber._open("small", "cuda", "int8_float32")
    assert copy.exists()
