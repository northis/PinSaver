"""
Drop the one thing in InsightFace that needs the `onnx` package to load a model.

`landmark.py`, `attribute.py` and `arcface_onnx.py` each read their own `.onnx` through
`onnx.load` only to guess the model's task from the first graph nodes. The detector already
says which tasks it wants (`allowed_modules`), so the guess is dead weight - and it is what
makes the library import `onnx` at all. Run by the Dockerfile after the sources are copied:

    python tools/strip_onnx_graph.py <site-packages>/insightface
"""
from __future__ import annotations

import pathlib
import re
import sys

MODULES = ("landmark.py", "attribute.py", "arcface_onnx.py")


def strip(package: pathlib.Path) -> None:
    for name in MODULES:
        path = package / "model_zoo" / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        text = re.sub(
            r"(?m)^( *)model = onnx\.load\(self\.model_file\)\n *graph = model\.graph\n",
            r"\1graph = None\n",
            text,
        )
        text = re.sub(
            r"(?ms)^( *)for nid, node in enumerate\(graph\.node\[:8\]\):\n(?: *[^\n]*\n)+?(?=\1\S)",
            r"\1for nid, node in enumerate([]):\n\1    pass\n",
            text,
        )
        path.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    strip(pathlib.Path(sys.argv[1]))
