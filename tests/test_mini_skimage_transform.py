"""A test for the transform the image substitutes for scikit-image's class."""
import importlib.util
import sys
from pathlib import Path

import numpy as np

TOOL = Path(__file__).resolve().parent.parent / "tools" / "mini_skimage_transform.py"


def load():
    spec = importlib.util.spec_from_file_location("mini_skimage_transform", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    namespace: dict = {}
    exec(module.MODULE, namespace)
    return module, namespace["SimilarityTransform"]


def test_estimate_maps_points_onto_their_own_similarity() -> None:
    """A known scale, rotation and shift comes back, and the points land on the target."""
    _, Similarity = load()
    truth = Similarity(scale=1.4, rotation=0.2, translation=(30, -12)).params
    src = np.array([[38.2, 51.7], [73.5, 51.5], [56.0, 71.7], [41.5, 92.4], [70.7, 92.2]])
    dst = (truth[:2, :2] @ src.T).T + truth[:2, 2]

    fit = Similarity()
    fit.estimate(src, dst)

    assert np.allclose(fit.params, truth)
    mapped = (fit.params[:2, :2] @ src.T).T + fit.params[:2, 2]
    assert np.allclose(mapped, dst)


def test_composition_is_a_matrix_product() -> None:
    _, Similarity = load()
    composed = Similarity(scale=2.0) + Similarity(translation=(-5, 7)) + Similarity(rotation=0.3)
    manual = (Similarity(scale=2.0).params
              @ Similarity(translation=(-5, 7)).params
              @ Similarity(rotation=0.3).params)
    assert np.allclose(composed.params, manual)


def test_install_replaces_the_skimage_import(tmp_path: Path) -> None:
    """The library's two files import the local module instead of scikit-image."""
    module, _ = load()
    utils = tmp_path / "insightface" / "utils"
    utils.mkdir(parents=True)
    for name in ("face_align.py", "transform.py"):
        (utils / name).write_text("from skimage import transform as trans\n", encoding="utf-8")

    module.install(tmp_path / "insightface")

    assert (utils / "local_transform.py").is_file()
    for name in ("face_align.py", "transform.py"):
        text = (utils / name).read_text(encoding="utf-8")
        assert "skimage" not in text
        assert "local_transform as trans" in text
