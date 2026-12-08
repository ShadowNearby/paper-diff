"""End-to-end test suite for paper-diff across diverse LaTeX setups."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_BIN = REPO_ROOT / "scripts" / "paper-diff"


def run_cli(*args: str, cwd: Path, stdin_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(
        [sys.executable, str(CLI_BIN), *args],
        cwd=cwd,
        input=stdin_text,
        capture_output=True,
        text=True,
    )
    if check and r.returncode != 0:
        raise AssertionError(
            f"CLI failed (rc={r.returncode}): {args}\n--- STDOUT ---\n{r.stdout}\n--- STDERR ---\n{r.stderr}"
        )
    return r


def has_cmd(name: str) -> bool:
    import os

    path = "/Library/TeX/texbin:/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", "")
    return shutil.which(name, path=path) is not None


TWO_COL_PAPER = r"""\documentclass[letterpaper,twocolumn,10pt]{article}
\usepackage{booktabs}
\usepackage{hyperref}
\usepackage{xspace}
\newcommand{\mytool}{\textsc{HyperTool}\xspace}
\newcommand{\mypara}[1]{\par\noindent\textbf{#1}\xspace}
\title{General Testing Paper for \mytool}
\author{Anonymous Author}
\date{}
\begin{document}
\maketitle
\input{sections/intro}
\input{sections/eval}
\bibliographystyle{plain}
\bibliography{refs}
\end{document}
"""

TWO_COL_INTRO = r"""\section{Introduction}
\label{sec:intro}

We evaluate \mytool across multiple workloads (\autoref{tab:results}).
Our method improves throughput by 12\% over the baseline~\cite{smith2025}
while keeping memory overhead small.

\mypara{Key takeaway.} Everything stays deterministic across runs.
"""

TWO_COL_EVAL = r"""\section{Evaluation}
\label{sec:eval}

\begin{table}[t]
  \centering
  \begin{tabular}{lc}
    \toprule
    System & Speedup \\
    \midrule
    Baseline & 1.00$\times$ \\
    \mytool & 1.12$\times$ \\
    \bottomrule
  \end{tabular}
  \caption{End-to-end speedup comparison of \mytool.}
  \label{tab:results}
\end{table}

As summarized in \autoref{tab:results}, \mytool achieves 1.12$\times$ speedup
on the standard benchmark suite.
"""

SAMPLE_BIB = r"""@inproceedings{smith2025,
  author = {Alice Smith},
  title = {A Sample Reference Paper},
  booktitle = {Proceedings of TestConf},
  year = {2025}
}
"""


class PaperDiffTestSuite(unittest.TestCase):
    def test_doctor_and_version(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            r = run_cli("--version", cwd=Path(td))
            self.assertIn("paper-diff", r.stdout)
            d = run_cli("doctor", cwd=Path(td))
            self.assertEqual(d.returncode, 0)
            self.assertIn("All required dependencies are ready", d.stdout)

    def test_two_column_run_deleted_float_page_limit_and_apply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "mypaper"
            (repo / "sections").mkdir(parents=True)
            (repo / "main.tex").write_text(TWO_COL_PAPER, encoding="utf-8")
            (repo / "sections" / "intro.tex").write_text(TWO_COL_INTRO, encoding="utf-8")
            (repo / "sections" / "eval.tex").write_text(TWO_COL_EVAL, encoding="utf-8")
            (repo / "refs.bib").write_text(SAMPLE_BIB, encoding="utf-8")

            # Test init creates .paper-diff.toml
            run_cli("init", cwd=repo)
            self.assertTrue((repo / ".paper-diff.toml").is_file())

            # Propose removing Table 1 and updating intro with soft-wrap old string!
            edits = [
                {
                    "file": "sections/intro.tex",
                    "old": "We evaluate \\mytool across multiple workloads (\\autoref{tab:results}). Our method improves throughput by 12\\%",
                    "new": "We evaluate \\mytool across multiple workloads (\\autoref{sec:eval}). Our method improves throughput by 25\\%",
                },
                {
                    "file": "sections/eval.tex",
                    "old": TWO_COL_EVAL,
                    "new": (
                        "\\section{Evaluation}\n\\label{sec:eval}\n\n"
                        "\\mytool achieves 1.25$\\times$ speedup on the standard benchmark suite.\n"
                    ),
                },
            ]
            r = run_cli(
                "run",
                "--name",
                "drop-table",
                "--page-limit",
                "1",
                "--json",
                "--edits",
                "-",
                cwd=repo,
                stdin_text=json.dumps(edits),
            )
            data = json.loads(r.stdout)
            self.assertEqual(data["engine"], "pdflatex")
            self.assertEqual(data["bib_backend"], "bibtex")
            self.assertTrue(Path(data["diff_pdf"]).is_file())
            self.assertTrue(Path(data["proposed_pdf"]).is_file())
            self.assertGreaterEqual(len(data["crops"]), 2)
            for c in data["crops"]:
                self.assertTrue(Path(c["png_path"]).is_file())
            self.assertTrue(data["page_limit_status"].startswith("PASS"))

            # Verify deleted \autoref{tab:results} rendered as "Table 1" and NOT "??"
            diff_txt = subprocess.check_output(["pdftotext", data["diff_pdf"], "-"], text=True)
            self.assertNotIn("??", diff_txt)
            self.assertIn("Table 1", diff_txt)
            self.assertIn("Removed Table 1", diff_txt)

            # Verify original repo untouched before apply
            self.assertIn("12\\%", (repo / "sections" / "intro.tex").read_text(encoding="utf-8"))

            # Apply and verify files updated
            run_cli("apply", "--name", "drop-table", "--no-build", cwd=repo)
            self.assertIn("25\\%", (repo / "sections" / "intro.tex").read_text(encoding="utf-8"))
            self.assertNotIn("\\begin{table}", (repo / "sections" / "eval.tex").read_text(encoding="utf-8"))

            # List & clean
            ls = run_cli("list", cwd=repo)
            self.assertIn("drop-table", ls.stdout)
            run_cli("clean", "--name", "drop-table", cwd=repo)

    def test_git_mode_keeps_unignored_repo_clean(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "gitpaper"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)

            v1 = r"""\documentclass{article}
\begin{document}
\section{Overview}
Initial latency is 100 ms.
\end{document}
"""
            v2 = r"""\documentclass{article}
\begin{document}
\section{Overview}
Optimized latency is 42 ms.
\end{document}
"""
            (repo / "paper.tex").write_text(v1, encoding="utf-8")
            subprocess.run(["git", "add", "paper.tex"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "v1"], cwd=repo, check=True)

            (repo / "paper.tex").write_text(v2, encoding="utf-8")
            subprocess.run(["git", "add", "paper.tex"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "v2"], cwd=repo, check=True)

            # NOTE: NO .gitignore at all! paper-diff must route cache outside repo so git status stays 100% clean.
            r = run_cli("git", "--from", "HEAD~1", "--to", "HEAD", "--json", cwd=repo)
            data = json.loads(r.stdout)
            self.assertTrue(Path(data["diff_pdf"]).is_file())
            self.assertEqual(len(data["crops"]), 1)

            status = subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True).strip()
            self.assertEqual(status, "", f"git status should remain completely clean, got: {status!r}")

    def test_compare_standalone_files_and_dirs_no_git(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            f1 = base / "v1.tex"
            f2 = base / "v2.tex"
            f1.write_text("\\documentclass{article}\n\\begin{document}\nHello old world.\n\\end{document}\n", encoding="utf-8")
            f2.write_text("\\documentclass{article}\n\\begin{document}\nHello bright new world.\n\\end{document}\n", encoding="utf-8")

            out_dir = base / "diff_out"
            r = run_cli("compare", str(f1), str(f2), "-o", str(out_dir), "--json", cwd=base)
            data = json.loads(r.stdout)
            self.assertTrue(Path(data["diff_pdf"]).is_file())
            self.assertEqual(len(data["crops"]), 1)

    @unittest.skipUnless(has_cmd("xelatex"), "xelatex not installed")
    def test_xelatex_auto_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "xepaper"
            repo.mkdir()
            (repo / "main.tex").write_text(
                "% !TEX program = xelatex\n"
                "\\documentclass[a4paper]{article}\n"
                "\\usepackage{geometry}\n"
                "\\begin{document}\n"
                "XeLaTeX compiles cleanly at speed 1.0x.\n"
                "\\end{document}\n",
                encoding="utf-8",
            )
            edits = [{"file": "main.tex", "old": "speed 1.0x", "new": "speed 3.5x"}]
            r = run_cli("run", "--name", "xe-test", "--json", "--edits", "-", cwd=repo, stdin_text=json.dumps(edits))
            data = json.loads(r.stdout)
            self.assertEqual(data["engine"], "xelatex")
            self.assertTrue(Path(data["diff_pdf"]).is_file())
            self.assertEqual(len(data["crops"]), 1)

    @unittest.skipUnless(has_cmd("lualatex"), "lualatex not installed")
    def test_lualatex_auto_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "luapaper"
            repo.mkdir()
            (repo / "main.tex").write_text(
                "% !TEX program = lualatex\n"
                "\\documentclass[letterpaper]{article}\n"
                "\\begin{document}\n"
                "LuaLaTeX uses native savepos primitives for value 10.\n"
                "\\end{document}\n",
                encoding="utf-8",
            )
            edits = [{"file": "main.tex", "old": "value 10", "new": "value 99"}]
            r = run_cli("run", "--name", "lua-test", "--json", "--edits", "-", cwd=repo, stdin_text=json.dumps(edits))
            data = json.loads(r.stdout)
            self.assertEqual(data["engine"], "lualatex")
            self.assertTrue(Path(data["diff_pdf"]).is_file())
            self.assertEqual(len(data["crops"]), 1)


if __name__ == "__main__":
    unittest.main()
