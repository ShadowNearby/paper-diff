# paper-diff

English · [中文](README.zh-CN.md)

Fast, clean LaTeX PDF diffs with **300-DPI smart paragraph crops** and **page-budget auditing** — built for both human authors and AI coding agents (Claude Code, Cursor, Codex).

Reviewing LaTeX diffs in raw `.tex` source is painful, and stock `latexdiff` / `git-latexdiff` breaks on modern academic templates (`hyperref`, `\autoref`, deleted floats, custom macros) or wastes 15 seconds cold-compiling an entire manuscript just to inspect a two-sentence edit.

`paper-diff` fixes all of that:

- **~1–2 s incremental preview** — seeds `.aux`/`.bbl` from your existing build and compiles clean `proposed.pdf` + marked `diff.pdf` in parallel, without touching your working tree.
- **Exact TeX-native 300-DPI smart crops** — injects `\pdfsavepos` / `\savepos` at compile time to record every `\DIFadd` / `\DIFdel` coordinate down to `0.01 pt`, aligns crops cleanly to column & line boundaries with context lines, and skips unchanged pages.
- **Publication-clean markup** — red strikethrough for deletions, blue for additions, and untouched `hyperref` link/citation colors automatically neutralized so only real diffs stand out.
- **Bulletproof `latexdiff` hardening** — auto-discovers custom `\newcommand` macros from your paper, `\mbox`-protects `\autoref`/`\cref`/`\cite` against `ulem` crashes, pre-resolves deleted labels (shows `~~Table 1~~` instead of `??`), replaces deleted floats with `[Removed Table 1]` instead of dumping orphan captions, and falls back gracefully on complex math.
- **Before-vs-Proposed side-by-side pages** — automatically rendered whenever a figure/table is added, removed, or updated.
- **Conference page-budget audit** — measures clean body line delta and `References` boundary on `proposed.pdf` (free of strikethrough bloat) and checks `--page-limit N`.
- **Works everywhere** — `pdflatex`, `xelatex`, `lualatex`; `bibtex` and `biber`; single-column and two-column templates; Letter and A4; Git repos, plain folders, or standalone `.tex` files; Python 3.9+ stdlib only (Pillow optional).

---

## Requirements

- **Python 3.9+** (zero mandatory pip packages; optional `Pillow` for crop borders & side-by-side PNGs)
- **TeXLive / MacTeX**: `latexdiff`, `pdflatex` (and optionally `xelatex`, `lualatex`, `bibtex`, `biber`)
- **Poppler**: `pdftotext`, `pdftoppm`, `pdfinfo`
  - macOS: `brew install poppler`
  - Ubuntu/Debian: `sudo apt install poppler-utils latexdiff texlive-plain-generic`

Run `paper-diff doctor` anytime to verify your setup.

---

## Install

Pick one:

**From a checkout (CLI + Claude/Cursor/Codex skill, zero pip deps):**

```bash
git clone https://github.com/ShadowNearby/paper-diff
cd paper-diff && ./install.sh
```

**One-liner:**

```bash
curl -fsSL https://raw.githubusercontent.com/ShadowNearby/paper-diff/main/install.sh | bash
```

**Via `pip` / `uv` / `pipx`:**

```bash
pip install "git+https://github.com/ShadowNearby/paper-diff.git#egg=paper-diff[images]"
# or with uv:
uv tool install "git+https://github.com/ShadowNearby/paper-diff.git[images]"
```

**As a Claude Code plugin:**

```text
/plugin marketplace add ShadowNearby/paper-diff
/plugin install paper-diff@paper-diff
```

---

## Quick Start

### 1. Preview proposed edits without touching tracked `.tex` files

```bash
paper-diff run --name intro-fix --edits - <<'EOF'
[
  {
    "file": "sections/intro.tex",
    "old": "Our system reduces latency by 20\\%.",
    "new": "Our system reduces p99 latency by 28\\% (\\autoref{sec:eval})."
  }
]
EOF
```

Example output:

```text
[paper-diff] Done in 1.48s  (draft='intro-fix', main=main.tex, engine=pdflatex, base=WORKTREE)
  Modified files : sections/intro.tex
  Diff PDF       : .../main-intro-fix-diff.pdf
  Proposed PDF   : .../main-intro-fix-proposed.pdf
  Layout impact  : total pages 12 -> 12 (+0), body lines 1042 -> 1043 (+1)
  Body boundary  : body ends p.9 right col (y=684.2pt) -> p.9 right col (y=696.2pt); 'References' starts at top of p.10
  Page limit     : PASS (body ends on p.9 <= 9)
  Cropped diffs  : 1 PNG(s) ready for inline markdown:
    ![p.1 right col — 1 Introduction](.../crops/crop-01-p01-col2.png)
```

- `old` matches exact strings first, then falls back to soft-linewrap-insensitive matching across single newlines.
- For large edits, use `paper-diff stage --name my-rewrite`, edit the isolated files under `.../proposed/`, then run `paper-diff run --name my-rewrite`.
- Once satisfied, write the approved draft back to your repository:

```bash
paper-diff apply --name intro-fix
```

### 2. Diff Git commits or uncommitted changes

```bash
paper-diff git                              # HEAD -> working tree
paper-diff git --from HEAD~1 --to HEAD      # compare two commits (tracks changed figures too)
paper-diff git --from v1-submit --page-limit 12
```

### 3. Compare any two `.tex` files or folders (no Git required)

Ideal for Overleaf exports or collaborator drafts:

```bash
paper-diff compare draft_v1.tex draft_v2.tex
paper-diff compare ./overleaf_v1 ./overleaf_v2 --main paper.tex
```

### 4. Using with AI Coding Agents (Claude Code / Cursor / Codex)

With the bundled `SKILL.md` installed, simply ask your agent:

- *"Show me a PDF diff of your proposed fix for Section 3 before editing the repo."*
- *"Compare `HEAD~2` and `HEAD` as a PDF diff and check if we're still within 12 pages."*

The agent runs `paper-diff run`, verifies the 300-DPI cropped PNGs, embeds them inline in chat alongside the page-budget delta, and only runs `paper-diff apply` once you approve.

---

## Optional Project Configuration (`.paper-diff.toml`)

`paper-diff` works with zero configuration by auto-detecting your main `.tex`, TeX engine (`pdflatex`/`xelatex`/`lualatex`), bibliography backend (`bibtex`/`biber`), style directories (`TEXINPUTS`/`BSTINPUTS`), and custom macros.

For multi-target papers or fixed conference page limits, run `paper-diff init` to create an optional `.paper-diff.toml`:

```toml
main = "main.tex"
engine = "auto"          # auto | pdflatex | xelatex | lualatex
bib = "auto"             # auto | bibtex | biber | none
page_limit = 12          # conference body page limit
build_dir = "build"      # where compiled PDF/.aux/.bbl live
build_cmd = "make"       # optional command run by `paper-diff apply`
style = "clean"          # clean (red strike + blue) | underline (blue wavy)
dpi = 300
context_lines = 3
neutralize_links = true

# Optional multi-target overrides (`paper-diff run -t arxiv ...`):
[targets.arxiv]
main = "paper-arxiv.tex"
build_cmd = "make arxiv"
```

---

## Command Reference

| Command | Description |
| --- | --- |
| `paper-diff run` | Render an isolated PDF diff (`--edits`, `--override`, `--incremental`, `--from`) |
| `paper-diff stage` | Stage an editable draft copy without touching the repo |
| `paper-diff apply` | Write approved draft changes back to the repo and optionally rebuild |
| `paper-diff git` | Diff Git commits or working tree (`--from`, `--to`) |
| `paper-diff compare OLD NEW` | Diff two standalone `.tex` files or two directories (no Git required) |
| `paper-diff list` | List active staged drafts |
| `paper-diff clean` | Clean one (`-n NAME`) or all draft workspaces |
| `paper-diff init` | Generate a starter `.paper-diff.toml` |
| `paper-diff doctor` | Check installed LaTeX, Poppler, and Python dependencies |

**Git hygiene:** If `build/` is gitignored, artifacts land in `build/paper-diff/` so you can open PDFs right inside your IDE without dirtying `git status`. Otherwise, artifacts are stored cleanly under `~/.cache/paper-diff/<repo>-<hash>/` (override anytime with `-o /path`).

---

## License

MIT
