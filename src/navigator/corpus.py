"""Corpus pipeline: download official PDFs, extract text, split into Article/Section chunks.

Usage:
    python -m navigator.corpus fetch      # download PDFs into data/corpus/raw/
    python -m navigator.corpus build      # parse PDFs -> data/corpus/processed/chunks.jsonl
    python -m navigator.corpus stats      # sanity-check counts per source

Design choice (D12): one chunk = one Article (Labour Law) or Section (ADGM),
so a citation like [UAE-LL Art 29] can be checked automatically against the gold answer.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
RAW = ROOT / "data" / "corpus" / "raw"
PROCESSED = ROOT / "data" / "corpus" / "processed"
SOURCES = ROOT / "config" / "sources.yaml"
MAX_CHARS = 3500  # long articles are split into parts that keep the same label

AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def load_sources() -> list[dict]:
    return yaml.safe_load(SOURCES.read_text(encoding="utf-8"))["sources"]


# ---------------------------------------------------------------- fetch
def fetch() -> None:
    import urllib.request

    RAW.mkdir(parents=True, exist_ok=True)
    manifest = {}
    for src in load_sources():
        out = RAW / f"{src['id']}.pdf"
        if out.exists() and out.stat().st_size > 10_000:
            print(f"✓ {src['id']} already downloaded")
            continue
        for url in src["urls"]:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (research benchmark)"})
                data = urllib.request.urlopen(req, timeout=60).read()
                if not data.startswith(b"%PDF"):
                    raise ValueError("response is not a PDF")
                out.write_bytes(data)
                manifest[src["id"]] = {"url": url, "downloaded": dt.date.today().isoformat(), "bytes": len(data)}
                print(f"✓ {src['id']} <- {url[:80]}…")
                break
            except Exception as e:  # try next mirror
                print(f"  ✗ {src['id']} mirror failed ({e})")
        else:
            print(f"!! Could not download {src['id']}. Download it manually from one of:\n   "
                  + "\n   ".join(src["urls"]) + f"\n   and save it as {out}")
    (RAW / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False))


# ---------------------------------------------------------------- parse
def pdf_text(path: Path, lang: str = "en") -> str:
    """Extract text page by page. The MOHRE PDFs are printed as two-page spreads (landscape pages), so each half
    is read separately (left then right for English; right then left for Arabic, which reads right to left).
    A form feed (\\f) marks every page boundary: the splitter uses it when two articles start side by side."""
    from pypdf import PdfReader

    out = []
    for page in PdfReader(str(path)).pages:
        w, h = float(page.mediabox.width), float(page.mediabox.height)
        if w <= h * 1.2 or lang == "ar":  # Arabic: whole-page extraction already keeps articles apart
            out.append(page.extract_text() or "")
            continue
        halves = {"L": [], "R": []}

        def visit(text, cm, tm, font_dict, font_size, halves=halves, w=w):
            x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
            halves["L" if x < w / 2 else "R"].append(text)

        page.extract_text(visitor_text=visit)
        order = ("R", "L") if lang == "ar" else ("L", "R")
        out += ["".join(halves[k]) for k in order]
    return "\n\f\n".join(out)


def normalize(text: str, lang: str) -> str:
    # NFKC folds Arabic presentation forms (common in PDF extraction) back to normal letters
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("/T_h", "Th")  # pypdf's rendering of the "Th" ligature in the MOHRE English PDF
    if lang == "ar":
        text = text.translate(AR_DIGITS)
        text = text.replace("ـ", "")  # tatweel
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


# Headings: "Article (29)" / "Article 29" ; Arabic "المادة (29)" (PDFs often flip brackets: ")29(")
# Amended articles carry a trailing "*" in the MOHRE consolidated text: "Article (54) *"
EN_ARTICLE = re.compile(r"^\s*Article\s*\(?\s*(\d{1,3})\s*\)?\s*\*?\s*$", re.M | re.I)
# pypdf extracts the Arabic heading "المادة (5)" right-to-left as "5المادة" / ")5المادة" / ") 8المادة";
# allow both orders. Table-of-contents lines ("9التعريفات1المادة") don't match because a title sits in between.
AR_ARTICLE = re.compile(r"^\s*\*?\s*(?:المادة\s*[\(\)]?\s*(\d{1,3})\s*[\(\)]?|[\(\)]?\s*(\d{1,3})\s*[\(\)]?\s*المادة)\s*\*?\s*$", re.M)
# ADGM: "29. Sick leave" at line start
# titles can contain digits ("...under section 35") and typographic hyphens ("Rule‐making")
ADGM_SECTION = re.compile(r"^\s*(\d{1,3})\.\s+([A-Z][A-Za-z0-9 ,’'\-‐–()/&]{2,90})\s*$", re.M)


TITLE_MARK = re.compile(r"^\s*[►◄]")


PAGE_NUMS = re.compile(r"^\s*\d{1,3}(\s+\d{1,3})?\s*$")


def _unstack(text: str, matches: list) -> list[str]:
    """Bodies for each heading. On a two-page spread, articles can start side by side, and the PDF then lists their
    headings (and ►titles) together before any text: "Article (10) ►title / Article (11) ►title / text of 10 /
    [page break] / text of 11". A heading whose body is only its title (or nothing) is "stacked" with the next one.
    The text after the last stacked heading is split at page breaks and handed out in article-number order."""
    raw = [text[m.end():(matches[i + 1].start() if i + 1 < len(matches) else len(text))] for i, m in enumerate(matches)]
    nums = [int(next(g for g in m.groups() if g and g.isdigit())) for m in matches]

    def content(r):
        return [ln for ln in r.replace("\f", "\n").split("\n") if ln.strip() and not PAGE_NUMS.match(ln)]

    bodies = [r.strip() for r in raw]
    i = 0
    while i < len(matches):
        j = i
        while j < len(matches) - 1 and len(content(raw[j])) <= 1 and all(TITLE_MARK.match(ln) for ln in content(raw[j])):
            j += 1
        if j > i:
            group = list(range(i, j + 1))
            titles = {g: next((ln for ln in content(raw[g]) if TITLE_MARK.match(ln)), "") for g in group}
            last_lines = raw[j].split("\n")
            if not titles[j]:                    # last heading's title may sit at the top of its text
                for n, ln in enumerate(last_lines):
                    if ln.strip():
                        if TITLE_MARK.match(ln):
                            titles[j] = ln
                            last_lines = last_lines[n + 1:]
                        break
            else:
                last_lines = [ln for ln in last_lines if ln != titles[j]]
            segs = [sg.strip() for sg in "\n".join(last_lines).split("\f")]
            segs = [sg for sg in segs if len(content(sg))]
            order = sorted(group, key=lambda g: nums[g])
            if all(titles[g] for g in group) and len(nonempty := segs) >= 1:
                for n, g in enumerate(order):
                    if n < len(order) - 1:
                        seg = nonempty[n] if n < len(nonempty) else ""
                    else:
                        seg = "\n".join(nonempty[n:])
                    bodies[g] = titles[g].strip() + "\n" + seg
        i = j + 1
    return [b.replace("\f", "\n") for b in bodies]


def split_articles(text: str, pattern: re.Pattern, src: dict) -> list[dict]:
    """Split on headings, then label parts.

    Numbering that restarts (e.g. 74 -> 1) starts a new run. The MOHRE consolidated PDFs put front matter (contents,
    amendment notes) first, then the law, then the Executive Regulation. So: the run with the most articles is the
    law; runs before it are front matter (dropped); runs after it are the Executive Regulation (merged).
    Duplicate headings keep the longer text (a contents line vs the real article)."""
    runs, last_num = [[]], 0
    matches = list(pattern.finditer(text))
    bodies = _unstack(text, matches)
    for i, m in enumerate(matches):
        num = int(next(g for g in m.groups() if g and g.isdigit()))
        body = bodies[i]
        if len(body) < 15:  # contents line, not a real article: must not start a new run
            continue
        if num + 20 < last_num:
            runs.append([])
        last_num = num
        title = m.group(2).strip() if pattern is ADGM_SECTION else body.split("\n", 1)[0][:90]
        runs[-1].append({"number": num, "title": title, "text": body})
    if pattern is ADGM_SECTION:
        parts = [("law", [c for r in runs for c in r])]
    else:
        law_i = max(range(len(runs)), key=lambda i: len({c["number"] for c in runs[i]}))
        parts = [("law", runs[law_i]), ("exec_reg", [c for r in runs[law_i + 1:] for c in r])]
    chunks = []
    for part, items in parts:
        best: dict[int, dict] = {}
        for c in items:
            if c["number"] not in best or len(c["text"]) > len(best[c["number"]]["text"]):
                best[c["number"]] = c
        chunks += [{"part": part, **best[n]} for n in sorted(best)]
    return chunks


def label(src: dict, number: int, part: str) -> str:
    unit = "Art" if src["unit"] == "Article" else "s"
    prefix = src["short"] if part == "law" else f"{src['short']}-ExecReg"
    return f"{prefix} {unit} {number}"


def build() -> list[dict]:
    PROCESSED.mkdir(parents=True, exist_ok=True)
    out = []
    for src in load_sources():
        pdf = RAW / src.get("file", f"{src['id']}.pdf")
        if not pdf.exists():
            print(f"!! missing {pdf.name}; run `python -m navigator.corpus fetch` first")
            continue
        text = normalize(pdf_text(pdf, src["lang"]), src["lang"])
        if src["unit"] == "Section":
            pattern = ADGM_SECTION
        else:
            pattern = AR_ARTICLE if src["lang"] == "ar" else EN_ARTICLE
        for c in split_articles(text, pattern, src):
            lab = label(src, c["number"], c["part"])
            pieces = [c["text"][i:i + MAX_CHARS] for i in range(0, len(c["text"]), MAX_CHARS)]
            for j, piece in enumerate(pieces):
                out.append({
                    "id": f"{src['id']}:{c['part']}:{c['number']}:{j}",
                    "label": lab,
                    "source_id": src["id"],
                    "jurisdiction": src["jurisdiction"],
                    "lang": src["lang"],
                    "part": c["part"],
                    "number": c["number"],
                    "title": c["title"],
                    "text": piece,
                })
    path = PROCESSED / "chunks.jsonl"
    with path.open("w", encoding="utf-8") as f:
        for r in out:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"wrote {len(out)} chunks -> {path}")
    return out


def load_chunks(path: Path | None = None) -> list[dict]:
    path = path or PROCESSED / "chunks.jsonl"
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def stats() -> None:
    chunks = load_chunks()
    c = Counter((r["source_id"], r["part"]) for r in chunks)
    for (sid, part), n in sorted(c.items()):
        nums = sorted({r["number"] for r in chunks if r["source_id"] == sid and r["part"] == part})
        missing = sorted(set(range(1, max(nums) + 1)) - set(nums))
        print(f"{sid:12} {part:10} chunks={n:4}  units={len(nums):3}  max={max(nums):3}  missing={missing[:15]}")
    print("\nExpect roughly: Labour Law law-part ≈ 74 articles (EN and AR); ADGM ER 2024 ≈ 75 sections.")
    print("Missing numbers usually mean a heading the regex didn't catch: check that page in the PDF.")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "build"
    {"fetch": fetch, "build": build, "stats": stats}[cmd]()
