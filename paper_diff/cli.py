"""Command-line interface for paper-diff."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

from . import __version__
from .config import (
    BASE_ENV,
    ProjectConfig,
    detect_repo,
    git_run,
    is_git_repo,
    load_project_config,
    resolve_main_tex,
    resolve_output_dirs,
    which,
)
from .latex import populate_text_tree
from .pdf_visual import HAS_PIL
from .pipeline import apply_json_edits, diff_trees, execute_diff_pipeline, print_report


def _split_csv(values: list[str] | None) -> list[str]:
    out: list[str] = []
    for item in values or []:
        for tok in item.split(","):
            tok = tok.strip().lstrip("\\")
            if tok:
                out.append(tok)
    return out


def _effective_render_kwargs(args: argparse.Namespace, cfg: ProjectConfig, target_meta: dict) -> dict:
    return dict(
        engine_override=args.engine or target_meta.get("engine"),
        bib_override=args.bib or target_meta.get("bib"),
        page_limit=args.page_limit if args.page_limit is not None else target_meta.get("page_limit", cfg.page_limit),
        dpi=args.dpi if args.dpi is not None else cfg.dpi,
        context_lines=args.context_lines if args.context_lines is not None else cfg.context_lines,
        style=args.style or cfg.style,
        neutralize_links=(False if args.keep_link_colors else cfg.neutralize_links),
        side_by_side=args.side_by_side,
        extra_safecmds=_split_csv(args.safecmd),
        extra_textcmds=_split_csv(args.textcmd),
        extra_mboxcmds=_split_csv(args.mboxsafecmd),
        extra_latexdiff_args=args.latexdiff_arg or [],
    )


# ---------------------------------------------------------------------------
# Subcommand Handlers
# ---------------------------------------------------------------------------


def cmd_stage(args: argparse.Namespace) -> None:
    repo = detect_repo(args.repo)
    cfg = load_project_config(repo)
    _, main_stem, _ = resolve_main_tex(repo, cfg, args.target, args.main)
    ws, _ = resolve_output_dirs(repo, args.out_dir, args.name)
    base_tree = ws / "base"
    prop_tree = ws / "proposed"
    populate_text_tree(repo, base_tree, args.from_ref, main_stem=main_stem, extra_ignores=cfg.ignore)
    if args.reset or not prop_tree.exists():
        populate_text_tree(repo, prop_tree, args.from_ref, main_stem=main_stem, extra_ignores=cfg.ignore)
    (ws / "meta.json").write_text(json.dumps({"from_ref": args.from_ref}, indent=2), encoding="utf-8")
    print(f"[paper-diff] Staged draft {args.name!r} (base={args.from_ref})")
    print(f"  Edit files in : {prop_tree}")
    print(f"  Then render   : paper-diff run --name {args.name}")


def cmd_run(args: argparse.Namespace) -> None:
    repo = detect_repo(args.repo)
    cfg = load_project_config(repo)
    target_short, main_stem, target_meta = resolve_main_tex(repo, cfg, args.target, args.main)
    ws, pdf_out = resolve_output_dirs(repo, args.out_dir, args.name)
    base_tree = ws / "base"
    prop_tree = ws / "proposed"
    meta_file = ws / "meta.json"

    prev_from = json.loads(meta_file.read_text(encoding="utf-8")).get("from_ref") if meta_file.is_file() else None
    from_ref = args.from_ref or prev_from or "WORKTREE"

    if args.reset or not base_tree.exists() or (args.from_ref and args.from_ref != prev_from):
        populate_text_tree(repo, base_tree, from_ref, main_stem=main_stem, extra_ignores=cfg.ignore)

    fresh_inputs = bool(args.edits or args.override) and not args.incremental
    if args.reset or not prop_tree.exists() or fresh_inputs:
        if prop_tree.exists():
            shutil.rmtree(prop_tree)
        shutil.copytree(base_tree, prop_tree)

    ws.mkdir(parents=True, exist_ok=True)
    meta_file.write_text(json.dumps({"from_ref": from_ref}, indent=2), encoding="utf-8")

    if args.override:
        for spec in args.override:
            if "=" not in spec:
                raise SystemExit(f"[paper-diff] Invalid --override {spec!r}; expected rel/path.tex=/path/to/new.tex")
            rel, src = spec.split("=", 1)
            src_p = Path(src).expanduser().resolve()
            if not src_p.is_file():
                raise SystemExit(f"[paper-diff] Override source file not found: {src_p}")
            dst_p = prop_tree / rel
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_p, dst_p)

    if args.edits:
        apply_json_edits(prop_tree, args.edits)

    report = execute_diff_pipeline(
        repo=repo,
        cfg=cfg,
        name=args.name,
        target_short=target_short,
        main_stem=main_stem,
        from_ref=from_ref,
        base_tree=base_tree,
        prop_tree=prop_tree,
        ws_root=ws,
        pdf_out_dir=pdf_out,
        git_repo_for_figs=repo if is_git_repo(repo) else None,
        **_effective_render_kwargs(args, cfg, target_meta),
    )
    print_report(report, as_json=args.json)


def cmd_git(args: argparse.Namespace) -> None:
    repo = detect_repo(args.repo)
    if not is_git_repo(repo):
        raise SystemExit(f"[paper-diff] {repo} is not a git repository (use `paper-diff compare` for non-git folders).")
    cfg = load_project_config(repo)
    target_short, main_stem, target_meta = resolve_main_tex(repo, cfg, args.target, args.main)

    from_ref = args.from_ref
    to_ref = args.to_ref
    slug = args.name or f"git-{re.sub(r'[^A-Za-z0-9]+', '', from_ref)[:8]}-{re.sub(r'[^A-Za-z0-9]+', '', to_ref)[:8]}"
    ws, pdf_out = resolve_output_dirs(repo, args.out_dir, slug)
    base_tree = ws / "base"
    prop_tree = ws / "proposed"

    populate_text_tree(repo, base_tree, from_ref, main_stem=main_stem, extra_ignores=cfg.ignore)
    populate_text_tree(repo, prop_tree, to_ref, main_stem=main_stem, extra_ignores=cfg.ignore)

    # Detect binary asset / figure changes between refs
    diff_cmd = ["diff", "--name-only", from_ref] + ([] if to_ref == "WORKTREE" else [to_ref])
    changed_paths = git_run(repo, diff_cmd, check=False).stdout.splitlines()
    changed_assets = {
        p.strip()
        for p in changed_paths
        if p.strip().lower().endswith((".pdf", ".png", ".jpg", ".jpeg", ".eps"))
        and not p.strip().startswith(("build/", "out/", "."))
    }

    report = execute_diff_pipeline(
        repo=repo,
        cfg=cfg,
        name=slug,
        target_short=target_short,
        main_stem=main_stem,
        from_ref=from_ref,
        base_tree=base_tree,
        prop_tree=prop_tree,
        ws_root=ws,
        pdf_out_dir=pdf_out,
        git_repo_for_figs=repo,
        changed_assets=changed_assets,
        to_ref_for_assets=to_ref,
        **_effective_render_kwargs(args, cfg, target_meta),
    )
    print_report(report, as_json=args.json)


def cmd_compare(args: argparse.Namespace) -> None:
    """Compare any two .tex files or any two paper directories (no Git required)."""
    old_p = Path(args.old).expanduser().resolve()
    new_p = Path(args.new).expanduser().resolve()
    if not old_p.exists():
        raise SystemExit(f"[paper-diff] Old path not found: {old_p}")
    if not new_p.exists():
        raise SystemExit(f"[paper-diff] New path not found: {new_p}")
    if old_p.is_file() != new_p.is_file():
        raise SystemExit("[paper-diff] `compare` expects either two .tex files OR two directories.")

    slug = args.name or "compare"

    if old_p.is_file():
        repo = new_p.parent
        cfg = load_project_config(repo)
        main_stem = new_p.stem
        target_short = main_stem
        target_meta: dict = {}
        ws, pdf_out = resolve_output_dirs(repo, args.out_dir, slug)
        base_tree = ws / "base"
        prop_tree = ws / "proposed"
        shutil.rmtree(base_tree, ignore_errors=True)
        shutil.rmtree(prop_tree, ignore_errors=True)
        base_tree.mkdir(parents=True, exist_ok=True)
        prop_tree.mkdir(parents=True, exist_ok=True)
        shutil.copy2(old_p, base_tree / f"{main_stem}.tex")
        shutil.copy2(new_p, prop_tree / f"{main_stem}.tex")
        base_asset_root = old_p.parent
        prop_asset_root = new_p.parent
    else:
        repo = new_p
        cfg = load_project_config(repo)
        target_short, main_stem, target_meta = resolve_main_tex(repo, cfg, args.target, args.main)
        ws, pdf_out = resolve_output_dirs(repo, args.out_dir, slug)
        base_tree = ws / "base"
        prop_tree = ws / "proposed"
        populate_text_tree(old_p, base_tree, "WORKTREE", main_stem=main_stem, extra_ignores=cfg.ignore)
        populate_text_tree(new_p, prop_tree, "WORKTREE", main_stem=main_stem, extra_ignores=cfg.ignore)
        base_asset_root = old_p
        prop_asset_root = new_p

    report = execute_diff_pipeline(
        repo=repo,
        cfg=cfg,
        name=slug,
        target_short=target_short,
        main_stem=main_stem,
        from_ref=old_p.name,
        base_tree=base_tree,
        prop_tree=prop_tree,
        ws_root=ws,
        pdf_out_dir=pdf_out,
        base_asset_root=base_asset_root,
        prop_asset_root=prop_asset_root,
        allow_repo_seed=False,
        **_effective_render_kwargs(args, cfg, target_meta),
    )
    print_report(report, as_json=args.json)


def cmd_apply(args: argparse.Namespace) -> None:
    repo = detect_repo(args.repo)
    cfg = load_project_config(repo)
    target_short, main_stem, target_meta = resolve_main_tex(repo, cfg, args.target, args.main)
    ws, _ = resolve_output_dirs(repo, args.out_dir, args.name)
    base_tree = ws / "base"
    prop_tree = ws / "proposed"
    if not prop_tree.is_dir():
        raise SystemExit(f"[paper-diff] Draft {args.name!r} not found at {prop_tree}")

    modified = diff_trees(base_tree, prop_tree) if base_tree.is_dir() else [
        p.relative_to(prop_tree).as_posix() for p in prop_tree.rglob("*.tex")
    ]
    written: list[str] = []
    for rel in modified:
        src = prop_tree / rel
        dst = repo / rel
        if src.is_file():
            if not dst.is_file() or dst.read_bytes() != src.read_bytes():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                written.append(rel)

    if not written:
        print(f"[paper-diff] Repo files already match draft {args.name!r} (0 files written).")
    else:
        print(f"[paper-diff] Applied {len(written)} file(s) from draft {args.name!r} -> {repo}:")
        for w in written:
            print(f"  wrote {w}")

    if args.no_build:
        return

    build_cmd = target_meta.get("build_cmd") or cfg.build_cmd
    if build_cmd:
        subprocess.run(build_cmd, cwd=repo, shell=True, check=True, env=BASE_ENV)
        print(f"[paper-diff] Rebuilt via `{build_cmd}`")
        return

    makefile = repo / "Makefile"
    if makefile.is_file():
        mk = makefile.read_text(encoding="utf-8", errors="ignore")
        if re.search(rf"^{re.escape(target_short)}\s*:", mk, re.MULTILINE):
            subprocess.run(["make", target_short], cwd=repo, check=True, env=BASE_ENV)
            print(f"[paper-diff] Rebuilt via `make {target_short}`")
            return


def cmd_list(args: argparse.Namespace) -> None:
    repo = detect_repo(args.repo)
    ws_probe, _ = resolve_output_dirs(repo, args.out_dir, "_probe")
    root = ws_probe.parent
    if not root.is_dir():
        print(f"[paper-diff] No active drafts in {root}")
        return
    drafts = sorted(d for d in root.iterdir() if d.is_dir())
    if not drafts:
        print(f"[paper-diff] No active drafts in {root}")
        return
    for d in drafts:
        rep = d / "report.json"
        if rep.is_file():
            info = json.loads(rep.read_text(encoding="utf-8"))
            print(
                f"- {d.name:18s} | main={info.get('main_stem', '?'):12s} | base={info.get('from_ref', '?'):8s} | "
                f"files={','.join(info.get('modified_files', []))} | pdf={info.get('diff_pdf', '')}"
            )
        else:
            print(f"- {d.name:18s} | (staged, not rendered yet) -> {d / 'proposed'}")


def cmd_clean(args: argparse.Namespace) -> None:
    repo = detect_repo(args.repo)
    target_name = args.name or getattr(args, "draft", None)
    ws_probe, pdf_out = resolve_output_dirs(repo, args.out_dir, target_name or "_probe")
    if target_name:
        shutil.rmtree(ws_probe, ignore_errors=True)
        if pdf_out.is_dir():
            for p in pdf_out.glob(f"*-{target_name}-diff.pdf"):
                p.unlink(missing_ok=True)
            for p in pdf_out.glob(f"*-{target_name}-proposed.pdf"):
                p.unlink(missing_ok=True)
        print(f"[paper-diff] Removed draft {target_name!r}")
    else:
        root = ws_probe.parent
        if root.is_dir() and pdf_out.is_dir():
            for d in root.iterdir():
                if d.is_dir():
                    for p in pdf_out.glob(f"*-{d.name}-diff.pdf"):
                        p.unlink(missing_ok=True)
                    for p in pdf_out.glob(f"*-{d.name}-proposed.pdf"):
                        p.unlink(missing_ok=True)
        shutil.rmtree(root, ignore_errors=True)
        print(f"[paper-diff] Cleaned all drafts under {root}")


def cmd_init(args: argparse.Namespace) -> None:
    repo = detect_repo(args.repo)
    cfg_path = repo / ".paper-diff.toml"
    if cfg_path.is_file() and not args.force:
        raise SystemExit(f"[paper-diff] {cfg_path} already exists (pass --force to overwrite).")

    cfg = load_project_config(repo)
    _, main_stem, _ = resolve_main_tex(repo, cfg, args.target, args.main)
    template = f"""# paper-diff project configuration (all fields optional)
main = "{main_stem}.tex"
engine = "auto"          # auto | pdflatex | xelatex | lualatex
bib = "auto"             # auto | bibtex | biber | none
# page_limit = 12        # uncomment to audit conference body page budget
# build_dir = "build"    # where your compiled PDF/.aux/.bbl live
# build_cmd = "make"     # command run by `paper-diff apply`
style = "clean"          # clean (red strike + blue) | underline (blue wavy)
dpi = 300
context_lines = 3
neutralize_links = true

# Optional extra macro hints (paper-diff also auto-discovers \\newcommand macros):
# safecmd = ["myMacro"]
# textcmd = ["myPara"]
# mboxsafecmd = ["myRef"]
"""
    cfg_path.write_text(template, encoding="utf-8")
    print(f"[paper-diff] Wrote {cfg_path}")


def cmd_doctor(args: argparse.Namespace) -> None:
    checks = [
        ("latexdiff", True, "TeXLive (brew install --cask mactex / apt install latexdiff)"),
        ("pdflatex", True, "TeXLive (brew install --cask mactex / apt install texlive-latex-base)"),
        ("pdftotext", True, "Poppler (brew install poppler / apt install poppler-utils)"),
        ("pdftoppm", True, "Poppler (brew install poppler / apt install poppler-utils)"),
        ("pdfinfo", True, "Poppler (brew install poppler / apt install poppler-utils)"),
        ("bibtex", False, "TeXLive (needed for BibTeX bibliographies)"),
        ("biber", False, "TeXLive (needed for BibLaTeX bibliographies)"),
        ("xelatex", False, "TeXLive (needed for XeLaTeX / CJK / fontspec papers)"),
        ("lualatex", False, "TeXLive (needed for LuaLaTeX papers)"),
        ("git", False, "Git (needed for `paper-diff git` mode)"),
    ]
    print(f"paper-diff {__version__} environment check (Python {sys.version.split()[0]}):\n")
    missing_req = False
    for name, required, hint in checks:
        found = which(name)
        tag = "OK  " if found else ("MISS" if required else "OPT ")
        req_lbl = "required" if required else "optional"
        detail = found if found else f"not found -> {hint}"
        print(f"  [{tag}] {name:10s} ({req_lbl:8s})  {detail}")
        if required and not found:
            missing_req = True

    pil_tag = "OK  " if HAS_PIL else "OPT "
    pil_detail = "installed (enables crop borders & side-by-side page diffs)" if HAS_PIL else "not installed -> pip install pillow"
    print(f"  [{pil_tag}] {'Pillow':10s} ({'optional':8s})  {pil_detail}")

    if missing_req:
        print("\nSome required tools are missing. Install them before running paper-diff.")
        sys.exit(1)
    print("\nAll required dependencies are ready!")


# ---------------------------------------------------------------------------
# Argument Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="paper-diff",
        description="Fast, clean LaTeX PDF diffs with 300-DPI smart paragraph crops and page-budget auditing.",
    )
    p.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", help="Path to LaTeX paper directory (auto-detected if omitted)")
    common.add_argument("-t", "--target", help="Named target or suffix matching a top-level .tex file")
    common.add_argument("--main", help="Explicit main .tex filename/stem (e.g., main.tex)")
    common.add_argument("-o", "--out-dir", help="Custom output directory for diff artifacts & PDFs")

    render_opts = argparse.ArgumentParser(add_help=False)
    render_opts.add_argument("--engine", choices=["auto", "pdflatex", "xelatex", "lualatex"], help="LaTeX engine")
    render_opts.add_argument("--bib", choices=["auto", "bibtex", "biber", "none"], help="Bibliography backend")
    render_opts.add_argument("--page-limit", type=int, help="Optional body page limit to audit (e.g. 9, 10, 12)")
    render_opts.add_argument("--dpi", type=int, help="Crop PNG resolution in DPI (default: 300)")
    render_opts.add_argument("--context-lines", type=int, help="Context lines above/below diff (default: 3)")
    render_opts.add_argument("--style", choices=["clean", "underline"], help="Markup style: clean | underline")
    render_opts.add_argument("--keep-link-colors", action="store_true", help="Keep original hyperref link colors")
    render_opts.add_argument(
        "--side-by-side",
        choices=["auto", "always", "never"],
        default="auto",
        help="Render Before-vs-Proposed page PNGs (default: auto when floats/figures change)",
    )
    render_opts.add_argument("--safecmd", action="append", help="Extra latexdiff safe commands (comma-separated)")
    render_opts.add_argument("--textcmd", action="append", help="Extra latexdiff text commands (comma-separated)")
    render_opts.add_argument("--mboxsafecmd", action="append", help="Extra latexdiff mbox-safe commands")
    render_opts.add_argument("--latexdiff-arg", action="append", help="Raw extra argument passed to latexdiff")
    render_opts.add_argument("--json", action="store_true", help="Print structured JSON report")

    sub = p.add_subparsers(dest="cmd", required=True)

    s_stage = sub.add_parser("stage", parents=[common], help="Stage an isolated draft tree for direct editing")
    s_stage.add_argument("-n", "--name", default="draft", help="Draft name (default: draft)")
    s_stage.add_argument("--from", dest="from_ref", default="WORKTREE", help="Baseline: WORKTREE | HEAD | <git-ref>")
    s_stage.add_argument("--reset", action="store_true", help="Reset staged draft back to baseline")
    s_stage.set_defaults(func=cmd_stage)

    s_run = sub.add_parser("run", parents=[common, render_opts], help="Preview proposed edits as PDF diff (no repo changes)")
    s_run.add_argument("-n", "--name", default="draft", help="Draft name (default: draft)")
    s_run.add_argument("--from", dest="from_ref", help="Baseline: WORKTREE (default) | HEAD | <git-ref>")
    s_run.add_argument("--edits", help="JSON file path or '-' (stdin) with [{file, old, new}] replacements")
    s_run.add_argument("--override", action="append", help="Override rel/file.tex=/abs/new.tex (repeatable)")
    s_run.add_argument("--incremental", action="store_true", help="Apply --edits/--override on top of existing draft")
    s_run.add_argument("--reset", action="store_true", help="Reset draft from baseline before applying edits")
    s_run.set_defaults(func=cmd_run)

    s_git = sub.add_parser("git", parents=[common, render_opts], help="Diff git revisions or uncommitted changes")
    s_git.add_argument("-n", "--name", help="Optional output slug name")
    s_git.add_argument("--from", dest="from_ref", default="HEAD", help="Base git ref (default: HEAD)")
    s_git.add_argument("--to", dest="to_ref", default="WORKTREE", help="Target git ref or WORKTREE (default: WORKTREE)")
    s_git.set_defaults(func=cmd_git)

    s_cmp = sub.add_parser("compare", parents=[common, render_opts], help="Diff any two .tex files or two directories (no Git)")
    s_cmp.add_argument("old", help="Old .tex file or old paper directory")
    s_cmp.add_argument("new", help="New .tex file or new paper directory")
    s_cmp.add_argument("-n", "--name", help="Optional output slug name (default: compare)")
    s_cmp.set_defaults(func=cmd_compare)

    s_apply = sub.add_parser("apply", parents=[common], help="Write an approved draft back to the paper repo")
    s_apply.add_argument("-n", "--name", default="draft", help="Draft name to apply")
    s_apply.add_argument("--no-build", action="store_true", help="Skip rebuilding the paper after writing")
    s_apply.set_defaults(func=cmd_apply)

    s_list = sub.add_parser("list", parents=[common], help="List active staged drafts")
    s_list.set_defaults(func=cmd_list)

    s_clean = sub.add_parser("clean", parents=[common], help="Remove draft workspace(s)")
    s_clean.add_argument("draft", nargs="?", help="Specific draft to remove (omit to remove all)")
    s_clean.add_argument("-n", "--name", help="Specific draft to remove (alias for positional draft)")
    s_clean.set_defaults(func=cmd_clean)

    s_init = sub.add_parser("init", parents=[common], help="Create an optional .paper-diff.toml config file")
    s_init.add_argument("--force", action="store_true", help="Overwrite existing .paper-diff.toml")
    s_init.set_defaults(func=cmd_init)

    s_doc = sub.add_parser("doctor", help="Check installed LaTeX, Poppler, and Python dependencies")
    s_doc.set_defaults(func=cmd_doctor)

    return p


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)
