"""hexcli.library — documents the user added, searchable with no network.

`/library add <file or folder>` cuts documents into passages and keeps them in
one SQLite file. The index is SQLite's own full-text search; the embedding
model memory uses re-orders the best hits when it is installed. The tool is
offered to the model only on a question some passage covers, so a user with no
library, or an unrelated question, gets the prompt they always had.
"""
from __future__ import annotations

import html
import json
import re
import shutil
import sqlite3
import subprocess
import zipfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

from hexcli import paths
from hexcli.tools import _encoding

PASSAGE_CHARS = 800
MAX_FILE_BYTES = 60_000_000
_CANDIDATES = 10
_TEXT = {".txt", ".md", ".markdown", ".rst", ".tex", ".csv", ".log", ".srt",
         ".py", ".js", ".ts", ".java", ".c", ".h", ".cpp", ".cs", ".go", ".rs", ".r", ".rmd", ".sql", ".ps1", ".sh"}
KINDS = _TEXT | {".html", ".htm", ".ipynb", ".docx", ".pptx", ".pdf"}
_SKIP_DIRS = {"node_modules", "__pycache__", "venv", "site-packages", "dist", "build"}
_STOP = frozenset("""a about according all also am an and any are as at be been but by can could did do does doing for from
    get give had has have how i if in into is it its just know like make many me mean means more most much my need no not of
    on one or our out say says should show so some tell than that the their them then there these they this to up us use used
    using was we were what whats when where which who why will with would you your explain describe define difference between
    please file files folder notes library document documents""".split())
_ASKED = re.compile(r"\b(my|the|our) (notes?|library|textbook|slides?|lectures?|handouts?|course|readings?|manual|docs?)\b", re.I)

_QUESTION = re.compile(r"^(what|why|how|when|where|who|which|explain|describe|define|compare|summari[sz]e|tell me|is|are|does|do|did"
                       r"|can|should|was|were)\b|\?\s*$", re.I)


def db_path() -> Path:
    return paths.data_dir() / "library.db"


def _open() -> sqlite3.Connection:
    db = sqlite3.connect(db_path(), timeout=10)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS docs(id INTEGER PRIMARY KEY, path TEXT UNIQUE, root TEXT, stamp TEXT);
        CREATE VIRTUAL TABLE IF NOT EXISTS passages USING fts5(body, title, doc UNINDEXED, place UNINDEXED,
                                                               tokenize='porter unicode61');""")
    return db


# --- reading documents -------------------------------------------------------

def _strip_tags(text: str) -> str:
    text = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", text)
    text = re.sub(r"(?i)<(br|/p|/div|/li|/tr|/h[1-6])\b[^>]*>", "\n", text)
    return html.unescape(re.sub(r"<[^>]+>", " ", text))


def _office(path: Path) -> Iterator[tuple[str, str]]:
    """Word and PowerPoint files are zipped XML: a paragraph ends at </w:p> or </a:p>."""
    with zipfile.ZipFile(path) as z:
        if path.suffix.lower() == ".docx":
            parts = [("", "word/document.xml")]
        else:
            slides = [n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
            slides.sort(key=lambda n: int(re.search(r"\d+", n)[0]))
            parts = [(f"slide {i}", n) for i, n in enumerate(slides, 1)]
        for place, name in parts:
            xml = z.read(name).decode("utf-8", "replace")
            yield place, html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"</[wa]:p>|<w:br/>|<a:br/>|<w:tab/>", "\n", xml)))


def _pdf(path: Path) -> Iterator[tuple[str, str]]:
    try:
        import pypdf
    except ImportError:
        pypdf = None
    if pypdf is not None:
        for i, page in enumerate(pypdf.PdfReader(str(path)).pages, 1):
            yield f"page {i}", page.extract_text() or ""
        return
    exe = shutil.which("pdftotext")
    if exe is None:
        raise RuntimeError("PDF files need pypdf: pip install pypdf")
    out = subprocess.run([exe, "-enc", "UTF-8", str(path), "-"], capture_output=True, timeout=120, check=True)
    for i, page in enumerate(out.stdout.decode("utf-8", "replace").split("\f"), 1):
        yield f"page {i}", page


def read_document(path: Path) -> Iterator[tuple[str, str]]:
    """(place, text) for each page, slide or whole file."""
    kind = path.suffix.lower()
    if kind == ".pdf":
        yield from _pdf(path)
    elif kind in {".docx", ".pptx"}:
        yield from _office(path)
    else:
        raw = path.read_bytes()
        text = raw.decode(_encoding(path), "replace").removeprefix("\ufeff")
        if kind == ".ipynb":
            text = "\n\n".join("".join(c.get("source", "")) for c in json.loads(text).get("cells", []))
        yield "", _strip_tags(text) if kind in {".html", ".htm"} else text


def split_passages(text: str) -> list[str]:
    """Paragraphs joined up to PASSAGE_CHARS; a longer paragraph is cut at a sentence or a space."""
    out, cur = [], ""
    for para in re.split(r"\n\s*\n", text.replace("\r\n", "\n")):
        para = re.sub(r"[ \t]+", " ", para).strip()
        at = 0
        while len(para) - at > PASSAGE_CHARS:
            end = at + PASSAGE_CHARS
            cut = max(para.rfind(". ", at, end) + 1, para.rfind("\n", at, end))
            if cut < at + PASSAGE_CHARS // 2:
                cut = para.rfind(" ", at, end)
            cut = cut if cut > at else end
            if cur:
                out.append(cur)
                cur = ""
            out.append(para[at:cut].strip())
            at = cut
        para = para[at:].strip()
        if cur and len(cur) + len(para) > PASSAGE_CHARS:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n\n{para}".strip() if para else cur
    return [p for p in [*out, cur] if len(re.findall(r"\w", p)) >= 20]


# --- the store ---------------------------------------------------------------

def _files(root: Path) -> list[Path]:
    if root.is_file():
        return [root]
    return sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in KINDS
                  and not any(x.startswith(".") or x.lower() in _SKIP_DIRS for x in p.relative_to(root).parts[:-1]))


def add(target: str) -> tuple[int, list[tuple[str, str]]]:
    """Index a file or folder. (files now up to date, [(file, why it was left out)]). Unchanged files are kept."""
    root = Path(target).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"No such file or folder: {target}")
    if root.is_file() and root.suffix.lower() not in KINDS:
        raise ValueError(f"Cannot read {root.suffix or 'this kind of'} files.")
    done, left = 0, []
    with closing(_open()) as db:
        files = _files(root)
        kept = {str(p) for p in files}
        for doc, path in db.execute("SELECT id, path FROM docs").fetchall():
            if root in Path(path).parents and path not in kept:
                _forget(db, doc)
        for p in files:
            old = None
            try:
                st = p.stat()
                stamp = f"{st.st_size}:{st.st_mtime_ns}"
                old = db.execute("SELECT id, stamp FROM docs WHERE path = ?", (str(p),)).fetchone()
                if old and p != root:        # a file added alone before belongs to its folder now
                    db.execute("UPDATE docs SET root = ? WHERE id = ?", (str(root), old[0]))
                if old and old[1] == stamp:
                    done += 1
                    continue
                if st.st_size > MAX_FILE_BYTES:
                    raise ValueError("too large")
                rows = [(x, p.stem, place) for place, text in read_document(p) for x in split_passages(text)]
                if not rows:
                    raise ValueError("no text in it")
            except Exception as exc:  # noqa: BLE001 -- one bad document must not lose the folder
                left.append((p.name, str(exc) or type(exc).__name__))
                if old and not isinstance(exc, OSError):     # its old text is no longer in it
                    _forget(db, old[0])
                continue
            if old:
                _forget(db, old[0])
            doc = db.execute("INSERT INTO docs(path, root, stamp) VALUES(?,?,?)", (str(p), str(root), stamp)).lastrowid
            db.executemany("INSERT INTO passages(body, title, doc, place) VALUES(?,?,?,?)",
                           [(b, t, doc, place) for b, t, place in rows])
            db.commit()
            done += 1
        db.commit()
    _seen.clear()
    return done, left


def _forget(db: sqlite3.Connection, doc: int) -> None:
    db.execute("DELETE FROM passages WHERE doc = ?", (doc,))
    db.execute("DELETE FROM docs WHERE id = ?", (doc,))


def remove(target: str) -> int:
    """Forget a file, or everything under a folder. The documents themselves are not touched."""
    if not db_path().exists():
        return 0
    path = Path(target).expanduser().resolve()
    with closing(_open()) as db:
        gone = [d for d, p in db.execute("SELECT id, path FROM docs").fetchall()
                if Path(p) == path or path in Path(p).parents]
        for doc in gone:
            _forget(db, doc)
        db.commit()
    _seen.clear()
    return len(gone)


def roots() -> list[tuple[str, int]]:
    """What was added, with the number of files under each."""
    if not db_path().exists():
        return []
    with closing(_open()) as db:
        return db.execute("SELECT root, COUNT(*) FROM docs GROUP BY root ORDER BY root").fetchall()


# --- searching ---------------------------------------------------------------

def _terms(query: str) -> list[str]:
    words = re.findall(r"[^\W_]+", query.lower())
    return list(dict.fromkeys(w for w in words if w not in _STOP and (len(w) > 1 or w.isdigit())))[:16]


def _hits(query: str, limit: int) -> list[tuple[str, str, str]]:
    terms = _terms(query)
    if not terms or not db_path().exists():
        return []
    match = " OR ".join(f'"{t}"' for t in terms)
    with closing(_open()) as db:
        return db.execute("SELECT p.body, d.path, p.place FROM passages p JOIN docs d ON d.id = p.doc "
                          "WHERE passages MATCH ? ORDER BY bm25(passages, 1.0, 2.0) LIMIT ?", (match, limit)).fetchall()


_seen: dict[str, bool] = {}


def covers(query: str) -> bool:
    """Whether to offer the library: the user names their notes, or asks a question and one of the best
    passages holds most of its words."""
    if not db_path().exists():
        return False
    if query not in _seen:
        if len(_seen) > 64:
            _seen.clear()
        _seen[query] = _covers(query)
    return _seen[query]


def _covers(query: str) -> bool:
    try:
        if _ASKED.search(query):
            return bool(roots())
        terms = _terms(query)
        if len(terms) < 2 or not _QUESTION.search(query.strip()):
            return False
        for body, path, _place in _hits(query, 5):
            text = f"{Path(path).stem} {body}".lower()
            if sum(t[:max(4, len(t) - 3)] in text for t in terms) >= max(2, 0.7 * len(terms)):
                return True
    except sqlite3.Error:
        pass
    return False


def search_library_tool(query: str, top_k: int = 3) -> str:
    hits = _hits(query, _CANDIDATES)
    if not hits:
        return "Nothing in the library matches. Try other words from the subject." if roots() else "The library is empty."
    from hexcli.memory import _Embedder
    vectors = _Embedder.instance().embed([query, *(h[0] for h in hits)])
    if vectors is not None:                               # full-text rank and meaning, equally weighted by rank
        near = sorted(range(len(hits)), key=lambda i: -float(vectors[i + 1] @ vectors[0]))
        score = {i: 1 / (10 + i) + 1 / (10 + near.index(i)) for i in range(len(hits))}
        hits = [hits[i] for i in sorted(score, key=lambda i: -score[i])]
    return "\n\n".join(f"[{Path(path).name}{', ' + place if place else ''}]\n{body}" for body, path, place in hits[:top_k])
