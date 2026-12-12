"""The Pages site builds, and what it tells people, search engines and answer engines matches the
repository: version, summary, tool counts, the FAQ (every answer is a README passage) and the
quick-start steps."""

import html
import json
import pathlib
import re
import runpy
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _site() -> dict:
    return runpy.run_path(str(ROOT / "site" / "build.py"))


def _graph(page: str) -> dict:
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)
    assert len(blocks) == 1, "one JSON-LD graph per page"
    return {node["@type"]: node for node in json.loads(blocks[0])["@graph"]}


def _links_resolve(page: str, out: pathlib.Path, here: pathlib.Path) -> None:
    for anchor in re.findall(r'href="#([^"]+)"', page):
        assert f'id="{anchor}"' in page, anchor
    for ref in re.findall(r'(?:href|src)="((?!https?:|#|mailto:)[^"]+)"', page):
        path, _, anchor = ref.partition("#")
        target = (here / path).resolve()
        assert target == out.resolve() or target.is_relative_to(out.resolve()), ref
        assert target.exists(), ref
        if anchor:
            doc = target / "index.html" if target.is_dir() else target
            assert f'id="{anchor}"' in doc.read_text(), ref


def test_site_builds_with_matching_metadata(server_module, tmp_path):
    site = _site()
    site["build"](tmp_path)
    page = (tmp_path / "index.html").read_text()
    readme = (ROOT / "README.md").read_text()
    counts = site["C"]

    g = _graph(page)
    app, faq, howto, org = g["SoftwareApplication"], g["FAQPage"], g["HowTo"], g["Organization"]
    assert app["softwareVersion"] == site["version"]()
    assert app["description"] == site["plain"](site["tagline_and_summary"](readme)[1])
    assert org["url"] == "https://ry-ops.dev" and app["author"] == {"@id": org["@id"]}
    # The README's own count, and the counts on the page, are the registry's.
    tools = server_module.TOOLS + server_module.PROVISIONING_TOOLS
    assert counts.ALL == len(tools) and f"{counts.ALL} tools" in readme
    assert (
        counts.CLUSTER_READ + counts.CLUSTER_WRITE + len(server_module.NO_CLUSTER_TOOLS)
        == counts.ALL
    )
    assert f"{counts.CLUSTER_WRITE} tools change things" in readme

    # The FAQ's questions are mine, but each answer is a README passage, word for word.
    plain_readme = site["plain"](readme)
    for q in faq["mainEntity"]:
        answer = q["acceptedAnswer"]["text"]
        assert answer and answer in plain_readme, q["name"]
        assert f"<h3>{q['name']}</h3>" in page.replace("&#x27;", "'").replace("&quot;", '"'), q[
            "name"
        ]
    assert [s["url"].split("#")[1] for s in howto["step"]] == [
        f"step-{i}" for i in range(1, len(howto["step"]) + 1)
    ]
    for s in howto["step"]:
        assert f'id="{s["url"].split("#")[1]}"' in page

    og = re.search(r'<meta property="og:image" content="([^"]+)">', page).group(1)
    assert (tmp_path / og.rsplit("/", 1)[1]).exists()
    assert 'href="https://ry-ops.dev"' in page
    assert 'data-stars="ry-ops/k3s-mcp-server"' in page
    _links_resolve(page, tmp_path, tmp_path)

    tools_page = (tmp_path / "tools" / "index.html").read_text()
    _graph(tools_page)
    _links_resolve(tools_page, tmp_path, tmp_path / "tools")
    data = json.loads((tmp_path / "tools.json").read_text())
    names = [t["name"] for t in data["tools"]]
    assert sorted(names) == sorted(t.name for t in tools)
    for t in data["tools"]:
        assert f'<tr id="{t["name"]}"' in tools_page, t["name"]
        assert t["kubernetes_api"] and t["rbac"], f"{t['name']} has no row in docs/ARCHITECTURE.md"
        assert t["read_only"] == (t["name"] in server_module.READ_TOOLS)
    offered = sum(
        t["in_read_only_mode"] for t in data["tools"] if "K3S_PROVISIONING=true" not in t["opt_in"]
    )
    assert offered == counts.READ_ONLY

    urls = [
        u.text
        for u in ET.fromstring((tmp_path / "sitemap.xml").read_text()).iter()
        if u.tag.endswith("loc")
    ]
    assert urls == [site["SITE"], site["SITE"] + "tools/"]
    assert (tmp_path / "llms.txt").read_text().startswith("# k3s-mcp-server\n\n> ")
    full = (tmp_path / "llms-full.txt").read_text()
    assert all(f"- {n} (" in full for n in names)
    assert 'content="noindex"' in (tmp_path / "404.html").read_text()


def test_build_is_reproducible(server_module, tmp_path):
    site = _site()
    site["build"](tmp_path / "a")
    site["build"](tmp_path / "b")
    for f in ("index.html", "tools/index.html", "llms-full.txt", "tools.json", "sitemap.xml"):
        assert (tmp_path / "a" / f).read_bytes() == (tmp_path / "b" / f).read_bytes(), f


def test_social_card_shows_current_counts(server_module):
    """site/og.png is drawn once and committed; its stamp says which counts it shows.
    If this fails, run: uv run python site/build.py --og (needs rsvg-convert)."""
    stamp = json.loads((ROOT / "site" / "og.json").read_text())
    assert stamp == _site()["og_stamp"]()


def test_footer_about_is_plain(server_module, tmp_path):
    """The footer's about text names Ryan and reads for people who don't write code."""
    _site()["build"](tmp_path)
    about = (tmp_path / "index.html").read_text().split('<div class="me">', 1)[1].split("</div>", 1)[0]
    text = html.unescape(re.sub(r"<[^>]+>", "", about))
    assert "Hi, I'm Ryan" in text
    assert "ry-ops.dev" in text
    assert "free for anyone to use under the MIT license" in text
    for word in ("push", "main", "drift", "repository", "repo", "README", "firmware", "commit", "deploy", "in the open", "registry", "fork"):
        assert not re.search(rf"\b{re.escape(word)}\b", text), f"footer about uses jargon: {word!r}"
