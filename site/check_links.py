"""Check every internal link of the built page: each #anchor must point to a page or a heading that exists.

    python3 -I site/check_links.py        (after `make site`)

Mirrors template.html: a page is `#<slug>`, a heading is `#<slug>--<ghslug(heading text)>`.
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
html = (ROOT / "observability-guide.html").read_text()
docs = json.loads(re.search(r'<script id="docs" type="application/json">(.*?)</script>', html, re.S).group(1).replace("<\\/", "</"))


def ghslug(t):
    t = t.lower()
    t = re.sub(r"<[^>]+>", "", t)
    t = re.sub(r"&[a-z]+;", "", t).strip()
    t = re.sub(r"[^\w\- ]+", "", t, flags=re.ASCII)
    return t.replace(" ", "-")


def headings(md):
    out, fence = [], False
    for line in md.splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
        elif not fence and (m := re.match(r"^(#{2,6})\s+(.+?)\s*#*\s*$", line)):
            out.append(m.group(2))
    return out


ids = set()
for d in docs:
    ids.add(d["slug"])
    ids.update(f'{d["slug"]}--{ghslug(h)}' for h in headings(d["md"]))

broken, total = [], 0
for d in docs:
    for target in re.findall(r"(?<!!)\[[^\]]+\]\(#([^)\s]+)\)", d["md"]):
        total += 1
        if target not in ids:
            broken.append(f'{d["path"]}: #{target}')

print(f"pages={len(docs)} internal_links={total} broken={len(broken)}")
for b in broken:
    print("  ", b)
sys.exit(1 if broken else 0)
