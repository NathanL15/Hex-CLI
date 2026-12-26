#!/usr/bin/env python3
"""evals/test_library.py: documents added with /library, their passages, search and when the tool is offered.

Offline: no model server is needed.
"""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest.mock
import zipfile
from collections.abc import Iterator
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import hexcli.agent as sa
from hexcli import library, memory, repl

NOTES = """# Kiln schedule

Stoneware is bisque fired to cone 06, about 999 C, over nine hours.

Glaze firing for the blue celadon stops at cone 6. Hold the peak temperature for fifteen minutes.
"""
QUESTION = "what cone is the celadon glaze fired to?"


@contextlib.contextmanager
def home(embed: bool = False) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        root = Path(d).resolve()
        (root / "docs").mkdir()
        (root / "docs" / "kiln.md").write_text(NOTES, encoding="utf-8")
        library._seen.clear()
        off = contextlib.nullcontext() if embed else unittest.mock.patch.object(memory._Embedder, "embed", lambda self, t: None)
        with unittest.mock.patch.dict(os.environ, {"HEXCLI_HOME": str(root / "home")}), off:
            yield root
        library._seen.clear()


def test_no_library_leaves_the_prompt_alone() -> None:
    with home() as root:
        prompt = sa.build_autopilot_prompt(str(root), 15, QUESTION)
        assert "search_library" not in prompt
        assert not library.db_path().exists(), "asking must not create the store"


def test_tool_is_offered_only_when_a_passage_covers_the_question() -> None:
    with home() as root:
        assert library.add(str(root / "docs")) == (1, [])
        assert "search_library" in sa.build_autopilot_prompt(str(root), 15, QUESTION)
        assert "search_library" in sa.build_autopilot_prompt(str(root), 15, "check my notes on firing")
        for q in ("fix the bug in app.py", "how much memory is free?", "hello", "what is a python decorator?",
                  "set the celadon glaze cone in config.py"):
            assert "search_library" not in sa.build_autopilot_prompt(str(root), 15, q), q


def test_answer_names_the_document() -> None:
    with home() as root:
        library.add(str(root / "docs"))
        out = sa.execute_tool_call({}, {"tool": "search_library", "args": {"query": "celadon glaze cone"}}, "powershell")
        assert out.startswith("[kiln.md]") and "cone 6" in out, out
        assert "Nothing in the library matches" in library.search_library_tool("submarine sonar")


def test_changed_and_deleted_files_are_picked_up() -> None:
    with home() as root:
        doc = root / "docs" / "kiln.md"
        library.add(str(root / "docs"))
        doc.write_text("The celadon glaze is now fired to cone 10 in a reduction atmosphere.", encoding="utf-8")
        library.add(str(root / "docs"))
        out = library.search_library_tool("celadon cone")
        assert "cone 10" in out and "fifteen" not in out, out
        doc.unlink()
        library.add(str(root / "docs"))
        assert library.roots() == []


def test_remove_forgets_the_passages_and_keeps_the_file() -> None:
    with home() as root:
        library.add(str(root / "docs"))
        assert library.remove(str(root / "docs")) == 1
        assert library.search_library_tool("celadon") == "The library is empty."
        assert (root / "docs" / "kiln.md").exists()


def test_office_html_and_notebook_text() -> None:
    with home() as root:
        d = root / "docs"
        with zipfile.ZipFile(d / "a.docx", "w") as z:
            z.writestr("word/document.xml", "<w:p><w:t>Walrus &amp; seal feeding </w:t><w:t>happens at noon daily.</w:t></w:p>")
        with zipfile.ZipFile(d / "b.pptx", "w") as z:
            for i in (1, 2, 10):
                z.writestr(f"ppt/slides/slide{i}.xml", f"<a:p><a:t>Heron colony survey number {i} results</a:t></a:p>")
        (d / "c.html").write_text("<head><title>x</title></head><p>Otter dens &lt;near&gt; the river bank</p><script>var z=1</script>", encoding="utf-8")
        (d / "d.ipynb").write_text('{"cells":[{"source":["Badger tracking ","collar notes here"]}]}', encoding="utf-8")
        (d / "bad.docx").write_bytes(b"not a zip")
        done, left = library.add(str(d))
        assert done == 5 and [n for n, _ in left] == ["bad.docx"], (done, left)
        assert "Walrus & seal feeding happens at noon" in library.search_library_tool("walrus")
        assert "[b.pptx, slide 3]\nHeron colony survey number 10" in library.search_library_tool("heron 10"), "slides in number order"
        assert "<near>" in library.search_library_tool("otter dens")
        assert "Badger tracking collar" in library.search_library_tool("badger")


def test_passages_keep_all_the_text_and_stay_short() -> None:
    text = "\n\n".join(f"Paragraph {i}. " + "Words of the passage follow here. " * (i % 40) for i in range(60))
    parts = library.split_passages(text)
    assert max(map(len, parts)) <= library.PASSAGE_CHARS
    assert "".join("".join(parts).split()) == "".join(text.split())
    assert library.split_passages("x" * 2000) and library.split_passages("") == []


def test_quotes_and_operators_in_a_question_are_plain_words() -> None:
    with home() as root:
        library.add(str(root / "docs"))
        for q in ('celadon" OR body:*', "NEAR(celadon, 5)", "celadon AND NOT", "''; DROP TABLE docs"):
            library.search_library_tool(q)
            library.covers(q)
        assert library.roots()


def test_command() -> None:
    with home() as root:
        def run(line: str) -> str:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                repl._handle_library_cmd(line)
            return buf.getvalue()
        assert "library is empty" in run("/library")
        assert "Library updated." in run(f'/library add "{root / "docs"}"')
        assert "1 file" in run("/library")
        assert "[kiln.md]" in run("/library search celadon")
        assert "No such file or folder" in run("/library add nowhere-at-all")
        assert "Usage" in run("/library add")
        assert "Removed" in run(f"/library remove {root / 'docs'}")

def test_long_text_without_blank_lines_is_cut_quickly() -> None:
    import time
    text = "\n".join(f"{i},name {i},value" for i in range(200_000))
    start = time.perf_counter()
    parts = library.split_passages(text)
    assert time.perf_counter() - start < 4 and max(map(len, parts)) <= library.PASSAGE_CHARS
    assert "".join("".join(parts).split()) == "".join(text.split()), "nothing is lost at a cut"


def test_an_emptied_document_and_a_deleted_one_are_forgotten() -> None:
    with home() as root:
        lone = root / "docs" / "kiln.md"
        library.add(str(lone))
        library.add(str(root / "docs"))
        assert [r for r, _n in library.roots()] == [str((root / "docs").resolve())]
        lone.write_text("", encoding="utf-8")
        library.add(str(root / "docs"))
        assert library.roots() == []


def test_older_windows_text_keeps_its_accents() -> None:
    with home() as root:
        (root / "docs" / "fr.txt").write_bytes("La cuisson céramique à haute température dure longtemps.".encode("cp1252"))
        library.add(str(root / "docs"))
        assert "céramique" in library.search_library_tool("cuisson longtemps")

def test_a_file_deleted_from_a_folder_added_twice_over_is_forgotten() -> None:
    with home() as root:
        docs = root / "docs"
        (docs / "sub").mkdir()
        (docs / "sub" / "z.md").write_text("Zeppelins were filled with hydrogen, a gas lighter than air.", encoding="utf-8")
        library.add(str(docs))
        library.add(str(docs / "sub"))
        (docs / "sub" / "z.md").unlink()
        library.add(str(docs))
        assert "hydrogen" not in library.search_library_tool("hydrogen zeppelins")


TESTS = [v for k, v in list(globals().items()) if k.startswith("test_")]


def main() -> int:
    failed = 0
    for t in TESTS:
        try:
            t()
            print(f"  PASS  {t.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  FAIL  {t.__name__}: {type(exc).__name__}: {exc}")
    print(f"{len(TESTS) - failed}/{len(TESTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
