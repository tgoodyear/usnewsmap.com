"""Tests for extract_images.py (#2107) on a small synthetic tar: rows are matched to their parquet, and two different
parquet files that share a file name stop the run instead of being merged."""
import io
import json
import os
import sys
import tarfile
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import extract_images  # noqa: E402

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")


def parquet_bytes(images):
    b = io.BytesIO()
    pq.write_table(pa.table({"page_image": [{"bytes": i, "path": "p"} for i in images]}), b)
    return b.getvalue()


def tar_bytes(members):
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w") as tf:
        for name, data in members:
            if not isinstance(data, bytes):
                data = json.dumps(data).encode()
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return b.getvalue()


def run(tmp_path, monkeypatch, members, paths):
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(tar_bytes(members))))
    argv = ["--out-dir", str(tmp_path / "out"), "--tmp-dir", str(tmp_path / "tmp")]
    for p in paths:
        argv += ["--paths", p]
    return extract_images.main(argv)


def test_rows_come_from_their_own_parquet(tmp_path, monkeypatch):
    members = [
        ("a/paths.json", {"p1": "/data/layout-refs/x/data/train-0.parquet#row=1"}),
        ("b/paths.json", {"p2": "/data/layout-refs/x/data/train-0.parquet#row=0",
                          "p3": "/data/layout-refs/x/data/train-1.parquet#row=0"}),
        ("x/data/train-0.parquet", parquet_bytes([b"zero", b"one"])),
        ("x/data/train-1.parquet", parquet_bytes([b"other"])),
    ]
    assert run(tmp_path, monkeypatch, members, ["a/paths.json", "b/paths.json"]) == 0
    images = tmp_path / "out" / "images"
    assert {f.name: f.read_bytes() for f in images.iterdir()} == {
        "p1.img": b"one", "p2.img": b"zero", "p3.img": b"other"}
    local = json.loads((tmp_path / "out" / "b" / "paths.local.json").read_text())
    assert local == {"p2": str(images / "p2.img"), "p3": str(images / "p3.img")}


def test_two_maps_naming_the_same_parquet_name_stop_the_run(tmp_path, monkeypatch):
    members = [
        ("a/paths.json", {"p1": "/data/layout-refs/x/data/train-0.parquet#row=0"}),
        ("b/paths.json", {"p2": "/data/layout-refs/y/data/train-0.parquet#row=1"}),
        ("x/data/train-0.parquet", parquet_bytes([b"x0", b"x1"])),
    ]
    with pytest.raises(SystemExit) as e:
        run(tmp_path, monkeypatch, members, ["a/paths.json", "b/paths.json"])
    assert "two parquet files called train-0.parquet" in str(e.value)
    assert not list((tmp_path / "out" / "images").iterdir())


def test_same_parquet_name_twice_in_the_tar_stops_the_run(tmp_path, monkeypatch):
    members = [
        ("a/paths.json", {"p1": "/data/layout-refs/x/data/train-0.parquet#row=0"}),
        ("x/data/train-0.parquet", parquet_bytes([b"x0"])),
        ("y/data/train-0.parquet", parquet_bytes([b"y0"])),
    ]
    with pytest.raises(SystemExit) as e:
        run(tmp_path, monkeypatch, members, ["a/paths.json"])
    assert "in the tar twice" in str(e.value)
    assert (tmp_path / "out" / "images" / "p1.img").read_bytes() == b"x0"
