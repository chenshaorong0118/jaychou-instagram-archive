#!/usr/bin/env python3
"""Build one local, reviewable Douyin video per completed UTC+8 Story day."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import subprocess
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
TZ = timezone(timedelta(hours=8))
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^[0-9a-f]{64}$")
STORY_PATH = re.compile(r"^stories/\d{4}/\d{2}/\d{2}/\d{8}T\d{6}\+0800_[A-Za-z0-9_-]+$")
FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]+$")
FPS = 30
WIDTH, HEIGHT = 1080, 1920


def require(ok, message):
    if not ok:
        raise ValueError(message)


def asset_ref(item, asset):
    filename = asset["filename"]
    require(REPO.fullmatch(item["repository"]), "Invalid media repository")
    require(SHA.fullmatch(item["media_commit"]), "Invalid media commit")
    require(STORY_PATH.fullmatch(item["path"]), "Invalid Story path")
    require(FILENAME.fullmatch(filename), "Invalid asset filename")
    require(DIGEST.fullmatch(asset["sha256"]), "Invalid asset checksum")
    require(type(asset["bytes"]) is int and asset["bytes"] > 0, "Invalid asset length")
    return {
        "repository": item["repository"], "commit": item["media_commit"],
        "path": item["path"] + "/" + filename,
        "sha256": asset["sha256"], "bytes": asset["bytes"],
    }


def one_asset(position, kind):
    matches = [a for a in position["assets"] if a["type"] == kind]
    require(len(matches) == 1, f"Expected one {kind} asset")
    return matches[0]


def load_plan(root, day, still_seconds=4, mute=False):
    rows = []
    ids = set()
    for line in (root / "index/items.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row["item_type"] != "story":
            continue
        published = datetime.fromisoformat(row["published_at_taipei"])
        require(published.utcoffset() == timedelta(hours=8), "Unexpected archive timezone")
        if published.date() != day:
            continue
        require(row["pk"] not in ids, "Duplicate Story PK")
        ids.add(row["pk"])
        rows.append(row)
    rows.sort(key=lambda row: (row["published_at_taipei"], row["pk"]))
    plan = {
        "schema_version": 1, "date": day.isoformat(), "timezone": "UTC+08:00",
        "still_seconds": still_seconds, "mute": mute, "story_count": len(rows),
        "segments": [],
    }
    if not rows:
        return plan
    shard = json.loads((root / "index/metadata" / f"{day:%Y-%m}.json").read_text(encoding="utf-8"))
    require(shard["schema_version"] == 2, "Unsupported metadata schema")
    require(shard["year_month"] == f"{day:%Y-%m}", "Metadata month mismatch")
    for row in rows:
        item = shard["items"][row["pk"]]
        for key in ("pk", "item_type", "published_at_taipei", "repository", "media_commit", "path"):
            require(item[key] == row[key], f"Index/metadata mismatch: {row['pk']} {key}")
        require(item["schema_version"] == 2, "Unsupported item schema")
        require(len(item["media"]) == row["media_count"] > 0, "Media count mismatch")
        for index, position in enumerate(item["media"], 1):
            require(position["index"] == index, "Invalid media order")
            kind = position["kind"]
            require(kind in ("image", "video", "image_with_audio"), f"Unsupported kind: {kind}")
            asset = one_asset(position, "video" if kind == "video" else "image")
            segment = {
                "pk": row["pk"], "published_at": row["published_at_taipei"],
                "index": index, "kind": kind, "media": asset_ref(item, asset),
                "duration_ms": asset.get("duration_ms") if kind == "video" else still_seconds * 1000,
            }
            if kind == "image_with_audio":
                audio = one_asset(position, "audio")
                segment["audio"] = asset_ref(item, audio)
                segment["duration_ms"] = audio.get("duration_ms")
            plan["segments"].append(segment)
    return plan


def sha256(path):
    with path.open("rb") as handle:
        digest = hashlib.sha256()
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch(ref, dest, local_root=None):
    # Only pinned, indexed primary assets; no thumbnails or mutable branch URLs.
    if local_root is not None:
        source = local_root / ref["path"]
        require(source.is_file(), f"Missing local media: {ref['path']}")
        require(source.stat().st_size == ref["bytes"], "Local asset size mismatch")
        shutil.copyfile(source, dest)
    else:
        url = ("https://raw.githubusercontent.com/" + ref["repository"] + "/"
               + ref["commit"] + "/" + quote(ref["path"], safe="/"))
        with urlopen(url, timeout=60) as response, dest.open("wb") as output:
            remaining = ref["bytes"]
            while remaining:
                chunk = response.read(min(remaining, 1024 * 1024))
                require(chunk, "Truncated media download")
                output.write(chunk)
                remaining -= len(chunk)
            require(not response.read(1), "Media download exceeds indexed size")
    require(dest.stat().st_size == ref["bytes"], "Asset size mismatch")
    require(sha256(dest) == ref["sha256"], "Asset SHA-256 mismatch")
    return dest


def run(args):
    subprocess.run(args, check=True)


def probe(path, ffprobe):
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    )
    return json.loads(result.stdout)


def stream_duration(info, kind):
    stream = next((s for s in info["streams"] if s["codec_type"] == kind), None)
    require(stream is not None, f"No {kind} stream")
    for value in (stream.get("duration"), info.get("format", {}).get("duration")):
        try:
            seconds = float(value)
            if math.isfinite(seconds) and seconds > 0:
                return seconds
        except (ValueError, TypeError):
            pass
    raise ValueError(f"Missing {kind} duration")


def encode_segment(segment, source, audio, target, plan, ffmpeg, ffprobe):
    kind = segment["kind"]
    is_video = kind == "video"
    source_info = probe(source, ffprobe)
    require(any(s["codec_type"] == "video" for s in source_info["streams"]), "No visual stream")
    if is_video:
        seconds = stream_duration(source_info, "video")
    elif audio is not None:
        seconds = stream_duration(probe(audio, ffprobe), "audio")
    else:
        seconds = plan["still_seconds"]
    duration = math.ceil(seconds * FPS) / FPS
    args = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    if not is_video:
        args += ["-loop", "1", "-framerate", str(FPS)]
    args += ["-i", str(source)]
    has_audio = any(s["codec_type"] == "audio" for s in source_info["streams"])
    if audio is not None and not plan["mute"]:
        args += ["-i", str(audio)]
        audio_map = "1:a:0"
    elif is_video and has_audio and not plan["mute"]:
        audio_map = "0:a:0"
    else:
        args += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        audio_map = "1:a:0"
    vf = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease:"
          "force_divisible_by=2,"
          f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=black,"
          f"setsar=1,fps={FPS},tpad=stop_mode=clone:stop_duration=0.1,format=yuv420p")
    run(args + [
        "-map", "0:v:0", "-map", audio_map, "-vf", vf,
        "-af", "aresample=48000,apad", "-t", f"{duration:.6f}",
        "-c:v", "libx264", "-preset", "fast", "-crf", "19",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
        "-ar", "48000", "-ac", "2", "-movflags", "+faststart",
        "-map_metadata", "-1", "-map_chapters", "-1", str(target),
    ])
    return duration


def render(plan, output_dir, local_root=None, ffmpeg="ffmpeg", ffprobe="ffprobe"):
    if not plan["segments"]:
        return None
    output_dir = output_dir.resolve()
    # Never place generated media within the public archive repository.
    require(not output_dir.is_relative_to(ROOT), "Choose an output directory outside the repository")
    output_dir.mkdir(parents=True, exist_ok=True)
    final = output_dir / plan["date"]
    if final.exists():
        previous = json.loads((final / "manifest.json").read_text(encoding="utf-8"))
        require(previous["plan"] == plan, "Existing date differs from current index; review late arrivals manually")
        require(sha256(final / "daily.mp4") == previous["video_sha256"], "Existing export checksum mismatch")
        return final
    with tempfile.TemporaryDirectory(prefix=".douyin-", dir=output_dir) as tmp:
        work = Path(tmp)
        package = work / "package"
        package.mkdir()
        clips = []
        duration = 0.0
        for i, segment in enumerate(plan["segments"]):
            ref = segment["media"]
            source = fetch(ref, work / ("source" + Path(ref["path"]).suffix), local_root)
            audio = None
            if "audio" in segment:
                ref = segment["audio"]
                audio = fetch(ref, work / ("audio" + Path(ref["path"]).suffix), local_root)
            clip = work / f"clip-{i:05d}.mp4"
            duration += encode_segment(segment, source, audio, clip, plan, ffmpeg, ffprobe)
            clips.append(clip)
            source.unlink()
            if audio:
                audio.unlink()
        listing = work / "concat.txt"
        listing.write_text("".join(f"file '{c.name}'\n" for c in clips), encoding="ascii")
        video = package / "daily.mp4"
        run([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "concat", "-safe", "1", "-i", str(listing),
             "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy",
             "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
             "-movflags", "+faststart", str(video)])
        info = probe(video, ffprobe)
        visual = next(s for s in info["streams"] if s["codec_type"] == "video")
        sound = next(s for s in info["streams"] if s["codec_type"] == "audio")
        require((visual["width"], visual["height"], visual["codec_name"], visual["pix_fmt"])
                == (WIDTH, HEIGHT, "h264", "yuv420p"), "Unexpected output video format")
        require(visual["avg_frame_rate"] == "30/1" or
                abs(float(visual["avg_frame_rate"].split("/")[0]) /
                    float(visual["avg_frame_rate"].split("/")[1]) - FPS) < 0.5,
                "Unexpected average frame rate")
        require(sound["codec_name"] == "aac" and sound["sample_rate"] == "48000"
                and sound["channels"] == 2, "Unexpected output audio format")
        actual = stream_duration(info, "video")
        require(abs(actual - duration) < max(0.5, len(clips) * 0.08), "Output duration mismatch")
        run([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror",
             "-i", str(video), "-f", "null", "-"])
        run([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(video), "-frames:v", "1", str(package / "cover.jpg")])
        title = f"周杰伦 Instagram 动态｜{plan['date']}"
        (package / "caption.txt").write_text(
            f"{title}\n共 {plan['story_count']} 条 Story｜来源 Instagram @jaychou\n"
            "粉丝整理，非官方账号。\n#周杰伦 #JayChou\n", encoding="utf-8")
        receipt = {"plan": plan, "status": "awaiting_review", "duration_seconds": actual,
                   "video_bytes": video.stat().st_size, "video_sha256": sha256(video)}
        (package / "manifest.json").write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        # A concurrent winner must not be overwritten (non-empty directory).
        package.rename(final)
    return final


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--date", type=date.fromisoformat,
                        default=datetime.now(TZ).date() - timedelta(days=1))
    parser.add_argument("--still-seconds", type=int, default=4)
    parser.add_argument("--mute", action="store_true", help="Mute all source audio")
    parser.add_argument("--render", action="store_true", help="Create a local review package; otherwise plan only")
    parser.add_argument("--confirm-rights", action="store_true", help="Confirm rights or legal basis for intended redistribution")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--media-root", type=Path, help="Optional local media shard checkout; hashes still verified")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    args = parser.parse_args()
    try:
        require(args.date < datetime.now(TZ).date(), "Only completed UTC+8 days can be exported")
        require(1 <= args.still_seconds <= 30, "Still duration must be 1–30 seconds")
        plan = load_plan(args.root, args.date, args.still_seconds, args.mute)
        if not args.render:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return 0
        require(args.confirm_rights, "Read MEDIA_RIGHTS.md and confirm rights before rendering for redistribution")
        require(args.output_dir is not None, "--output-dir is required for rendering")
        result = render(plan, args.output_dir, args.media_root, args.ffmpeg, args.ffprobe)
        print(json.dumps({"status": "awaiting_review" if result else "no_stories",
                          "date": plan["date"], "directory": str(result) if result else None},
                         ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Export failed: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
