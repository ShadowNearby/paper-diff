# paper-diff

[English](README.md) · 中文

为人类作者与 AI 编程助手（Claude Code、Cursor、Codex）打造的 **LaTeX 论文极速 PDF Diff 工具链**：1–2 秒内生成干净的红蓝标记 Diff PDF、300-DPI 自动分栏局部截图，以及会议正文页数红线审计。

在原始 `.tex` 里看 diff 很难判断最终排版与语气，而原生的 `latexdiff` / `git-latexdiff` 在现代顶会模板上频繁踩坑（`ulem` 与 `hyperref`/`\autoref` 冲突崩溃、删表后表注泄露到正文、满屏蓝色超链接与新增蓝色难区分、冷编译慢到 15 秒以上）。

`paper-diff` 一次性解决这些问题：

- **1–2 秒隔离预览**：自动复用已有 `.aux`/`.bbl` 种子并行编译干净版 `proposed.pdf` 与标记版 `diff.pdf`，全程不污染你的工作区和 `git status`。
- **TeX 原生精确坐标 + 300-DPI 智能裁图**：编译时通过 `\pdfsavepos` / `\savepos` 精确记录每处 `\DIFadd` / `\DIFdel` 的物理坐标（精度 `0.01 pt`），结合 `pdftotext -bbox-layout` 自动按分栏和行边界对齐并保留上下文，只渲染真正改动的段落，绝不切半行文字。
- **出版级视觉区分**：红色删除线 = 删除，蓝色 = 新增；自动将未改动的 `hyperref` 超链接与文献引用中性化，不再和真正的改动混色。
- **`latexdiff` 常见坑全自动兜底**：自动扫描论文里的 `\newcommand` 宏注入安全名单；对 `\autoref`/`\cref`/`\cite` 自动加 `\mbox` 防 `\UL@stop` 崩溃；从基线 `.aux` 反查被删标签避免出现 `??`；整张图表被删时替换为紧凑的 `[Removed Table 1]` 避免孤立表注污染正文；遇到复杂数学宏编译失败时自动降级重试。
- **图表变更自动并排对比**：检测到 `table`/`figure` 增删或图片 PDF 更新时，自动生成 Before-vs-Proposed 双页并排图。
- **会议页数与行数审计**：基于不含删除线冗余词的干净 `proposed.pdf` 统计正文行数净变化、`References` 起始边界，并支持 `--page-limit N` 一键判定是否超页。
- **全场景泛用**：自动识别 `pdflatex` / `xelatex` / `lualatex`、`bibtex` / `biber`、单栏/双栏、Letter/A4、多文件 `\input`/`\include` 工程；支持 Git 仓库、普通目录、甚至任意两个独立 `.tex` 文件对比；纯 Python 3.9+ 标准库即可运行（Pillow 可选）。

---

## 环境依赖

- **Python 3.9+**（零必选第三方包；安装 `Pillow` 可启用截图细边框和 Before-vs-Proposed 并排对比图）
- **TeXLive / MacTeX**：`latexdiff`、`pdflatex`（按需支持 `xelatex`、`lualatex`、`bibtex`、`biber`）
- **Poppler**：`pdftotext`、`pdftoppm`、`pdfinfo`
  - macOS：`brew install poppler`
  - Ubuntu/Debian：`sudo apt install poppler-utils latexdiff texlive-plain-generic`

安装后随时可运行 `paper-diff doctor` 检查环境。

---

## 安装

任选一种方式：

**从仓库安装（同时装好 CLI 和 Claude/Cursor/Codex Skill，无需虚拟环境）：**

```bash
git clone https://github.com/ShadowNearby/paper-diff
cd paper-diff && ./install.sh
```

**一行命令安装：**

```bash
curl -fsSL https://raw.githubusercontent.com/ShadowNearby/paper-diff/main/install.sh | bash
```

**通过 `pip` / `uv` / `pipx` 安装：**

```bash
pip install "git+https://github.com/ShadowNearby/paper-diff.git#egg=paper-diff[images]"
# 或使用 uv：
uv tool install "git+https://github.com/ShadowNearby/paper-diff.git[images]"
```

**作为 Claude Code 插件安装：**

```text
/plugin marketplace add ShadowNearby/paper-diff
/plugin install paper-diff@paper-diff
```

---

## 快速上手

### 1. 不改动仓库源码，先看修改的 PDF Diff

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

- `old` 优先精确匹配，失败时自动回退到跨 LaTeX 软换行匹配（不必在意单行折行位置）。
- 大段重写时，可先 `paper-diff stage --name my-rewrite`，直接编辑隔离目录里的 `proposed/` 文件，再 `paper-diff run --name my-rewrite`。
- 确认满意后，一键写回原仓库并重编：

```bash
paper-diff apply --name intro-fix
```

### 2. 对比 Git 提交或未提交修改

```bash
paper-diff git                              # HEAD -> 当前工作区
paper-diff git --from HEAD~1 --to HEAD      # 任意两次 commit（包含插图 PDF 变更）
paper-diff git --from v1-submit --page-limit 12
```

### 3. 无 Git 直接对比两个 `.tex` 文件或两个目录

适合对比 Overleaf 导出的压缩包或合作者发来的改稿：

```bash
paper-diff compare draft_v1.tex draft_v2.tex
paper-diff compare ./overleaf_v1 ./overleaf_v2 --main paper.tex
```

### 4. 配合 AI 助手使用（Claude Code / Cursor / Codex）

安装内置 `SKILL.md` 后，直接对助手说：

- “先给我看这一节修改后的 PDF diff，别直接改源码。”
- “对比 `HEAD~1` 和 `HEAD` 出一个 PDF diff，顺便看有没有超过 12 页。”

助手会自动调用 `paper-diff` 生成截图并内嵌在对话里给你审阅，你点头确认后再通过 `paper-diff apply` 落盘。

---

## 可选项目配置（`.paper-diff.toml`）

默认零配置即可自动识别主 `.tex`、编译引擎、文献后端、自定义样式目录和自定义宏。如果论文有多个编译目标或固定页数上限，可以运行 `paper-diff init` 生成 `.paper-diff.toml`：

```toml
main = "main.tex"
engine = "auto"          # auto | pdflatex | xelatex | lualatex
bib = "auto"             # auto | bibtex | biber | none
page_limit = 12          # 会议正文页数上限
build_dir = "build"      # 已有编译产物目录
build_cmd = "make"       # `paper-diff apply` 写回后执行的重编命令
style = "clean"          # clean（红删除线+纯蓝）| underline（红删除线+蓝波浪）
dpi = 300
context_lines = 3
neutralize_links = true

[targets.arxiv]
main = "paper-arxiv.tex"
build_cmd = "make arxiv"
```

---

## 命令一览

| 命令 | 说明 |
| --- | --- |
| `paper-diff run` | 隔离预览拟定修改（支持 `--edits`、`--override`、`--incremental`、`--from`） |
| `paper-diff stage` | 创建可自由编辑的隔离草稿目录 |
| `paper-diff apply` | 将确认后的草稿写回论文仓库并按需重编 |
| `paper-diff git` | 对比 Git 历史提交或工作区修改（`--from`、`--to`） |
| `paper-diff compare OLD NEW` | 无 Git 对比两个 `.tex` 文件或两个目录 |
| `paper-diff list` | 查看当前所有草稿 |
| `paper-diff clean` | 清理指定（`-n NAME`）或全部草稿 |
| `paper-diff init` | 生成项目 `.paper-diff.toml` 配置模板 |
| `paper-diff doctor` | 检测本机 LaTeX、Poppler 与 Python 依赖状态 |

**Git 零污染设计**：如果仓库已忽略 `build/`，产物默认放在 `build/paper-diff/`（方便在 IDE 里直接打开 PDF）；否则自动存放在 `~/.cache/paper-diff/<repo>-<hash>/`（也可用 `-o` 自行指定），确保任何仓库的 `git status` 始终干净。

---

## 开源协议

MIT
