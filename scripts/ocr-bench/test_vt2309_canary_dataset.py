import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    "vt2309_canary_dataset", Path(__file__).with_name("vt2309_canary_dataset.py")
)
canary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(canary)


def crop_row(n, key, uses, data):
    return {
        "crop": f"vt2309-c{n:05d}:c{n:05d}",
        "key": key,
        "w": 10,
        "h": 5,
        "sha256": hashlib.sha256(data).hexdigest(),
        "uses": uses,
        "unit": 1,
    }


class Build(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.crops = self.dir / "crops"
        self.crops.mkdir()
        specs = [
            ("en-read/gate1915-v1/lines/sn82014248_1919-04-28_ed-1_seq-5_w1016.jpg",
             [["en-read/gate1915-v1/sn82014248_1919-04-28_ed-1_seq-5~1016", "line"]]),
            ("pl/tess-loc-v1/lines/sn83045462_1900-01-01_ed-1_seq-2_w1.jpg",
             [["pl/tess-loc-v1/sn83045462_1900-01-01_ed-1_seq-2~1", "line"]]),
            ("it/tess-loc-v1/words/sn84037025_1917-06-23_ed-1_seq-4_w1128.jpg",
             [["it/tess-loc-v1/sn84037025_1917-06-23_ed-1_seq-4~1128", "word"],
              ["it/tess-loc-v1/sn84037025_1917-06-23_ed-1_seq-4~1129", "word"]]),
            ("en-read/tess-loc-v1/words/77618337_1942-07-20_ed-1_seq-91_w53.jpg",
             [["en-read/tess-loc-v1/77618337_1942-07-20_ed-1_seq-91~53", "word"]]),
        ]
        self.rows = []
        for n, (key, uses) in enumerate(specs, 1):
            data = f"jpeg {n}".encode()
            name = hashlib.sha256(key.encode()).hexdigest()[:24] + ".jpg"
            (self.crops / name).write_bytes(data)
            self.rows.append(crop_row(n, key, uses, data))
        self.write_map()

    def tearDown(self):
        self.tmp.cleanup()

    def write_map(self):
        self.cropmap = self.dir / "cropmap.jsonl"
        self.cropmap.write_text("".join(json.dumps(r) + "\n" for r in self.rows))

    def read(self, out, name):
        return [json.loads(line) for line in (out / name).read_text().splitlines()]

    def test_writes_the_layout_benchmark_stage_reads_without_truth(self):
        out = self.dir / "out"
        n = canary.build(str(self.cropmap), str(self.crops), str(out), ["en-read", "it"], "vt2309-canary")
        self.assertEqual(n, 3)
        crops = self.read(out, "crops.jsonl")
        manifest = self.read(out, "manifest.jsonl")
        self.assertEqual([c["crop_id"] for c in crops], ["vt2309-c00001", "vt2309-c00003", "vt2309-c00004"])
        self.assertEqual([c["crop_id"] for c in manifest], [c["crop_id"] for c in crops])
        self.assertEqual([(c["group"], c["lang"]) for c in crops],
                         [("en-read", "eng"), ("it", "ita"), ("en-read", "eng")])
        for c in crops:
            self.assertIs(c["for_scoring"], True)
            self.assertNotIn("transcription", c)
            self.assertNotIn("transcriber", c)
            self.assertFalse(os.path.isabs(c["image"]))
        for c, m in zip(crops, manifest):
            data = (out / c["image"]).read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), m["crop_sha256"])
            self.assertEqual(m["source_license"], "NKC-1.0")
            self.assertEqual(m["source_attribution"], "Library of Congress, Chronicling America")
            self.assertEqual(m["source_dataset"], "vt2309-canary")
        self.assertEqual(manifest[0]["source_url"],
                         "https://chroniclingamerica.loc.gov/lccn/sn82014248/1919-04-28/ed-1/seq-5/")
        self.assertEqual(manifest[2]["source_url"],
                         "https://chroniclingamerica.loc.gov/lccn/77618337/1942-07-20/ed-1/seq-91/")
        self.assertEqual(len(manifest[1]["uses"]), 2)
        notice = (out / "LICENSES" / "NKC-1.0.txt").read_text()
        self.assertIn("http://rightsstatements.org/vocab/NKC/1.0/", notice)
        self.assertNotIn("publicdomain", notice)

    def test_refuses_a_changed_crop_unknown_prefix_mixed_ids_and_a_used_out_dir(self):
        out = self.dir / "out"
        with self.assertRaisesRegex(ValueError, "unknown language prefix"):
            canary.build(str(self.cropmap), str(self.crops), str(out), ["en"], "vt2309-canary")
        (out / "stale").parent.mkdir(exist_ok=True)
        (out / "stale").write_text("x")
        with self.assertRaisesRegex(ValueError, "not empty"):
            canary.build(str(self.cropmap), str(self.crops), str(out), ["it"], "vt2309-canary")
        self.rows[2]["sha256"] = "0" * 64
        self.write_map()
        with self.assertRaisesRegex(ValueError, "checksum"):
            canary.build(str(self.cropmap), str(self.crops), str(self.dir / "o2"), ["it"], "vt2309-canary")
        self.rows[2]["uses"].append(["en-read/x/y~1", "word"])
        self.write_map()
        with self.assertRaisesRegex(ValueError, "2 languages"):
            canary.build(str(self.cropmap), str(self.crops), str(self.dir / "o3"), ["it"], "vt2309-canary")

    def test_cli(self):
        out = self.dir / "cli"
        rc = canary.main(["--cropmap", str(self.cropmap), "--crops", str(self.crops),
                          "--out", str(out), "--prefix", "it"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.read(out, "crops.jsonl")), 1)
        self.assertEqual(canary.main(["--cropmap", str(self.cropmap), "--crops", str(self.crops),
                                      "--out", str(out), "--prefix", "it"]), 1)


if __name__ == "__main__":
    unittest.main()
