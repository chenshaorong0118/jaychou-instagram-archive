import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import douyin_daily as daily


class DailyExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "index/metadata").mkdir(parents=True)
        self.day = date(2026, 11, 29)

    def fixture(self, pk, time, kind="image", data=b"test", filename=None):
        filename = filename or ("01-video.mp4" if kind == "video" else "01-image.jpg")
        item = {
            "pk": pk, "item_type": "story", "published_at_taipei": f"2026-11-29T{time}+08:00",
            "repository": "owner/media", "media_commit": "a" * 40,
            "path": f"stories/2026/11/29/20261129T{time.replace(':', '')}+0800_{pk}",
            "media_count": 1,
        }
        asset = {"type": kind, "filename": filename, "bytes": len(data),
                 "sha256": hashlib.sha256(data).hexdigest()}
        if kind == "video":
            asset["duration_ms"] = 1000
        metadata = dict(item, schema_version=2, media=[{"index": 1, "kind": kind, "assets": [
            asset, {"type": "thumbnail", "filename": "01-thumbnail.webp"}]}])
        path = self.root / "media" / item["path"] / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return item, metadata

    def write_index(self, pairs):
        (self.root / "index/items.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row, _ in pairs), encoding="utf-8")
        (self.root / "index/metadata/2026-11.json").write_text(
            json.dumps({"schema_version": 2, "year_month": "2026-11",
                        "items": {row["pk"]: metadata for row, metadata in pairs}}),
            encoding="utf-8")

    def test_sort_filter_and_primary_assets(self):
        first = self.fixture("1", "00:01:00")
        second = self.fixture("2", "23:59:00", "video")
        post = (dict(first[0], pk="3", item_type="post"), first[1])
        self.write_index([second, post, first])
        plan = daily.load_plan(self.root, self.day)
        self.assertEqual(plan["story_count"], 2)
        self.assertEqual([s["pk"] for s in plan["segments"]], ["1", "2"])
        self.assertTrue(plan["segments"][0]["media"]["path"].endswith("01-image.jpg"))
        self.assertEqual(plan["segments"][0]["duration_ms"], 4000)
        self.assertEqual(daily.load_plan(self.root, date(2026, 11, 28))["segments"], [])

    def test_duplicate_fails(self):
        pair = self.fixture("1", "00:01:00")
        self.write_index([pair, pair])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            daily.load_plan(self.root, self.day)

    def test_bad_hash_fails(self):
        pair = self.fixture("1", "00:01:00")
        self.write_index([pair])
        ref = daily.load_plan(self.root, self.day)["segments"][0]["media"]
        (self.root / "media" / ref["path"]).write_bytes(b"oops")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            daily.fetch(ref, self.root / "download.jpg", self.root / "media")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_mixed_media_render_and_idempotency(self):
        image = self.root / "test.jpg"
        video = self.root / "test.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "color=red:s=160x240", "-frames:v", "1", "-threads", "1", str(image)], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "color=blue:s=180x320:r=24", "-f", "lavfi", "-i",
                        "sine=frequency=440:sample_rate=44100", "-t", "1",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(video)], check=True)
        self.write_index([self.fixture("1", "01:00:00", data=image.read_bytes()),
                          self.fixture("2", "02:00:00", "video", video.read_bytes())])
        plan = daily.load_plan(self.root, self.day, still_seconds=1)
        output = self.root / "output"
        result = daily.render(plan, output, self.root / "media")
        self.assertTrue((result / "cover.jpg").is_file())
        manifest = json.loads((result / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "awaiting_review")
        self.assertAlmostEqual(manifest["duration_seconds"], 2, delta=0.3)
        self.assertEqual(daily.render(plan, output, self.root / "media"), result)
        with self.assertRaisesRegex(ValueError, "Existing date differs"):
            daily.render(dict(plan, mute=True), output, self.root / "media")


if __name__ == "__main__":
    unittest.main()
