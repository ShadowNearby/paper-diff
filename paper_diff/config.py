"""Project discovery, configuration loading, and environment detection."""

from __future__ import annotations

from dataclasses import dataclass, field
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

COMMON_EXTRA_BIN_DIRS = [
    "/Library/TeX/texbin",
    "/opt/homebrew/bin",
    "/usr/local/bin",
]

SKIP_DIR_NAMES = {
    ".git",
    ".hg",
    ".svn",
    ".vscode",
    ".idea",
    ".cursor",
    ".claude",
    ".paper-diff",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    "build",
    "dist",
    "out",
    "_build",
    "tmp",
}

COMMON_MAIN_NAMES = (
    "main",
    "paper",
    "ms",
    "manuscript",
    "article",
    "root",
    "thesis",
    "document",
)

COMMON_BUILD_DIRS = ("build", "out", "output", "_build", ".build", ".")


def build_base_env() -> dict[str, str]:
    """Return an environment with standard TeXLive / Poppler directories on PATH."""
    env = os.environ.copy()
    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    extra = list(COMMON_EXTRA_BIN_DIRS)
    # Also probe standard Linux TeXLive locations if present
    for tl in sorted(glob.glob("/usr/local/texlive/*/bin/*"), reverse=True):
        if os.path.isdir(tl):
            extra.append(tl)
    for d in reversed(extra):
        if os.path.isdir(d) and d not in parts:
            parts.insert(0, d)
    env["PATH"] = os.pathsep.join(parts)
    return env


BASE_ENV = build_base_env()


def which(cmd: str) -> str | None:
    return shutil.which(cmd, path=BASE_ENV.get("PATH"))


# ---------------------------------------------------------------------------
# Zero-dependency TOML / JSON config parser (Python 3.9+)
# ---------------------------------------------------------------------------


def _parse_toml_value(raw: str) -> Any:
    s = raw.strip()
    if s.lower() == "true":
        return True
    if s.lower() == "false":
        return False
    if re.fullmatch(r"[+-]?\d+", s):
        return int(s)
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        if s.startswith("'"):
            return s[1:-1]
        return json.loads(s)
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        # Split on commas outside quotes
        items: list[Any] = []
        buf: list[str] = []
        quote: str | None = None
        esc = False
        for ch in inner:
            if esc:
                buf.append(ch)
                esc = False
                continue
            if ch == "\\" and quote == '"':
                buf.append(ch)
                esc = True
                continue
            if ch in ('"', "'"):
                if quote is None:
                    quote = ch
                elif quote == ch:
                    quote = None
                buf.append(ch)
                continue
            if ch == "," and quote is None:
                tok = "".join(buf).strip()
                if tok:
                    items.append(_parse_toml_value(tok))
                buf = []
            else:
                buf.append(ch)
        tok = "".join(buf).strip()
        if tok:
            items.append(_parse_toml_value(tok))
        return items
    return s


def _strip_toml_comment(line: str) -> str:
    quote: str | None = None
    esc = False
    for idx, ch in enumerate(line):
        if esc:
            esc = False
            continue
        if ch == "\\" and quote == '"':
            esc = True
            continue
        if ch in ('"', "'"):
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
        elif ch == "#" and quote is None:
            return line[:idx]
    return line


def parse_toml(text: str) -> dict[str, Any]:
    """Parse a TOML config file using stdlib tomllib (3.11+) or a lightweight fallback."""
    try:
        import tomllib  # type: ignore[import-not-found]

        return tomllib.loads(text)
    except ImportError:
        pass

    root: dict[str, Any] = {}
    cur: dict[str, Any] = root
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = _strip_toml_comment(lines[i]).strip()
        i += 1
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            path_parts = [p.strip().strip('"').strip("'") for p in line[1:-1].split(".") if p.strip()]
            cur = root
            for part in path_parts:
                cur = cur.setdefault(part, {})
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip().strip('"').strip("'")
        val = val.strip()
        # Handle multiline arrays [...]
        while val.startswith("[") and not val.endswith("]") and i < len(lines):
            val += " " + _strip_toml_comment(lines[i]).strip()
            i += 1
        cur[key] = _parse_toml_value(val)
    return root


@dataclass
class ProjectConfig:
    main: str | None = None
    target: str | None = None
    engine: str = "auto"  # auto | pdflatex | xelatex | lualatex
    bib: str = "auto"  # auto | bibtex | biber | none
    page_limit: int | None = None
    build_dir: str | None = None
    build_cmd: str | None = None
    style: str = "clean"
    dpi: int = 300
    context_lines: int = 3
    neutralize_links: bool = True
    safecmd: list[str] = field(default_factory=list)
    textcmd: list[str] = field(default_factory=list)
    mboxsafecmd: list[str] = field(default_factory=list)
    latexdiff_args: list[str] = field(default_factory=list)
    ignore: list[str] = field(default_factory=list)
    targets: dict[str, dict[str, Any]] = field(default_factory=dict)


def load_project_config(repo: Path) -> ProjectConfig:
    cfg_data: dict[str, Any] = {}
    toml_path = repo / ".paper-diff.toml"
    json_path = repo / ".paper-diff.json"
    if toml_path.is_file():
        cfg_data = parse_toml(toml_path.read_text(encoding="utf-8", errors="ignore"))
    elif json_path.is_file():
        cfg_data = json.loads(json_path.read_text(encoding="utf-8", errors="ignore"))

    cfg = ProjectConfig()
    for fld in (
        "main",
        "target",
        "engine",
        "bib",
        "page_limit",
        "build_dir",
        "build_cmd",
        "style",
        "dpi",
        "context_lines",
        "neutralize_links",
        "safecmd",
        "textcmd",
        "mboxsafecmd",
        "latexdiff_args",
        "ignore",
    ):
        if fld in cfg_data and cfg_data[fld] is not None:
            setattr(cfg, fld, cfg_data[fld])
    if isinstance(cfg_data.get("targets"), dict):
        cfg.targets = cfg_data["targets"]
    return cfg


# ---------------------------------------------------------------------------
# Git & Repository Discovery
# ---------------------------------------------------------------------------


def is_git_repo(repo: Path) -> bool:
    r = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        env=BASE_ENV,
    )
    return r.returncode == 0


def git_run(repo: Path, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
        env=BASE_ENV,
    )


def git_is_ignored(repo: Path, rel_path: str) -> bool:
    if not is_git_repo(repo):
        return False
    r = subprocess.run(
        ["git", "-C", str(repo), "check-ignore", "-q", rel_path],
        capture_output=True,
        text=True,
        env=BASE_ENV,
    )
    return r.returncode == 0


def has_latex_root(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    for f in directory.glob("*.tex"):
        try:
            txt = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "\\documentclass" in txt or "\\input{" in txt:
            return True
    return False


def detect_repo(explicit_repo: str | None) -> Path:
    if explicit_repo:
        p = Path(explicit_repo).expanduser().resolve()
        if not p.is_dir():
            raise SystemExit(f"[paper-diff] Repository directory not found: {p}")
        return p

    cwd = Path.cwd().resolve()
    for candidate in [cwd, *cwd.parents]:
        if (candidate / ".paper-diff.toml").is_file() or (candidate / ".paper-diff.json").is_file():
            return candidate
        if has_latex_root(candidate):
            return candidate
        if candidate == Path.home() or candidate == Path("/"):
            break

    # Check immediate child directories (useful when workspace wraps a paper subfolder)
    sub_candidates = [
        sub
        for sub in sorted(cwd.iterdir())
        if sub.is_dir() and sub.name not in SKIP_DIR_NAMES and not sub.name.startswith(".") and has_latex_root(sub)
    ]
    if len(sub_candidates) == 1:
        return sub_candidates[0]
    if len(sub_candidates) > 1:
        # Prefer one containing .paper-diff.toml or a Makefile/.latexmkrc
        scored = sorted(
            sub_candidates,
            key=lambda d: (
                not (d / ".paper-diff.toml").is_file(),
                not ((d / "Makefile").is_file() or (d / ".latexmkrc").is_file()),
                d.name,
            ),
        )
        return scored[0]

    raise SystemExit(
        f"[paper-diff] Could not auto-detect a LaTeX project from {cwd}.\n"
        f"  Run inside a LaTeX paper directory or pass --repo /path/to/paper."
    )


def parse_latexmkrc_defaults(repo: Path) -> tuple[list[str], str | None, str | None]:
    """Extract (@default_files, $out_dir, engine_hint) from .latexmkrc / latexmkrc if present."""
    for name in (".latexmkrc", "latexmkrc"):
        rc = repo / name
        if not rc.is_file():
            continue
        txt = rc.read_text(encoding="utf-8", errors="ignore")
        defaults: list[str] = []
        m_def = re.search(r"@default_files\s*=\s*\(([^)]+)\)", txt)
        if m_def:
            defaults = [
                tok.strip().strip('"').strip("'")
                for tok in re.split(r"[\s,]+", m_def.group(1))
                if tok.strip().strip('"').strip("'")
            ]
        m_out = re.search(r"\$out_dir\s*=\s*['\"]([^'\"]+)['\"]", txt)
        out_dir = m_out.group(1) if m_out else None
        engine_hint = None
        m_mode = re.search(r"\$pdf_mode\s*=\s*(\d+)", txt)
        if m_mode:
            mode = m_mode.group(1)
            if mode == "4":
                engine_hint = "lualatex"
            elif mode == "5":
                engine_hint = "xelatex"
            elif mode == "1":
                engine_hint = "pdflatex"
        return defaults, out_dir, engine_hint
    return [], None, None


def find_existing_build_dir(repo: Path, main_stem: str, cfg: ProjectConfig) -> Path:
    """Locate where compiled PDFs / .aux / .bbl already live (if any)."""
    if cfg.build_dir:
        return (repo / cfg.build_dir).resolve()
    _, rc_out, _ = parse_latexmkrc_defaults(repo)
    candidates: list[str] = []
    if rc_out:
        candidates.append(rc_out)
    candidates.extend(COMMON_BUILD_DIRS)

    for rel in candidates:
        d = (repo / rel).resolve()
        if (d / f"{main_stem}.pdf").is_file() or (d / f"{main_stem}.aux").is_file():
            return d
    # Fallback: prefer build/ if it exists, else repo root
    if (repo / "build").is_dir():
        return (repo / "build").resolve()
    return repo.resolve()


def resolve_output_dirs(repo: Path, explicit_out_dir: str | None, name: str) -> tuple[Path, Path]:
    """Return (workspace_dir, pdf_delivery_dir) while keeping git status clean by default."""
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip("-") or "draft"
    if explicit_out_dir:
        root = Path(explicit_out_dir).expanduser().resolve()
        return root / safe_name, root

    # Prefer in-repo build/ ONLY when build/ is gitignored (or repo is not a git repo and build/ exists)
    build_dir = repo / "build"
    if is_git_repo(repo):
        if git_is_ignored(repo, "build") or git_is_ignored(repo, "build/"):
            return build_dir / "paper-diff" / safe_name, build_dir
        if git_is_ignored(repo, ".paper-diff") or git_is_ignored(repo, ".paper-diff/"):
            out = repo / ".paper-diff"
            return out / safe_name, out
        # Neither is gitignored: store cleanly under ~/.cache/paper-diff/<repo>-<hash>/ so git status stays 100% clean!
        h = hashlib.sha1(str(repo.resolve()).encode("utf-8")).hexdigest()[:8]
        cache_root = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "paper-diff" / f"{repo.name}-{h}"
        return cache_root / safe_name, cache_root

    # Non-git directory: store in .paper-diff/ alongside the project
    out = build_dir if build_dir.is_dir() else (repo / ".paper-diff")
    return out / "paper-diff" / safe_name, out


def resolve_main_tex(
    repo: Path,
    cfg: ProjectConfig,
    target: str | None = None,
    main_tex: str | None = None,
) -> tuple[str, str, dict[str, Any]]:
    """Resolve (target_short_name, main_stem, target_overrides) for any LaTeX repo."""
    eff_target = target or cfg.target
    target_meta: dict[str, Any] = {}
    if eff_target and eff_target in cfg.targets:
        target_meta = dict(cfg.targets[eff_target])

    eff_main = main_tex or target_meta.get("main") or (None if target else cfg.main)
    if eff_main:
        stem = eff_main[:-4] if eff_main.endswith(".tex") else eff_main
        if not (repo / f"{stem}.tex").is_file():
            raise SystemExit(f"[paper-diff] Main TeX file not found: {repo / (stem + '.tex')}")
        short = eff_target or (stem.split("-")[-1] if "-" in stem else stem)
        return short, stem, target_meta

    tex_files = sorted(f.stem for f in repo.glob("*.tex"))
    if not tex_files:
        raise SystemExit(f"[paper-diff] No top-level .tex files found in {repo}")

    if eff_target:
        if (repo / f"{eff_target}.tex").is_file():
            short = eff_target.split("-")[-1] if "-" in eff_target else eff_target
            return short, eff_target, target_meta
        matches = [s for s in tex_files if s == eff_target or s.endswith(f"-{eff_target}") or s.endswith(f"_{eff_target}")]
        if len(matches) == 1:
            return eff_target, matches[0], target_meta
        raise SystemExit(
            f"[paper-diff] Unknown target {eff_target!r} in {repo}.\n"
            f"  Available top-level .tex files: {', '.join(s + '.tex' for s in tex_files)}"
        )

    # 1. .latexmkrc @default_files
    rc_defaults, _, _ = parse_latexmkrc_defaults(repo)
    for d in rc_defaults:
        stem = d[:-4] if d.endswith(".tex") else d
        if (repo / f"{stem}.tex").is_file():
            short = stem.split("-")[-1] if "-" in stem else stem
            return short, stem, target_meta

    # 2. Common canonical root filenames
    for common in COMMON_MAIN_NAMES:
        if common in tex_files:
            return common, common, target_meta

    # 3. Sole top-level file containing \documentclass (or wrapper \input)
    docclass_stems = [
        s for s in tex_files if "\\documentclass" in (repo / f"{s}.tex").read_text(encoding="utf-8", errors="ignore")
    ]
    if len(docclass_stems) == 1:
        s = docclass_stems[0]
        return (s.split("-")[-1] if "-" in s else s), s, target_meta

    # 4. Multiple top-level entrypoints: prefer one with the newest existing compiled PDF
    candidates = docclass_stems or tex_files
    best_by_pdf: list[tuple[float, str]] = []
    for s in candidates:
        for bdir in COMMON_BUILD_DIRS:
            pdf = repo / bdir / f"{s}.pdf"
            if pdf.is_file():
                best_by_pdf.append((pdf.stat().st_mtime, s))
                break
    if best_by_pdf:
        best_by_pdf.sort(reverse=True)
        s = best_by_pdf[0][1]
        return (s.split("-")[-1] if "-" in s else s), s, target_meta

    # 5. Deterministic fallback to first candidate
    s = candidates[0]
    return (s.split("-")[-1] if "-" in s else s), s, target_meta


def detect_tex_engine(
    repo: Path,
    main_stem: str,
    carrier_text: str,
    explicit_engine: str = "auto",
) -> str:
    """Auto-detect pdflatex | xelatex | lualatex."""
    if explicit_engine in ("pdflatex", "xelatex", "lualatex"):
        return explicit_engine

    # 1. Magic comment `% !TEX program = xelatex` in main or carrier
    main_txt = (repo / f"{main_stem}.tex").read_text(encoding="utf-8", errors="ignore")
    for txt in (main_txt, carrier_text):
        for line in txt.splitlines()[:15]:
            m = re.match(r"^\s*%\s*!TEX\s+(?:TS-)?program\s*=\s*(\S+)", line, re.IGNORECASE)
            if m:
                prog = m.group(1).lower()
                if prog in ("pdflatex", "xelatex", "lualatex"):
                    return prog

    # 2. .latexmkrc $pdf_mode
    _, _, rc_engine = parse_latexmkrc_defaults(repo)
    if rc_engine:
        return rc_engine

    # 3. Preamble package inspection
    pre = carrier_text.split("\\begin{document}", 1)[0]
    code_lines = [re.split(r"(?<!\\)%", l, maxsplit=1)[0] for l in pre.splitlines()]
    pre_clean = "\n".join(code_lines)
    if re.search(r"\\usepackage(?:\[[^\]]*\])?\{[^}]*(?:luacode|luatextra|luatexbase)", pre_clean):
        return "lualatex"
    if re.search(r"\\usepackage(?:\[[^\]]*\])?\{[^}]*(?:xeCJK|fontspec|polyglossia|xltxtra|xunicode)", pre_clean):
        return "xelatex"
    if re.search(r"\\documentclass(?:\[[^\]]*\])?\{ctex", pre_clean) or re.search(
        r"\\usepackage(?:\[[^\]]*\])?\{ctex\}", pre_clean
    ):
        return "xelatex"

    return "pdflatex"


def detect_bib_backend(
    carrier_text: str,
    all_tex_text: str,
    explicit_bib: str = "auto",
) -> str:
    """Auto-detect bibtex | biber | none."""
    if explicit_bib in ("bibtex", "biber", "none"):
        return explicit_bib

    pre = carrier_text.split("\\begin{document}", 1)[0]
    pre_clean = "\n".join(re.split(r"(?<!\\)%", l, maxsplit=1)[0] for l in pre.splitlines())
    if re.search(r"\\usepackage(?:\[[^\]]*\])?\{[^}]*biblatex", pre_clean) or "\\addbibresource{" in pre_clean:
        if "backend=bibtex" in pre_clean:
            return "bibtex"
        return "biber"

    body_clean = "\n".join(re.split(r"(?<!\\)%", l, maxsplit=1)[0] for l in all_tex_text.splitlines())
    if "\\bibliography{" in body_clean:
        return "bibtex"
    return "none"
