"""Build the GitHub Pages site: python3 site/build.py [OUTDIR] (default: _site).

Two pages and the files search and answer engines read:

- index.html: the landing page. Its words come from README.md (summary, example questions, why
  this one, safety, tools, resources and prompts, setup, troubleshooting, upcoming) and
  docs/PROVISIONING.md, and its numbers from the tool registry in k3s_mcp_server.server, so the
  site can't drift from the repository. The FAQ's questions are mine; every answer is a passage
  of the README, and tests/test_site.py checks that.
- tools/index.html: every tool, searchable, with the Kubernetes API call it makes and the RBAC it
  needs, from the registry and the table in docs/ARCHITECTURE.md.
- JSON-LD (one @graph per page), llms.txt, llms-full.txt, tools.json, sitemap.xml, robots.txt,
  404.html, the ry-ops mark as favicon and the social card (site/og.png).

python3 site/build.py --og redraws site/og.png from site/art.py (needs rsvg-convert) and stamps
site/og.json with the counts on it; tests/test_site.py fails when the stamp is out of date.
The .github/workflows/pages.yml workflow runs the build and deploys the result.
site/PLAYBOOK.md says how the site is put together and what each new ry-ops site must match.
"""

from __future__ import annotations

import contextlib
import html
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for _p in (ROOT / "src", HERE):
    sys.path.insert(0, str(_p))

import art  # noqa: E402

if "k3s_mcp_server.server" not in sys.modules:
    # Importing the server loads a kubeconfig. The site needs only the tool registry, so point it
    # at nothing (and keep its startup message out of the build log).
    _saved = {k: os.environ.get(k) for k in ("KUBECONFIG", "K3S_KUBECONFIG_DIR")}
    os.environ.update(dict.fromkeys(_saved, os.path.join(os.devnull, "none")))
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            from k3s_mcp_server import server as S  # noqa: E402
    finally:
        for _k, _v in _saved.items():
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v
else:
    from k3s_mcp_server import server as S  # noqa: E402

from k3s_mcp_server import resources as R  # noqa: E402

SITE = "https://ry-ops.github.io/k3s-mcp-server/"
REPO = "https://github.com/ry-ops/k3s-mcp-server"
BLOB = REPO + "/blob/main/"
RAW = "https://raw.githubusercontent.com/ry-ops/k3s-mcp-server/main/"
NAME = "k3s-mcp-server"
SLUG = "ry-ops/k3s-mcp-server"
BRAND = "ry-ops"
BRAND_URL = "https://ry-ops.dev"
PROXMOX = ("proxmox-mcp-server", "https://ry-ops.github.io/proxmox-mcp-server/")
TITLE = "k3s-mcp-server: run your K3s cluster from a conversation, within its RBAC"
STAR = (
    '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">'
    '<path d="M12 3.5l2.6 5.3 5.9.9-4.3 4.1 1 5.8L12 16.9l-5.2 2.7 1-5.8L3.5 9.7l5.9-.9z"/></svg>'
)

# README anchors that have a home on this page; any other #anchor links to the README.
ANCHORS = {"tools": "tools", "safety": "safety", "setup": "setup", "guides": "guides",
           "troubleshooting": "faq", "upcoming": "faq"}  # fmt: skip


def version() -> str:
    m = re.search(r'^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(), re.M)
    assert m, "no version in pyproject.toml"
    return m.group(1)


def modified() -> str:
    """The date of the last commit, so a rebuild of the same commit is byte-for-byte the same."""
    try:
        out = subprocess.run(
            ["git", "-C", str(ROOT), "log", "-1", "--format=%cs"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()  # fmt: skip
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", out):
            return out
    except (OSError, subprocess.CalledProcessError):
        pass
    return date.today().isoformat()


# --- README sections ---------------------------------------------------------------------------


def section(md: str, heading: str) -> str:
    """The body of the ## section whose heading contains heading, up to the next ## heading."""
    m = re.search(rf"^## [^\n]*{re.escape(heading)}[^\n]*\n(.*?)(?=^## |\Z)", md, re.M | re.S)
    assert m, f"no section {heading!r}"
    return m.group(1)


def subsection(md: str, heading: str) -> str:
    """The body of the ### section whose heading contains heading, up to the next ## or ###."""
    m = re.search(rf"^### [^\n]*{re.escape(heading)}[^\n]*\n(.*?)(?=^###? |\Z)", md, re.M | re.S)
    assert m, f"no subsection {heading!r}"
    return m.group(1)


def tagline_and_summary(readme: str) -> tuple[str, str]:
    """The README's opening line: the bold tagline and the sentence after it."""
    m = re.search(r'<p align="center"><b>(.+?)</b>\s*(.+?)</p>', readme, re.S)
    assert m and "MCP server" in m.group(2), "README lost its opening sentence"
    return m.group(1).strip(), re.sub(r"\s+", " ", m.group(2)).strip()


def table(md: str) -> list[list[str]]:
    """The rows of the first Markdown table in md, header row first, separator dropped."""
    rows: list[list[str]] = []
    for line in md.splitlines():
        if not line.startswith("|"):
            if rows:
                break
            continue
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip())[1:-1]]
        if not all(re.fullmatch(r":?-+:?", c) for c in cells):
            rows.append(cells)
    assert len(rows) > 1, "no table found"
    return rows


def bullets(md: str) -> list[tuple[str, str]]:
    """Top-level '- **Title.** text' or '- **Title:** text' bullets, as (title, text)."""
    out = []
    for line in md.splitlines():
        m = re.match(r"- \*\*(.+?)[.:,]?\*\*[.:]?\s*(.+)$", line)
        if m:
            out.append((m.group(1).rstrip(".,"), m.group(2)))
    assert out, "no bullets found"
    return out


def asks(readme: str) -> list[str]:
    """The example questions under 'What you can ask', with any note after them."""
    out = re.findall(r'^> \*"(.+?)"\*(.*)$', section(readme, "What you can ask"), re.M)
    assert out, "README lost its example questions"
    return [q + (f" {n.strip()}" if n.strip() else "") for q, n in out]


def chunks(md: str) -> list[str]:
    """Paragraphs, fenced code blocks and tables of md, in order."""
    lines, out, i = md.strip("\n").split("\n"), [], 0
    while i < len(lines):
        if not lines[i].strip():
            i += 1
        elif lines[i].startswith("```"):
            j = i + 1
            while not lines[j].startswith("```"):
                j += 1
            out.append("\n".join(lines[i : j + 1]))
            i = j + 1
        else:
            j = i
            while j < len(lines) and lines[j].strip() and not lines[j].startswith("```"):
                j += 1
            out.append("\n".join(lines[i:j]))
            i = j
    return out


def take(md: str, start: str, n: int) -> str:
    """n chunks of md, from the one that starts with start."""
    cs = chunks(md)
    for k, c in enumerate(cs):
        if c.startswith(start):
            return "\n\n".join(cs[k : k + n])
    raise AssertionError(f"no paragraph starting {start!r}")


def details(md: str) -> list[tuple[str, str]]:
    """<details> blocks as (summary, body)."""
    out = re.findall(r"<summary><b>(.+?)</b></summary>\n(.*?)</details>", md, re.S)
    assert out, "no <details> blocks"
    return [(s, b.strip()) for s, b in out]


# --- Markdown: the parts the README uses ---------------------------------------------------------

ITALIC = r"(?<![*\w])\*(?![\s*])(.+?)(?<![\s*])\*(?![*\w])"


def _link(url: str, depth: int = 0, base: str = "") -> str:
    if url.startswith(("http://", "https://")):
        return url
    if url.startswith("#"):
        home = ANCHORS.get(url[1:])
        return "../" * depth + "#" + home if home else REPO + url
    path, _, frag = url.partition("#")
    path = posixpath.normpath(posixpath.join(base, path))
    return BLOB + path + (f"#{frag}" if frag else "")


def inline(md: str, depth: int = 0, base: str = "") -> str:
    """Inline Markdown to HTML: code spans, bold, italics and links. Everything else is escaped."""
    codes: list[str] = []

    def stash(m: re.Match) -> str:
        codes.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00{len(codes) - 1}\x00"

    s = re.sub(r"`([^`]+)`", stash, md)
    s = html.escape(s, quote=False)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(ITALIC, r"<em>\1</em>", s)
    s = re.sub(
        r"\[([^\]]+)\]\(([^)\s]+)\)",
        lambda m: (
            f'<a href="{html.escape(_link(html.unescape(m.group(2)), depth, base))}">{m.group(1)}</a>'
        ),
        s,
    )
    return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], s)


def plain(md: str) -> str:
    """Markdown to plain text, for JSON-LD, llms.txt and meta tags."""
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", md)
    s = s.replace("**", "").replace("`", "")
    s = re.sub(ITALIC, r"\1", s)
    s = re.sub(r"^\s*- ", "", s, flags=re.M)
    return re.sub(r"\s+", " ", s).strip()


def blocks(md: str, depth: int = 0) -> str:
    """Block Markdown to HTML: paragraphs, bullet lists, fenced code and tables."""
    out = []
    for c in chunks(md):
        if c.startswith("```"):
            first, *body = c.split("\n")[:-1]
            lang = first[3:].strip()
            cls = f' class="language-{lang}"' if lang else ""
            out.append(f"<pre><code{cls}>{html.escape(chr(10).join(body))}</code></pre>")
        elif c.startswith("|"):
            rows = table(c)
            head = "".join(f'<th scope="col">{inline(h, depth)}</th>' for h in rows[0])
            body = "".join(
                "<tr>"
                + f'<th scope="row">{inline(r[0], depth)}</th>'
                + "".join(f"<td>{inline(x, depth)}</td>" for x in r[1:])
                + "</tr>"
                for r in rows[1:]
            )
            out.append(f'<table class="tbl stack"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>')
        elif c.startswith("- "):
            items = re.split(r"^- ", c, flags=re.M)[1:]
            out.append("<ul class=\"dots\">" + "".join(f"<li>{inline(' '.join(x.split()), depth)}</li>" for x in items) + "</ul>")
        else:
            out.append(f"<p>{inline(' '.join(c.split()), depth)}</p>")
    return "\n".join(out)


# --- Data from the registry ----------------------------------------------------------------------

ALL_TOOLS = S.TOOLS + S.PROVISIONING_TOOLS
NAMES = [t.name for t in ALL_TOOLS]
PROVISIONING = set(S.PROVISIONING_TOOLS_NAMES)
NODE_OPS = {"cordon_node", "uncordon_node", "taint_node", "drain_node"}
NO_CLUSTER = set(S.NO_CLUSTER_TOOLS) - PROVISIONING
CLUSTER = [n for n in NAMES if n not in S.NO_CLUSTER_TOOLS]
DEFAULT = [t.name for t in S.TOOLS]
READ_ONLY_MODE = [n for n in DEFAULT if n in S.READ_ONLY_MODE_TOOLS]


def is_read(name: str) -> bool:
    return name in S.READ_TOOLS


def is_destructive(name: str) -> bool:
    return not is_read(name) and name in S.DESTRUCTIVE


_CLUSTER_READ = sum(is_read(n) for n in CLUSTER)
_DESTRUCTIVE = sum(is_destructive(n) for n in NAMES)


class C:
    """The numbers the site prints, all from the registry."""

    ALL = len(NAMES)
    DEFAULT = len(DEFAULT)
    CLUSTER = len(CLUSTER)
    CLUSTER_READ = _CLUSTER_READ
    CLUSTER_WRITE = CLUSTER - _CLUSTER_READ
    PROVISIONING = len(PROVISIONING)
    READ_ONLY = len(READ_ONLY_MODE)
    DESTRUCTIVE = _DESTRUCTIVE
    RESOURCES = len(R.RESOURCES) + len(R.TEMPLATES)
    PROMPTS = len(R.PROMPTS)


# The README's tool table groups tools with an emoji. Each gets a name and an anchor here.
GROUPS = {
    "👀": ("look", "Look"),
    "✏️": ("change", "Change"),
    "🐮": ("k3s", "K3s kinds"),
    "🛡️": ("access", "Permissions"),
    "🩺": ("health", "Health"),
    "📖": ("schema", "Schema"),
    "🔀": ("clusters", "Switch clusters"),
    "🏗️": ("build", "Build clusters"),
}  # fmt: skip


def tool_table(readme: str) -> list[tuple[str, list[str], str]]:
    """The README's tool table as (emoji, tool names, what it does)."""
    body = section(readme, "🧰 Tools").split("### ")[0]
    rows = table(body[body.index("| |") :])[1:]
    out = [(e, re.findall(r"`([a-z0-9_]+)`", t), d) for e, t, d in rows]
    for e, _, _ in out:
        assert e in GROUPS, f"no group for {e!r}"
    return out


def group_of(readme: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for e, names, _ in tool_table(readme):
        for n in names:
            assert n not in out, f"{n} is in two README rows"
            out[n] = e
    missing = [n for n in NAMES if n not in out]
    assert not missing, f"README tool table lacks {missing}"
    return out


def architecture() -> dict[str, tuple[str, str]]:
    """Each tool's Kubernetes API call and RBAC, from docs/ARCHITECTURE.md's table."""
    doc = (ROOT / "docs" / "ARCHITECTURE.md").read_text()
    rows = table(section(doc, "Tools and the API calls behind them"))[1:]
    out: dict[str, tuple[str, str]] = {}
    for tools_cell, api, rbac in rows:
        extra = re.sub(r"`[a-z0-9_]+`|[/·]", "", tools_cell).strip()
        for n in re.findall(r"`([a-z0-9_]+)`", tools_cell):
            if n in out:  # a second row, such as "for StatefulSets and DaemonSets"
                a, r = out[n]
                label = extra[:1].upper() + extra[1:]
                out[n] = (f"{a}. {label}: {api}", f"{r}; {label}: {rbac}")
            else:
                out[n] = (api, rbac)
    return out


def first_sentence(text: str) -> str:
    s = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text.strip())[0]
    return s if s.endswith((".", "!", "?")) else s + "."


DESCRIPTIONS = {t.name: t.description for t in ALL_TOOLS}


def short(name: str) -> str:
    return first_sentence(DESCRIPTIONS[name])


def tools(readme: str) -> list[dict]:
    groups, arch = group_of(readme), architecture()
    out = []
    order = list(GROUPS)
    for name in sorted(NAMES, key=lambda n: (order.index(groups[n]), NAMES.index(n))):
        api, rbac = arch.get(name, ("", ""))
        gid, gtitle = GROUPS[groups[name]]
        opt_in = []
        if name in PROVISIONING:
            opt_in.append("K3S_PROVISIONING=true")
        if name in NODE_OPS:
            opt_in.append("deploy/rbac-node-ops.yaml")
        out.append(
            {
                "name": name,
                "group": gid,
                "group_title": gtitle,
                "kind": "read" if is_read(name) else ("write, destructive" if is_destructive(name) else "write"),
                "read_only": is_read(name),
                "destructive": is_destructive(name),
                "in_read_only_mode": name in S.READ_ONLY_MODE_TOOLS,
                "opt_in": opt_in,
                "needs_cluster": name not in S.NO_CLUSTER_TOOLS,
                "summary": short(name),
                "description": DESCRIPTIONS[name],
                "kubernetes_api": plain(api),
                "rbac": plain(rbac),
                "_api_md": api,
                "_rbac_md": rbac,
            }
        )
    return out


def kind(name: str) -> str:
    if is_read(name):
        return '<span class="k read">read-only</span>'
    if is_destructive(name):
        return '<span class="k destructive">destructive</span>'
    return '<span class="k write">write</span>'


def call(name: str) -> str:
    return f'<span class="call"><code>{name}</code>{kind(name)}</span>'


# --- Shared page parts --------------------------------------------------------------------------

CSS = (HERE / "style.css").read_text()
FONT = "fonts/schibsted-grotesk-latin-wght-normal.woff2"
ORG_ID = SITE + "#ry-ops"
ORG = {
    "@type": "Organization", "@id": ORG_ID, "name": BRAND, "url": BRAND_URL,
    "logo": {"@type": "ImageObject", "url": SITE + "ry-ops.png", "width": 512, "height": 512},
    "sameAs": ["https://github.com/ry-ops"],
}  # fmt: skip


def ld_script(graph: list[dict]) -> str:
    blob = json.dumps({"@context": "https://schema.org", "@graph": graph}, ensure_ascii=False)
    # "</" can't appear inside a script element; JSON allows "<\/" for it.
    return '<script type="application/ld+json">' + blob.replace("</", "<\\/") + "</script>"


def head(
    *, title: str, desc: str, url: str, depth: int, graph: list[dict], og_alt: str, robots: str = ""
) -> str:
    up = "../" * depth
    css = CSS.replace("url(fonts/", f"url({up}fonts/")
    robots = robots or "index, follow, max-image-preview:large, max-snippet:-1"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<meta name="description" content="{html.escape(desc)}">
<link rel="canonical" href="{url}">
<meta name="robots" content="{robots}">
<meta name="author" content="{BRAND}">
<meta name="color-scheme" content="light dark">
<meta name="theme-color" media="(prefers-color-scheme: light)" content="#f2f0e9">
<meta name="theme-color" media="(prefers-color-scheme: dark)" content="#181715">
<meta property="og:type" content="website">
<meta property="og:site_name" content="{NAME} by {BRAND}">
<meta property="og:locale" content="en_US">
<meta property="og:title" content="{html.escape(title)}">
<meta property="og:description" content="{html.escape(desc)}">
<meta property="og:url" content="{url}">
<meta property="og:image" content="{SITE}og.png">
<meta property="og:image:type" content="image/png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="{html.escape(og_alt)}">
<meta property="og:logo" content="{SITE}ry-ops.png">
<meta property="article:author" content="{BRAND_URL}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{html.escape(title)}">
<meta name="twitter:description" content="{html.escape(desc)}">
<meta name="twitter:image" content="{SITE}og.png">
<meta name="twitter:image:alt" content="{html.escape(og_alt)}">
<link rel="icon" href="{up}favicon.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="{up}ry-ops.png">
<link rel="author" href="{BRAND_URL}">
<link rel="alternate" type="text/plain" title="llms.txt" href="{up}llms.txt">
<link rel="alternate" type="application/json" title="Every tool, as JSON" href="{up}tools.json">
<link rel="preload" href="{up}{FONT}" as="font" type="font/woff2" crossorigin>
<script>try{{var t=localStorage.getItem("theme");if(t)document.documentElement.dataset.theme=t;if(localStorage.getItem("motion")==="off")document.documentElement.classList.add("still")}}catch(e){{}}document.documentElement.classList.add("js")</script>
{ld_script(graph)}
<style>{css}</style>
<script src="{up}site.js" defer></script>
</head>"""


def header(depth: int) -> str:
    links = [
        ("#ask", "Ask it", True),
        ("#how", "How it works", True),
        ("#safety", "Safety", False),
        ("tools/", "Tools", False),
        ("#setup", "Install", False),
        ("#faq", "FAQ", True),
    ]
    items = []
    for href, label, opt in links:
        cur = ""
        if depth:
            href, cur = ("./", ' aria-current="page"') if href == "tools/" else ("../" + href, "")
        items.append(f'<li{" class=opt" if opt else ""}><a href="{href}"{cur}>{label}</a></li>')
    home = "../" if depth else "./"
    return f"""<body>
<a class="skip" href="#main">Skip to content</a>
<header class="top">
<div class="wrap">
<a class="by" href="{BRAND_URL}" title="ry-ops.dev">{art.ryops("mark", "ry-ops")}</a>
<span class="sep" aria-hidden="true">/</span>
<a class="brand" href="{home}">{NAME}</a>
<nav aria-label="Main"><ul>
{chr(10).join(items)}
</ul></nav>
<a class="star" href="{REPO}" title="Star {NAME} on GitHub">{STAR}<span class="w">Star</span><span class="n" data-stars="{SLUG}"></span></a>
<button class="toggle" type="button" aria-label="Dark theme" aria-pressed="false">{art.SUN}{art.MOON}</button>
</div>
</header>"""


def share(url: str, text: str) -> str:
    """Plain share-intent links: no third-party scripts, nothing loads until someone clicks."""
    u, t = quote(url, safe=""), quote(text, safe="")
    links = [
        ("X", f"https://x.com/intent/tweet?text={t}&url={u}"),
        ("LinkedIn", f"https://www.linkedin.com/sharing/share-offsite/?url={u}"),
        ("Bluesky", f"https://bsky.app/intent/compose?text={t}%20{u}"),
        ("Hacker News", f"https://news.ycombinator.com/submitlink?u={u}&t={t}"),
        ("Reddit", f"https://www.reddit.com/submit?url={u}&title={t}"),
    ]
    a = "".join(
        f'<a href="{html.escape(h)}" target="_blank" rel="noopener noreferrer">{n}<span class="sr"> (opens in a new tab)</span></a>'
        for n, h in links
    )
    return (
        f'<aside class="share" aria-label="Share this page"><span class="lbl">Share</span>{a}'
        f'<button class="copylink" type="button" data-url="{url}">Copy link</button>'
        f'<button class="native" type="button" data-url="{url}">Share…</button>'
        f'<a class="star" href="{REPO}">{STAR}Star on GitHub<span class="n" data-stars="{SLUG}"></span></a></aside>'
    )


def footer(ver: str, depth: int, url: str = SITE, text: str = TITLE) -> str:
    up = "../" * depth
    docs = [
        ("Quick start", BLOB + "docs/QUICKSTART.md"),
        ("Clients", BLOB + "docs/CLIENTS.md"),
        ("Building clusters", BLOB + "docs/PROVISIONING.md"),
        ("Architecture", BLOB + "docs/ARCHITECTURE.md"),
        ("RBAC manifest", BLOB + "deploy/rbac.yaml"),
    ]
    project = [
        ("Releases", REPO + "/releases"),
        ("Changelog", BLOB + "CHANGELOG.md"),
        ("Roadmap", BLOB + "ROADMAP.md"),
        ("Issues", REPO + "/issues"),
        (PROXMOX[0], PROXMOX[1]),
    ]
    machine = [
        ("Every tool", up + "tools/" if depth == 0 else "./"),
        ("llms.txt", up + "llms.txt"),
        ("llms-full.txt", up + "llms-full.txt"),
        ("tools.json", up + "tools.json"),
        ("sitemap.xml", up + "sitemap.xml"),
    ]

    def col(title: str, links: list[tuple[str, str]]) -> str:
        lis = "".join(f'<li><a href="{h}">{t}</a></li>' for t, h in links)
        return f"<div><h2>{title}</h2><ul>{lis}</ul></div>"

    return f"""<footer>
<div class="wrap">
{share(url, text)}
<div class="cols">
<div class="me">
<a class="by big" href="{BRAND_URL}">{art.ryops("mark")}<span>ry-ops</span></a>
<p>Hi, I'm Ryan, and ry-ops is the name I make things under. I build small tools for the computers and gadgets I use and share them openly, so anyone can see how they work. {NAME} lets an AI assistant like Claude check on and fix the apps running on a K3s cluster, a lightweight way to run apps across a few computers, and it can only do what you've allowed it to. You'll find more of my work at <a href="{BRAND_URL}">ry-ops.dev</a>.</p>
<p>This page rebuilds itself from {NAME}'s own instructions and code every time I make a change, so it always matches the latest version. You're looking at version {ver}. It's free for anyone to use under the MIT license.</p>
</div>
{col("Docs", docs)}
{col("Project", project)}
{col("For machines", machine)}
</div>
<p class="legal"><a href="{BRAND_URL}">ry-ops.dev</a> · <a href="{REPO}">Source on GitHub</a> · K3s is a CNCF project and Kubernetes is a registered trademark of the Linux Foundation. This project is independent and not affiliated with either.</p>
</div>
</footer>
</body>
</html>
"""


def site_nodes(desc: str) -> list[dict]:
    return [
        {"@type": "WebSite", "@id": SITE + "#website", "url": SITE, "name": NAME, "description": desc, "inLanguage": "en", "publisher": {"@id": ORG_ID}},
        ORG,
    ]  # fmt: skip


# --- Landing page ----------------------------------------------------------------------------

WHY_ICONS = {
    "Reads and writes, 80 tools": "rw",
    "Knows K3s": "k3s",
    "Checks before it acts": "checks",
    "Safe rollouts": "rollout",
    "Built for troubleshooting": "trouble",
    "Apply like kubectl": "apply",
    "Least privilege, ready to apply": "rbac",
    "Cluster-wide by default": "wide",
    "Builds clusters too": "build",
    "Any client, any number of clusters": "clusters",
    "Checks itself first": "self",
    "Small enough to read": "small",
}

# Four of the README's example questions, with the tools that answer them.
CHAT = [
    ("Why is the api pod crash-looping? Show me its restarts and last 100 log lines.", ["describe_pod", "get_logs"]),
    ("Scale `web` to 3 replicas.", ["scale_deployment"]),
    ("Create this deployment. (paste the YAML)", ["diff_manifest", "apply_manifest"]),
    ("Build a K3s cluster called lab2 on these three VMs. (with `K3S_PROVISIONING=true`)", ["plan_cluster", "create_cluster"]),
]  # fmt: skip

# How a call travels, from docs/ARCHITECTURE.md. The third item marks the checks.
PIPE = [
    ("Your MCP client", "Claude Code, Claude Desktop or any stdio MCP client.", False),
    ("stdio", "JSON-RPC over the server's stdin and stdout. No port, no daemon.", False),
    ("Schema check", "Arguments that don't match the tool's input schema are rejected before it runs.", True),
    ("Read-only switch", "With K3S_READ_ONLY=true only the reading tools are listed, and the others are refused.", True),
    ("Router", "Fills in the default namespace and hands the call to the one handler for that tool.", False),
    ("API server and RBAC", "The kubeconfig's identity is allowed, or gets 403 Forbidden. The server never checks permissions itself.", True),
]  # fmt: skip

OUTCOMES = [
    ("scale_deployment web", "pass", "allowed", "The scoped identity has edit in default, so the API server patches the scale and two pods are scheduled."),
    ("apply_manifest + dry_run", "hold", "dry run", "Server-side apply with dryRun=All: the API server answers what would change, and saves nothing."),
    ("delete_resource in kube-system", "stop", "403 Forbidden", "No edit binding there, so the API server refuses it. The error names the identity and the verb."),
]  # fmt: skip

# The RBAC matrix: what the service account from deploy/rbac.yaml may do where (README, Safety).
MATRIX_COLS = ["Namespaces you bind to edit", "Every other namespace"]
MATRIX = [
    ("Read pods, deployments, events, logs", ("yes", "allowed"), ("yes", "allowed")),
    ("Scale, patch, apply, restart, delete", ("yes", "allowed"), ("no", "403 Forbidden")),
    ("Secrets", ("part", "names, types and keys, never values"), ("no", "not readable")),
    ("Cordon, taint and drain nodes", ("part", "only with rbac-node-ops.yaml"), ("part", "only with rbac-node-ops.yaml")),
    ("Build clusters over SSH", ("part", "only with K3S_PROVISIONING=true"), ("part", "outside RBAC: your SSH key")),
]  # fmt: skip

FAQ_PASSAGES = [
    # (question, where the answer is in the README)
    ("Which MCP clients does it work with?", ("bullet", "Why this one", "Any client, any number of clusters")),
    ("Can it change things, or only read?", ("bullet", "Why this one", "Reads and writes, 80 tools")),
    ("Is it safe to connect to my cluster?", ("sentences", "🔒 Safety", "The server can do whatever", 3)),
    ("Can it read my Secrets?", ("line", "🔒 Safety", "Read")),
    ("Can it delete things outside the namespaces I choose?", ("line", "🔒 Safety", "Write")),
    ("Can it build a K3s cluster for me?", ("bullet", "Why this one", "Builds clusters too")),
    ("What do I need to run it?", ("para", "🚀 Setup", "You need")),
    ("Why do I get 403 Forbidden?", ("details", "403 Forbidden")),
    ('What does "Kubeconfig not found" mean?', ("details", '"Kubeconfig not found"')),
    ("Why do I get connection refused or timeouts?", ("details", "Connection refused or timeouts")),
    ("Why did an apply fail with a conflict?", ("details", "Apply failed with a conflict")),
    ("Why don't the tools show up in Claude?", ("details", "Tools don't show up in Claude")),
    ("What's planned next?", ("upcoming",)),
]


def faq(readme: str) -> list[tuple[str, str]]:
    """The FAQ: my questions, each answered by a README passage, word for word."""
    trouble = dict(details(section(readme, "Troubleshooting")))
    out = []
    for q, where in FAQ_PASSAGES:
        if where[0] == "bullet":
            found = dict(bullets(section(readme, where[1])))
            a = found[where[2]]
        elif where[0] == "line":
            found = dict(bullets(section(readme, where[1])))
            a = f"**{where[2]}** {found[where[2]]}"
        elif where[0] == "sentences":
            para = " ".join(take(section(readme, where[1]), where[2], 1).split())
            a = " ".join(re.split(r"(?<=[.!?])\s+(?=[A-Z`[])", para)[: where[3]])
        elif where[0] == "para":
            a = take(section(readme, where[1]), where[2], 1)
        elif where[0] == "details":
            a = trouble[where[1]]
        else:
            items = re.findall(r"^- \[ \] (.+)$", section(readme, "Upcoming"), re.M)
            assert items, "README lost its upcoming list"
            a = " ".join(items)
        out.append((q, a))
    return out


def setup_steps(readme: str) -> tuple[list[tuple[str, str, str]], str]:
    """The install as HowTo steps [(title, html, plain text)] and what follows them, as html."""
    safety, setup = section(readme, "🔒 Safety"), section(readme, "🚀 Setup")
    raw = [
        ("Make a scoped kubeconfig", take(safety, "Apply it with your admin kubeconfig", 3)),
        ("Install it and check the connection", take(setup, "You need", 2)),
        ("Connect Claude Code", take(setup, "**Connect Claude Code**", 2)),
        ("Or connect Claude Desktop", take(setup, "**Or Claude Desktop.**", 3)),
    ]
    steps = [(t, blocks(md), plain(chunks(md)[0])) for t, md in raw]
    after = take(setup, "**To build clusters too,**", 4)
    return steps, blocks(after)


def tool_chips(rows: list[dict]) -> str:
    """Every tool as a chip, grouped, with the switches that offer it."""
    out = []
    for gid, gtitle in GROUPS.values():
        mine = [r for r in rows if r["group"] == gid]
        chips = "".join(
            f'<a href="tools/#{r["name"]}" class="tc {"r" if r["read_only"] else "d" if r["destructive"] else "w"}"'
            f' data-ro="{int(r["in_read_only_mode"])}" data-prov="{int(r["name"] in PROVISIONING)}"'
            f' title="{html.escape(r["summary"])}">{r["name"]}</a>'
            for r in mine
        )
        out.append(
            f'<div class="tg" id="g-{gid}"><h3>{html.escape(gtitle)} <span>{len(mine)}</span></h3><div>{chips}</div></div>'
        )
    modes = [
        ("Default", "default", C.DEFAULT, "no switches: every tool but the cluster builders", True),
        ("K3S_READ_ONLY=true", "ro", C.READ_ONLY, "only the tools that read, plus use_cluster", False),
        ("K3S_PROVISIONING=true", "prov", C.ALL, "adds the eight tools that build and run clusters over SSH", False),
    ]
    buttons = "".join(
        f'<button class="chip" type="button" data-mode="{m}" data-total="{n}" data-env="{html.escape(e)}" '
        f'aria-pressed="{str(on).lower()}">{html.escape(label)}</button>'
        for label, m, n, e, on in modes
    )
    legend = (
        '<p class="legend"><span class="tc r">read-only</span><span class="tc w">write</span>'
        '<span class="tc d">destructive</span></p>'
    )
    return f"""<div class="toolbar" role="group" aria-label="Preview which tools a setting offers">
<span class="lbl">Offer</span>{buttons}
<p class="sum" aria-live="polite"><b>{C.DEFAULT}</b> tools · <span class="env">{modes[0][3]}</span></p>
</div>
{legend}
<div class="matrix" data-mode="default">{"".join(out)}</div>"""


def landing(readme: str, ver: str, rows: list[dict]) -> str:
    tagline, summary = tagline_and_summary(readme)
    desc = (
        f"Open-source MCP server that lets Claude and other AI assistants run a K3s cluster: {C.ALL} tools, "
        f"{C.CLUSTER_READ} that only read and {C.CLUSTER_WRITE} that change things, scoped by your kubeconfig's "
        "RBAC, with server-side apply, dry runs, read-only mode and cluster building over SSH."
    )
    why = bullets(section(readme, "Why this one"))
    for t, _ in why:
        assert t in WHY_ICONS, f"no icon for {t!r}"
    safety = section(readme, "🔒 Safety")
    safety_intro = take(safety, "The server can do whatever", 1)
    layers = bullets(safety)
    approval = take(safety, "**Keep your MCP client", 1)
    k3s_rows = [r for r in tool_table(readme) if r[0] == "🐮"]
    knows = dict(why)["Knows K3s"]
    prov = (ROOT / "docs" / "PROVISIONING.md").read_text()
    prov_intro = take(prov, "k3s-mcp-server can build", 1)
    prov_ask = re.search(r'^> \*"(.+?)"\*$', prov, re.M)
    assert prov_ask, "PROVISIONING.md lost its example"
    prov_steps = re.findall(r"^\d\. (.+)$", prov.split("\n## ")[0], re.M)
    assert len(prov_steps) == 4, "PROVISIONING.md lost its four steps"
    prov_off = take(section(prov, "Turn it on"), "`plan_cluster`, `create_cluster`", 1)
    day2 = [r for r in tool_table(readme) if r[0] == "🏗️"]
    rp = section(readme, "🧰 Tools")
    rp = rp[rp.index("### Resources and prompts") :]
    rp_intro = take(rp.split("\n", 1)[1], "Clients that support", 1)
    res_rows = table(rp)
    prompt_rows = table(rp[rp.index("| Prompt") :])
    steps, after = setup_steps(readme)
    env_rows = table(section(readme, "🚀 Setup")[section(readme, "🚀 Setup").index("| Variable") :])
    faqs = faq(readme)
    questions = asks(readme)
    for q, _ in CHAT:
        assert q in questions, f"README lost the question {q!r}"
    modified_on = modified()

    app_id, page_id = SITE + "#app", SITE + "#webpage"
    graph = [
        *site_nodes(desc),
        {
            "@type": "WebPage", "@id": page_id, "url": SITE, "name": TITLE, "description": desc, "inLanguage": "en",
            "isPartOf": {"@id": SITE + "#website"}, "about": {"@id": app_id}, "mainEntity": {"@id": app_id},
            "author": {"@id": ORG_ID}, "publisher": {"@id": ORG_ID},
            "primaryImageOfPage": {"@type": "ImageObject", "url": SITE + "og.png", "width": 1200, "height": 630},
            "dateModified": modified_on,
            "speakable": {"@type": "SpeakableSpecification", "cssSelector": ["#top-h", ".hero .lede", ".faq h3", ".faq p"]},
            "mentions": {"@type": "SoftwareApplication", "name": PROXMOX[0], "url": PROXMOX[1], "author": {"@id": ORG_ID}},
            "breadcrumb": {"@type": "BreadcrumbList", "itemListElement": [{"@type": "ListItem", "position": 1, "name": NAME, "item": SITE}]},
        },
        {
            "@type": "SoftwareApplication", "@id": app_id, "name": NAME, "alternateName": "K3s MCP Server",
            "description": plain(summary), "url": SITE,
            "applicationCategory": "DeveloperApplication", "applicationSubCategory": "Model Context Protocol server",
            "operatingSystem": "Linux, macOS, Windows", "softwareVersion": ver,
            "softwareRequirements": "Python 3.10+ with uv; a K3s or Kubernetes API server you can reach",
            "license": "https://opensource.org/licenses/MIT", "isAccessibleForFree": True,
            "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
            "downloadUrl": REPO + "/releases/latest", "installUrl": SITE + "#setup",
            "releaseNotes": BLOB + "CHANGELOG.md",
            "softwareHelp": {"@type": "CreativeWork", "url": BLOB + "docs/QUICKSTART.md"},
            "image": SITE + "og.png", "screenshot": SITE + "og.png", "sameAs": [REPO],
            "author": {"@id": ORG_ID}, "publisher": {"@id": ORG_ID},
            "featureList": [
                f"{C.CLUSTER} cluster tools: {C.CLUSTER_READ} read, {C.CLUSTER_WRITE} change",
                f"{C.PROVISIONING} opt-in tools that build and run K3s clusters over SSH",
                f"{C.RESOURCES} MCP resources and {C.PROMPTS} prompts",
                *[f"{t}: {plain(d)}" for t, d in why],
            ],
            "keywords": "K3s, Kubernetes, MCP, Model Context Protocol, Claude, AI assistant, kubectl, RBAC, homelab, DevOps",
        },
        {
            "@type": "SoftwareSourceCode", "@id": SITE + "#source", "name": NAME, "codeRepository": REPO,
            "programmingLanguage": {"@type": "ComputerLanguage", "name": "Python"}, "runtimePlatform": "Python 3.10+",
            "license": "https://opensource.org/licenses/MIT", "targetProduct": {"@id": app_id},
            "author": {"@id": ORG_ID}, "version": ver,
        },
        {
            "@type": "FAQPage", "@id": SITE + "#faq", "isPartOf": {"@id": page_id},
            "mainEntity": [
                {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": plain(a)}}
                for q, a in faqs
            ],
        },
        {
            "@type": "HowTo", "@id": SITE + "#setup", "name": "How to connect Claude to a K3s cluster with k3s-mcp-server",
            "description": "Make a scoped kubeconfig, install the server, check the connection and add it to your MCP client.",
            "tool": [{"@type": "HowToTool", "name": "Python 3.10+ with uv"}, {"@type": "HowToTool", "name": "A K3s cluster and its admin kubeconfig"}],
            "step": [
                {"@type": "HowToStep", "position": i, "name": t, "text": p, "url": f"{SITE}#step-{i}"}
                for i, (t, _, p) in enumerate(steps, 1)
            ],
        },
    ]  # fmt: skip

    facts = [
        (C.ALL, "tools in all"),
        (C.CLUSTER_READ, "cluster tools that only read"),
        (C.CLUSTER_WRITE, "that change things, within RBAC"),
        (C.PROVISIONING, "build and run clusters, opt-in"),
        (C.RESOURCES, "MCP resources, plus 3 prompts" if C.PROMPTS == 3 else "MCP resources"),
    ]
    fact_lis = "".join(f'<li><b data-count="{n}">{n}</b><span>{w}</span></li>' for n, w in facts)
    fact_lis += f"<li><b>v{ver}</b><span>version on main, MIT</span></li>"

    chat = "".join(
        f'<li><p class="q">{inline(q)}</p><div class="calls">{"".join(call(n) for n in names)}</div>'
        f'<p class="a">{html.escape(short(names[-1]))}</p></li>'
        for q, names in CHAT
    )
    ticker = "".join(f"<li>{inline(a)}</li>" for a in questions)
    ticker += "".join(f'<li aria-hidden="true">{inline(a)}</li>' for a in questions)
    pipe = "".join(
        f"<li{' class=gate' if gate else ''}><h3>{t}</h3><p>{d}</p></li>" for t, d, gate in PIPE
    )
    outcomes = "".join(
        f'<li><code>{c}</code><span class="st {s}">{label}</span><p>{d}</p></li>'
        for c, s, label, d in OUTCOMES
    )
    cards = "".join(
        f'<li><span class="n">{i:02d}</span>{art.icon(WHY_ICONS[t])}<h3>{html.escape(t)}</h3><p>{inline(d)}</p></li>'
        for i, (t, d) in enumerate(why, 1)
    )
    marks = {"yes": "✓", "no": "×", "part": "~"}
    matrix_rows = "".join(
        f'<tr><th scope="row">{html.escape(what)}</th>'
        + "".join(
            f'<td class="m {k}"><span class="mk" aria-hidden="true">{marks[k]}</span>{html.escape(v)}</td>'
            for k, v in cells
        )
        + "</tr>"
        for what, *cells in MATRIX
    )
    layer_lis = "".join(
        f'<li><span class="n">{i:02d}</span><h3>{html.escape(t)}</h3><p>{inline(d)}</p></li>'
        for i, (t, d) in enumerate(layers, 1)
    )
    k3s_trs = "".join(
        f'<tr><th scope="row">{" · ".join(f"<code>{n}</code>" for n in names)}</th><td>{inline(d)}</td></tr>'
        for _, names, d in k3s_rows
    )
    day2_trs = "".join(
        f'<tr><th scope="row">{" · ".join(f"<code>{n}</code>" for n in names)}</th><td>{inline(d)}</td></tr>'
        for _, names, d in day2
    )
    prov_lis = "".join(f"<li>{inline(s, base='docs')}</li>" for s in prov_steps)
    res_trs = "".join(
        f'<tr><th scope="row">{inline(a)}</th><td>{inline(b)}</td></tr>' for a, b in res_rows[1:]
    )
    prompt_trs = "".join(
        f'<tr><th scope="row">{inline(a)}</th><td>{inline(b)}</td><td>{inline(c)}</td></tr>'
        for a, b, c in prompt_rows[1:]
    )
    env_trs = "".join(
        f'<tr><th scope="row">{inline(a)}</th><td>{inline(b)}</td><td>{inline(c)}</td></tr>'
        for a, b, c in env_rows[1:]
    )
    step_lis = "".join(
        f'<li id="step-{i}"><div><h3>{html.escape(t)}</h3>{b}</div></li>'
        for i, (t, b, _) in enumerate(steps, 1)
    )
    faq_items = "".join(
        f'<div id="faq-{i}"><h3>{html.escape(q)}</h3>{blocks(a)}</div>' for i, (q, a) in enumerate(faqs, 1)
    )
    og_alt = (
        f"k3s-mcp-server by ry-ops: run your K3s cluster from a conversation. {C.ALL} tools: "
        f"{C.CLUSTER_READ} cluster tools that only read, {C.CLUSTER_WRITE} that change things within RBAC."
    )

    return f"""{head(title=TITLE, desc=desc, url=SITE, depth=0, graph=graph, og_alt=og_alt)}
{header(0)}
<main id="main">

<section class="hero" aria-labelledby="top-h">
<div class="wrap">
<span class="run"><b>000</b> / <a href="{BRAND_URL}">ry-ops</a> / {NAME} / v{ver}</span>
<h1 id="top-h">{html.escape(tagline.rsplit(" from ", 1)[0])} <em>from {html.escape(tagline.rsplit(" from ", 1)[1])}</em></h1>
<p class="lede">{inline(summary)} Your kubeconfig's RBAC decides what every call may do.</p>
<ul class="cta">
<li><a class="btn on" href="#setup">Install it</a></li>
<li><a class="btn" href="{REPO}">{STAR}Star on GitHub<span class="n" data-stars="{SLUG}"></span></a></li>
<li><a class="btn" href="tools/">Browse all {C.ALL} tools</a></li>
</ul>
<figure class="heroart">
{art.hero_wide()}
{art.hero_narrow()}
<button class="motion" type="button" aria-pressed="false">Pause motion</button>
</figure>
<ul class="facts">{fact_lis}</ul>
</div>
</section>

<section class="band" id="ask" aria-labelledby="ask-h">
<div class="wrap">
<span class="run"><b>001</b> / What you can ask</span>
<div class="split">
<div>
<h2 id="ask-h">What can you ask it?</h2>
<p class="intro">Anything your cluster's API can answer or do, in plain English. The assistant picks the tools, and each one is labelled read-only, write or destructive, so your client can ask you before every change.</p>
</div>
<ol class="chat" data-reveal aria-label="Four questions and the tools that answer them">{chat}</ol>
</div>
</div>
<div class="ticker"><ul aria-label="More things to ask">{ticker}</ul></div>
</section>

<section class="band alt" id="how" aria-labelledby="how-h">
<div class="wrap">
<span class="run"><b>002</b> / How a call travels</span>
<h2 id="how-h">What happens to every tool call?</h2>
<p class="intro">It passes the server's own checks, then the Kubernetes API server decides. The server holds no permissions of its own and adds no checks beyond the read-only switch: the kubeconfig's RBAC is the boundary, so a model can't talk its way past it.</p>
<div class="pipebox"><ol class="pipe">{pipe}</ol><span class="packet" aria-hidden="true"></span></div>
<ol class="outcomes" data-reveal aria-label="Three calls and how they end">{outcomes}</ol>
</div>
</section>

<section class="band" id="why" aria-labelledby="why-h">
<div class="wrap">
<span class="run"><b>003</b> / Why this one</span>
<h2 id="why-h">Why use this K3s MCP server?</h2>
<p class="intro">{len(why)} reasons, straight from the README. Each one is in the code, and the tests check it.</p>
<ul class="cards" data-reveal>{cards}</ul>
</div>
</section>

<section class="band alt" id="safety" aria-labelledby="safety-h">
<div class="wrap">
<span class="run"><b>004</b> / Least privilege</span>
<h2 id="safety-h">How does it stay inside the limits you set?</h2>
<p class="intro">{inline(safety_intro)}</p>
<ul class="cards layers" data-reveal>{layer_lis}</ul>
<table class="tbl matrix-t">
<caption>In short: what that service account may do, and where</caption>
<thead><tr><th scope="col">Action</th>{"".join(f'<th scope="col">{html.escape(c)}</th>' for c in MATRIX_COLS)}</tr></thead>
<tbody>{matrix_rows}</tbody>
</table>
<div class="warn" role="note"><p>{inline(approval)}</p></div>
<p style="margin-top:18px"><a href="{BLOB}deploy/rbac.yaml">deploy/rbac.yaml</a> · <a href="{BLOB}deploy/rbac-node-ops.yaml">deploy/rbac-node-ops.yaml</a> · <a href="#step-1">Make the scoped kubeconfig</a></p>
</div>
</section>

<section class="band" id="tools" aria-labelledby="tools-h">
<div class="wrap">
<span class="run"><b>005</b> / {C.ALL} tools, {len(GROUPS)} kinds</span>
<h2 id="tools-h">Which parts of the cluster can it reach?</h2>
<p class="intro">Workloads, networking, storage, RBAC, autoscaling, disruption budgets, quotas, endpoints, logs, events and any custom resource. {C.CLUSTER_READ} cluster tools only look; {C.CLUSTER_WRITE} change something, and {C.DESTRUCTIVE} of those are hard to undo. Pick a setting to see which tools your client is offered.</p>
{tool_chips(rows)}
<p style="margin-top:22px"><a href="tools/">Every tool, with the API call it makes and the RBAC it needs</a> · <a href="{BLOB}docs/ARCHITECTURE.md">docs/ARCHITECTURE.md</a></p>
</div>
</section>

<section class="band alt" id="k3s" aria-labelledby="k3s-h">
<div class="wrap">
<span class="run"><b>006</b> / K3s, not just Kubernetes</span>
<h2 id="k3s-h">What does it know about K3s?</h2>
<p class="intro">{inline(knows)}</p>
<table class="tbl stack">
<thead><tr><th scope="col">Tool</th><th scope="col">What it does</th></tr></thead>
<tbody>{k3s_trs}</tbody>
</table>
</div>
</section>

<section class="band" id="build" aria-labelledby="build-h">
<div class="wrap">
<span class="run"><b>007</b> / Build clusters</span>
<div class="split">
<div>
<h2 id="build-h">Can it build a K3s cluster from bare VMs?</h2>
<p class="intro">{inline(prov_intro, base="docs")}</p>
<blockquote class="ask"><p>{inline(prov_ask.group(1))}</p></blockquote>
<ol class="nums">{prov_lis}</ol>
</div>
<figure class="buildart" data-reveal>{art.build_art()}</figure>
</div>
<div class="warn" role="note"><p>{inline(prov_off)}</p></div>
<table class="tbl stack">
<caption>Opt-in with K3S_PROVISIONING=true</caption>
<thead><tr><th scope="col">Tool</th><th scope="col">What it does</th></tr></thead>
<tbody>{day2_trs}</tbody>
</table>
<p style="margin-top:18px"><a href="{BLOB}docs/PROVISIONING.md">Building clusters, in full</a> · Pair it with <a href="{PROXMOX[1]}">{PROXMOX[0]}</a>, which makes the VMs.</p>
</div>
</section>

<section class="band alt" id="prompts" aria-labelledby="prompts-h">
<div class="wrap">
<span class="run"><b>008</b> / Resources and prompts</span>
<h2 id="prompts-h">What can your client use without calling a tool?</h2>
<p class="intro">{inline(rp_intro)}</p>
<div class="split even">
<table class="tbl stack"><caption>{C.RESOURCES} resources</caption><thead><tr><th scope="col">Resource</th><th scope="col">What it holds</th></tr></thead><tbody>{res_trs}</tbody></table>
<table class="tbl stack"><caption>{C.PROMPTS} prompts</caption><thead><tr><th scope="col">Prompt</th><th scope="col">Arguments</th><th scope="col">What it does</th></tr></thead><tbody>{prompt_trs}</tbody></table>
</div>
</div>
</section>

<section class="band" id="setup" aria-labelledby="setup-h">
<div class="wrap">
<span class="run"><b>009</b> / Setup</span>
<h2 id="setup-h">How do you install it?</h2>
<p class="intro">Four steps: a kubeconfig that can only do what you allow, the server, a connection check, and your client. <a href="{BLOB}docs/QUICKSTART.md">QUICKSTART.md</a> has every detail, including getting the kubeconfig off a K3s node.</p>
<ol class="steps">{step_lis}</ol>
<h3 class="sub" id="guides">Build clusters too</h3>
<div class="intro">{after}</div>
<table class="tbl stack">
<caption>Settings</caption>
<thead><tr><th scope="col">Variable</th><th scope="col">Default</th><th scope="col">What it does</th></tr></thead>
<tbody>{env_trs}</tbody>
</table>
</div>
</section>

<section class="band alt" id="faq" aria-labelledby="faq-h">
<div class="wrap">
<span class="run"><b>010</b> / FAQ</span>
<h2 id="faq-h">Questions people ask</h2>
<p class="intro">Every answer here is quoted from the README.</p>
<div class="faq">{faq_items}</div>
</div>
</section>

</main>
{footer(ver, 0)}"""


# --- Tools page ------------------------------------------------------------------------------


def tools_page(ver: str, rows: list[dict]) -> str:
    url = SITE + "tools/"
    title = f"All {len(rows)} k3s-mcp-server tools, with their API calls and RBAC"
    desc = (
        f"Search every tool in k3s-mcp-server: {C.CLUSTER} for the cluster and {C.PROVISIONING} that build clusters. "
        "What each one does, whether it reads, writes or destroys, the Kubernetes API call it makes and the RBAC it needs."
    )
    graph = [
        *site_nodes(desc),
        {
            "@type": "CollectionPage", "@id": url + "#webpage", "url": url, "name": title, "description": desc,
            "inLanguage": "en", "isPartOf": {"@id": SITE + "#website"}, "about": {"@id": SITE + "#app"},
            "author": {"@id": ORG_ID}, "publisher": {"@id": ORG_ID}, "dateModified": modified(),
            "breadcrumb": {"@type": "BreadcrumbList", "itemListElement": [
                {"@type": "ListItem", "position": 1, "name": NAME, "item": SITE},
                {"@type": "ListItem", "position": 2, "name": "Tools", "item": url},
            ]},
            "mainEntity": {
                "@type": "ItemList", "numberOfItems": len(rows),
                "itemListElement": [
                    {"@type": "ListItem", "position": i, "name": r["name"], "url": f"{url}#{r['name']}", "description": r["summary"]}
                    for i, r in enumerate(rows, 1)
                ],
            },
        },
    ]  # fmt: skip
    idx = "".join(
        f'<li><a href="#{gid}">{html.escape(t)} <span>{sum(r["group"] == gid for r in rows)}</span></a></li>'
        for gid, t in GROUPS.values()
    )
    sections = []
    for gid, gtitle in GROUPS.values():
        trs = []
        for r in (x for x in rows if x["group"] == gid):
            k = "read" if r["read_only"] else ("write destructive" if r["destructive"] else "write")
            text = " ".join([r["name"], r["summary"], r["group_title"], r["kubernetes_api"], r["rbac"]]).lower()
            opt = "".join(f'<span class="opt">needs {html.escape(o)}</span>' for o in r["opt_in"])
            ro = "" if r["in_read_only_mode"] else '<span class="opt">hidden when K3S_READ_ONLY=true</span>'
            trs.append(
                f'<tr id="{r["name"]}" data-k="{k}" data-text="{html.escape(text)}">'
                f'<th scope="row"><a href="#{r["name"]}"><code>{r["name"]}</code></a></th><td>{kind(r["name"])}</td>'
                f'<td>{html.escape(r["summary"])}{opt}{ro}</td>'
                f'<td class="api">{inline(r["_api_md"], 1, "docs")}</td><td class="rbac">{inline(r["_rbac_md"], 1, "docs")}</td></tr>'
            )
        n = sum(r["group"] == gid for r in rows)
        sections.append(
            f'<section class="area" id="{gid}" aria-labelledby="h-{gid}"><h2 id="h-{gid}">{html.escape(gtitle)} '
            f"<small>{n} tools</small></h2>"
            '<table class="tbl stack tools"><thead><tr><th scope="col">Tool</th><th scope="col">Kind</th>'
            '<th scope="col">What it does</th><th scope="col">Kubernetes API</th><th scope="col">RBAC it needs</th></tr></thead>'
            f"<tbody>{''.join(trs)}</tbody></table></section>"
        )
    reads = sum(r["read_only"] for r in rows)
    destr = sum(r["destructive"] for r in rows)
    og_alt = f"k3s-mcp-server by ry-ops: {len(rows)} tools, each with its Kubernetes API call and RBAC."
    return f"""{head(title=title, desc=desc, url=url, depth=1, graph=graph, og_alt=og_alt)}
{header(1)}
<main id="main">
<section class="hero slim" aria-labelledby="top-h">
<div class="wrap">
<span class="run"><b>005</b> / <a href="../">{NAME}</a> / tools</span>
<h1 id="top-h">Every tool, <em>and the RBAC it needs.</em></h1>
<p class="lede">{C.CLUSTER} work on the cluster through your kubeconfig, {len(NO_CLUSTER)} switch and inspect clusters, and {C.PROVISIONING} build them over SSH when you turn that on. {reads} only read; {destr} change something that is hard to undo. I generate this list from the same registry your MCP client sees, and the API and RBAC columns from docs/ARCHITECTURE.md.</p>
<ul class="areaidx">{idx}</ul>
</div>
</section>
<div class="wrap">
<div class="filters" role="search">
<label class="sr" for="q">Search tools</label>
<input id="q" type="search" placeholder="Search: logs, rollout, patch nodes, helm…" autocomplete="off" spellcheck="false">
<div class="kinds" role="group" aria-label="Kind">
<button class="chip" type="button" data-kind="" aria-pressed="true">All</button>
<button class="chip" type="button" data-kind="read" aria-pressed="false">Read-only</button>
<button class="chip" type="button" data-kind="write" aria-pressed="false">Writes</button>
<button class="chip" type="button" data-kind="destructive" aria-pressed="false">Destructive</button>
</div>
<p class="count" aria-live="polite">{len(rows)} tools</p>
</div>
{"".join(sections)}
<p class="none">No tool matches. Try fewer words.</p>
</div>
</main>
{footer(ver, 1, url, title)}"""


# --- Text files for answer engines --------------------------------------------------------------

DOCS = [
    ("README", "README.md", "overview, tools, safety, setup, troubleshooting"),
    ("Quick start", "docs/QUICKSTART.md", "from clone to a working client, with least-privilege access"),
    ("Clients", "docs/CLIENTS.md", "Claude Code, Claude Desktop, several clusters, settings"),
    ("Building clusters", "docs/PROVISIONING.md", "plan_cluster, create_cluster, HA, nodes, etcd snapshots, upgrades"),
    ("Architecture", "docs/ARCHITECTURE.md", "how a call flows, every tool's API call and RBAC, known limits"),
    ("RBAC manifest", "deploy/rbac.yaml", "the service account, roles and bindings"),
]


def llms_txt(readme: str) -> str:
    tagline, summary = tagline_and_summary(readme)
    lines = [f"# {NAME}", "", f"> {tagline} {plain(summary)}", ""]
    lines += [
        "Install it with a clone and uv (see Setup). Point KUBECONFIG at a scoped kubeconfig: "
        "the kubeconfig's RBAC decides what every tool may do.",
        "",
        f"Made by ry-ops: {BRAND_URL}",
        "",
        "## Site",
        "",
        f"- [Landing page]({SITE}): what to ask, how a call is checked, RBAC, tools, cluster building, setup, FAQ",
        f"- [Every tool]({SITE}tools/): all {C.ALL} tools with the Kubernetes API call and RBAC each needs",
        f"- [tools.json]({SITE}tools.json): the same list as JSON",
        f"- [llms-full.txt]({SITE}llms-full.txt): safety, setup, FAQ and every tool in one file",
        "",
        "## Docs",
        "",
    ]
    lines += [f"- [{t}]({RAW}{p}): {d}" for t, p, d in DOCS]
    lines += ["", "## FAQ", ""]
    lines += [f"- {q} {plain(a)}" for q, a in faq(readme)]
    lines += [
        "",
        "## Optional",
        "",
        f"- [Changelog]({RAW}CHANGELOG.md)",
        f"- [{PROXMOX[0]}]({PROXMOX[1]}): makes the VMs that create_cluster turns into a K3s cluster",
        f"- [ry-ops.dev]({BRAND_URL}): the author's site",
        "",
    ]
    return "\n".join(lines)


def llms_full(readme: str, ver: str, rows: list[dict]) -> str:
    tagline, summary = tagline_and_summary(readme)
    out = [f"# {NAME} {ver}", "", f"> {tagline} {plain(summary)}", ""]
    out += [f"Site: {SITE}", f"Source: {REPO}", f"Author: ry-ops, {BRAND_URL}", ""]
    out += ["## Why this one", ""]
    out += [f"- {t}: {plain(d)}" for t, d in bullets(section(readme, "Why this one"))]
    safety = section(readme, "🔒 Safety")
    out += ["", "## Safety", "", plain(take(safety, "The server can do whatever", 1)), ""]
    out += [f"- {t}: {plain(d)}" for t, d in bullets(safety)]
    out += ["", "## Install", ""]
    steps, _ = setup_steps(readme)
    out += [f"{i}. {t}: {p}" for i, (t, _, p) in enumerate(steps, 1)]
    out += ["", "## FAQ", ""]
    for q, a in faq(readme):
        out += [f"### {q}", "", plain(a), ""]
    out += [
        "## Tools",
        "",
        "Kind is read, write, or write, destructive. API is the Kubernetes call; RBAC is what the kubeconfig needs.",
        "",
    ]
    for gid, gtitle in GROUPS.values():
        mine = [r for r in rows if r["group"] == gid]
        out += [f"### {gtitle} ({len(mine)})", ""]
        for r in mine:
            extra = f"; opt-in: {', '.join(r['opt_in'])}" if r["opt_in"] else ""
            out.append(f"- {r['name']} ({r['kind']}{extra}): {r['summary']} API: {r['kubernetes_api']} RBAC: {r['rbac']}")
        out.append("")
    return "\n".join(out)


def page_404() -> str:
    base = "/k3s-mcp-server/"
    top = head(
        title=f"Not found · {NAME}", desc="This page doesn't exist.", url=SITE + "404.html", depth=0,
        graph=site_nodes("Not found"), og_alt=NAME, robots="noindex",
    )  # fmt: skip
    # GitHub serves 404.html for any missing path, so its links must not be relative.
    top = re.sub(
        r'(href|src)="(?!https?:|#|/)([^"]+)"', lambda m: f'{m.group(1)}="{base}{m.group(2)}"', top
    )
    top = top.replace("url(fonts/", f"url({base}fonts/")
    return f"""{top}
<body>
<main id="main" class="hero"><div class="wrap">
<span class="run"><b>404</b> / <a href="{BRAND_URL}">ry-ops</a> / {NAME}</span>
<h1>That page isn't <em>scheduled.</em></h1>
<p class="lede">Try the <a href="{base}">home page</a>, the <a href="{base}tools/">tool list</a> or the <a href="{REPO}">repository</a>.</p>
</div></main>
</body>
</html>
"""


# --- Social card ---------------------------------------------------------------------------------


def og_stamp() -> dict:
    return {"all": C.ALL, "read": C.CLUSTER_READ, "write": C.CLUSTER_WRITE}


def draw_og() -> None:
    """Redraw site/og.png from the social card SVG. Needs rsvg-convert (librsvg2-bin)."""
    rsvg = shutil.which("rsvg-convert")
    assert rsvg, "install rsvg-convert (librsvg2-bin) to draw the social card"
    s = og_stamp()
    svg = art.social_card(s["all"], s["read"], s["write"])
    subprocess.run(
        [rsvg, "-w", "1200", "-h", "630", "-o", str(HERE / "og.png")], input=svg.encode(), check=True
    )
    (HERE / "og.json").write_text(json.dumps(s) + "\n")


# --- Build ---------------------------------------------------------------------------------------


def build(out: Path) -> None:
    readme = (ROOT / "README.md").read_text()
    ver = version()
    rows = tools(readme)
    public = [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]
    if out.exists():
        shutil.rmtree(out)
    (out / "tools").mkdir(parents=True)
    shutil.copytree(HERE / "fonts", out / "fonts")
    for name in ("site.js", "og.png", "ry-ops.png"):
        shutil.copy(HERE / name, out / name)
    shutil.copy(HERE / "ry-ops.svg", out / "favicon.svg")
    (out / "index.html").write_text(landing(readme, ver, rows))
    (out / "tools" / "index.html").write_text(tools_page(ver, rows))
    (out / "404.html").write_text(page_404())
    (out / "tools.json").write_text(
        json.dumps({"name": NAME, "version": ver, "site": SITE, "tools": public}, indent=1, ensure_ascii=False) + "\n"
    )
    (out / "llms.txt").write_text(llms_txt(readme))
    (out / "llms-full.txt").write_text(llms_full(readme, ver, rows))
    (out / "robots.txt").write_text(f"User-agent: *\nAllow: /\n\nSitemap: {SITE}sitemap.xml\n")
    day = modified()
    urls = "".join(f"  <url><loc>{u}</loc><lastmod>{day}</lastmod></url>\n" for u in (SITE, SITE + "tools/"))
    (out / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{urls}</urlset>\n'
    )
    (out / ".nojekyll").write_text("")


if __name__ == "__main__":
    if sys.argv[1:] == ["--og"]:
        draw_og()
        print("drew", HERE / "og.png")
    else:
        target = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "_site"
        build(target)
        print("built", target)
