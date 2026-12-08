"""LaTeX dependency tracing, macro discovery, latexdiff wrapping, and fast compilation."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess

from .config import BASE_ENV, SKIP_DIR_NAMES, git_is_ignored, git_run, is_git_repo

DIF_PREAMBLE_TEMPLATE = r"""
% === PAPER-DIFF AUTO PREAMBLE ===
\RequirePackage[normalem]{ulem}
\RequirePackage{color}
\definecolor{DIFaddcolor}{rgb}{0,0.28,0.82}
\definecolor{DIFdelcolor}{rgb}{0.82,0.08,0.08}
\newwrite\difflocfile
\immediate\openout\difflocfile=\jobname.diffloc
\newcount\difflocid
\makeatletter
\ifdefined\savepos
  \let\diffloc@savepos\savepos
  \let\diffloc@lastxpos\lastxpos
  \let\diffloc@lastypos\lastypos
  \let\diffloc@pageh\pageheight
  \def\diffloc@eng{lua}
\else
  \let\diffloc@savepos\pdfsavepos
  \let\diffloc@lastxpos\pdflastxpos
  \let\diffloc@lastypos\pdflastypos
  \let\diffloc@pageh\pdfpageheight
  \ifdefined\XeTeXversion\def\diffloc@eng{xe}\else\def\diffloc@eng{pdf}\fi
\fi
\newcommand{\DIFmarkpos}[1]{%
  \ifhmode
    \global\advance\difflocid by 1\relax
    \diffloc@savepos
    \begingroup
    \edef\diffloc@tmp{\write\difflocfile{#1|\the\difflocid|\noexpand\the\count0|\noexpand\number\diffloc@lastxpos|\noexpand\number\diffloc@lastypos|\number\diffloc@pageh|\number\paperheight|\diffloc@eng}}%
    \diffloc@tmp
    \endgroup
  \else\ifmmode
    \global\advance\difflocid by 1\relax
    \diffloc@savepos
    \begingroup
    \edef\diffloc@tmp{\write\difflocfile{#1|\the\difflocid|\noexpand\the\count0|\noexpand\number\diffloc@lastxpos|\noexpand\number\diffloc@lastypos|\number\diffloc@pageh|\number\paperheight|\diffloc@eng}}%
    \diffloc@tmp
    \endgroup
  \fi\fi
}
\providecommand{\DIFaddtex}[1]{{\protect\color{DIFaddcolor}__ADD_BODY__}}
\providecommand{\DIFdeltex}[1]{{\protect\color{DIFdelcolor}\sout{#1}}}
\providecommand{\DIFadd}[1]{\DIFmarkpos{ADD_S}\DIFaddtex{#1}\DIFmarkpos{ADD_E}}
\providecommand{\DIFdel}[1]{\DIFmarkpos{DEL_S}\DIFdeltex{#1}\DIFmarkpos{DEL_E}}
\providecommand{\DIFaddbegin}{}
\providecommand{\DIFaddend}{}
\providecommand{\DIFdelbegin}{}
\providecommand{\DIFdelend}{}
\providecommand{\DIFmodbegin}{}
\providecommand{\DIFmodend}{}
\providecommand{\DIFaddFL}[1]{\DIFadd{#1}}
\providecommand{\DIFdelFL}[1]{\DIFdel{#1}}
\providecommand{\DIFaddbeginFL}{}
\providecommand{\DIFaddendFL}{}
\providecommand{\DIFdelbeginFL}{}
\providecommand{\DIFdelendFL}{}
\AtBeginDocument{%
  \@ifpackageloaded{hyperref}{%
    __HYPERSETUP_LINE__
    \providecommand{\pdfstringdefDisableCommands}[1]{}%
    \pdfstringdefDisableCommands{%
      \def\DIFadd#1{#1}%
      \def\DIFdel#1{}%
      \def\DIFaddFL#1{#1}%
      \def\DIFdelFL#1{}%
      \def\sout#1{}%
      \def\uwave#1{#1}%
      \def\DIFmarkpos#1{}%
    }%
  }{}%
}
\makeatother
% === END PAPER-DIFF PREAMBLE ===
"""

DEFAULT_MBOX_SAFE_CMDS = [
    "autoref",
    "cref",
    "Cref",
    "vref",
    "nameref",
    "ref",
    "eqref",
    "pageref",
    "cite",
    "citet",
    "citep",
    "citeauthor",
    "citeyear",
    "autocite",
    "textcite",
    "parencite",
    "footcite",
    "SI",
    "num",
    "gls",
    "glspl",
    "ac",
    "acp",
]

DEFAULT_TEXT_CMDS = [
    "emph",
    "textbf",
    "textit",
    "texttt",
    "textsc",
    "underline",
]

# Never pass these standard structural/control commands as safecmd/textcmd
RESERVED_MACRO_NAMES = {
    "documentclass",
    "usepackage",
    "RequirePackage",
    "begin",
    "end",
    "input",
    "include",
    "subfile",
    "label",
    "caption",
    "includegraphics",
    "bibliography",
    "bibliographystyle",
    "addbibresource",
    "section",
    "subsection",
    "subsubsection",
    "paragraph",
    "subparagraph",
    "chapter",
    "title",
    "author",
    "date",
    "maketitle",
    "tableofcontents",
    "footnote",
    "thanks",
    "newcommand",
    "renewcommand",
    "providecommand",
    "DeclareRobustCommand",
    "def",
    "let",
    "if",
    "else",
    "fi",
    "the",
    "par",
    "item",
    "hline",
    "cline",
    "toprule",
    "midrule",
    "bottomrule",
    "DIFadd",
    "DIFdel",
    "DIFaddFL",
    "DIFdelFL",
    "DIFmarkpos",
    "sectionautorefname",
    "subsectionautorefname",
    "subsubsectionautorefname",
    "thesubfigure",
    "headrulewidth",
    "footrulewidth",
}

INCLUDE_CMD_RE = re.compile(r"\\(?:input|include|subfile)\s*\{([^}]+)\}")
BIB_CMD_RE = re.compile(r"\\(?:bibliography|addbibresource)\s*\{([^}]+)\}")
CITE_RE = re.compile(r"\\(?:[a-zA-Z]*cite[a-zA-Z*]*)\s*(?:\[[^\]]*\]\s*)*\{([^}]+)\}")
NEWLABEL_RE = re.compile(r"^\\newlabel\{([^}@]+)\}\{\{([^}]*)\}\{([^}]*)\}\{.*?\}\{([^}]*)\}")
LABEL_DEF_RE = re.compile(r"\\label\{([^}]+)\}")
FLOAT_ENV_RE = re.compile(r"\\begin\{(table|figure|algorithm|listing|wrapfigure|wraptable)\*?\}")
CUSTOM_MACRO_RE = re.compile(
    r"\\(?:newcommand|renewcommand|providecommand|DeclareRobustCommand)\*?\s*"
    r"\{\s*\\([A-Za-z]+)\s*\}(?:\s*\[\s*(\d+)\s*\])?"
)
DELETED_FLOAT_BLOCK_RE = re.compile(
    r"%DIFDELCMD < \\begin\{(table|figure|algorithm|listing)(\*?)\}.*?%DIFDELCMD < \\end\{\1\2\}",
    re.DOTALL,
)


def strip_tex_comments(text: str) -> str:
    return "\n".join(re.split(r"(?<!\\)%", line, maxsplit=1)[0] for line in text.splitlines())


def make_dif_preamble(style: str = "clean", neutralize_links: bool = True) -> str:
    add_body = r"\uwave{#1}" if style == "underline" else "#1"
    hypersetup = r"\hypersetup{linkcolor=.,citecolor=.,urlcolor=.}%" if neutralize_links else "%"
    return DIF_PREAMBLE_TEMPLATE.replace("__ADD_BODY__", add_body).replace("__HYPERSETUP_LINE__", hypersetup)


# ---------------------------------------------------------------------------
# Dependency Graph & Snapshot Helpers
# ---------------------------------------------------------------------------


def trace_tex_dependencies(root_dir: Path, main_stem: str) -> tuple[list[str], list[str]]:
    """Trace all .tex and .bib files reachable from main_stem.tex.

    Returns (tex_rel_paths, bib_rel_paths).
    """
    visited_tex: set[str] = set()
    bib_files: set[str] = set()
    queue: list[str] = [f"{main_stem}.tex"]

    while queue:
        rel = queue.pop(0)
        rel_norm = Path(rel).as_posix()
        if rel_norm in visited_tex:
            continue
        full = root_dir / rel_norm
        if not full.is_file():
            continue
        visited_tex.add(rel_norm)
        txt = strip_tex_comments(full.read_text(encoding="utf-8", errors="ignore"))

        for inc in INCLUDE_CMD_RE.findall(txt):
            inc = inc.strip()
            if not inc or "\\" in inc:
                continue
            cand = inc if inc.endswith(".tex") else f"{inc}.tex"
            if (root_dir / cand).is_file():
                queue.append(cand)
            else:
                rel_from_cur = (Path(rel_norm).parent / cand).as_posix()
                if (root_dir / rel_from_cur).is_file():
                    queue.append(rel_from_cur)

        for bib_arg in BIB_CMD_RE.findall(txt):
            for entry in bib_arg.split(","):
                entry = entry.strip()
                if not entry or "\\" in entry:
                    continue
                cand = entry if entry.endswith(".bib") else f"{entry}.bib"
                if (root_dir / cand).is_file():
                    bib_files.add(Path(cand).as_posix())

    return sorted(visited_tex), sorted(bib_files)


def find_document_carrier(work_dir: Path, main_stem: str) -> Path:
    """Find the .tex file reachable from main_stem that actually contains \\begin{document}."""
    visited: set[Path] = set()
    queue = [work_dir / f"{main_stem}.tex"]
    while queue:
        cur = queue.pop(0)
        if cur in visited or not cur.is_file():
            continue
        visited.add(cur)
        txt = cur.read_text(encoding="utf-8", errors="ignore")
        if "\\begin{document}" in txt:
            return cur
        for inc in INCLUDE_CMD_RE.findall(strip_tex_comments(txt)):
            inc = inc.strip()
            if not inc or "\\" in inc:
                continue
            cand = work_dir / (inc if inc.endswith(".tex") else f"{inc}.tex")
            queue.append(cand)
    raise SystemExit(f"[paper-diff] Could not find \\begin{{document}} starting from {main_stem}.tex")


def list_project_text_files(
    repo: Path,
    main_stem: str | None = None,
    extra_ignores: list[str] | None = None,
) -> list[str]:
    """List text source files (.tex/.bib/.sty/.cls/.bst) belonging to the paper."""
    ignore_names = set(SKIP_DIR_NAMES) | set(extra_ignores or [])
    results: set[str] = set()

    # Always include traced dependencies of main_stem first
    if main_stem and (repo / f"{main_stem}.tex").is_file():
        tex_deps, bib_deps = trace_tex_dependencies(repo, main_stem)
        results.update(tex_deps)
        results.update(bib_deps)

    # Also include non-ignored project .tex/.bib/.sty/.cls/.bst files (skip nested subrepos)
    use_git_ignore = is_git_repo(repo)
    for root, dirs, files in os.walk(repo):
        rel_root = Path(root).relative_to(repo)
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            if d in ignore_names or d.startswith("."):
                continue
            sub = Path(root) / d
            # Skip nested git repositories
            if (sub / ".git").exists():
                continue
            rel_d = (rel_root / d).as_posix() if rel_root != Path(".") else d
            if use_git_ignore and git_is_ignored(repo, rel_d):
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for fname in sorted(files):
            if not fname.endswith((".tex", ".bib", ".sty", ".cls", ".bst")):
                continue
            rel_f = (rel_root / fname).as_posix() if rel_root != Path(".") else fname
            if use_git_ignore and git_is_ignored(repo, rel_f):
                continue
            results.add(rel_f)

    return sorted(results)


def populate_text_tree(
    repo: Path,
    dst: Path,
    ref: str,
    main_stem: str | None = None,
    extra_ignores: list[str] | None = None,
) -> None:
    """Populate dst with paper source files from WORKTREE or a git ref."""
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)

    if ref == "WORKTREE":
        for rel in list_project_text_files(repo, main_stem=main_stem, extra_ignores=extra_ignores):
            src_file = repo / rel
            if src_file.is_file():
                out = dst / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, out)
        return

    if not is_git_repo(repo):
        raise SystemExit(f"[paper-diff] Cannot resolve git ref {ref!r}: {repo} is not a git repository")

    ignore_top = set(SKIP_DIR_NAMES) | set(extra_ignores or [])
    ls = git_run(repo, ["ls-tree", "-r", "--name-only", ref])
    for rel in ls.stdout.splitlines():
        parts = Path(rel).parts
        if not parts or parts[0] in ignore_top or any(p.startswith(".") for p in parts):
            continue
        if rel.endswith((".tex", ".bib", ".sty", ".cls", ".bst")):
            blob = subprocess.run(
                ["git", "-C", str(repo), "show", f"{ref}:{rel}"],
                capture_output=True,
                check=True,
                env=BASE_ENV,
            ).stdout
            out = dst / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(blob)


def link_assets_into_workdir(
    asset_root: Path,
    text_tree: Path,
    work_dir: Path,
    git_repo_for_figs: Path | None = None,
    ref: str = "WORKTREE",
    changed_assets: set[str] | None = None,
) -> None:
    """Create a fast symlinked compilation directory in work_dir from text_tree + asset_root."""
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    # 1. Copy all source text files from text_tree
    for path in text_tree.rglob("*"):
        if path.is_file():
            rel = path.relative_to(text_tree)
            out = work_dir / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, out)

    # 2. Symlink remaining asset directories/files from asset_root (figures, logos, styles, etc.)
    skip_top = SKIP_DIR_NAMES | {".DS_Store"}
    if asset_root.is_dir():
        for item in asset_root.iterdir():
            if item.name in skip_top or item.name.startswith("."):
                continue
            target = work_dir / item.name
            if not target.exists():
                os.symlink(item, target)
            elif item.is_dir():
                for sub in item.rglob("*"):
                    if sub.is_file():
                        rel = sub.relative_to(asset_root)
                        sub_out = work_dir / rel
                        if not sub_out.exists():
                            sub_out.parent.mkdir(parents=True, exist_ok=True)
                            os.symlink(sub, sub_out)

    # 3. Materialize exact historical binary assets (figures/images) when ref != WORKTREE
    if git_repo_for_figs is not None and ref != "WORKTREE" and changed_assets:
        for rel_asset in changed_assets:
            parts = Path(rel_asset).parts
            if not parts:
                continue
            top_link = work_dir / parts[0]
            if top_link.is_symlink():
                orig_dir = top_link.resolve()
                top_link.unlink()
                top_link.mkdir(parents=True, exist_ok=True)
                if orig_dir.is_dir():
                    for sub in orig_dir.rglob("*"):
                        if sub.is_file():
                            rel_sub = sub.relative_to(orig_dir)
                            out_sub = top_link / rel_sub
                            out_sub.parent.mkdir(parents=True, exist_ok=True)
                            os.symlink(sub, out_sub)

            out = work_dir / rel_asset
            if out.is_symlink() or out.exists():
                out.unlink()
            out.parent.mkdir(parents=True, exist_ok=True)
            proc = subprocess.run(
                ["git", "-C", str(git_repo_for_figs), "show", f"{ref}:{rel_asset}"],
                capture_output=True,
                env=BASE_ENV,
            )
            if proc.returncode == 0:
                out.write_bytes(proc.stdout)


def discover_tex_search_dirs(work_dir: Path) -> tuple[list[str], list[str]]:
    """Find subdirectories containing .sty/.cls and .bst files for TEXINPUTS/BSTINPUTS."""
    tex_dirs: set[str] = set()
    bst_dirs: set[str] = set()
    for root, dirs, files in os.walk(work_dir):
        rel = Path(root).relative_to(work_dir)
        dirs[:] = [d for d in dirs if d not in SKIP_DIR_NAMES and not d.startswith(".")]
        if rel == Path("."):
            continue
        if any(f.endswith((".sty", ".cls", ".def")) for f in files):
            tex_dirs.add(f"./{rel.parts[0]}//")
        if any(f.endswith(".bst") for f in files):
            bst_dirs.add(f"./{rel.parts[0]}//")
    return sorted(tex_dirs), sorted(bst_dirs)


# ---------------------------------------------------------------------------
# Automatic Custom Macro Discovery & latexdiff Execution
# ---------------------------------------------------------------------------


def discover_custom_macros(tree: Path) -> tuple[list[str], list[str], list[str]]:
    """Auto-discover custom macros from paper .tex files.

    Returns (safe_0arg_cmds, text_1arg_cmds, mbox_0arg_cmds).
    """
    safe_cmds: set[str] = set()
    text_cmds: set[str] = set()
    mbox_cmds: set[str] = set()

    for f in tree.rglob("*.tex"):
        txt = strip_tex_comments(f.read_text(encoding="utf-8", errors="ignore"))
        for m in CUSTOM_MACRO_RE.finditer(txt):
            name = m.group(1)
            nargs = int(m.group(2)) if m.group(2) else 0
            if name in RESERVED_MACRO_NAMES or len(name) < 2:
                continue
            # Inspect a small window of the definition body to decide if it needs \mbox protection
            body_preview = txt[m.end() : m.end() + 120]
            if nargs == 0:
                safe_cmds.add(name)
                if any(tok in body_preview for tok in ("\\xspace", "\\ding", "\\textsc", "\\textcolor", "\\mathbf")):
                    mbox_cmds.add(name)
            elif nargs == 1:
                # Skip layout/structural/color-only or conditional macros that shouldn't be treated as plain text wrappers
                if any(tok in body_preview for tok in ("\\looseness", "\\setlength", "\\captionsetup", "\\if", "\\new")):
                    continue
                if any(tok in body_preview for tok in ("\\textbf", "\\textit", "\\emph", "\\textsc", "\\texttt", "\\textcolor")):
                    text_cmds.add(name)

    return sorted(safe_cmds), sorted(text_cmds), sorted(mbox_cmds)


@dataclass
class AuxLabel:
    key: str
    num: str
    page: str
    anchor: str

    def render_autoref(self, uses_section_symbol: bool = False) -> str:
        anc = self.anchor.lower()
        if anc.startswith(("section.", "subsection.", "subsubsection.")):
            return f"\\S{self.num}" if uses_section_symbol else f"Section~{self.num}"
        if anc.startswith("figure."):
            return f"Figure~{self.num}"
        if anc.startswith("table."):
            return f"Table~{self.num}"
        if anc.startswith(("algocf.", "algorithm.")):
            return f"Algorithm~{self.num}"
        if anc.startswith("equation."):
            return f"Equation~{self.num}"
        if anc.startswith("proposition."):
            return f"Proposition~{self.num}"
        if anc.startswith("theorem."):
            return f"Theorem~{self.num}"
        if anc.startswith("lemma."):
            return f"Lemma~{self.num}"
        if anc.startswith("listing."):
            return f"Listing~{self.num}"
        return f"\\S{self.num}" if uses_section_symbol else self.num


def parse_aux_labels(aux_path: Path) -> dict[str, AuxLabel]:
    labels: dict[str, AuxLabel] = {}
    if not aux_path.is_file():
        return labels
    for line in aux_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = NEWLABEL_RE.match(line.strip())
        if m:
            key, num, page, anchor = m.group(1), m.group(2), m.group(3), m.group(4)
            labels[key] = AuxLabel(key=key, num=num, page=page, anchor=anchor)
    return labels


def collect_defined_labels(tree: Path) -> set[str]:
    defined: set[str] = set()
    for f in tree.rglob("*.tex"):
        txt = strip_tex_comments(f.read_text(encoding="utf-8", errors="ignore"))
        defined.update(LABEL_DEF_RE.findall(txt))
    return defined


def extract_citations(tree: Path) -> set[str]:
    cites: set[str] = set()
    for f in tree.rglob("*.tex"):
        txt = strip_tex_comments(f.read_text(encoding="utf-8", errors="ignore"))
        for grp in CITE_RE.findall(txt):
            for k in grp.split(","):
                if k.strip():
                    cites.add(k.strip())
    return cites


def resolve_deleted_refs_in_text(
    text: str,
    deleted_keys: set[str],
    aux_labels: dict[str, AuxLabel],
    uses_section_symbol: bool = False,
) -> str:
    """Replace \\autoref/\\ref/\\cref to labels deleted in proposed so diff never shows ??."""
    if not deleted_keys:
        return text

    def repl(match: re.Match[str]) -> str:
        cmd, key = match.group(1), match.group(2).strip()
        if key not in deleted_keys or key not in aux_labels:
            return match.group(0)
        lbl = aux_labels[key]
        if cmd in ("autoref", "cref", "Cref", "vref"):
            return lbl.render_autoref(uses_section_symbol=uses_section_symbol)
        if cmd == "eqref":
            return f"({lbl.num})"
        return lbl.num

    return re.sub(r"\\(autoref|cref|Cref|vref|eqref|ref)\{([^}]+)\}", repl, text)


def clean_deleted_floats(diff_tex: str, aux_labels: dict[str, AuxLabel]) -> tuple[str, bool]:
    """Replace deleted full floats with a compact inline marker instead of orphan captions."""
    changed = False

    def repl(match: re.Match[str]) -> str:
        nonlocal changed
        changed = True
        block = match.group(0)
        env = match.group(1).capitalize()
        lbl_match = re.search(r"%DIFDELCMD < \\label\{([^}]+)\}", block)
        if lbl_match and lbl_match.group(1) in aux_labels:
            al = aux_labels[lbl_match.group(1)]
            tag = f"{env}~{al.num}"
        elif lbl_match:
            tag = f"{env} ({lbl_match.group(1)})"
        else:
            tag = env
        return f"\n\\par\\noindent\\DIFdel{{[Removed {tag}]}}\\par\n"

    cleaned = DELETED_FLOAT_BLOCK_RE.sub(repl, diff_tex)
    return cleaned, changed


def detect_float_count_change(base_text: str, prop_text: str) -> bool:
    return FLOAT_ENV_RE.findall(strip_tex_comments(base_text)) != FLOAT_ENV_RE.findall(strip_tex_comments(prop_text))


def run_latexdiff_on_text(
    old_tex: str,
    new_tex: str,
    work_tmp: Path,
    tag: str,
    aux_labels: dict[str, AuxLabel],
    deleted_keys: set[str],
    uses_section_symbol: bool = False,
    safecmds: list[str] | None = None,
    textcmds: list[str] | None = None,
    mboxsafecmds: list[str] | None = None,
    extra_args: list[str] | None = None,
    fallback_safe: bool = False,
) -> tuple[str, bool]:
    old_resolved = resolve_deleted_refs_in_text(old_tex, deleted_keys, aux_labels, uses_section_symbol)
    old_file = work_tmp / f"{tag}.old.tex"
    new_file = work_tmp / f"{tag}.new.tex"
    old_file.write_text(old_resolved, encoding="utf-8")
    new_file.write_text(new_tex, encoding="utf-8")

    cmd = ["latexdiff", "--allow-spaces"]
    if not fallback_safe:
        cmd.extend(["--enforce-auto-mbox", "--math-markup=coarse"])
    else:
        cmd.extend(["--math-markup=off", "--floattype=IDENTICAL", "--disable-auto-mbox"])

    if safecmds:
        cmd.append("--append-safecmd=" + ",".join(sorted(set(safecmds))))
    merged_text = sorted(set(DEFAULT_TEXT_CMDS) | set(textcmds or []))
    if merged_text:
        cmd.append("--append-textcmd=" + ",".join(merged_text))
    merged_mbox = sorted(set(DEFAULT_MBOX_SAFE_CMDS) | set(mboxsafecmds or []))
    if merged_mbox and not fallback_safe:
        cmd.append("--append-mboxsafecmd=" + ",".join(merged_mbox))
    if extra_args:
        cmd.extend(extra_args)

    cmd.extend([str(old_file), str(new_file)])
    res = subprocess.run(cmd, capture_output=True, text=True, env=BASE_ENV)
    if res.returncode != 0:
        raise RuntimeError(f"latexdiff failed on {tag}: {res.stderr.strip()}")

    cleaned, del_float = clean_deleted_floats(res.stdout, aux_labels)
    float_changed = del_float or detect_float_count_change(old_tex, new_tex)
    return cleaned, float_changed


# ---------------------------------------------------------------------------
# Fast Seeded Multi-Engine Compiler (pdflatex / xelatex / lualatex + bibtex / biber)
# ---------------------------------------------------------------------------


def is_existing_build_fresh(repo: Path, build_dir: Path, main_stem: str, text_files: list[str]) -> bool:
    pdf = build_dir / f"{main_stem}.pdf"
    aux = build_dir / f"{main_stem}.aux"
    if not (pdf.is_file() and aux.is_file()):
        return False
    pdf_mtime = pdf.stat().st_mtime
    for rel in text_files:
        p = repo / rel
        if p.is_file() and p.stat().st_mtime > pdf_mtime:
            return False
    for fig_dir_name in ("figures", "figs", "images", "img"):
        fig_dir = repo / fig_dir_name
        if fig_dir.is_dir():
            for f in fig_dir.rglob("*"):
                if f.is_file() and f.suffix.lower() in (".pdf", ".png", ".jpg", ".jpeg", ".eps"):
                    if f.stat().st_mtime > pdf_mtime:
                        return False
    return True


def compile_latex_fast(
    work_dir: Path,
    main_stem: str,
    engine: str = "pdflatex",
    bib_backend: str = "bibtex",
    seed_aux: Path | None = None,
    seed_bbl: Path | None = None,
    need_bib: bool = False,
    exact_refs: bool = True,
) -> Path:
    """Compile main_stem.tex inside work_dir/build in minimal passes (~1-2s when seeded)."""
    out_dir = work_dir / "build"
    out_dir.mkdir(parents=True, exist_ok=True)

    if seed_bbl and seed_bbl.is_file() and not need_bib:
        shutil.copy2(seed_bbl, out_dir / f"{main_stem}.bbl")
    if seed_aux and seed_aux.is_file() and not need_bib:
        shutil.copy2(seed_aux, out_dir / f"{main_stem}.aux")

    env = BASE_ENV.copy()
    tex_dirs, bst_dirs = discover_tex_search_dirs(work_dir)
    if tex_dirs:
        env["TEXINPUTS"] = ":".join(tex_dirs) + ":" + env.get("TEXINPUTS", "")
    if bst_dirs:
        env["BSTINPUTS"] = ":".join(bst_dirs) + ":" + env.get("BSTINPUTS", "")

    def run_engine() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [engine, "-interaction=nonstopmode", "-output-directory=build", f"{main_stem}.tex"],
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
        )

    p1 = run_engine()
    pdf_path = out_dir / f"{main_stem}.pdf"
    log_path = out_dir / f"{main_stem}.log"
    log_txt = log_path.read_text(encoding="utf-8", errors="ignore") if log_path.is_file() else p1.stdout

    if p1.returncode != 0 or not pdf_path.is_file():
        err_lines = [l for l in log_txt.splitlines() if l.startswith("!") or "Error:" in l]
        tail = "\n".join(log_txt.splitlines()[-35:])
        raise RuntimeError(
            f"{engine} failed in {work_dir.name} (rc={p1.returncode}):\n"
            + ("\n".join(err_lines[:12]) if err_lines else tail)
        )

    undef_cite = (
        ("Citation `" in log_txt and "undefined" in log_txt)
        or ("Citation '" in log_txt and "undefined" in log_txt)
        or ("Please (re)run Biber" in log_txt)
    )
    has_bib = bib_backend != "none" and (any(work_dir.rglob("*.bib")) or (out_dir / f"{main_stem}.bcf").is_file())
    if has_bib and (need_bib or undef_cite or not (out_dir / f"{main_stem}.bbl").is_file()):
        bib_env = env.copy()
        bib_env["BIBINPUTS"] = ".:" + bib_env.get("BIBINPUTS", "")
        if bib_backend == "biber" or (out_dir / f"{main_stem}.bcf").is_file():
            subprocess.run(
                ["biber", "--input-directory=build", "--output-directory=build", main_stem],
                cwd=work_dir,
                env=bib_env,
                capture_output=True,
                text=True,
            )
        else:
            subprocess.run(
                ["bibtex", f"build/{main_stem}"],
                cwd=work_dir,
                env=bib_env,
                capture_output=True,
                text=True,
            )
        run_engine()
        run_engine()
        return pdf_path

    label_changed = (
        "Rerun to get cross-references right" in log_txt
        or "LaTeX Warning: Reference `" in log_txt
        or "LaTeX Warning: Label(s) may have changed" in log_txt
    )
    if label_changed and exact_refs:
        run_engine()

    return pdf_path
