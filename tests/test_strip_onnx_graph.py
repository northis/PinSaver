"""A test for the helper the image uses: the graph read must go, the file stay importable."""
from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(SRC))

import strip_onnx_graph  # noqa: E402


def test_strip_removes_the_onnx_graph_read(tmp_path: Path) -> None:
    """`onnx.load` is what forces onnx into the import; the task guess it feeds is not used."""
    package = tmp_path / "insightface"
    zoo = package / "model_zoo"
    zoo.mkdir(parents=True)
    (zoo / "landmark.py").write_text(
        "class Landmark:\n"
        "    def __init__(self, model_file=None, session=None):\n"
        "        find_sub = False\n"
        "        model = onnx.load(self.model_file)\n"
        "        graph = model.graph\n"
        "        for nid, node in enumerate(graph.node[:8]):\n"
        "            #print(nid, node.name)\n"
        "            if node.name.startswith('Sub'):\n"
        "                find_sub = True\n"
        "        if find_sub:\n"
        "            input_mean = 0.0\n"
        "        else:\n"
        "            input_mean = 127.5\n"
        "        self.input_mean = input_mean\n",
        encoding="utf-8",
    )

    strip_onnx_graph.strip(package)

    text = (zoo / "landmark.py").read_text(encoding="utf-8")
    assert "onnx.load" not in text
    assert "graph.node" not in text
    assert "if find_sub:" in text
    assert "self.input_mean = input_mean" in text
    compile(text, "landmark.py", "exec")


def test_strip_leaves_a_package_without_those_files_alone(tmp_path: Path) -> None:
    (tmp_path / "insightface" / "model_zoo").mkdir(parents=True)
    strip_onnx_graph.strip(tmp_path / "insightface")
