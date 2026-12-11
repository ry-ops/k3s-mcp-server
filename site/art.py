"""Inline SVG artwork for the site: the hero (wide and phone layouts), the social card, the logo
mark and the card icons.

The hero tells three true stories from the README and docs/ARCHITECTURE.md, one after another on
a 15-second loop. Every call passes the server's own checks (schema, read-only switch, router) and
then meets the API server, where the kubeconfig's RBAC decides:

- scale_deployment in a namespace with an edit binding is allowed, and two new web pods are
  scheduled onto the agents;
- apply_manifest with a dry run reaches the API server with dryRun=All and nothing is saved;
- delete_resource in kube-system, where the server has no edit binding, gets 403 Forbidden.

Colours come from the page's CSS variables (style.css), so the art follows light and dark mode.
With no animation (reduced motion, the pause button, or a still render for the social card) the
default styles show the last frame: all three outcomes at once.
"""

from __future__ import annotations

import math
import re
from html import escape
from pathlib import Path

MONO_ADV = 0.6  # JetBrains Mono advance width, in em


def pill_width(label: str, size: float) -> float:
    return len(label) * size * MONO_ADV + size * 1.3


def _pill(x: float, y: float, label: str, *, size: float, cls: str, anim: str, stop: float) -> str:
    """A tool call: starts at x and, in the still frame, rests with its right edge at stop."""
    w = pill_width(label, size)
    h = size * 2
    dx = stop - x - w
    return (
        f'<g class="pill {cls} {anim}" style="--dx:{dx:g}px;--dy:0px">'
        f'<rect x="{x:g}" y="{y - h / 2:g}" width="{w:g}" height="{h:g}" rx="{h / 2:g}"/>'
        f'<text x="{x + w / 2:g}" y="{y + size * 0.36:g}" text-anchor="middle" style="font-size:{size:g}px">{escape(label)}</text></g>'
    )


def _note(x: float, y: float, text: str, cls: str, anim: str, size: float = 11) -> str:
    w = len(text) * size * MONO_ADV + 10
    return (
        f'<g class="{anim}"><rect x="{x - 5:g}" y="{y - size:g}" width="{w:g}" height="{size * 1.6:g}" rx="3" style="fill:var(--panel)"/>'
        f'<text x="{x:g}" y="{y:g}" class="note {cls}" style="font-size:{size:g}px">{escape(text)}</text></g>'
    )


def _dots(w: int, h: int, pid: str) -> str:
    return (
        f'<defs><pattern id="{pid}" width="16" height="16" patternUnits="userSpaceOnUse">'
        '<circle cx="1" cy="1" r="1" style="fill:var(--rule)"/></pattern></defs>'
        f'<rect width="{w}" height="{h}" fill="url(#{pid})"/>'
    )


def hexagon(cx: float, cy: float, r: float) -> str:
    """A flat-topped hexagon's points: the pod shape used across this site."""
    pts = []
    for k in range(6):
        a = math.radians(60 * k)
        pts.append(f"{cx + r * math.cos(a):.1f},{cy + r * math.sin(a):.1f}")
    return " ".join(pts)


def _pod(cx: float, cy: float, label: str, *, r: float = 21, cls: str = "pod", size: float = 9) -> str:
    return (
        f'<polygon class="{cls}" points="{hexagon(cx, cy, r)}"/>'
        f'<text x="{cx:g}" y="{cy + size * 0.36:g}" text-anchor="middle" class="mono" style="font-size:{size:g}px">{escape(label)}</text>'
    )


def _new_pod(cx: float, cy: float, label: str, anim: str, *, r: float = 21, size: float = 9) -> str:
    """An empty slot, and the pod the scheduler puts there."""
    return (
        f'<polygon class="slot" points="{hexagon(cx, cy, r)}"/>'
        f'<g class="{anim} born" style="transform-origin:{cx:g}px {cy:g}px">'
        f'<polygon class="pod live" points="{hexagon(cx, cy, r)}"/>'
        f'<text x="{cx:g}" y="{cy + size * 0.36:g}" text-anchor="middle" class="mono okf" style="font-size:{size:g}px;font-weight:600">{escape(label)}</text></g>'
    )


# The three nodes of the example cluster: (name, role, pods). None marks the slot a new web
# pod is scheduled into. The system pods are the ones K3s ships (CoreDNS, Traefik,
# metrics-server, ServiceLB); web, api and db are an example app.
NODES = [
    ("server-1", "control-plane", ["coredns", "traefik", "metrics", "svclb"]),
    ("agent-1", "agent", ["web", "api", None, "svclb"]),
    ("agent-2", "agent", ["db", None, "api", "svclb"]),
]

PROMPTS = [
    ("Scale web to 3 replicas.", "It's in the default namespace."),
    ("Apply this deployment.", "Dry run first."),
    ("Delete the ingress", "in kube-system."),
]


def hero_wide(title_id: str = "hw-t", desc_id: str = "hw-d") -> str:
    W, H = 960, 500
    lanes = [160, 270, 380]
    o = [_dots(W, H, "hw-dots")]
    lab = 'class="mono dim" style="font-size:11px;letter-spacing:.08em"'
    o.append(f'<text x="24" y="80" {lab}>YOU, TO YOUR ASSISTANT</text>')
    o.append(f'<text x="708" y="80" {lab}>K3S CLUSTER</text>')

    for i, (y, (a, b)) in enumerate(zip(lanes, PROMPTS, strict=True), start=1):
        o.append(
            f'<rect class="bubble a-b{i}" x="24" y="{y - 34}" width="262" height="68" rx="16"/>'
        )
        o.append(f'<text x="42" y="{y - 6}" style="font-size:15px">{escape(a)}</text>')
        o.append(f'<text x="42" y="{y + 16}" class="dim" style="font-size:14px">{escape(b)}</text>')
        o.append(
            f'<path class="wire" d="M286 {y}H340"/><path class="wire" d="M548 {y}H568"/>'
            f'<path class="wire" d="M684 {y}H708"/>'
        )

    # the server and its own checks, none of which decide permissions
    o.append('<rect class="card" x="340" y="96" width="208" height="350" rx="18"/>')
    o.append(
        '<text x="444" y="124" text-anchor="middle" class="mono" style="font-size:12.5px;font-weight:600">k3s-mcp-server</text>'
    )
    o.append('<path class="hair" d="M356 138H532"/>')
    for name, x in [("schema", 384), ("read-only", 444), ("router", 504)]:
        o.append(f'<rect class="slab" x="{x - 4}" y="152" width="8" height="256" rx="4"/>')
        o.append(
            f'<text x="{x}" y="430" text-anchor="middle" class="mono dim" style="font-size:10px">{name}</text>'
        )
    # the API server, where RBAC allows a call or answers 403
    o.append('<rect class="card" x="568" y="96" width="116" height="350" rx="18"/>')
    o.append(
        '<text x="626" y="120" text-anchor="middle" class="mono" style="font-size:12px;font-weight:600">API server</text>'
    )
    o.append(
        '<text x="626" y="135" text-anchor="middle" class="mono dim" style="font-size:10px">:6443</text>'
    )
    o.append('<rect class="slab a-g3" x="582" y="152" width="8" height="256" rx="4"/>')
    o.append(
        '<text x="586" y="430" text-anchor="middle" class="mono dim" style="font-size:10px">RBAC</text>'
    )
    for y in lanes:
        o.append(f'<path class="hair" d="M340 {y}H684"/>')
    o.append(
        f'<g class="a-n2"><rect class="badge" x="604" y="{lanes[1] - 33}" width="68" height="18" rx="4"/>'
        f'<text x="638" y="{lanes[1] - 20}" text-anchor="middle" class="mono" style="font-size:9.5px">dryRun=All</text></g>'
    )

    # nodes and their pods
    for (name, role, pods), y in zip(NODES, lanes, strict=True):
        top = y - 46
        o.append(f'<rect class="card" x="708" y="{top}" width="228" height="92" rx="12"/>')
        o.append(
            f'<text x="722" y="{top + 18}" class="mono" style="font-size:11.5px;font-weight:600">{name}</text>'
        )
        o.append(
            f'<text x="904" y="{top + 18}" text-anchor="end" class="mono dim" style="font-size:9.5px">{role}</text>'
        )
        o.append(f'<circle class="led" cx="922" cy="{top + 14}" r="3.5"/>')
        for k, pod in enumerate(pods):
            cx, cy = 742 + k * 54, top + 56
            if pod is None:
                o.append(_new_pod(cx, cy, "web", "a-n1"))
            else:
                o.append(_pod(cx, cy, pod))

    # three calls, each held at its stop in the still frame
    size, start = 12, 222
    o.append(_pill(start, lanes[0], "scale_deployment", size=size, cls="", anim="a-p1", stop=704))
    o.append(_pill(start, lanes[1], "apply_manifest", size=size, cls="hold", anim="a-p2", stop=672))
    o.append(_pill(start, lanes[2], "delete_resource", size=size, cls="no", anim="a-p3", stop=578))
    o.append(_note(356, lanes[0] + 34, "allowed · web 1 → 3 replicas", "okf", "a-n1"))
    o.append(_note(356, lanes[1] + 34, "dry run: would create, nothing saved", "", "a-n2"))
    o.append(_note(356, lanes[2] + 34, "403 Forbidden · no edit in kube-system", "acc", "a-n3"))

    o.append(
        '<text x="480" y="478" text-anchor="middle" class="mono dim" style="font-size:11px">'
        "the kubeconfig's RBAC is the boundary: the API server allows a call or answers 403</text>"
    )
    return _svg(W, H, "wide", title_id, desc_id, "".join(o))


def hero_narrow(title_id: str = "hn-t", desc_id: str = "hn-d") -> str:
    W, H = 340, 580
    o = [_dots(W, H, "hn-dots")]
    o.append(
        '<text x="12" y="28" class="mono dim" style="font-size:10.5px;letter-spacing:.06em">EVERY CALL ENDS AT THE API SERVER:</text>'
    )
    o.append(
        '<text x="12" y="46" class="mono" style="font-size:10.5px">schema › read-only › router › RBAC</text>'
    )
    stories = [
        (PROMPTS[0][0], "scale_deployment", "", 270, "allowed · web 1 → 3 replicas", "okf"),
        ("Apply this deployment. Dry run first.", "apply_manifest", "hold", 258, "dryRun=All · nothing saved", ""),
        ("Delete the ingress in kube-system.", "delete_resource", "no", 210, "403 Forbidden · no edit there", "acc"),
    ]  # fmt: skip
    size = 10
    for i, (prompt, label, cls, stop, note, ncls) in enumerate(stories, start=1):
        y0 = 62 + (i - 1) * 170
        o.append(f'<rect class="bubble a-b{i}" x="4" y="{y0}" width="332" height="158" rx="16"/>')
        o.append(f'<text x="18" y="{y0 + 30}" style="font-size:15px">{escape(prompt)}</text>')
        fy = y0 + 82
        o.append(f'<rect class="card" x="96" y="{fy - 30}" width="96" height="60" rx="10"/>')
        for sx in (116, 144, 172):
            o.append(f'<rect class="slab" x="{sx - 3}" y="{fy - 22}" width="6" height="44" rx="3"/>')
        o.append(f'<rect class="card" x="200" y="{fy - 30}" width="62" height="60" rx="10"/>')
        o.append(f'<rect class="slab a-g3" x="207" y="{fy - 22}" width="6" height="44" rx="3"/>')
        o.append(
            f'<text x="238" y="{fy - 14}" text-anchor="middle" class="mono dim" style="font-size:8.5px">API</text>'
        )
        o.append(f'<rect class="card" x="270" y="{fy - 30}" width="64" height="60" rx="10"/>')
        o.append(f'<circle class="led" cx="324" cy="{fy - 21}" r="3"/>')
        if i == 1:
            o.append(_new_pod(302, fy + 6, "web", "a-n1", r=17, size=8.5))
        else:
            o.append(_pod(302, fy + 6, "api" if i == 2 else "svclb", r=17, size=8.5))
        if i == 2:
            o.append(
                f'<g class="a-n2"><rect class="badge" x="214" y="{fy + 12}" width="44" height="14" rx="3"/>'
                f'<text x="236" y="{fy + 22}" text-anchor="middle" class="mono" style="font-size:7.5px">dryRun</text></g>'
            )
        o.append(_pill(12, fy, label, size=size, cls=cls, anim=f"a-p{i}", stop=stop))
        o.append(_note(18, y0 + 138, note, ncls, f"a-n{i}", 11))
    return _svg(W, H, "narrow", title_id, desc_id, "".join(o))


ALT = (
    "An assistant sends three requests through k3s-mcp-server to a K3s cluster with one server and two agents. "
    "Each call passes the server's own checks (its input schema, the read-only switch and the router) and then "
    "reaches the Kubernetes API server, where the kubeconfig's RBAC decides. "
    "scale_deployment in the default namespace is allowed, and two new web pods are scheduled onto the agents. "
    "apply_manifest with a dry run reaches the API server with dryRun=All and nothing is saved. "
    "delete_resource in kube-system, where the server has no edit binding, gets 403 Forbidden."
)


def _svg(w: int, h: int, cls: str, title_id: str, desc_id: str, body: str) -> str:
    return (
        f'<svg class="art {cls}" viewBox="0 0 {w} {h}" role="img" aria-labelledby="{title_id} {desc_id}" '
        f'xmlns="http://www.w3.org/2000/svg"><title id="{title_id}">How k3s-mcp-server handles three requests</title>'
        f'<desc id="{desc_id}">{escape(ALT)}</desc>{body}</svg>'
    )


# --- build animation: plan_cluster then create_cluster -------------------------------------------


def build_art() -> str:
    """Three empty machines become a K3s cluster: plan_cluster checks each over SSH, then
    create_cluster installs the server, joins the agents and writes two kubeconfigs.
    The still frame is the finished cluster."""
    W, H = 560, 300
    o = [_dots(W, H, "bd-dots")]
    o.append(
        '<text x="20" y="34" class="mono dim" style="font-size:11px;letter-spacing:.08em">THREE VMS, ONE CONVERSATION</text>'
    )
    machines = [("10.0.0.11", "server"), ("10.0.0.12", "agent"), ("10.0.0.13", "agent")]
    for i, (ip, role) in enumerate(machines):
        x = 20 + i * 180
        o.append(f'<rect class="card" x="{x}" y="56" width="160" height="150" rx="14"/>')
        o.append(
            f'<text x="{x + 14}" y="80" class="mono" style="font-size:11.5px;font-weight:600">{ip}</text>'
        )
        o.append(f'<g class="b-ok b-ok{i + 1}">{_tick(x + 142, 75)}</g>')
        o.append(
            f'<text x="{x + 14}" y="100" class="mono dim" style="font-size:10px">ssh · sudo · cpu · ram</text>'
        )
        o.append(
            f'<g class="b-k3s b-k3s{i + 1}"><rect class="tile live" x="{x + 14}" y="114" width="132" height="30" rx="8"/>'
            f'<text x="{x + 80}" y="134" text-anchor="middle" class="mono okf" style="font-size:11px;font-weight:600">k3s {role}</text></g>'
        )
        o.append(
            f'<g class="b-k3s b-k3s{i + 1}"><circle class="led" cx="{x + 24}" cy="174" r="4"/>'
            f'<text x="{x + 34}" y="178" class="mono" style="font-size:11px">Ready</text></g>'
        )
        if i:
            o.append(
                f'<path class="join b-k3s b-k3s{i + 1}" d="M{x - 20} 130H{x}" style="stroke-width:1.4"/>'
            )
    o.append(
        '<g class="b-files"><rect class="badge" x="20" y="228" width="248" height="52" rx="10"/>'
        '<text x="34" y="250" class="mono" style="font-size:11px">~/.kube/clusters/lab2.yaml</text>'
        '<text x="34" y="268" class="mono dim" style="font-size:10px">scoped: k3s-mcp service account</text></g>'
    )
    o.append(
        '<g class="b-files"><rect class="badge" x="290" y="228" width="250" height="52" rx="10"/>'
        '<text x="304" y="250" class="mono" style="font-size:11px">lab2-admin.yaml · lab2.cluster.json</text>'
        '<text x="304" y="268" class="mono dim" style="font-size:10px">admin: never offered to use_cluster</text></g>'
    )
    return (
        f'<svg class="art build" viewBox="0 0 {W} {H}" role="img" aria-labelledby="bd-t bd-d" xmlns="http://www.w3.org/2000/svg">'
        '<title id="bd-t">Building a K3s cluster on three machines</title>'
        '<desc id="bd-d">plan_cluster checks three machines over SSH: reachable, passwordless sudo, CPU and RAM. '
        "create_cluster installs the K3s server on the first and joins the other two as agents, waits until every node "
        "is Ready, then writes a scoped kubeconfig for the k3s-mcp service account, an admin kubeconfig that use_cluster "
        "never offers, and a record of the cluster's hosts.</desc>" + "".join(o) + "</svg>"
    )


def _tick(x: float, y: float) -> str:
    return (
        f'<circle cx="{x}" cy="{y}" r="8" class="tickbg"/>'
        f'<path d="M{x - 4} {y}l3 3 5-6" class="tickmark"/>'
    )


# --- social card ---------------------------------------------------------------------------

LIGHT = {
    "--bg": "#f2f0e9", "--panel": "#faf9f5", "--clay": "#e6dfd2", "--clay2": "#d8cfbf", "--ink": "#161514",
    "--ink2": "#3d3c39", "--stone": "#5f5d57", "--rule": "#d8d4c9", "--accent": "#d9442a", "--accent-ink": "#b0331b",
    "--accent-wash": "#f6ddd3", "--ok": "#3f6b4a", "--ok-wash": "#dde9df",
}  # fmt: skip


def social_card(total: int, reads: int, writes: int) -> str:
    """1200x630 still card for og:image, in the light palette with fixed colours, since link
    previews show a PNG with no page CSS around it. It carries no version number, so it only goes
    stale when the tool counts change, and tests/test_site.py catches that."""
    rules = (
        "text{font-family:'Schibsted Grotesk',sans-serif;fill:var(--ink)}.mono{font-family:'JetBrains Mono',monospace}"
        ".dim{fill:var(--stone)}.acc{fill:var(--accent)}.okf{fill:var(--ok)}"
        ".card{fill:var(--panel);stroke:var(--ink);stroke-width:1}.hair{fill:none;stroke:var(--rule);stroke-width:1}"
        ".wire{fill:none;stroke:var(--clay2);stroke-width:1.2;stroke-dasharray:3 5}.pod{fill:var(--clay)}"
        ".pod.live{fill:var(--ok-wash);stroke:var(--ok)}.slot{fill:none;stroke:var(--stone);stroke-dasharray:4 3}"
        ".slab{fill:var(--clay)}.a-g3{fill:var(--accent)}.led{fill:var(--ok)}.badge{fill:var(--clay)}"
        ".pill rect{fill:var(--ink)}.pill text{fill:var(--bg);font-family:'JetBrains Mono',monospace}"
        ".pill.no rect{fill:var(--accent)}.pill.no text{fill:#fff}.pill.hold rect{fill:var(--ink2)}"
        ".note{font-family:'JetBrains Mono',monospace}.bubble{fill:var(--bg);stroke:var(--rule)}"
    )
    art = hero_wide("og-t", "og-d")
    inner = art[art.index("</desc>") + 7 : art.rindex("</svg>")]
    # SVG 1.1 renderers ignore CSS transforms: bake the still frame's translate into each pill.
    inner = re.sub(
        r'<g class="pill ([^"]*)" style="--dx:([-\d.]+)px;--dy:([-\d.]+)px">',
        lambda m: f'<g class="pill {m.group(1)}" transform="translate({m.group(2)} {m.group(3)})">',
        inner,
    )
    body = (
        "<style>" + rules + "</style>"
        '<rect width="1200" height="630" fill="var(--bg)"/>'
        '<rect width="1200" height="8" fill="var(--accent)"/>'
        f'<g transform="translate(1088 42) scale(.3)"><path fill="var(--ink)" d="{RYOPS_PATH}"/></g>'
        '<text x="1070" y="80" text-anchor="end" class="mono" style="font-size:18px;letter-spacing:.4px">ry-ops.dev</text>'
        '<text x="64" y="80" class="mono dim" style="font-size:18px;letter-spacing:1.4px">000 / RY-OPS / OPEN SOURCE / MIT</text>'
        '<text x="61" y="156" style="font-size:68px;font-weight:700;letter-spacing:-2.4px">k3s-mcp-server</text>'
        '<text x="64" y="206" class="dim" style="font-size:30px;font-weight:500">Run your K3s cluster from a conversation.</text>'
        '<path d="M64 250H496" style="stroke:var(--ink);stroke-width:1"/>'
    )
    for i, (n, what) in enumerate(
        [(total, "tools, 8 build clusters"), (reads, "cluster tools only read"), (writes, "change, within RBAC")]
    ):
        y = 318 + i * 84
        body += f'<text x="62" y="{y}" style="font-size:58px;font-weight:700;letter-spacing:-2px">{n}</text>'
        body += f'<text x="170" y="{y - 8}" class="dim" style="font-size:24px">{what}</text>'
        body += f'<path d="M64 {y + 22}H496" class="hair"/>'
    body += (
        '<text x="64" y="590" class="mono" style="font-size:17px">RBAC-scoped · server-side apply · dry runs · read-only mode</text>'
        '<g transform="translate(528 236) scale(.64)">'
        '<rect x="0" y="0" width="960" height="500" rx="24" style="fill:var(--panel);stroke:var(--rule)"/>'
        f"{inner}</g>"
    )
    # librsvg and most preview renderers don't resolve CSS variables: write the colours out.
    body = re.sub(r"var\(--([a-z0-9-]+)(?:,[^)]*)?\)", lambda m: LIGHT[f"--{m.group(1)}"], body)
    return f'<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630">{body}</svg>'


# --- small marks -----------------------------------------------------------------------------

# The ry-ops mark, copied unchanged from ry-ops.dev (site/ry-ops.svg). Don't redraw it.
RYOPS_PATH = re.search(r' d="([^"]+)"', (Path(__file__).with_name("ry-ops.svg")).read_text()).group(
    1
)
RYOPS_BOX = "0 0 163.493 180.469"


def ryops(cls: str = "mark", title: str = "") -> str:
    """The ry-ops mark in the current text colour, so it follows light and dark mode."""
    label = f'role="img" aria-label="{escape(title)}"' if title else 'aria-hidden="true"'
    return f'<svg class="{cls}" viewBox="{RYOPS_BOX}" {label} focusable="false"><path fill="currentColor" d="{RYOPS_PATH}"/></svg>'


SUN = (
    '<svg class="sun ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4.5"/>'
    '<path d="M12 2v2.5M12 19.5V22M2 12h2.5M19.5 12H22M4.9 4.9l1.8 1.8M17.3 17.3l1.8 1.8M4.9 19.1l1.8-1.8M17.3 6.7l1.8-1.8"/></svg>'
)
MOON = '<svg class="moon ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z"/></svg>'


def _hex44(cx: float, cy: float, r: float, cls: str = "") -> str:
    c = f' class="{cls}"' if cls else ""
    return f'<polygon{c} points="{hexagon(cx, cy, r)}"/>'


# 44x44 line icons for the "Why this one" cards, one per README bullet, each with a small motion.
ICONS = {
    "rw": _hex44(15, 22, 9) + _hex44(29, 14, 9) + _hex44(29, 30, 9, "a pulse"),
    "k3s": '<path d="M22 5l15 8.5v17L22 39 7 30.5v-17z"/><path class="a" d="M17 16v12M17 22l9-6M17 22l9 6"/>',
    "checks": '<g class="eye"><path d="M5 22s6-10 17-10 17 10 17 10-6 10-17 10S5 22 5 22z"/><circle class="a" cx="22" cy="22" r="4.5"/></g>',
    "rollout": '<g class="spin"><path d="M35 22a13 13 0 1 1-4-9.4"/><path d="M31 6v7h-7"/></g><path class="a tick" d="M16 22l4 4 8-9"/>',
    "trouble": '<path d="M6 24h7l4-10 6 18 4-12 3 4h8"/><circle class="a pulse" cx="38" cy="24" r="2.2"/>',
    "apply": '<rect x="8" y="7" width="22" height="28" rx="3"/><path d="M13 14h12M13 20h9M13 26h11"/>'
    '<path class="a tick" d="M26 31l4 4 8-9"/>',
    "rbac": '<rect x="12" y="20" width="20" height="16" rx="2.5"/><path d="M16 20v-5a6 6 0 0 1 12 0v5"/>'
    '<circle class="a" cx="22" cy="28" r="2"/>',
    "wide": '<circle cx="22" cy="22" r="15"/><path d="M7 22h30M22 7c-5 5-5 25 0 30M22 7c5 5 5 25 0 30"/>'
    '<g class="spin"><circle class="a" cx="22" cy="7" r="2.2"/></g>',
    "build": _hex44(22, 14, 8) + _hex44(13, 29, 8) + _hex44(31, 29, 8) + '<path class="a tick" d="M18 22h8"/>',
    "clusters": '<rect x="6" y="9" width="20" height="14" rx="3"/><rect x="18" y="21" width="20" height="14" rx="3"/>'
    '<g class="sw"><circle class="a" cx="12" cy="16" r="2"/></g>',
    "self": '<path d="M8 30l8-8-8-8"/><path class="a cursor" d="M20 31h16"/>',
    "small": '<path d="M10 8h16l8 8v20H10z"/><path d="M26 8v8h8"/><g class="scroll"><path class="a" d="M15 22h14M15 27h10"/></g>',
}


def icon(name: str) -> str:
    return f'<svg class="ico" viewBox="0 0 44 44" aria-hidden="true" focusable="false">{ICONS[name]}</svg>'
