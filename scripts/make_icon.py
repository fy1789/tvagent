"""Generate the home-screen icons. Run once; outputs live in app/web/."""

from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "app" / "web"
SIZE = 512

BG_TOP = (28, 33, 30)
BG_BOTTOM = (18, 21, 20)
ACCENT = (93, 202, 165)

img = Image.new("RGB", (SIZE, SIZE), BG_TOP)
draw = ImageDraw.Draw(img)

# Soft vertical gradient so the icon does not look like flat paint.
for y in range(SIZE):
    t = y / (SIZE - 1)
    colour = tuple(int(BG_TOP[i] + (BG_BOTTOM[i] - BG_TOP[i]) * t) for i in range(3))
    draw.line([(0, y), (SIZE, y)], fill=colour)

# 16:9 screen outline, centred slightly above middle.
left, right = 88, 424
top, bottom = 158, 347
draw.rounded_rectangle([left, top, right, bottom], radius=26, outline=ACCENT, width=16)

# Centre dot: the "on air" indicator.
cx, cy, radius = SIZE // 2, (top + bottom) // 2, 34
draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill=ACCENT)

# Stand, so the shape reads as a TV rather than a browser window.
draw.rounded_rectangle([238, 352, 274, 366], radius=5, fill=ACCENT)
draw.rounded_rectangle([196, 364, 316, 376], radius=6, fill=ACCENT)

img.save(OUT / "icon-512.png", optimize=True)
for size, name in ((192, "icon-192.png"), (180, "icon-180.png"), (32, "favicon.png")):
    img.resize((size, size), Image.LANCZOS).save(OUT / name, optimize=True)

print("wrote:", ", ".join(p.name for p in sorted(OUT.glob("icon-*.png"))))
