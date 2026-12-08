"""Compose contact sheets from unaltered Blender and browser images."""

import argparse
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

NAMES = {"full-anatomy": "Anatomy layers", "skeleton": "Skeleton and joints",
         "muscles": "Muscles", "organs": "Organs", "arteries-veins": "Arteries and veins",
         "nervous-system": "Nervous system", "head-neck": "Head and neck",
         "thorax": "Thorax", "abdomen-pelvis": "Abdomen and pelvis",
         "leg-foot": "Leg and foot", "pectoralis": "Pectoralis", "hand": "Hand and support"}


def sheet(destination, title, subtitle, tiles, columns, width, height, font_path):
    size = (columns * (width + 12) + 32, ((len(tiles) + columns - 1) // columns) * (height + 47) + 112)
    picture = Image.new("RGB", size, "#121a23")
    draw = ImageDraw.Draw(picture)
    h1, h2, label = [ImageFont.truetype(str(font_path), size) for size in (30, 16, 16)]
    draw.text((20, 15), title, "#edf4fc", font=h1)
    draw.text((22, 60), subtitle, "#bccbda", font=h2)
    for i, (path, name) in enumerate(tiles):
        x, y = 22 + i % columns * (width + 12), 100 + i // columns * (height + 47)
        if not path.is_file():
            raise FileNotFoundError(path)
        with Image.open(path) as tile:
            tile.thumbnail((width, height), Image.Resampling.LANCZOS)
            picture.paste(tile, (x + (width - tile.width) // 2, y + (height - tile.height) // 2))
        draw.text((x, y + height + 7), name, "#edf4fc", font=label)
    picture.save(destination)


def main(args):
    plan = json.loads(Path(__file__).with_name("full_anatomy_views.json").read_bytes())
    args.output.mkdir(parents=True, exist_ok=True)
    for source, fixture in ((args.browser, "Chromium"), (args.blender_reference, "Blender · Cycles")):
        label = "browser" if source == args.browser else "cycles"
        tiles = [(source / f"reference-{name}.png", NAMES[name]) for name in plan["static"]]
        sheet(args.output / f"reference-{label}-sheet.png", "BodyParts3D 4.3 · Static atlas",
              f"{fixture} · Original atlas pose · 3,210 FJ in the full view",
              tiles, 3, 480, 311, args.font)
    for source, label in ((args.browser, "browser"), (args.blender_motion, "cycles")):
        tiles = [(source / f"motion-{name}-{i:03}.png", f"{NAMES[name]} · {i:03}")
                 for name in plan["motion"] for i in plan["states"]]
        sheet(args.output / f"motion-{label}-sheet.png", "Saved experiment · 111 states",
              "Illustrative motion · full_pushup=FAIL · four_supports=FAIL · stationary_supports=FAIL · numerical_bounds=FAIL",
              tiles, len(plan["states"]), 390, 250, args.font)
    names = ["Original OBJ, pose 000", "Saved pose 055", "Overlay · cyan 000, orange 055"]
    comparison = args.comparison or args.blender_motion
    for region, label in (("thorax", "Thoracic"), ("lumbar", "Lumbar")):
        if not (comparison / f"{region}-overlay-055.png").is_file():
            continue
        tiles = [(comparison / f"{region}-{name}-055.png", caption) for name, caption in
                 zip(("source", "motion", "overlay"), names, strict=True)]
        sheet(args.output / f"{region}-source-motion-overlay.png", f"{label} comparison of original FJ surfaces",
              "Same camera, scale and FJ IDs · The static sample uses the registered pose 000",
              tiles, 3, 600, 396, args.font)
    if args.combined:
        tiles = [(args.browser / "motion-and-reference-055.png", "Chromium · NVIDIA Vulkan"),
                 (args.combined / "motion-motion-and-reference-055.png", "Blender · Cycles CUDA")]
        sheet(args.output / "combined-browser-blender-055.png", "Static atlas and saved experiment",
              "Frame 055 / 2.20 s · Shared metric scale · full_pushup=FAIL · Human validation unavailable",
              tiles, 2, 830, 520, args.font)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("browser", "blender_reference", "blender_motion", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--comparison", type=Path)
    parser.add_argument("--combined", type=Path)
    parser.add_argument("--font", type=Path, default=Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"))
    main(parser.parse_args())
