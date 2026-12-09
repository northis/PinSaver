"""
The few lines of scikit-image the face alignment uses, as one tiny module.

`insightface/utils/face_align.py` and `transform.py` import `skimage.transform` only for
`SimilarityTransform`: a 3x3 matrix built from scale, rotation and translation, composed by
addition. scikit-image is a large package for that, so the Dockerfile drops the import and
puts this file next to the library instead.

Run by the Dockerfile after the sources are copied:

    python tools/mini_skimage_transform.py <site-packages>/insightface
"""
from __future__ import annotations

import pathlib
import sys

MODULE = '''"""A SimilarityTransform without scikit-image: scale, rotation, translation."""

import numpy as np


class SimilarityTransform:
    def __init__(self, scale=1.0, rotation=0.0, translation=(0.0, 0.0)):
        self.scale = float(scale)
        self.rotation = float(rotation)
        self.translation = (float(translation[0]), float(translation[1]))
        self._src = None
        self._dst = None
        self.params = self._matrix()

    def _matrix(self):
        cos = np.cos(self.rotation) * self.scale
        sin = np.sin(self.rotation) * self.scale
        return np.array(
            [
                [cos, -sin, self.translation[0]],
                [sin, cos, self.translation[1]],
                [0.0, 0.0, 1.0],
            ]
        )

    def estimate(self, src, dst):
        """The best similarity fit of `src` points onto `dst`, as a 3x3 matrix."""
        src = np.asarray(src, dtype=np.float64)
        dst = np.asarray(dst, dtype=np.float64)
        src_mean = src.mean(axis=0)
        dst_mean = dst.mean(axis=0)
        src_centred = src - src_mean
        dst_centred = dst - dst_mean
        denominator = float((src_centred ** 2).sum())
        if denominator == 0.0:
            return False
        a = float((src_centred * dst_centred).sum()) / denominator
        b = float((src_centred[:, 0] * dst_centred[:, 1]
                   - src_centred[:, 1] * dst_centred[:, 0]).sum()) / denominator
        matrix = np.array([[a, -b], [b, a]])
        translation = dst_mean - matrix @ src_mean
        self._src, self._dst = src, dst
        self.params = np.array(
            [
                [a, -b, translation[0]],
                [b, a, translation[1]],
                [0.0, 0.0, 1.0],
            ]
        )
        return True

    def __add__(self, other):
        composed = SimilarityTransform()
        composed.params = self.params @ other.params
        return composed
'''


def install(package: pathlib.Path) -> pathlib.Path:
    """Write the module into the package and make the two files import it."""
    utils = package / "utils"
    module = utils / "local_transform.py"
    module.write_text(MODULE, encoding="utf-8")
    for name in ("face_align.py", "transform.py"):
        path = utils / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        text = text.replace(
            "from skimage import transform as trans",
            "from . import local_transform as trans",
        )
        path.write_text(text, encoding="utf-8")
    return module


if __name__ == "__main__":
    print("wrote", install(pathlib.Path(sys.argv[1])))
