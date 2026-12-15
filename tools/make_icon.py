"""Draw static/ship.ico (same design as static/ship.svg). Run: python tools/make_icon.py"""
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw

S = 1024  # draw big, shrink for smooth edges
K = S / 64


def p(*pts):
    return [(x * K, y * K) for x, y in pts]


def lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def build() -> Image.Image:
    c1, c2 = (0x4F, 0x8B, 0xFF), (0x7C, 0x4D, 0xFF)
    grad = Image.new("RGB", (S, S))
    px = grad.load()
    for y in range(S):
        for x in range(S):
            px[x, y] = lerp(c1, c2, (x + y) / (2 * S))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=int(15 * K), fill=255)
    img = grad.convert("RGBA")
    img.putalpha(mask)

    layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    # waves
    for dx, y in ((10, 46),):
        d.line(p((dx, y + 0), (16, y - 2.5), (22, y), (28, y + 2.5), (34, y)), fill=(255, 255, 255, 90), width=int(3 * K), joint="curve")
    # paper plane
    d.polygon(p((13, 29), (52, 12), (40, 50), (31, 36)), fill=(255, 255, 255, 255))
    d.polygon(p((31, 36), (52, 12), (36, 42)), fill=(0xC7, 0xD2, 0xFE, 255))
    img = Image.alpha_composite(img, layer)
    img.putalpha(ImageChops.multiply(img.getchannel("A"), mask))
    return img


if __name__ == "__main__":
    out = Path(__file__).resolve().parent.parent / "static" / "ship.ico"
    big = build()
    sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)]
    big.resize((256, 256), Image.LANCZOS).save(out, format="ICO", sizes=sizes)
    print("wrote", out)
