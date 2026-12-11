---
name: weekly-skill
description: 科研论文 PDF 解析与证据定位 Skill（回答问题，也给出依据）。把 PDF（双栏/多栏、扫描件、加密件、中英文）解析成带页码与 bbox 的结构化结果，覆盖以下内容：正确阅读顺序与跨栏跨页续接、章节层级、表格单元格（合并单元格/多层表头）、公式编号与上下标、图表题注、脚注和参考文献；同时剔除页眉页脚与审稿行号。提供 search/show 检索取证和 verify 引文回查。适用于 /input/case.json 的科研阅读任务（解析、问答、提取、翻译、核验、知识结构化），并生成含 case_id 与全部 output_contract 字段的 /app/output/result.json。Use for scientific PDF parsing, multi-column reading order, tables, equations, OCR, QA with page-level evidence.
---

# 科研 PDF 解析 + 证据定位（weekly-skill）

## 何时使用
- 任务材料是论文 PDF 或页面图片，需要做以下任一件事：按原文回答问题并给出处，抽取字段、表格或公式，输出结构化全文，翻译，核验某个说法，构建知识结构。
- 特别适合的版式：双栏或多栏论文，带页眉页脚、行号的稿件，复杂表格（跨行跨列、多层表头），以及无文字层的扫描件。

## 工具位置
```bash
SKILL_DIR=/skills/weekly-skill
[ -f "$SKILL_DIR/parse_pdf.py" ] || SKILL_DIR=$(dirname "$(find / -name parse_pdf.py -path '*skill*' 2>/dev/null | head -1)")
P="python3 $SKILL_DIR/parse_pdf.py"
```
运行只需要 Python 3。后端优先用 PyMuPDF，缺失时依次退到 pdfplumber、pdftotext、pypdf；OCR 用 tesseract。不需要联网。

## 标准流程（请求越少越好）
1. **一条命令完成“读案例、解析、写骨架”**
   ```bash
   $P case      # 默认读 /input/case.json 与 task.md；输出写到 /app/output，临时文件放 /app/work
   ```
   它会打印以下内容：
   - `case_id`、task.md 全文和 `output_contract` 的字段；
   - 找到的 PDF 列表；
   - 每个 PDF 的摘要（标题、作者、摘要、章节目录、表/图/公式清单、警告）。

   同时它会**立即**写好 `/app/output/result.json` 骨架，内容包括：`case_id`、全部合同字段（值为 null）、`status=partial`、`sources`、`uncertainty`、`change_log`。这样即使后面超时，也留下了诚实的部分结果。
2. **核对原始要求**：如果 case 输出被截断，执行 `cat /input/case.json`。字段名、类型和格式一律以 `output_contract` 与 task.md 为准。
3. **精准取证**：除非全文很短，否则不要通读。
   ```bash
   $P search "原文关键词或短语" [-k 8] [--type paragraph|table|caption|equation|heading|reference|footnote] [--page N]
   $P show --block p7:b5        # 块全文 + bbox + 行级 bbox + 所属章节
   $P show --section 3.2        # 整节内容（可填编号或标题片段）
   $P show --table 2 --cells    # 表格 Markdown + 逐单元格（行、列、跨行跨列、bbox）
   $P show --equation 3         # 也可用 --figure 4 / --refs / --outline / --footnotes / --page 5
   ```
   解析结果放在 `/app/output/parsed/<文件名>/`，各文件用途如下：
   - `document.md`：按阅读顺序排好的全文，每段前带 `[p页:b块]` 锚点；
   - `document.json`：全量结构；`structure.json`：精简结构，可直接映射到合同字段；
   - `tables/T*.md|csv|html`：表格；
   - `crops/*.png`：表、图、公式的裁剪图。
4. **写结果**到 `/app/output/result.json`（格式见下节），每个关键结论都要附证据。尽早写，再逐步完善。
5. **核验**：
   ```bash
   $P verify    # 回查每条 quote 是否真在原文里；补全 page/block_id/bbox/quote_bbox；生成 evidence_previews/*.png
   ```
   - 引文“未找到”：用 search 找到真实原文改正，或者删掉这条证据并在 `uncertainty` 里说明。**不能保留找不到的引文**。
   - “页码不符”：按 `page_found` 改正页码。
   - 改完后再跑一次 verify。
6. 最后确认 `status` 和 `status_reason` 与实际情况一致。

## result.json 写法
- 保留 `case_id` 和 output_contract 里的**每个字段名**（大小写一致），类型照合同。`sources`、`uncertainty`、`change_log`、`evidence_check` 由工具维护，保留即可，可以追加内容。
- 证据对象：合同规定了格式就照合同，并尽量带上 page 和 quote；合同没规定时用下面这个：
  ```json
  {"page": 7, "block_id": "p7:b5", "quote": "This leads to 3.57% top-5 error on the test set (Table 5).",
   "bbox": [50.1, 261.0, 286.4, 378.5], "section": "4.1 ImageNet Classification"}
  ```
  - `page` 指**物理页序号（从 1 起）**；印刷页码另见 `page_label`。bbox 单位是 PDF 点，原点在页面左上角。
  - `quote` 必须逐字摘自 search/show 的输出，长度不超过 200 字。
  - 引用表格时写成 `"Table 2, row ResNet-34, col top-1 err.: 25.03"`，并附表格块的 block_id 或单元格 bbox。
- 答不出时给明确的值，**不要猜**：
  - **原文未报告**：写 `"not_reported"`（合同另有写法就照合同），并在 `uncertainty` 写明检索了哪些关键词和章节。
  - **无法判断**：适用于 OCR 低置信、图片表格看不清、公式字形缺失等情况。写 `"undetermined"`，附原因和可人工接管的位置（页码、bbox、crops 图）。
  - **材料冲突**：例如正文和表格的数值不一致。两处证据都给出，并标注 `"conflict"`。
- `status` 取值：
  - `success`：全部字段都有已核验的证据；
  - `partial`：有缺失或不确定；
  - `failed`：读不了 PDF；
  - `refused`：任务越界。
  
  `status_reason` 用一句话说明原因和需要人工接管的位置。

## 按任务类型
- **问答 / 核验**：先用原文用词搜索（英文论文用英文关键词，数值直接搜），再用 show 看上下文。核验时给出“支持 / 矛盾 / 未提及”的结论和证据。
- **结构化解析 / 抽取**：读 `structure.json`。它包含 title、authors、affiliations、abstract、keywords、sections（编号、层级、页码）、figures、tables、equations、references（DOI/arXiv/年份）、footnotes、furniture_removed，按合同字段映射，并保留 page、bbox、block_id。
- **表格**：`show --table N --cells` 给出行列和跨行跨列信息，多层表头写成“上层 / 下层”。如果 `confidence < 0.6`，或 notes 里有提示，先看 `crops/table_*.png` 核对再写。
- **公式**：每个公式有 `number`、`text`（纯文本）、`text_marked`（`^{上标}`、`_{下标}`）和 `crop` 图。`layout_2d=true`（分式、求和上下限）时文本只是近似，引用时要注明并附 crop。
- **翻译**：逐块翻译，保留 block_id 对照。页眉页脚已剔除，不要翻译。
- **扫描件**：会自动 OCR，此时页面的 `text_source` 为 `"ocr"`，块上带 `ocr_conf` 和 `low_conf_words`。低置信的词不要擅自更正，标记为不确定。中文扫描件用 `$P case --lang chi_sim+eng` 重跑。

## 异常处理
| 情况 | 工具的处理 | 你要做的 |
|---|---|---|
| 加密 PDF，需要密码 | `status=failed`，并写明原因 | case 里给了密码就用 `$P case --password XXX` 重跑；没给就 `status=failed` 并说明 |
| 无文字层、乱码、整页是图片 | 自动 OCR（含纠斜），记录置信度 | 关键数字对照 crops 或原页核对；置信度低就写 `undetermined` |
| 表格是图片 | 标 `image_table=true`，尝试 OCR | 注明数值来自 OCR，附 bbox |
| 页码错乱 | 在 warnings 里给出 `page_number_disorder` | 一律用物理页 `page`，可以附 `page_label` |
| 案例含多个 PDF | 分别解析到 `parsed/<名>/` | 在证据里加 `"file"` 字段 |
| 部分页解析出错 | `status=partial`，附原因和出错页 | 在 `status_reason` 写明，并给出可人工接管的页码 |
| 时间紧 | OCR 默认最多 300 秒；可用 `--pages 1-5` 只解析部分页 | 先交部分结果，`status=partial` |

## 规则
- 只用实际文件内容。不要根据题目标签、常识或记忆补造数据，不要编造页码或引文。
- 每个关键结论都要能指回“页码 + 块（+ bbox）”。verify 没通过的证据，要么改对，要么删掉。
- 预算是 64 次请求、900 秒：
  - `case` 只跑一次，耗时约 1–5 秒，扫描件约每页 3 秒；
  - 之后用 search 和 show 精准取证，尽早写 result.json；
  - 最后跑 verify。
