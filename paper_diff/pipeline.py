"""Core end-to-end diff pipeline: editing, parallel compilation, layout audit, and reporting."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
import difflib
import json
from pathlib import Path
import re
import shutil
import sys
import time

from .config import (
    ProjectConfig,
    detect_bib_backend,
    detect_tex_engine,
    find_existing_build_dir,
)
from .latex import (
    AuxLabel,
    collect_defined_labels,
    compile_latex_fast,
    discover_custom_macros,
    extract_citations,
    find_document_carrier,
    is_existing_build_fresh,
    link_assets_into_workdir,
    list_project_text_files,
    make_dif_preamble,
    parse_aux_labels,
    run_latexdiff_on_text,
)
from .pdf_visual import (
    HAS_PIL,
    CropItem,
    LayoutMetrics,
    analyze_pdf_layout,
    generate_diff_crops,
    generate_side_by_side_pages,
)


@dataclass
class DiffReport:
    name: str
    repo: str
    target: str
    main_stem: str
    engine: str
    bib_backend: str
    from_ref: str
    modified_files: list[str]
    diff_pdf: str
    proposed_pdf: str
    base_pdf: str
    elapsed_sec: float
    base_layout: LayoutMetrics
    proposed_layout: LayoutMetrics
    page_limit: int | None = None
    page_limit_status: str | None = None
    crops: list[CropItem] = field(default_factory=list)
    side_by_side_pngs: list[str] = field(default_factory=list)


def apply_json_edits(prop_tree: Path, edits_spec: str) -> list[str]:
    """Apply [{file, old, new}] or [{file, contents}] edits onto prop_tree with soft-wrap matching."""
    raw = sys.stdin.read() if edits_spec == "-" else Path(edits_spec).read_text(encoding="utf-8")
    payload = json.loads(raw)
    if isinstance(payload, dict):
        edits = payload.get("edits", [payload])
    elif isinstance(payload, list):
        edits = payload
    else:
        raise SystemExit("[paper-diff] --edits JSON must be a list of {file, old, new} objects")

    touched: list[str] = []
    for idx, item in enumerate(edits, start=1):
        rel = item["file"]
        target_file = prop_tree / rel
        if "contents" in item and "old" not in item:
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_text(item["contents"], encoding="utf-8")
            if rel not in touched:
                touched.append(rel)
            continue

        if not target_file.is_file():
            raise SystemExit(f"[paper-diff] Edit #{idx}: file not found in staged tree: {rel}")
        old_s = item["old"]
        new_s = item["new"]
        replace_all = bool(item.get("replace_all", False))
        cur = target_file.read_text(encoding="utf-8")
        count = cur.count(old_s)
        if count == 1 or (count > 1 and replace_all):
            updated = cur.replace(old_s, new_s) if replace_all else cur.replace(old_s, new_s, 1)
            target_file.write_text(updated, encoding="utf-8")
            if rel not in touched:
                touched.append(rel)
            continue

        if count == 0:
            # Fallback: LaTeX soft-linewrap-insensitive match (preserves blank-line paragraph breaks)
            para_parts = re.split(r"(\n[ \t]*\n)", old_s)
            pat_pieces: list[str] = []
            for part in para_parts:
                if re.fullmatch(r"\n[ \t]*\n", part):
                    pat_pieces.append(r"\n[ \t]*\n")
                else:
                    tokens = [re.escape(tok) for tok in re.split(r"[ \t\n]+", part) if tok]
                    if tokens:
                        pat_pieces.append(r"(?:[ \t]+|[ \t]*\n[ \t]*)".join(tokens))
            if pat_pieces:
                flex_re = re.compile("".join(pat_pieces))
                hits = list(flex_re.finditer(cur))
                if len(hits) == 1 or (len(hits) > 1 and replace_all):
                    if replace_all:
                        updated = flex_re.sub(lambda _: new_s, cur)
                    else:
                        m = hits[0]
                        updated = cur[: m.start()] + new_s + cur[m.end() :]
                    target_file.write_text(updated, encoding="utf-8")
                    if rel not in touched:
                        touched.append(rel)
                    continue
                if len(hits) > 1:
                    raise SystemExit(
                        f"[paper-diff] Edit #{idx}: `old` matched {len(hits)} times (with soft wraps) in {rel}; add more context."
                    )

            first_line = old_s.strip().splitlines()[0] if old_s.strip() else old_s
            close = difflib.get_close_matches(first_line, cur.splitlines(), n=3, cutoff=0.45)
            hint = f"\n  Closest lines in {rel}: {close}" if close else ""
            raise SystemExit(f"[paper-diff] Edit #{idx}: `old` string not found in {rel}.{hint}")

        raise SystemExit(
            f"[paper-diff] Edit #{idx}: `old` matched {count} times in {rel}; add more context or set replace_all=true."
        )
    return touched


def diff_trees(base_tree: Path, prop_tree: Path) -> list[str]:
    rels = sorted(
        {p.relative_to(base_tree).as_posix() for p in base_tree.rglob("*") if p.is_file()}
        | {p.relative_to(prop_tree).as_posix() for p in prop_tree.rglob("*") if p.is_file()}
    )
    changed: list[str] = []
    for rel in rels:
        b = base_tree / rel
        p = prop_tree / rel
        if not b.is_file() or not p.is_file() or b.read_bytes() != p.read_bytes():
            changed.append(rel)
    return changed


def _is_preamble_only_tex(text: str) -> bool:
    """Detect pure macro/preamble files that define commands rather than body text."""
    if "\\begin{document}" in text or "\\section" in text or "\\subsection" in text or "\\chapter" in text:
        return False
    macro_defs = len(
        re.findall(r"\\(?:newcommand|renewcommand|providecommand|DeclareRobustCommand|definecolor|newif|usepackage)", text)
    )
    return macro_defs >= 3 and len(re.findall(r"[A-Za-z]{4,}", text)) < macro_defs * 30


def _evaluate_page_limit(layout: LayoutMetrics, limit: int | None) -> str | None:
    if limit is None:
        return None
    if layout.body_end_page <= limit:
        return f"PASS (body ends on p.{layout.body_end_page} <= {limit})"
    if layout.ref_start_page == limit + 1 and layout.lines_before_ref_on_ref_page > 0:
        return f"OVER LIMIT (+{layout.lines_before_ref_on_ref_page} body line(s) spill onto p.{limit + 1}, limit={limit})"
    return f"OVER LIMIT (body ends on p.{layout.body_end_page}, limit={limit})"


def execute_diff_pipeline(
    repo: Path,
    cfg: ProjectConfig,
    name: str,
    target_short: str,
    main_stem: str,
    from_ref: str,
    base_tree: Path,
    prop_tree: Path,
    ws_root: Path,
    pdf_out_dir: Path,
    *,
    base_asset_root: Path | None = None,
    prop_asset_root: Path | None = None,
    git_repo_for_figs: Path | None = None,
    engine_override: str | None = None,
    bib_override: str | None = None,
    page_limit: int | None = None,
    dpi: int = 300,
    context_lines: int = 3,
    style: str = "clean",
    neutralize_links: bool = True,
    side_by_side: str = "auto",
    extra_safecmds: list[str] | None = None,
    extra_textcmds: list[str] | None = None,
    extra_mboxcmds: list[str] | None = None,
    extra_latexdiff_args: list[str] | None = None,
    changed_assets: set[str] | None = None,
    to_ref_for_assets: str = "WORKTREE",
    allow_repo_seed: bool = True,
) -> DiffReport:
    t_start = time.perf_counter()
    changed_assets = changed_assets or set()
    b_assets = base_asset_root or repo
    p_assets = prop_asset_root or repo

    modified_tex = diff_trees(base_tree, prop_tree)
    if not modified_tex and not changed_assets:
        raise SystemExit(
            f"[paper-diff] No differences found between base ({from_ref}) and proposed in {prop_tree}."
        )

    # Locate carrier file and auto-detect engine, bib backend, and custom macros
    carrier_in_prop = find_document_carrier(prop_tree, main_stem)
    carrier_rel = carrier_in_prop.relative_to(prop_tree).as_posix()
    carrier_txt = carrier_in_prop.read_text(encoding="utf-8", errors="ignore")
    all_prop_tex = "\n".join(
        f.read_text(encoding="utf-8", errors="ignore") for f in prop_tree.rglob("*.tex")
    )
    engine = detect_tex_engine(prop_tree, main_stem, carrier_txt, engine_override or cfg.engine)
    bib_backend = detect_bib_backend(carrier_txt, all_prop_tex, bib_override or cfg.bib)

    auto_safe, auto_text, auto_mbox = discover_custom_macros(prop_tree)
    merged_safe = sorted(set(auto_safe) | set(cfg.safecmd) | set(extra_safecmds or []))
    merged_text = sorted(set(auto_text) | set(cfg.textcmd) | set(extra_textcmds or []))
    merged_mbox = sorted(set(auto_mbox) | set(cfg.mboxsafecmd) | set(extra_mboxcmds or []))
    merged_ld_args = list(cfg.latexdiff_args) + list(extra_latexdiff_args or [])

    # Check if an existing build in repo is fresh and reusable as base/proposed/seed
    existing_build = find_existing_build_dir(repo, main_stem, cfg) if allow_repo_seed else None
    repo_pdf = (existing_build / f"{main_stem}.pdf") if existing_build else None
    repo_aux = (existing_build / f"{main_stem}.aux") if existing_build else None
    repo_bbl = (existing_build / f"{main_stem}.bbl") if existing_build else None

    repo_fresh = False
    if allow_repo_seed and existing_build is not None and repo_pdf and repo_pdf.is_file():
        project_files = list_project_text_files(repo, main_stem=main_stem, extra_ignores=cfg.ignore)
        repo_fresh = is_existing_build_fresh(repo, existing_build, main_stem, project_files)

    reuse_repo_base = allow_repo_seed and from_ref == "WORKTREE" and not changed_assets and repo_fresh
    prop_matches_repo = False
    if allow_repo_seed and repo_fresh and not changed_assets and to_ref_for_assets in ("WORKTREE", "HEAD"):
        prop_files = [p.relative_to(prop_tree).as_posix() for p in prop_tree.rglob("*") if p.is_file()]
        prop_matches_repo = bool(prop_files) and all(
            (repo / rel).is_file() and (repo / rel).read_bytes() == (prop_tree / rel).read_bytes()
            for rel in prop_files
        )

    base_work = ws_root / "_work_base"
    prop_work = ws_root / "_work_prop"
    diff_work = ws_root / "_work_diff"
    tmp_ldiff = ws_root / "_tmp_ldiff"
    shutil.rmtree(tmp_ldiff, ignore_errors=True)
    tmp_ldiff.mkdir(parents=True, exist_ok=True)

    bib_changed = any(r.endswith(".bib") for r in modified_tex)
    base_cites = extract_citations(base_tree)
    prop_cites = extract_citations(prop_tree)
    has_seed_bbl = bool(repo_bbl and repo_bbl.is_file())
    need_bib_prop = bib_backend != "none" and (bib_changed or not (prop_cites <= base_cites) or not has_seed_bbl)
    need_bib_diff = bib_backend != "none" and (bib_changed or not ((prop_cites | base_cites) <= base_cites) or not has_seed_bbl)

    base_defined = collect_defined_labels(base_tree)
    prop_defined = collect_defined_labels(prop_tree)
    deleted_keys = base_defined - prop_defined
    repo_aux_labels = parse_aux_labels(repo_aux) if (repo_aux and repo_aux.is_file()) else {}
    need_base_aux_for_deleted = bool(deleted_keys - set(repo_aux_labels.keys()))

    uses_sec_sym = r"\sectionautorefname" in carrier_txt and r"\S" in carrier_txt

    def build_base() -> tuple[Path, Path, Path | None]:
        if reuse_repo_base and repo_pdf and repo_aux:
            return repo_pdf, repo_aux, (repo_bbl if (repo_bbl and repo_bbl.is_file()) else None)
        link_assets_into_workdir(
            b_assets,
            base_tree,
            base_work,
            git_repo_for_figs=git_repo_for_figs,
            ref=from_ref,
            changed_assets=changed_assets,
        )
        b_pdf = compile_latex_fast(
            base_work,
            main_stem,
            engine=engine,
            bib_backend=bib_backend,
            seed_aux=repo_aux if (repo_aux and repo_aux.is_file()) else None,
            seed_bbl=repo_bbl if (repo_bbl and repo_bbl.is_file()) else None,
            need_bib=(bib_backend != "none" and not has_seed_bbl),
            exact_refs=True,
        )
        return (
            b_pdf,
            base_work / "build" / f"{main_stem}.aux",
            base_work / "build" / f"{main_stem}.bbl",
        )

    def build_prop(s_aux: Path | None, s_bbl: Path | None) -> Path:
        if prop_matches_repo and repo_pdf:
            return repo_pdf
        link_assets_into_workdir(
            p_assets,
            prop_tree,
            prop_work,
            git_repo_for_figs=git_repo_for_figs,
            ref=to_ref_for_assets,
            changed_assets=changed_assets,
        )
        return compile_latex_fast(
            prop_work,
            main_stem,
            engine=engine,
            bib_backend=bib_backend,
            seed_aux=s_aux,
            seed_bbl=s_bbl,
            need_bib=need_bib_prop,
            exact_refs=True,
        )

    link_assets_into_workdir(
        p_assets,
        prop_tree,
        diff_work,
        git_repo_for_figs=git_repo_for_figs,
        ref=to_ref_for_assets,
        changed_assets=changed_assets,
    )

    def build_diff_sources(aux_labels_map: dict[str, AuxLabel], fallback_safe: bool = False) -> bool:
        any_float_change = bool(changed_assets)
        for rel in modified_tex:
            if not rel.endswith(".tex"):
                continue
            b_file = base_tree / rel
            p_file = prop_tree / rel
            old_txt = b_file.read_text(encoding="utf-8", errors="ignore") if b_file.is_file() else ""
            new_txt = p_file.read_text(encoding="utf-8", errors="ignore") if p_file.is_file() else ""

            if rel != carrier_rel and _is_preamble_only_tex(new_txt):
                # Keep proposed macro definitions intact so newly added commands compile cleanly
                continue

            if rel == carrier_rel and "\\begin{document}" in new_txt:
                prop_pre, new_rest = new_txt.split("\\begin{document}", 1)
                old_rest = old_txt.split("\\begin{document}", 1)[1] if "\\begin{document}" in old_txt else old_txt
                new_body, new_tail = (
                    new_rest.rsplit("\\end{document}", 1) if "\\end{document}" in new_rest else (new_rest, "")
                )
                old_body = old_rest.rsplit("\\end{document}", 1)[0] if "\\end{document}" in old_rest else old_rest
                diff_body, fl_chg = run_latexdiff_on_text(
                    old_body,
                    new_body,
                    tmp_ldiff,
                    rel.replace("/", "_"),
                    aux_labels_map,
                    deleted_keys,
                    uses_section_symbol=uses_sec_sym,
                    safecmds=merged_safe,
                    textcmds=merged_text,
                    mboxsafecmds=merged_mbox,
                    extra_args=merged_ld_args,
                    fallback_safe=fallback_safe,
                )
                any_float_change = any_float_change or fl_chg
                dif_pre = make_dif_preamble(style=style, neutralize_links=neutralize_links)
                end_doc = "\\end{document}" + new_tail if "\\end{document}" in new_rest else ""
                (diff_work / rel).write_text(
                    prop_pre + "\n" + dif_pre + "\n\\begin{document}" + diff_body + "\n" + end_doc,
                    encoding="utf-8",
                )
            elif "\\input{" in new_txt and "\\begin{document}" not in new_txt and rel == f"{main_stem}.tex":
                # Thin entrypoint wrapper (e.g. \def\flag{}\input{main})
                continue
            else:
                diff_sec, fl_chg = run_latexdiff_on_text(
                    old_txt,
                    new_txt,
                    tmp_ldiff,
                    rel.replace("/", "_"),
                    aux_labels_map,
                    deleted_keys,
                    uses_section_symbol=uses_sec_sym,
                    safecmds=merged_safe,
                    textcmds=merged_text,
                    mboxsafecmds=merged_mbox,
                    extra_args=merged_ld_args,
                    fallback_safe=fallback_safe,
                )
                any_float_change = any_float_change or fl_chg
                out_f = diff_work / rel
                out_f.parent.mkdir(parents=True, exist_ok=True)
                out_f.write_text(diff_sec, encoding="utf-8")

        cur_carrier = (diff_work / carrier_rel).read_text(encoding="utf-8", errors="ignore")
        if "PAPER-DIFF AUTO PREAMBLE" not in cur_carrier:
            dif_pre = make_dif_preamble(style=style, neutralize_links=neutralize_links)
            (diff_work / carrier_rel).write_text(
                cur_carrier.replace("\\begin{document}", dif_pre + "\n\\begin{document}", 1),
                encoding="utf-8",
            )
        return any_float_change

    def compile_diff_with_labels(
        aux_labels_map: dict[str, AuxLabel],
        s_aux: Path | None,
        s_bbl: Path | None,
    ) -> tuple[Path, bool]:
        fl_change = build_diff_sources(aux_labels_map, fallback_safe=False)
        try:
            d_pdf = compile_latex_fast(
                diff_work,
                main_stem,
                engine=engine,
                bib_backend=bib_backend,
                seed_aux=s_aux,
                seed_bbl=s_bbl,
                need_bib=need_bib_diff,
                exact_refs=False,
            )
            return d_pdf, fl_change
        except RuntimeError:
            fl_change = build_diff_sources(aux_labels_map, fallback_safe=True)
            d_pdf = compile_latex_fast(
                diff_work,
                main_stem,
                engine=engine,
                bib_backend=bib_backend,
                seed_aux=s_aux,
                seed_bbl=s_bbl,
                need_bib=need_bib_diff,
                exact_refs=False,
            )
            return d_pdf, fl_change

    init_seed_aux = repo_aux if (repo_aux and repo_aux.is_file()) else None
    init_seed_bbl = repo_bbl if (repo_bbl and repo_bbl.is_file()) else None

    if not need_base_aux_for_deleted and init_seed_aux is not None:
        with ThreadPoolExecutor(max_workers=3) as pool:
            fb = pool.submit(build_base)
            fp = pool.submit(build_prop, init_seed_aux, init_seed_bbl)
            fd = pool.submit(compile_diff_with_labels, repo_aux_labels, init_seed_aux, init_seed_bbl)
            base_pdf_path, _, _ = fb.result()
            built_prop_pdf = fp.result()
            built_diff_pdf, any_float_change = fd.result()
        aux_labels = repo_aux_labels
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:
            fb = pool.submit(build_base)
            fp = pool.submit(build_prop, init_seed_aux, init_seed_bbl)
            base_pdf_path, seed_aux_path, seed_bbl_path = fb.result()
            built_prop_pdf = fp.result()
        aux_labels = parse_aux_labels(seed_aux_path)
        built_diff_pdf, any_float_change = compile_diff_with_labels(aux_labels, seed_aux_path, seed_bbl_path)

    pdf_out_dir.mkdir(parents=True, exist_ok=True)
    final_diff_pdf = pdf_out_dir / f"{main_stem}-{name}-diff.pdf"
    final_prop_pdf = pdf_out_dir / f"{main_stem}-{name}-proposed.pdf"
    shutil.copy2(built_diff_pdf, final_diff_pdf)
    if built_prop_pdf.resolve() != final_prop_pdf.resolve():
        shutil.copy2(built_prop_pdf, final_prop_pdf)

    crops_dir = ws_root / "crops"
    shutil.rmtree(crops_dir, ignore_errors=True)
    crops_dir.mkdir(parents=True, exist_ok=True)
    diffloc_path = diff_work / "build" / f"{main_stem}.diffloc"

    with ThreadPoolExecutor(max_workers=3) as pool:
        fut_b_layout = pool.submit(analyze_pdf_layout, base_pdf_path)
        fut_p_layout = pool.submit(analyze_pdf_layout, final_prop_pdf)
        fut_crops = pool.submit(generate_diff_crops, final_diff_pdf, diffloc_path, crops_dir, dpi, context_lines)
        base_layout = fut_b_layout.result()
        prop_layout = fut_p_layout.result()
        crops = fut_crops.result()

    want_sbs = side_by_side == "always" or (
        side_by_side == "auto" and (any_float_change or (not crops and (modified_tex or changed_assets)))
    )
    sbs_pngs: list[str] = []
    if want_sbs:
        target_sbs_pages: list[int] | None = None
        if side_by_side == "auto" and deleted_keys:
            del_pages = sorted(
                {int(aux_labels[k].page) for k in deleted_keys if k in aux_labels and aux_labels[k].page.isdigit()}
            )
            if del_pages:
                target_sbs_pages = del_pages[:3]
        elif side_by_side == "always" and crops:
            target_sbs_pages = sorted({c.page for c in crops})[:4]
        sbs_pngs = generate_side_by_side_pages(base_pdf_path, final_prop_pdf, crops_dir, pages=target_sbs_pages)

    eff_limit = page_limit if page_limit is not None else cfg.page_limit
    elapsed = round(time.perf_counter() - t_start, 2)
    report = DiffReport(
        name=name,
        repo=str(repo),
        target=target_short,
        main_stem=main_stem,
        engine=engine,
        bib_backend=bib_backend,
        from_ref=from_ref,
        modified_files=sorted(set(modified_tex) | changed_assets),
        diff_pdf=str(final_diff_pdf),
        proposed_pdf=str(final_prop_pdf),
        base_pdf=str(base_pdf_path),
        elapsed_sec=elapsed,
        base_layout=base_layout,
        proposed_layout=prop_layout,
        page_limit=eff_limit,
        page_limit_status=_evaluate_page_limit(prop_layout, eff_limit),
        crops=crops,
        side_by_side_pngs=sbs_pngs,
    )
    (ws_root / "report.json").write_text(json.dumps(asdict(report), indent=2, ensure_ascii=False), encoding="utf-8")
    return report


def print_report(r: DiffReport, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(asdict(r), indent=2, ensure_ascii=False))
        return

    bl = r.base_layout
    pl = r.proposed_layout
    line_delta = pl.total_body_lines - bl.total_body_lines
    page_delta = pl.total_pages - bl.total_pages

    print(
        f"[paper-diff] Done in {r.elapsed_sec:.2f}s  "
        f"(draft={r.name!r}, main={r.main_stem}.tex, engine={r.engine}, base={r.from_ref})"
    )
    print(f"  Modified files : {', '.join(r.modified_files)}")
    print(f"  Diff PDF       : {r.diff_pdf}")
    print(f"  Proposed PDF   : {r.proposed_pdf}")
    print(
        f"  Layout impact  : total pages {bl.total_pages} -> {pl.total_pages} ({page_delta:+d}), "
        f"body lines {bl.total_body_lines} -> {pl.total_body_lines} ({line_delta:+d})"
    )
    if pl.ref_start_page is not None:
        b_col = f" {bl.body_end_col} col" if bl.body_end_col != "full" else ""
        p_col = f" {pl.body_end_col} col" if pl.body_end_col != "full" else ""
        b_desc = f"p.{bl.body_end_page}{b_col} (y={bl.body_end_y_pt}pt)"
        p_desc = f"p.{pl.body_end_page}{p_col} (y={pl.body_end_y_pt}pt)"
        if pl.lines_before_ref_on_ref_page == 0:
            ref_desc = f"'References' starts at top of p.{pl.ref_start_page}"
        else:
            ref_desc = (
                f"'References' starts on p.{pl.ref_start_page} after "
                f"{pl.lines_before_ref_on_ref_page} body line(s)"
            )
        print(f"  Body boundary  : body ends {b_desc} -> {p_desc}; {ref_desc}")
    if r.page_limit_status:
        print(f"  Page limit     : {r.page_limit_status}")

    if r.crops:
        print(f"  Cropped diffs  : {len(r.crops)} PNG(s) ready for inline markdown:")
        for c in r.crops:
            sec = f" — {c.section_hint}" if c.section_hint else ""
            label = f"p.{c.page} {c.column} col{sec}" if c.column != "full" else f"p.{c.page}{sec}"
            print(f"    ![{label}]({c.png_path})")

    if r.side_by_side_pngs:
        print(f"  Side-by-side   : {len(r.side_by_side_pngs)} Before-vs-Proposed page PNG(s):")
        for p in r.side_by_side_pngs:
            pg_m = re.search(r"sbs-p(\d+)\.png$", p)
            pg_lbl = f"Before vs Proposed p.{int(pg_m.group(1))}" if pg_m else "Before vs Proposed"
            print(f"    ![{pg_lbl}]({p})")
    elif not HAS_PIL:
        print("  Note           : Install Pillow (`pip install pillow`) to enable side-by-side PNGs & crop borders.")
