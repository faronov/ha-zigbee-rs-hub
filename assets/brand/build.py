"""Brand images of the integration, rendered from the SVG sources next to this file.

Home Assistant 2026.3 and newer show `custom_components/zigbee_rs_hub/brand/`
(its `brands` integration serves them); the sizes are those of the
home-assistant/brands image specification, which hassfest checks: icons
256x256 and 512x512 (`@2x`), logos 256 and 512 pixels high.

    pip install cairosvg pillow fonttools  # cairosvg needs the cairo library
    python assets/brand/build.py            # the PNGs from the SVGs
    python assets/brand/build.py --font FiraSans-SemiBold.ttf

`--font` first writes `logo.svg` and `dark_logo.svg` again: the mark of
`icon.svg` and the wordmark as the font's outlines (no font needed to render
them; the committed ones are Fira Sans SemiBold, SIL Open Font License 1.1).
"""

from __future__ import annotations

import argparse
import io
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
BRAND = HERE.parents[1] / "custom_components" / "zigbee_rs_hub" / "brand"

# The mark's extent in icon.svg (its hexagon), the logo's height.
MARK_LEFT, MARK_RIGHT, HEIGHT = 13.4, 242.6, 256.0
WORDMARK = (("zigbee-rs", "text"), (" hub", "accent"))
FONT_SIZE = 132.0
GAP = 52.0
COLOURS = {
    "logo": {"text": "#1E2D47", "accent": "#F26B2A"},
    "dark_logo": {"text": "#E8EDF5", "accent": "#F26B2A"},
}
# Source, output and its height in pixels (width to scale).
IMAGES = (
    ("icon.svg", "icon.png", 256),
    ("icon.svg", "icon@2x.png", 512),
    ("logo.svg", "logo.png", 256),
    ("logo.svg", "logo@2x.png", 512),
    ("dark_logo.svg", "dark_logo.png", 256),
    ("dark_logo.svg", "dark_logo@2x.png", 512),
)


def wordmark(font_path: Path) -> tuple[dict[str, str], float]:
    """SVG path data of each part of the wordmark, and the logo's width."""
    from fontTools.pens.boundsPen import BoundsPen  # noqa: PLC0415
    from fontTools.pens.svgPathPen import SVGPathPen  # noqa: PLC0415
    from fontTools.pens.transformPen import TransformPen  # noqa: PLC0415
    from fontTools.ttLib import TTFont  # noqa: PLC0415

    font = TTFont(font_path)
    glyphs = font.getGlyphSet()
    cmap = font.getBestCmap()
    scale = FONT_SIZE / font["head"].unitsPerEm
    placed: list[tuple[str, str, float]] = []
    x = 0.0
    for text, part in WORDMARK:
        for char in text:
            name = cmap[ord(char)]
            placed.append((part, name, x))
            x += glyphs[name].width * scale
    bounds = BoundsPen(glyphs)
    for _part, name, gx in placed:
        glyphs[name].draw(TransformPen(bounds, (scale, 0, 0, -scale, gx, 0)))
    assert bounds.bounds is not None
    left, top, right, bottom = bounds.bounds
    # The ink starts after the gap, centred on the mark.
    dx = MARK_RIGHT + GAP - left
    dy = HEIGHT / 2 - (top + bottom) / 2
    pens: dict[str, SVGPathPen] = {}
    for part, name, gx in placed:
        pen = pens.setdefault(
            part, SVGPathPen(glyphs, lambda v: f"{v:.2f}".rstrip("0").rstrip("."))
        )
        glyphs[name].draw(TransformPen(pen, (scale, 0, 0, -scale, gx + dx, dy)))
    return {part: pen.getCommands() for part, pen in pens.items()}, right + dx - MARK_LEFT


def write_logos(font_path: Path) -> None:
    """Write logo.svg and dark_logo.svg: the mark and the wordmark."""
    icon = (HERE / "icon.svg").read_text()
    mark = re.sub(r"<!--.*?-->\s*", "", icon.split(">", 1)[1].rsplit("</svg>", 1)[0], flags=re.S)
    paths, width = wordmark(font_path)
    for name, colours in COLOURS.items():
        parts = "".join(f'  <path fill="{colours[part]}" d="{d}"/>\n' for part, d in paths.items())
        (HERE / f"{name}.svg").write_text(
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.1f}" height="{HEIGHT:g}"'
            f' viewBox="{MARK_LEFT} 0 {width:.1f} {HEIGHT:g}">\n'
            "  <!-- The mark of icon.svg and the wordmark in Fira Sans SemiBold outlines"
            " (SIL OFL 1.1), written by assets/brand/build.py with the font option. -->"
            f"{mark.rstrip()}\n{parts}</svg>\n"
        )


def render() -> None:
    """Render the PNGs into the integration's brand folder."""
    import cairosvg  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    BRAND.mkdir(exist_ok=True)
    for source, target, height in IMAGES:
        png = cairosvg.svg2png(url=str(HERE / source), output_height=height)
        image = Image.open(io.BytesIO(png))
        image.save(BRAND / target, optimize=True)
        print(f"{target}: {image.width}x{image.height}")


def main() -> None:
    """Command line."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--font", type=Path, help="rebuild the logos' wordmark from this font")
    args = parser.parse_args()
    if args.font:
        write_logos(args.font)
    render()


if __name__ == "__main__":
    main()
