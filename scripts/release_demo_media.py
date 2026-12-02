"""Compose the release gallery from captured Anatomy Lab and Blender images."""

import argparse
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from PIL import Image, ImageDraw, ImageFont, ImageOps

BG = "#19212b"
PANEL = "#202832"
FOREGROUND = "#f1f1eb"
MUTED = "#bdc8ce"
ACCENT = "#f6c5a9"


def label(image, position, text, font, size, color=FOREGROUND):
    ImageDraw.Draw(image).text(position, text, font=ImageFont.truetype(font, size), fill=color)


def panel(image, path, box, crop=None, fill=PANEL):
    x, y, width, height = box
    source = Image.open(path).convert("RGB")
    if crop:
        source = source.crop(crop)
    placed = ImageOps.contain(source, (width, height), Image.Resampling.LANCZOS)
    ImageDraw.Draw(image).rectangle((x, y, x + width - 1, y + height - 1), fill=fill)
    image.paste(placed, (x + (width - placed.width) // 2, y + (height - placed.height) // 2))


def write(image, output, name):
    image.save(output / (name + ".jpg"), quality=89, optimize=True, subsampling=0)


def main(capture, gallery, blender, output, font):
    output.mkdir(parents=True, exist_ok=True)
    receipt = json.loads((capture / "RELEASE_CAPTURE.json").read_text())
    frames = [record for record in receipt["records"] if record["file"].startswith("state-")]
    assert [row["state"] for row in frames] == list(range(111))
    assert all(abs(row["time_s"] - row["state"] / 25) < 1e-9 for row in frames)
    assert receipt["acceptance"]["full_pushup"] == "FAIL"

    hero = Image.new("RGB", (1600, 900), BG)
    label(hero, (36, 21), "Static Atlas", font, 46)
    label(hero, (533, 21), "Computed / Illustrative", font, 46)
    label(hero, (38, 86), "BodyParts3D 4.3 reference", font, 26, MUTED)
    label(hero, (536, 86), "MS-Human-700  ·  State 55  ·  2.20 s", font, 26, MUTED)
    panel(hero, gallery / "reference-full-anatomy.png", (36, 133, 458, 694), (158, 34, 701, 795))
    panel(hero, blender, (533, 133, 1031, 694), fill="#404d59")
    label(hero, (38, 842), "Separate upright view", font, 26, MUTED)
    label(hero, (536, 842), "Assisted flat-palm replay  ·  Full push-up FAIL", font, 31, ACCENT)
    write(hero, output, "hero")

    atlas = Image.new("RGB", (1500, 1250), BG)
    label(atlas, (34, 14), "Static Atlas", font, 46)
    entries = [
        ("Skeleton", gallery / "reference-skeleton.png"),
        ("Muscles", gallery / "reference-muscles.png"),
        ("Organs", gallery / "reference-organs.png"),
        ("Arteries and veins", gallery / "reference-arteries-veins.png"),
        ("Nervous system", gallery / "reference-nervous-system.png"),
        ("Skin", capture / "reference-skin.png"),
    ]
    for i, (name, asset) in enumerate(entries):
        x, y = 34 + i % 3 * 490, 88 + i // 3 * 577
        label(atlas, (x, y), name, font, 32)
        panel(atlas, asset, (x, y + 53, 452, 506), (150, 35, 713, 795))
    write(atlas, output, "static-layers")

    selected = Image.open(capture / "desktop-muscle.png").convert("RGB")
    write(selected, output, "muscle-inspector")

    matched = Image.new("RGB", (1600, 695), BG)
    label(matched, (31, 24), "Chromium", font, 42)
    label(matched, (807, 24), "Blender", font, 42)
    panel(matched, capture / "state-055.png", (30, 90, 748, 522), (0, 100, 1037, 650))
    panel(matched, blender, (806, 90, 764, 522), fill="#404d59")
    label(matched, (33, 636), "Same saved state 55  ·  2.20 s  ·  Full push-up FAIL", font, 32, ACCENT)
    write(matched, output, "matched-state")

    with TemporaryDirectory() as temporary:
        work = Path(temporary)
        for row in frames:
            frame = Image.new("RGB", (1200, 712), BG)
            label(frame, (24, 12), "Computed / Illustrative  ·  Assisted flat-palm replay", font, 30)
            panel(frame, capture / row["file"], (0, 61, 1200, 570), (105, 155, 1000, 640))
            label(frame, (24, 651), "Full push-up FAIL", font, 27, ACCENT)
            label(frame, (726, 651), f"Saved state {row['state']:03d}  ·  {row['time_s']:.2f} s", font, 27, MUTED)
            frame.save(work / row["file"])
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-framerate", "25",
             "-i", str(work / "state-%03d.png"), "-frames:v", str(len(frames)),
             "-c:v", "libvpx-vp9", "-row-mt", "1", "-b:v", "0", "-crf", "29",
             "-pix_fmt", "yuv420p", "-map_metadata", "-1", str(output / "flat-palm.webm")],
            check=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("capture", "gallery", "blender", "output", "font"):
        parser.add_argument(name, type=Path)
    main(**vars(parser.parse_args()))
