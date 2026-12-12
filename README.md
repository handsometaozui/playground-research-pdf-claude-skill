# weekly-skill：科研 PDF 解析与证据定位（parse_pdf.py）

把科研论文 PDF 解析成**可复核**的结构化结果。工具做四件事：

- 每段文字、每张表、每个公式都带物理页码、区块 ID 和 bbox；
- 按版面恢复正确的阅读顺序，页眉、页脚、行号不混进正文；
- 表格还原到单元格级，公式带编号；
- 提供检索、查看、引文核验三类命令，让 Agent 的每个结论都能回到原文。

本工具聚焦题目方向中的“**多栏阅读顺序与文字提取**”与“**核得回**”。在同一套版面模型上，还同时覆盖章节层级、复杂表格、公式编号与特殊字符、扫描件 OCR。

| 题面关注点 | 本工具的做法 |
|---|---|
| 提得全 | 正文、图题注、表题注、脚注、参考文献、表格单元格逐块提取。页眉、页脚、页码、审稿行号、侧边 arXiv 水印单列在 `furniture`，不混进正文。图内坐标轴和图例文字归到图区域，不打断正文 |
| 排得对 | 按几何关系做拓扑排序（Breuel 规则），不依赖 PDF 内容流顺序。先在跨栏元素处把页面切成水平带，再按“空白河道”（贯穿上下多行的竖向空白）切分栏缝。跨栏、跨页段落会续接（`continues_to` / `continued_from`），连字符断词会修复 |
| 拆得清 | 章节编号和层级（阿拉伯、罗马、字母、中文编号，并用 PDF 书签校正）。表格支持行列、跨行跨列、多层表头、竖线与三线表、跨页续表。公式给出编号、`^{}` / `_{}` 上下标和希腊字母原样输出。另外识别标题、作者、单位、摘要、关键词和参考文献条目 |
| 核得回 | 每块都有 `page`、`page_label`、`bbox`、`lines[].bbox`，表格单元格也有 bbox。`verify` 回查引文、补全定位、给出行级 `quote_bbox`，并生成高亮预览图。OCR 结果带逐词置信度，低置信词单独列出 |

## 1. 文件
| 文件 | 说明 |
|---|---|
| `SKILL.md` | Skill 入口，Agent 调用流程（YAML frontmatter：`name: weekly-skill`） |
| `parse_pdf.py` | 解析器本体，单文件、纯 Python，子命令：`parse` `case` `search` `show` `verify` `selftest` |
| `README.md` | 本说明 |
| `SUBMISSION.md` | 参赛说明（好任务、好作品、好效果）与自测记录 |

> Harbor 约定把 Skill 安装到 `/skills/weekly-skill`，所以 `name` 与目录名保持一致。如果在别处复用，改目录名的同时把 `name` 改成一样的即可。

## 2. 依赖与安装
| 组件 | 是否必需 | 用途 | 开发自测时的版本 |
|---|---|---|---|
| Python | 必需，≥ 3.8 | 运行环境 | 3.13 |
| PyMuPDF（`pymupdf` 或旧名 `fitz`） | 推荐 | 字符级坐标、字体、上下标、矢量图形、书签、页面标签、渲染与裁剪图 | 2.2（MuPDF 1.28.6） |
| pdfplumber / pdfminer.six | 备选 | 无 PyMuPDF 时的文字与线条后端 | 0.11.10 |
| poppler-utils（`pdftotext`、`pdftoppm`） | 备选 | 第三后端；无 PyMuPDF 时用于渲染 | 系统自带 |
| pypdf | 备选 | 最后的纯文本后端（无坐标，状态会标成 partial） | 6.x |
| tesseract + Pillow（numpy 可选） | 扫描件需要 | OCR、纠斜、自动对比度；numpy 用于纠斜角估计 | tesseract 5.3.4，Pillow 13 |
| pypdfium2 | 可选 | 无 PyMuPDF 时用于渲染 | — |

```bash
pip install pymupdf pdfplumber pillow numpy          # 推荐组合
apt-get install -y tesseract-ocr tesseract-ocr-chi-sim poppler-utils   # 扫描件、中文 OCR（按需）
```
不需要联网，不需要模型权重。缺少哪个组件就自动降级，降级情况会写进 `warnings` 和 `status_reasons`。

## 3. 命令
```bash
P="python3 parse_pdf.py"

$P case                                   # 评测用：读 /input/case.json 与 task.md → 解析全部输入 → 写 /app/output/result.json 骨架 → 打印摘要
$P parse paper.pdf -o out/paper           # 解析单个 PDF 或页面图片（png/jpg/tif）
$P search "top-5 error" [--type table] [--page 6] [-k 8] [--regex] [--doc out/paper]
$P show --block p7:b5 | --page 5 | --section 3.2 | --table 2 --cells | --figure 3 | --equation 2 | --refs | --outline | --footnotes
$P verify [--result /app/output/result.json] [--doc out/paper] [--no-write] [--no-render]
$P selftest -o demo                       # 生成合成样本，跑解析与基线对比（可复现示例）
```
`parse` 和 `case` 的通用选项：

| 选项 | 默认 | 说明 |
|---|---|---|
| `--ocr auto\|off\|force` | `auto` | `auto` 只对无文字层或乱码页做 OCR |
| `--lang auto\|eng\|chi_sim+eng` | `auto` | tesseract 语言 |
| `--pages 1-3,5` | 全部 | 只解析部分页 |
| `--password XXX` | — | 加密 PDF 的用户密码 |
| `--dpi` | 300 | OCR 渲染分辨率 |
| `--time-budget` | `case` 为 300 秒，`parse` 为 420 秒 | OCR 时间预算 |

`search`、`show`、`verify` 不加 `--doc` 时，会自动读取 `<输出目录>/parsed/*/document.json`。输出目录依次取：`$PDF_SKILL_OUT`，可写的 `/app/output`，当前目录下的 `./pdf_skill_output`。

## 4. 输入与输出
**评测输入**：`/input/case.json` 和 `task.md`。`case` 子命令会做以下几件事：
- 递归查找 `case_id`，以及 `output_contract`（支持 JSON Schema、字段映射、字段列表、文字描述几种写法）；
- 从 case.json 的字符串里，以及 `/input` 目录下，找出 PDF 或页面图片（也认无扩展名但以 `%PDF` 开头的文件）；
- 打印 task.md 全文。

**输出目录**：
```
/app/output/
├── result.json                 # 结果文件：case_id + 合同字段 + status/status_reason + sources + uncertainty + change_log (+ evidence_check)
├── evidence_check.json         # verify 的逐条核验报告
├── evidence_previews/*.png     # 引文所在页，证据位置用红框高亮
└── parsed/<文件名>/
    ├── document.json           # 全量结构（见下）
    ├── document.md             # 阅读顺序全文，每段前有 [p页:b块] 锚点，表格转 Markdown，公式用 $$…$$ (n)
    ├── structure.json          # 精简结构：标题/作者/单位/摘要/关键词/章节/图/表/公式/脚注/参考文献/剔除的页眉页脚
    ├── summary.txt             # 一屏摘要：状态、版式、计数、目录、表/图/公式清单、警告
    ├── tables/T*.md|.html|.csv # 每张表的 Markdown、HTML（带 colspan/rowspan）、CSV
    └── crops/*.png             # 表、图、公式的裁剪图，用于人工核对
```

**`document.json` 主要字段**：

| 字段 | 内容 |
|---|---|
| `source` | 路径、sha256、页数、是否加密、元数据 |
| `parser` | 版本、后端、OCR 引擎与语言、选项、耗时 |
| `status` / `status_reasons` | success、partial 或 failed，及原因 |
| `warnings` | 告警，逐页给出 code 和 message |
| `pages[]` | page、label、printed_page、width/height、`text_source`（text_layer/ocr/image/none）、`columns`、`ocr{mean_conf,preprocess,low_conf_words}`、`garbled_ratio` |
| `blocks[]` | 阅读顺序排列的块：`id`（`p3:b12`）、`page`、`type`、`role`、`text`、`text_marked`、`bbox`、`lines[{text,bbox}]`、`section`、`font_size`、`bold`、`continues_to`/`continued_from`、`ocr_conf`/`low_conf_words` |
| `sections[]` | id、number、title、level、page、block_id、bbox、parent，书签校正过的标 `toc_confirmed` |
| `tables[]` | label、caption、bbox、`n_rows`/`n_cols`/`header_rows`，`cells[{r,c,rowspan,colspan,text,bbox,header}]`，markdown、html，`confidence`、`method`、`notes`，跨页续表标 `continues_to`/`continued_from`，图片表格标 `image_table` |
| `figures[]` | label、caption、bbox、`internal_text`（图内文字）、crop |
| `equations[]` | number、text、`text_marked`、`layout_2d`、fonts、crop |
| `references[]` | label、text、page、bbox、doi、arxiv、year |
| `footnotes[]`、`furniture[]` | 脚注；剔除的页眉、页脚、页码、行号、边注 |
| `front_matter` | 标题、作者、单位、摘要、关键词 |
| `outline_pdf` | PDF 自带书签 |

`blocks[].type` 的取值：
- 正文类：`title` `heading` `paragraph` `list_item` `code`；
- 图表公式类：`caption` `table` `table_note` `figure` `equation`；
- 其他：`footnote` `reference`。

`role` 的取值：`authors` `affiliation` `abstract` `keywords` `references_heading` `reference_text` 等。

坐标说明：bbox 为 `[x0, y0, x1, y1]`，单位是 PDF 点，原点在页面显示时的左上角。`page` 是从 1 起的物理页序号。旋转页和纠斜后的 OCR 页，bbox 已经换算回原页坐标。

## 5. 方法
1. **抽取**：PyMuPDF `rawdict` 给出字符级 bbox、基线、字号、字体和上下标标志；矢量图形拆成横线、竖线（表格线）和图形块；图片位置单独记录。连字（ﬁ、ﬂ 等）展开，重复绘制的伪粗体去重。
2. **OCR**（按页判断）：无文字层、乱码率超过 25% 或整页是图片时触发。流程是：渲染到 300 dpi → 灰度和自动对比度 → 用投影方差估计倾斜角（−4°～+4°，0.1° 精度）并纠斜 → tesseract TSV 输出逐词 bbox 和置信度。版面分析在纠斜后的坐标系里做，输出时再把 bbox 换回原页。
3. **行构建**：先按基线聚成水平带。悬空的上下标词组挂回相邻词。行内间隙只在满足两个条件之一时才切开：上下邻行在同一位置留有 ≥0.45 em 的竖向空白（即“空白河道”），或间隙超过 3 em。这样能切开栏缝和表格列，又不会切碎两端对齐的正文。
4. **页面家具**：页眉、页脚靠“去掉数字后的签名”在多页重复出现来识别；页码靠正则；审稿行号靠“边缘位置的递增整数列”识别，并在全文档复用；侧边水印靠旋转文字识别。印刷页码与物理页序不一致时会告警。
5. **栏框**：统计正文行的左右边界得到栏框。页内样本不够时，用全文档统计出的栏框补上。
6. **题注、表格、图、公式**：
   - **题注**：正则（Figure、Fig.、Table、TABLE II、图、表、算法等），排除“as shown in Figure 3”这类正文引用。
   - **表格位置**：先对全文档投票，判断表格位于题注上方还是下方。从题注出发生长表格区域：先用同宽横线（三线表、全框线）确定边界；没有横线时按多片段行生长，遇到正文行或其他题注就停止。
   - **表格网格**：列分隔取“几乎所有正文行都留空的 x 区间”，再并入竖线。被多层表头里的横跨单元格挡住的分隔，用“表头在此处断开”来确认。生成跨列单元格、折行合并、表头行，并删掉空列。另外，无题注的整框线表会单独识别。
   - **图**：图片和矢量图形聚成区域；题注吸附对应区域，侧并排和上下堆叠的子图都合并。图内标签的吸收不会越界吞掉正文。
   - **公式**：行要居中或缩进，且满足数学字体、数学符号、上下标之一；带 `(n)` 编号的行（编号可在行尾或单独一行）同样识别。同一栏内的多行合并，分式和上下限碎片吸入。
7. **成块与阅读顺序**：行合并成块，依据行距、字号、对齐、标题样式和列表符号。第 1 页前置区按“同排结构”保护作者网格。在跨栏元素处切水平带，带内按 Breuel 的两条规则拓扑排序：x 重叠时上者在前；左者在前，除非两者之间有横跨元素。脚注放在该页末尾。
8. **段落与续接**：按首行缩进、悬挂缩进、短行加句末标点切分段落。跨栏、跨页续接看三个信号：上一段不以句末标点结束，下一段首行不缩进，下一段以小写开头或上一段以连字符结尾。
9. **结构化**：
   - 标题、作者、单位、摘要和关键词；无“Abstract”标题时，按版式推断摘要段。
   - 章节：用编号深度、样式签名、PDF 书签确定层级；IEEE 字母小节归到罗马编号章之下。
   - 参考文献：按 `[n]`、`n.`、悬挂缩进切分条目，并抽取 DOI、arXiv 号、年份。无“References”标题时，按条目密度推断参考文献区。
10. **核验（`verify`）**：遍历 result.json 中带 `quote`（或 `evidence_text`、`原文` 等）的对象，按“给定块 → 给定页 → 全文”的顺序查找。规范化处理包括：Unicode NFKC、连字、各类破折号与引号、断词连字符、空格和中文间距。命中后，块内取最短命中行，表格取行或单元格，得到 `quote_bbox`。对模糊匹配给出相似度；不一致的页码写入 `page_found`。合同字段缺失或引文找不到时，把 `success` 降为 `partial` 并写明原因。

## 6. 适用范围与限制
- **适用**：born-digital 科研论文，包括 LaTeX（IEEE、ACM、CVPR、ACL、NeurIPS、revtex、Elsevier 等）、Word 或出版社排版的单栏、双栏、三栏论文。也适用于中英文混排、扫描论文、页面图片，以及带审稿行号的稿件。
- **限制**：
  - **公式**：只识别为结构元素，给出编号、文本、上下标标记和裁剪图；不还原成完整 LaTeX。分式、矩阵、多行对齐的线性文本是近似结果（会标 `layout_2d=true`）。缺 ToUnicode 映射的字形会显示为 `�`，并给出告警。
  - **表格**：无线、无规则对齐的表格，以及纵向居中跨 3 行以上的多行单元格，可能需要人工复核（看 `confidence`、`notes` 和 `crops/`）。
  - **OCR 页**：文字可靠；表格和公式结构是近似结果，并有告警。手写体、极低分辨率页的识别效果有限。
  - **图**：只给区域和图内文字，不理解图的语义。
  - **后端差异**：只有 pdftotext 或 pypdf 可用时没有字体信息，标题和样式识别会变弱；pypdf 后端没有坐标（`bbox=null`，状态为 partial）。
- **不会做的事**：不联网，不补造数据，不猜读不出的字。读不出、读不准的内容会写成 warnings、`low_conf_words` 或 `undetermined`，由使用者决定是否人工接管。

## 7. 最小可复现示例
下面的输出均为**示例**，来自开发环境运行的合成样本，**不是**正式评测案例的结果。

```bash
# (1) 自测：生成“内容流顺序被打乱”的合成双栏样本，与常见提取方式对比（需要 PyMuPDF；有 tesseract 时附带 OCR 往返测试）
python3 parse_pdf.py selftest -o demo
```
示例输出（节选，demo/selftest_report.json）：
```text
parse_pdf.py                 paragraphs_intact 6/6  order_lcs_recall 1.0    header_leaks 0  table_cells_exact 16/16  equation_numbers ["1"]  footnotes 1
pymupdf get_text()           paragraphs_intact 0/6  order_lcs_recall 0.303  header_leaks 2
pymupdf get_text(sort=True)  paragraphs_intact 1/6  order_lcs_recall 0.769  header_leaks 2
pdftotext (default)          paragraphs_intact 5/6  order_lcs_recall 0.769  header_leaks 2
pdfplumber extract_text()    paragraphs_intact 1/6  order_lcs_recall 0.769  header_leaks 2
ocr_roundtrip                mean_conf 95.9  deskew(+1.30°)  word_order_recall 1.0
```

```bash
# (2) 用该样本走一遍评测流程（路径换成本地目录）
mkdir -p demo/input && cp demo/synthetic_two_column.pdf demo/input/paper.pdf
cat > demo/input/case.json <<'EOF'
{"case_id": "demo-001", "materials": ["paper.pdf"],
 "questions": ["What Order score does Ours obtain in Table 1?", "Which GPU was used?"],
 "output_contract": {"answers": "list of {question, answer, evidence:[{page, quote}]}", "status": "string"}}
EOF
python3 parse_pdf.py case --case demo/input/case.json --input-dir demo/input --out demo/output --work demo/work
python3 parse_pdf.py search "Ours" --doc demo/output/parsed/paper --type table -k 2
python3 parse_pdf.py show   --doc demo/output/parsed/paper --table 1
```
示例输出（节选）：
```text
[case] case_id = 'demo-001'
[case] output_contract fields = ['answers', 'status']
[case] wrote demo/output/result.json (status=partial; pending fields: ['answers'])
T1:r2 | p2 | table_row | bbox=[317.0, 161.0, 497.5, 170.0] | score=6.7
    «ours» | 0.99 | 0.95 | 1.9
| Method | Order | Cells | Time (s) |
| Baseline | 0.42 | 0.10 | 1.2 |
| Ours | 0.99 | 0.95 | 1.9 |
```
接下来，Agent 把答案写进 `demo/output/result.json`（例：`{"answer": "0.99", "evidence": [{"page": 2, "block_id": "p2:b2", "quote": "Ours | 0.99 | 0.95 | 1.9"}]}`；第二题写 `"not_reported"`，并在 `uncertainty` 说明检索过程），然后核验：
```bash
python3 parse_pdf.py verify --result demo/output/result.json --doc demo/output/parsed/paper --case demo/input/case.json
```
示例输出：
```text
证据核验：1 条，通过 1，未找到 0，页码不符 0，补全定位 0
  高亮预览: evidence_previews/paper_p2.png
# 该证据被补充为：{"verified": true, "match": "exact", "bbox": [315.0,130.0,540.0,188.0], "quote_bbox": [317.0,161.0,497.5,170.0]}
```

## 8. 自查方法
- `python3 parse_pdf.py selftest`：检查阅读顺序、页眉剔除、表格单元格、公式编号、脚注、OCR 往返是否正常。
- 看 `summary.txt` 中的 `LAYOUT`（每页栏数）、`COUNTS`、`WARNINGS`。题注没匹配到区域、OCR 置信度低、页码错乱、阶段出错，都会出现在这里。
- 对照 `crops/` 中表、图、公式的裁剪图，以及 `evidence_previews/` 中的高亮图。
- 测降级：`PDF_SKILL_BACKEND=pdfplumber|pdftotext|pypdf` 强制指定后端，或用 `PDF_SKILL_NO_PYMUPDF=1` 禁用 PyMuPDF，看降级后的表现。
- 环境变量：

  | 变量 | 作用 |
  |---|---|
  | `PDF_SKILL_OUT` | 输出目录 |
  | `PDF_SKILL_WORK` | 临时目录 |
  | `PDF_SKILL_BACKEND` | 强制后端 |
  | `PDF_SKILL_NO_PYMUPDF` | 禁用 PyMuPDF |

## 9. 维护信息
- 版本为 parse_pdf.py 1.0.1（`python3 parse_pdf.py --version`）。输出 schema 为 `sci-pdf-parse/1.0`。
- 1.0.1 在无表线的候选区域中保留与独立正文栏对齐的短句，避免跨栏题注吸收后续正文。Poppler 后端使用 UTF-8 读取词框、传递加密件密码，并对空文本页启用自动 OCR。
- 单文件实现，Skill 资源只有 4 个 UTF-8 文本文件，符合“≤50 个文件、单文件 ≤500 KB”的约束。
- 开发自测用过的样本见 SUBMISSION.md：8 篇公开 arXiv 论文，3 个可复现的 LaTeX 合成基准，以及降质扫描件、加密件、行号稿、中文稿等。
- 想扩展版式规则，可以从 `PDFParser.analyse_page`（逐页流水线）和 `Assembler.classify`（文档级分类）入手。改完后建议依次跑 `selftest`、`parse` 和 `verify`。
