"""Draw a static SVG thumbnail of the RMA flow from the same JSON the chart uses.

The interactive chart (static/rma-flow.html) is the full viewer; this is the
compact version shown on the home page and above each step panel, so it must
stay self-contained (no external CSS).
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "tools" / "rma-flow.workflow.json"
OUT = ROOT / "static" / "flow-thumb.svg"

LANE_FILL = {
    "customer": "#f1f5f9",
    "app": "#ecfdf5",
    "odoo": "#eef2ff",
    "ext": "#fff7ed",
}
NODE_FILL = {
    "frontend": "#ffffff",
    "backend": "#ffffff",
    "database": "#ffffff",
    "security": "#ffffff",
    "cloud": "#ffffff",
    "messagebus": "#ffffff",
    "external": "#ffffff",
}
TYPE_STROKE = {
    "frontend": "#0e7490",
    "backend": "#0f766e",
    "database": "#5b21b6",
    "security": "#b91c1c",
    "cloud": "#c2410c",
    "messagebus": "#c2410c",
    "external": "#334155",
}

COL_W = 150
LANE_H = 96
LABEL_W = 130
PAD = 18
TOP = 14


def esc(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def short(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1].rstrip() + "\u2026"


def main():
    flow = json.loads(SRC.read_text(encoding="utf-8"))
    lanes = flow["lanes"]
    nodes = flow["nodes"]
    edges = flow["edges"]
    cols = max(n["col"] for n in nodes) + 1
    width = LABEL_W + PAD * 2 + cols * COL_W
    height = TOP * 2 + len(lanes) * LANE_H
    pos = {}
    for lane_i, lane in enumerate(lanes):
        for n in nodes:
            if n["lane"] != lane["id"]:
                continue
            x = LABEL_W + PAD + n["col"] * COL_W + (COL_W - 116) / 2
            y = TOP + lane_i * LANE_H + (LANE_H - 46) / 2
            pos[n["id"]] = (x, y)

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="100%" role="img" aria-label="RMA flow: app-owned steps and the four Odoo handoffs">',
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
        'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="#64748b"/></marker></defs>',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
    ]
    # lanes
    for lane_i, lane in enumerate(lanes):
        y = TOP + lane_i * LANE_H
        out.append(
            f'<rect x="8" y="{y}" width="{width - 16}" height="{LANE_H - 8}" rx="10" '
            f'fill="{LANE_FILL.get(lane["id"], "#f8fafc")}" stroke="#e2e8f0"/>'
        )
        out.append(
            f'<text x="20" y="{y + LANE_H / 2 + 4}" font-family="ui-sans-serif,system-ui,sans-serif" '
            f'font-size="10" font-weight="700" fill="#475569" letter-spacing="0.04em">'
            f'{esc(lane["label"].upper()[:30])}</text>'
        )
    # edges
    for e in edges:
        if e["from"] not in pos or e["to"] not in pos:
            continue
        x1, y1 = pos[e["from"]]
        x2, y2 = pos[e["to"]]
        ax, ay = x1 + 116, y1 + 23
        bx, by = x2, y2 + 23
        if abs(y1 - y2) < 6 and x2 > x1:
            path = f"M{ax},{ay} L{bx - 4},{by}"
        else:
            mid = (ay + by) / 2
            path = f"M{ax},{ay} C{ax + 24},{mid} {bx - 30},{mid} {bx - 4},{by}"
        dashed = ' stroke-dasharray="4 3"' if e.get("variant") == "dashed" else ""
        color = "#94a3b8" if e.get("variant") == "dashed" else "#64748b"
        w = 2.2 if e.get("variant") == "emphasis" else 1.4
        out.append(
            f'<path d="{path}" fill="none" stroke="{color}" stroke-width="{w}"{dashed} '
            f'marker-end="url(#arrow)"/>'
        )
    # nodes
    for n in nodes:
        x, y = pos[n["id"]]
        stroke = TYPE_STROKE.get(n["type"], "#334155")
        out.append(
            f'<rect x="{x}" y="{y}" width="116" height="46" rx="7" fill="#ffffff" '
            f'stroke="{stroke}" stroke-width="1.4"/>'
        )
        out.append(
            f'<text x="{x + 58}" y="{y + 19}" text-anchor="middle" font-family="ui-sans-serif,system-ui,sans-serif" '
            f'font-size="10.5" font-weight="700" fill="#0f172a">{esc(short(n["label"], 17))}</text>'
        )
        if n.get("sublabel"):
            out.append(
                f'<text x="{x + 58}" y="{y + 33}" text-anchor="middle" font-family="ui-sans-serif,system-ui,sans-serif" '
                f'font-size="8" fill="#64748b">{esc(short(n["sublabel"], 24))}</text>'
            )
    out.append("</svg>")
    OUT.write_text("\n".join(out), encoding="utf-8")
    print(f"wrote {OUT} ({width}x{height}), {len(nodes)} nodes, {len(edges)} edges")


if __name__ == "__main__":
    main()