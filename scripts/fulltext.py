#!/usr/bin/env python3
"""Resolve a paper's full text from whatever source actually has it.

A chain, tried in order, stopping at the first source long enough to be a paper. Each
covers a different slice of one person's corpus, and a hole here means a sidecar
drafted from a title:

  0. data/fulltext/<slug>.pdf|.txt   a file you put there yourself, then the URL in
                                     overrides.yaml `fulltext_source` if there is one
  1. links.html                      arXiv LaTeXML / ar5iv -- real HTML, best text
  2. ACL Anthology PDF               from links.acl_anthology, or a 10.18653/... DOI
  3. links.arxiv_pdf                 when the HTML rendering is missing or a stub
  4. Unpaywall best_oa_location      what publishers have deposited
  5. Semantic Scholar openAccessPdf  a second crawler, different coverage
  6. Europe PMC full text            the biomedical-indexed ones
  7. OpenReview PDF                  403s every non-browser client, so last. One
                                     unretried request, and the only source for a few
                                     workshop papers.

`data/fulltext/` is gitignored: a publisher PDF is not ours to redistribute, and what
gets published from it is a distillation, never the text.

What comes back is the paper minus its bibliography, shortened to LIMIT characters by
keeping both ends with the gap marked in place -- the tables a claim's magnitude needs
are at the back. arXiv HTML renders every formula three times and html_to_text keeps
the TeX; caches carry an `extractor` version and are refetched once when it moves.

Two entry points:

    resolve(p)           -> (text, source_label)   cached under build/fulltext/
    resolve_abstract(p)  -> (abstract, source)     for records with no abstract at all

    python scripts/fulltext.py --report          what each paper's text came from
    python scripts/fulltext.py --slug S --show   resolve one, print the first lines
"""
from __future__ import annotations

import argparse
import html as _html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import (BUILD, DATA, get, get_json, load_config, paper_doi,  # noqa: E402
                    read_overrides, read_papers, write_json)

CACHE = os.path.join(BUILD, "fulltext")
LOCAL = os.path.join(DATA, "fulltext")
INDEX = os.path.join(CACHE, "sources.json")

# Below this, HTML that came back is not a paper: arXiv answers a request for an
# unrendered id with a stub page rather than a 404, and a paywalled DOI resolves to a
# landing page. Length is the only signal the two share, and a short abstract-only text
# is worse than useless because it reads like success while silently capping every
# claim's evidence.
MIN_CHARS = 4000

# Bumped whenever extraction starts producing materially different text, so caches
# written by an older one are refetched instead of trusted forever.
#   v2  collapse arXiv's tripled math to its LaTeX (v1 spent up to 44% of a paper's
#       length on the two renderings that were then thrown away)
#   v3  keep the appendices, which the reference-cutting had been discarding along with
#       the bibliography -- 36% of tinyBenchmarks, tables included
#   v4  keep a figure that follows inline math: a table cell `$<$0.001` unescaped to a bare
#       `<` before tags were stripped, so `< 0.001</td>` read as one tag and the number went
EXTRACTOR = 4

# A PDF is held to a much lower bar, because the stub problem is specific to HTML: a
# response whose first bytes are %PDF- *is* the document, so a short one is a short
# paper, not a failure. Two-page shared-task calls and workshop reports are exactly the
# records that were coming back empty under one shared threshold. Below this even a real
# PDF is a title page or a scan that extracted nothing.
MIN_PDF_CHARS = 1200

# What arXiv's abstract landing page says and a rendered paper never does. Length cannot
# separate them: with title, abstract, author list and chrome, one abs page came to 4,344
# characters and cleared MIN_CHARS -- and the sidecar drafted from it could state no
# result, because none were in it. So the test is what the page *is*, not how long.
_LANDING = "View a PDF of the paper titled"


# --------------------------------------------------------------- text extraction

_TAG = re.compile(r"<(script|style)\b.*?</\1>|<[^>]+>", re.S | re.I)
_WS = re.compile(r"[ \t\r\f\v]+")

_MATH = re.compile(r"<math\b.*?</math>", re.S | re.I)
_ALTTEXT = re.compile(r'\balttext="([^"]*)"')


def _collapse_math(m: re.Match) -> str:
    """One <math> subtree -> its LaTeX, or nothing.

    arXiv's LaTeXML rendering spells every formula out three times: the MathML glyphs
    ("subscript Y E"), a screen-reader gloss ("italic_Y start_POSTSUBSCRIPT"), and the
    TeX source in an annotation. Stripping tags concatenates all three, so a paper's
    notation arrives tripled and unreadable -- 44% of one measured paper's extracted
    text was this. The `alttext` attribute holds the TeX on its own, which is both
    shorter and the version a reader can actually follow.

    Left escaped: `html_to_text` unescapes once, after tags are stripped. Unescaping here
    turns an alttext of `&lt;` into a bare `<` that the tag pass then reads as the start of
    a tag running to the next `>` -- taking the `0.001` of a `< 0.001` cell with it.
    """
    a = _ALTTEXT.search(m.group(0)[:400])
    return f" {a.group(1)} " if a else " "


_BIB_OPEN = re.compile(r'<section[^>]*class="[^"]*ltx_bibliography[^"]*"[^>]*>', re.I)
_SECTION = re.compile(r"<section\b", re.I)


def _drop_bibliography(s: str) -> str:
    """The bibliography element, removed. Structural, so the appendices survive it.

    In LaTeXML's output the bibliography sits *between* the body and the appendices, so
    cutting at the word "References" takes every appendix with it -- and the appendices are
    where the per-scenario tables a claim's magnitude needs live. Cut from the section's
    opening tag to the next `<section`: a bibliography holds no nested section, but it does
    end with a `</section>` that a non-greedy match would find thousands of entries early.
    """
    m = _BIB_OPEN.search(s)
    if not m:
        return s
    nxt = _SECTION.search(s, m.end())
    return s[:m.start()] + s[nxt.start():] if nxt else s[:m.start()]


def html_to_text(raw: bytes) -> str:
    """Crude HTML -> text. Enough for a model, and it adds no dependency.

    Block tags become newlines before tags are stripped, because the alternative runs a
    table caption into the sentence after it and the model then attributes a number to
    the wrong result.
    """
    s = raw.decode("utf-8", "replace")
    s = _drop_bibliography(s)
    s = _MATH.sub(_collapse_math, s)
    s = re.sub(r"(?i)</(p|div|li|tr|h[1-6]|figcaption|caption|section)>", "\n", s)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = _TAG.sub(" ", s)
    s = _html.unescape(s)
    s = _WS.sub(" ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


def _pdftotext() -> str | None:
    """poppler's pdftotext if it is installed. Not a dependency, just preferred.

    It keeps reading order and column layout far better than the pure-Python readers,
    which matters for exactly the content we are here for: a two-column results table
    extracted in the wrong order pairs each number with its neighbour's row label.
    """
    return shutil.which("pdftotext") or next(
        (c for c in ("/opt/homebrew/bin/pdftotext", "/usr/local/bin/pdftotext",
                     "/usr/bin/pdftotext") if os.path.exists(c)), None)


def pdf_to_text(raw: bytes) -> str:
    """PDF bytes -> text, via pdftotext if present, else pypdf, else nothing.

    Deliberately no hard dependency. A missing extractor degrades this source to
    "unavailable" and the chain moves on, which is the same outcome as a 404 -- while a
    `pip install` in the middle of a rerun is a failure the whole pipeline stops for.
    """
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "paper.pdf")
        with open(src, "wb") as f:
            f.write(raw)
        exe = _pdftotext()
        if exe:
            out = os.path.join(d, "paper.txt")
            try:
                subprocess.run([exe, "-q", "-nopgbrk", src, out],
                               check=True, timeout=180,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                with open(out, errors="replace", encoding="utf-8") as f:
                    return clean_pdf_text(f.read())
            except Exception:
                pass
        try:
            import pypdf
            r = pypdf.PdfReader(src)
            return clean_pdf_text("\n".join(
                (pg.extract_text() or "") for pg in r.pages))
        except Exception:
            return ""


_HYPHEN_BREAK = re.compile(r"(\w)-\n(\w)")


def clean_pdf_text(s: str) -> str:
    """Undo the two artefacts of PDF extraction that change meaning, not just looks.

    Line-end hyphenation is the one that matters: `evalu-\\nation` left as-is becomes two
    tokens, so a search for the term inside the paper misses, and a model quoting the
    sentence reproduces the break. The rest is whitespace.
    """
    s = s.replace("\x0c", "\n\n")
    s = _HYPHEN_BREAK.sub(r"\1\2", s)
    s = _WS.sub(" ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


_REFS = re.compile(r"^\s*(references|bibliography)\s*$", re.I | re.M)

# Where a paper starts up again after its bibliography. Anchored to a line of its own and
# to the forms a heading actually takes -- "Appendix A", "A Extra results", "A.1 ..." --
# so that the word "appendix" inside a reference title cannot end the cut early.
_APPENDIX = re.compile(
    r"^[ \t]*(?:appendix(?:es|ices)?\b.*|[A-J](?:\.\d+)*[ \t]+[A-Z].*|"
    r"supplement(?:ary|al)?(?:\s+materials?)?\s*)$", re.I | re.M)


def drop_references(s: str) -> str:
    """Cut the bibliography, which is the largest block of numbers that are not ours.

    Only a heading in the last 40% counts, so a paper with an early section called
    "References" is not beheaded, and the cut stops at the appendix when one follows the
    bibliography. Belt-and-braces on the HTML route, where _drop_bibliography has already
    removed the element structurally; it still carries the PDFs on its own.

    Worth doing beyond saving budget: a model reading a reference list can attribute a
    cited paper's result to this one.
    """
    hits = [m.start() for m in _REFS.finditer(s) if m.start() > len(s) * 0.6]
    if not hits:
        return s
    cut = hits[-1]
    resumes = _APPENDIX.search(s, cut)
    return (s[:cut].rstrip() + "\n\n" + s[resumes.start():] if resumes
            else s[:cut].rstrip())


# --------------------------------------------------------------- source chain

def _anthology_id(p: dict, doi: str | None) -> str | None:
    """The Anthology paper id, from the link if we have it or from the ACL DOI if not.

    Both spellings appear in the corpus, and the DOI fallback is not a nicety: the third
    BabyLM findings paper has `10.18653/v1/2025.babylm-main.28` and no anthology link,
    which is the whole paper reachable from a field we already store.
    """
    url = (p.get("links") or {}).get("acl_anthology")
    if url:
        return url.rstrip("/").split("/")[-1].removesuffix(".pdf")
    if doi and doi.lower().startswith("10.18653/v1/"):
        return doi.split("/", 2)[2]
    return None


def _openreview_id(p: dict) -> str | None:
    for url in ((p.get("links") or {}).get("publisher"), p.get("url")):
        m = re.search(r"openreview\.net/(?:forum|pdf)\?id=([\w-]+)", url or "")
        if m:
            return m.group(1)
    return None


def _unpaywall_pdf(doi: str, email: str) -> str | None:
    """Unpaywall's own best guess at where the free copy is.

    The email is required by the API and is not a credential -- it is the same address
    printed on every one of these papers, and it exists so a maintainer can be told
    when a client misbehaves.
    """
    d = get_json(f"https://api.unpaywall.org/v2/{doi}?email={email}", retries=3)
    if not isinstance(d, dict):
        return None
    locs = [d.get("best_oa_location")] + list(d.get("oa_locations") or [])
    for loc in locs:
        if isinstance(loc, dict):
            u = loc.get("url_for_pdf") or (
                loc.get("url") if str(loc.get("url") or "").endswith(".pdf") else None)
            if u:
                return u
    return None


def _s2_keys(p: dict, doi: str | None) -> list[str]:
    """Every way to name this paper to Semantic Scholar, most specific first.

    The bare paper id matters more than it looks: the records with no DOI and no arXiv id
    are precisely the ones the rest of the chain cannot reach, and for several of them an
    S2 id is the only identifier we hold. Never a title search -- a fuzzy hit here would
    attach a stranger's paper to his page.
    """
    s2 = (p.get("links") or {}).get("semantic_scholar", "").rstrip("/").split("/")[-1]
    return ([f"DOI:{doi}"] if doi else []) \
        + ([f"arXiv:{p['arxiv']}"] if p.get("arxiv") else []) \
        + ([s2] if s2.isdigit() else [])


def _s2_pdf(p: dict, doi: str | None) -> str | None:
    for key in _s2_keys(p, doi):
        d = get_json(f"https://api.semanticscholar.org/graph/v1/paper/{key}"
                     f"?fields=openAccessPdf", retries=3)
        url = ((d or {}).get("openAccessPdf") or {}).get("url") \
            if isinstance(d, dict) else None
        if url:
            return url
    return None


def _epmc_record(doi: str) -> dict | None:
    """Europe PMC's record for a DOI. Holds the abstract even when the text is closed.

    The query is encoded: Europe PMC answers a raw `"` in the query string with HTTP
    400, which is why this source failed on every paper since it was added.
    """
    query = urllib.parse.quote(f'DOI:"{doi}"')
    d = get_json("https://www.ebi.ac.uk/europepmc/webservices/rest/search"
                 f"?query={query}&format=json&resultType=core&pageSize=1",
                 retries=3)
    hits = ((d or {}).get("resultList") or {}).get("result") or []
    return hits[0] if hits else None


def _candidates(p: dict, cfg: dict):
    """(name, kind, url) for every place this paper's text might be, best first.

    A generator, and that is load-bearing: the API lookups happen only when the
    consumer asks for the next candidate, so a paper whose arXiv HTML renders costs
    zero requests to Unpaywall, Semantic Scholar and Europe PMC.
    """
    L = p.get("links") or {}
    doi = paper_doi(p)
    email = ((cfg.get("identity") or {}).get("email") or "").strip()

    pin = _pin(p.get("slug") or "")
    if pin:
        yield ("pinned", "pdf" if _looks_pdf(pin) else "html", pin)
    if L.get("html"):
        yield ("arxiv-html", "html", L["html"])
    aid = _anthology_id(p, doi)
    if aid:
        yield ("acl-anthology", "pdf", f"https://aclanthology.org/{aid}.pdf")
    if L.get("arxiv_pdf"):
        yield ("arxiv-pdf", "pdf", L["arxiv_pdf"])
    if p.get("arxiv"):
        # The versionless PDF path 404s for some older ids while `...v1` serves fine
        # (1805.12386 is one: 404 unversioned, 200 at v1). Only reached after the
        # unversioned URL has already failed, so it costs nothing normally -- and when it
        # does fire, v1 may be an earlier version than the record describes, which is
        # still a better basis for a claim than the title alone.
        yield ("arxiv-pdf-v1", "pdf", f"https://arxiv.org/pdf/{p['arxiv']}v1")
    if doi and email:
        u = _unpaywall_pdf(doi, email)
        if u:
            yield ("unpaywall", "pdf", u)
    u = _s2_pdf(p, doi)
    if u:
        yield ("semantic-scholar", "pdf", u)
    if doi:
        rec = _epmc_record(doi)
        if rec and rec.get("inEPMC") == "Y" and rec.get("pmcid"):
            yield ("europe-pmc", "html",
                   "https://www.ebi.ac.uk/europepmc/webservices/rest/"
                   f"{rec['pmcid']}/fullTextXML")
    orid = _openreview_id(p)
    if orid:
        yield ("openreview", "pdf", f"https://openreview.net/pdf?id={orid}")


def _looks_pdf(url: str) -> bool:
    # `openreview.net/pdf?id=...` is why the query string goes first and why a bare
    # trailing `/pdf` counts. Every source in the chain above matches one of these three.
    u = url.lower().split("?")[0].rstrip("/")
    return u.endswith(".pdf") or u.endswith("/pdf") or "/pdf/" in u


def _local(slug: str) -> tuple[str, str] | None:
    for ext in ("txt", "md", "pdf"):
        path = os.path.join(LOCAL, f"{slug}.{ext}")
        if not os.path.exists(path):
            continue
        with open(path, "rb") as f:
            raw = f.read()
        text = pdf_to_text(raw) if ext == "pdf" else raw.decode("utf-8", "replace")
        if text.strip():
            return text, f"data/fulltext/{slug}.{ext}"
    return None


def _fetch(kind: str, url: str) -> tuple[str, int]:
    """(text, the length it has to clear). The threshold travels with the response.

    Decided by the magic bytes rather than by the URL: a `.pdf` link that answers with a
    Cloudflare interstitial must be judged as the HTML it is, and a DOI that redirects to
    a real PDF gets the PDF's lower bar.
    """
    raw = get(url, timeout=90, retries=3)
    if not raw:
        return "", MIN_CHARS
    if raw[:5] == b"%PDF-":
        return pdf_to_text(raw), MIN_PDF_CHARS
    text = html_to_text(raw)
    # Refused outright rather than length-judged, so the chain falls through to the PDF rung.
    return ("", MIN_CHARS) if _LANDING in text else (text, MIN_CHARS)


# --------------------------------------------------------------- cache

def _read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _remember(slug: str, source: str, chars: int, version: int = EXTRACTOR,
              pin: str | None = None, arxiv: int | None = None) -> None:
    idx = _read_json(INDEX)
    idx[slug] = {"source": source, "chars": chars, "extractor": version}
    if arxiv:
        idx[slug]["arxiv_version"] = int(arxiv)
    if pin:
        # Recorded even when the chain fell past a pin that would not answer, so a dead pin
        # costs one refetch instead of one on every read.
        idx[slug]["pin"] = pin
    write_json(INDEX, idx, indent=1, sort_keys=True)


def _pin(slug: str) -> str:
    """The `fulltext_source` override for this paper, or "" if it has none."""
    return (read_overrides().get("fulltext_source") or {}).get(slug) or ""


def source_of(slug: str) -> str:
    return (_read_json(INDEX).get(slug) or {}).get("source") or "(unrecorded)"


def _stale(slug: str, source: str, arxiv: int | None = None) -> bool:
    """Is this cache due a refetch -- superseded extractor, a pin it predates, or an arXiv
    version newer than the one it holds?

    Coarse on the extractor. Deciding per source which extractor change could have touched
    it is the kind of bookkeeping that is right until the day it is quietly wrong, and the
    cost of being coarse is one download of a paper we already have.

    The arXiv version matters because every check and every draft reads this file: a v1
    cache kept after v2 appeared validates the sidecar against text no reader opens. A
    cache from before the version was recorded is refetched once if the paper is past v1,
    since it may predate the revision; a v1 paper cannot have moved.
    """
    if not found(source):
        return False
    rec = _read_json(INDEX).get(slug) or {}
    if _pin(slug) != (rec.get("pin") or ""):
        return True
    if arxiv and int(arxiv) > int(rec.get("arxiv_version") or 1):
        return True
    return int(rec.get("extractor") or 0) < EXTRACTOR


NONE = "(none found)"


def found(source: str) -> bool:
    """Did the chain actually land somewhere? The recorded source, not the length.

    Length stopped being the test once PDFs got their own threshold: a real two-page
    shared-task call is shorter than an arXiv stub page, so `chars` can no longer tell
    success from failure. What can is the name of the source that answered.
    """
    return bool(source) and source not in (NONE, "(unrecorded)")


_CUT = "\n\n[... {n:,} characters cut from the middle of the paper ...]\n\n"

# What one paper is allowed to contribute to an evidence dump. The old 60,000 threw away
# the results of half the corpus: 52 of 114 cached papers are longer than that, and a
# paper's numbers live in section 6 and the appendix tables, which is exactly what a cut
# at 60k removes. 140,000 clears the 90th percentile once the math is collapsed.
LIMIT = 140000


def fit(text: str, limit: int = LIMIT) -> tuple[str, int]:
    """(text shortened to `limit` keeping both ends, characters cut).

    Three quarters from the front, the rest from the back, with the seam stating how much
    is gone -- a shortened paper that does not say it is shortened reads exactly like a
    whole one. Both ends because a claim needs a magnitude, and the results tables, the
    per-task breakdowns and the limitations section are all at the back.
    """
    if limit <= 0 or len(text) <= limit:
        return text, 0
    # Sized with the widest number the marker can hold, so the result never exceeds
    # `limit` however many digits the count turns out to need.
    room = max(limit - len(_CUT.format(n=len(text))), 0)
    head = int(room * 0.75)
    tail = room - head
    return text[:head] + _CUT.format(n=len(text) - room) + text[len(text) - tail:], \
        len(text) - room


def cut_chars(text: str) -> int:
    """How much `fit` removed from this text, read back off the marker it left. 0 if whole.

    The count travels inside the text rather than beside it so that a consumer cannot
    forget to carry it. The previous evidence builder labelled every dump "truncated"
    whether it was or not, which made a cut paper indistinguishable from a complete one.
    """
    m = re.search(r"\[\.\.\. ([\d,]+) characters cut from the middle", text)
    return int(m.group(1).replace(",", "")) if m else 0


def resolve(p: dict, cfg: dict | None = None, limit: int = LIMIT,
            refetch: bool = False, quiet: bool = True) -> tuple[str, str]:
    """(text, where it came from) for one paper. Cached under build/fulltext/<slug>.txt.

    Cached because a re-draft after a prompt change must not re-download 117 papers, and
    because arXiv asks for that restraint. A miss is retried and a cached *failure* is
    never honoured, so a source added today fixes a paper that came up empty yesterday; a
    cache written by a superseded extractor is refetched too (see _stale), one paper at a
    time as each is read. The cache holds the whole text -- shortening to `limit`, keeping
    both ends and saying so, is per-call.
    """
    cfg = cfg or load_config()
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"{p['slug']}.txt")
    if os.path.exists(path) and not refetch:
        with open(path, encoding="utf-8") as f:
            cached = f.read()
        src = source_of(p["slug"])
        # Long-and-unattributed caches are honoured too, from before this file recorded a
        # source. Not a guess: the implementation that wrote them could read one field and no
        # other, so a long cache with no source came from links.html. Labelled `inferred`
        # anyway, so a reader can tell a reconstruction from a fetch that happened.
        if cached and len(cached) >= MIN_CHARS and not found(src):
            url = (p.get("links") or {}).get("html")
            src = f"arxiv-html {url} (inferred)" if url else "(unrecorded)"
            # Version 1 on purpose: an inferred source came from the implementation that
            # only ever read links.html, so it is html-extracted and due a refetch.
            _remember(p["slug"], src, len(cached), version=1)
        if cached and (found(src) or len(cached) >= MIN_CHARS) \
                and not _stale(p["slug"], src, p.get("arxiv_version")):
            return fit(cached, limit)[0], src

    got = _local(p["slug"])
    if got:
        text, source = got
    else:
        text, source = "", ""
        for name, kind, url in _candidates(p, cfg):
            if not quiet:
                print(f"    try {name}: {url}", file=sys.stderr)
            cand, floor = _fetch(kind, url)
            cand = drop_references(cand)
            if len(cand) >= floor:
                text, source = cand, f"{name} {url}"
                break

    if not text and os.path.exists(path):
        # Keep what we have. A refetch this file initiated (a bumped extractor, not a
        # user asking) must not turn a paper we can read into one we cannot because
        # arXiv answered 503 this minute.
        with open(path, encoding="utf-8") as f:
            cached = f.read()
        if cached and (found(source_of(p["slug"])) or len(cached) >= MIN_CHARS):
            return fit(cached, limit)[0], f"{source_of(p['slug'])} (refetch failed)"

    if text:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    elif os.path.exists(path):
        # Removed rather than overwritten with nothing. Every other reader of this
        # directory tests the cache's content before honouring it, but validate.py's
        # figure check tests only that the file is there, and zero bytes tells it the
        # paper states no numbers when what happened is that no source answered.
        os.remove(path)
    _remember(p["slug"], source or NONE, len(text), pin=_pin(p["slug"]),
              arxiv=p.get("arxiv_version") if text else None)
    return fit(text, limit)[0], source or NONE


# --------------------------------------------------------------- abstracts

def _strip_jats(s: str) -> str:
    s = re.sub(r"(?i)<(title|h\d)[^>]*>\s*abstract\s*</\1>", " ", s or "")
    return _WS.sub(" ", _html.unescape(_TAG.sub(" ", s))).strip()


def resolve_abstract(p: dict) -> tuple[str, str] | None:
    """An abstract for a record that has none, from the metadata APIs.

    Separate from `resolve` because it answers a different question and has a different
    bar. `collect.py` gets abstracts from arXiv, which leaves the never-preprinted
    papers empty -- and an empty abstract is close to unretrievable in embedding search
    and makes the paper's own page thin enough that Scholar may not index it. The Nature
    debating-system paper is the case: no OA full text anywhere legitimate, but Europe
    PMC publishes the abstract, and Crossref has it as JATS.
    """
    doi = paper_doi(p)
    # An id we already hold, never a title search. A fuzzy title match here would
    # publish another paper's abstract on his page, which is the one error in this file
    # that is worse than the empty field it fixes.
    for key in _s2_keys(p, doi):
        d = get_json("https://api.semanticscholar.org/graph/v1/paper/"
                     f"{key}?fields=abstract", retries=3)
        if isinstance(d, dict) and (d.get("abstract") or "").strip():
            return " ".join(d["abstract"].split()), "semantic-scholar"
    if not doi:
        return None
    rec = _epmc_record(doi)
    if rec and (rec.get("abstractText") or "").strip():
        return _strip_jats(rec["abstractText"]), "europe-pmc"
    d = get_json(f"https://api.crossref.org/works/{doi}", retries=3)
    abst = ((d or {}).get("message") or {}).get("abstract")
    if abst:
        return _strip_jats(abst), "crossref"
    oa = get_json(f"https://api.openalex.org/works/doi:{doi}", retries=3)
    inv = (oa or {}).get("abstract_inverted_index")
    if isinstance(inv, dict) and inv:
        # OpenAlex ships abstracts word -> [positions] to sidestep redistribution
        # limits. Inverting it back is lossless for our purposes and is what every
        # client does.
        words = sorted(((i, w) for w, ps in inv.items() for i in ps))
        return " ".join(w for _, w in words), "openalex"
    return None


# --------------------------------------------------------------- cli

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--report", action="store_true",
                    help="one line per paper: chars and where the text came from")
    ap.add_argument("--slug", nargs="+", help="resolve exactly these papers")
    ap.add_argument("--refetch", action="store_true", help="ignore the cache")
    ap.add_argument("--show", type=int, default=0, metavar="N",
                    help="print the first N characters of each resolved text")
    ap.add_argument("--abstracts", action="store_true",
                    help="show what resolve_abstract() finds for records with none")
    args = ap.parse_args()

    cfg = load_config()
    papers = read_papers()
    by_slug = {p["slug"]: p for p in papers}

    if args.abstracts:
        for p in papers:
            if (p.get("abstract") or "").strip():
                continue
            got = resolve_abstract(p)
            print(f"{p['slug']}\n  "
                  + (f"{got[1]}: {got[0][:200]}..." if got else "(nothing)"))
        return

    todo = ([by_slug[s] for s in args.slug if s in by_slug] if args.slug
            else sorted(papers, key=lambda q: -(q.get("citations") or 0)))
    if args.report and not args.slug:
        print(f"{'chars':>7}  {'source':<18} slug")
    missing = []
    shortened = []
    for p in todo:
        text, source = resolve(p, cfg, refetch=args.refetch,
                               quiet=not (args.slug or args.show))
        if not found(source):
            missing.append(p["slug"])
        # The whole length, not the length of what one call returned: the column used to
        # print the latter, so a paper longer than the limit reported the limit and read
        # as if that were all there was of it.
        cut = cut_chars(text)
        if cut:
            shortened.append((p["slug"], len(text) + cut))
        print(f"{len(text) + cut:>7}{'+' if cut else ' '} "
              f"{source.split()[0][:18]:<18} {p['slug']}")
        if args.show:
            print("  | " + "\n  | ".join(text[:args.show].splitlines()[:40]))
    print(f"\n{len(todo) - len(missing)}/{len(todo)} papers resolved to a text",
          file=sys.stderr)
    if shortened:
        print(f"{len(shortened)} longer than the {LIMIT:,}-char limit, so a draft sees "
              "both ends and a marked gap:", file=sys.stderr)
        for slug, n in sorted(shortened, key=lambda x: -x[1]):
            print(f"  {n:>7}  {slug}", file=sys.stderr)
    if missing:
        print("No open copy found for:", file=sys.stderr)
        for slug in missing:
            print(f"  {slug}", file=sys.stderr)
        print("Put the PDF at data/fulltext/<slug>.pdf (gitignored) and rerun.",
              file=sys.stderr)


if __name__ == "__main__":
    main()
