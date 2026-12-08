---
name: paper-diff
description: Fast, clean LaTeX PDF diff toolchain (`paper-diff`) for academic papers. Compiles isolated red-strikethrough / blue-addition PDF diffs in ~1–2s without modifying tracked `.tex` files, neutralizes untouched hyperlink colors, resolves deleted float/section cross-references, prevents deleted float captions from leaking into prose, renders 300-DPI column-aligned paragraph crop PNGs (plus Before-vs-Proposed side-by-side pages when floats/figures change), and audits body page/line budgets. Use whenever the user asks for a PDF diff of a LaTeX paper, wants to preview proposed manuscript edits visually before applying them, compares git revisions or drafts of a paper, or checks whether an edit exceeds a conference page limit.
---

# LaTeX Paper PDF Diff (`paper-diff`)

Use the `paper-diff` CLI (installed on `PATH`, e.g., `~/.local/bin/paper-diff` or via `pip`/`uv`). Do not write ad-hoc `/tmp` `latexdiff` shell scripts when `paper-diff` is available.

If `paper-diff` is missing or reports missing TeX/Poppler tools, run `paper-diff doctor` to inspect the environment.

## Core Workflows

### 1. Preview Proposed Edits Without Touching the Paper Repo (Default)

When the user wants to review edits visually in PDF form before modifying tracked `.tex` files, run `paper-diff run` with `--edits -`:

```bash
paper-diff run --name <slug> --edits - <<'EOF'
[
  {
    "file": "sections/intro.tex",
    "old": "original passage from the paper",
    "new": "revised passage to preview"
  }
]
EOF
```

- `old` automatically falls back to soft-linewrap-insensitive matching across single newlines while preserving paragraph boundaries.
- For large multi-paragraph rewrites, run `paper-diff stage --name <slug>`, edit the staged files under `<draft>/proposed/`, and then run `paper-diff run --name <slug>`.
- Pass `--incremental` to layer additional `--edits` onto an existing draft, or `--from HEAD` to diff the draft against `HEAD` instead of `WORKTREE`.

### 2. Apply Approved Edits Back to the Paper

Only after the user approves the diff:

```bash
paper-diff apply --name <slug>
```

Writes only modified files back to the paper directory and rebuilds if `build_cmd` or a matching `Makefile` target is configured (pass `--no-build` to skip rebuilding).

### 3. Diff Git Commits or Uncommitted Changes

```bash
paper-diff git                              # HEAD -> working tree
paper-diff git --from HEAD~1 --to HEAD      # compare two commits (including figure changes)
```

### 4. Compare Arbitrary Files or Folders (No Git Required)

```bash
paper-diff compare draft_v1.tex draft_v2.tex
paper-diff compare ./overleaf_v1 ./overleaf_v2 --main main.tex
```

## Presenting Results to the User

After running `paper-diff`:

1. Inspect the generated 300-DPI crop PNGs (and any `sbs-pXX.png` side-by-side PNGs) using the `Read` tool to verify typesetting and markup quality.
2. Report:
   - Full `Diff PDF` and clean `Proposed PDF` paths.
   - `Layout impact` (total pages, body line delta, `References` boundary, and `--page-limit` pass/fail if applicable).
   - Every relevant cropped PNG embedded inline via standard Markdown image syntax (`![...](...)`).

## Key Options

| Flag | Purpose |
| --- | --- |
| `--repo PATH` | Paper root directory (auto-detected if omitted) |
| `-t TARGET` / `--main FILE` | Select target or main `.tex` entrypoint |
| `--engine auto\|pdflatex\|xelatex\|lualatex` | Override auto-detected TeX engine |
| `--bib auto\|bibtex\|biber\|none` | Override auto-detected bibliography backend |
| `--page-limit N` | Audit whether body text stays within `N` pages |
| `--style clean\|underline` | `clean` (red strike + blue) or `underline` (blue wavy) |
| `--context-lines N` | Context lines kept above/below each diff crop (default `3`) |
| `--side-by-side auto\|always\|never` | Control Before-vs-Proposed full-page PNGs |
| `--json` | Emit machine-readable JSON report |
