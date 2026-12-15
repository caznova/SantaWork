"""Writes apps/tauri/icons/* (png/ico/icns) for `tauri build`; needs Pillow. No-op when production icons already exist."""
from pathlib import Path

from PIL import Image, ImageDraw

out = Path(__file__).resolve().parent / "icons"
if (out / "icon.icns").exists():
    raise SystemExit(0)
out.mkdir(exist_ok=True)
image = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
draw = ImageDraw.Draw(image)
draw.ellipse((64, 64, 960, 960), fill=(200, 30, 45, 255))
draw.ellipse((352, 352, 672, 672), fill=(255, 255, 255, 255))
for name, size in {"32x32.png": 32, "128x128.png": 128, "128x128@2x.png": 256, "icon.png": 512}.items():
    image.resize((size, size), Image.LANCZOS).save(out / name)
image.save(out / "icon.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
image.save(out / "icon.icns")
