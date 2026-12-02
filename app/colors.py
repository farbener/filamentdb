"""Official colour codes published by filament makers.

Hand-picked colours (the browser colour picker) and TD1 readings (measured
with light shining through the filament, usually with a blue cast) are often
far off. Where the maker publishes a hex code, FilamentDB suggests it.

Bambu Lab PLA Basic: hex code table on Bambu's product pages (retailer copies
list the same codes). Cobalt Blue is not in that table; its value comes from
HueForge's BambuLab library.
"""

import re

OFFICIAL = {
    ("bambulab", "PLA"): {
        "jade white": "#ffffff", "beige": "#f7e6de", "gold": "#e4bd68",
        "silver": "#a6a9aa", "gray": "#8e9089", "grey": "#8e9089",
        "light gray": "#d1d3d5", "dark gray": "#545454", "black": "#000000",
        "bronze": "#847d48", "brown": "#9d432c", "cocoa brown": "#6f5034",
        "red": "#c12e1f", "maroon red": "#9d2235", "magenta": "#ec008c",
        "pink": "#f55a74", "hot pink": "#f5547c", "orange": "#ff6a13",
        "pumpkin orange": "#ff9016", "sunflower yellow": "#fec600",
        "yellow": "#f4ee2a", "bright green": "#becf00", "bambu green": "#00ae42",
        "mistletoe green": "#3f8e43", "cyan": "#0086d6", "blue": "#0a2989",
        "cobalt blue": "#0056b8",
    },
}


def _brand_key(brand):
    return re.sub(r"[^a-z0-9]", "", (brand or "").lower())


def official_color(brand, material, color_name):
    """Published hex code for this spool, or None."""
    table = OFFICIAL.get((_brand_key(brand), (material or "").upper()))
    if not table:
        return None
    # "Black / Schwarz" -> "black"; FilamentDB stores the maker's English name
    name = (color_name or "").split("/")[0].strip().lower()
    return table.get(name)
