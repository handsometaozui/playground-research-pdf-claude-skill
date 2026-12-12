#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
parse_pdf.py -- 科研 PDF 结构化解析器（weekly-skill / sci-pdf-parse）

把一份科研论文 PDF 解析成「每一块都能指回原文」的结构化结果：

  * 多栏阅读顺序：按几何关系做拓扑排序（Breuel 规则），不依赖 PDF 内容流顺序；
    跨栏、跨页段落续接；图内文字（坐标轴、图例）不混入正文。
  * 页眉 / 页脚 / 页码 / 审稿行号 / 侧边水印 识别后剔除，单独记录在 furniture。
  * 标题、作者、单位、摘要、关键词；章节层级（编号 + 字号字重 + PDF 书签校正）。
  * 图题注、表题注、图区域；表格结构（行/列、跨列、多层表头、跨页续表、单元格 bbox）。
  * 行间公式与公式编号，上下标标记（^{} / _{}），希腊字母与数学符号原样保留。
  * 脚注、参考文献条目（编号、DOI、arXiv、年份）。
  * 无文字层 / 乱码页自动 OCR（tesseract），逐词置信度，低置信词单列，不猜补。
  * 每个块：页码（物理页，从 1 起）+ 印刷页码标签 + bbox（PDF 点，左上角原点）。

子命令
  parse    PDF [-o DIR]            解析单个 PDF（或页面图片）
  case     [--case /input/case.json]  按 Harbor 合同：找输入 PDF、解析、写 result.json 骨架
  search   QUERY                  在已解析文档中检索证据（返回块 ID / 页码 / bbox / 片段）
  show     --block/--page/--section/--table/--figure/--equation/--refs/--outline
  verify   [--result result.json]  回查 result.json 里每条引文是否真在原文中，补全定位
  selftest [-o DIR]               生成合成双栏样本，跑解析与基线对比（可复现示例）

依赖：Python >= 3.8。推荐 PyMuPDF（pymupdf / fitz）；可退化到 pdfplumber、
poppler 的 pdftotext、pypdf。OCR 需要 tesseract 命令 + Pillow（numpy 可选，用于纠斜）。
"""
from __future__ import annotations

import argparse
import bisect
import collections
import datetime as _dt
import difflib
import glob
import hashlib
import heapq
import html as _html
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unicodedata
import warnings

warnings.filterwarnings("ignore")

VERSION = "1.0.1"
SCHEMA = "sci-pdf-parse/1.0"
COORDS = ("bbox = [x0, y0, x1, y1] in PDF points (1/72 inch), origin = top-left corner of the "
          "page as displayed; page = 1-based physical page index; page_label = printed label if any")

# ---------------------------------------------------------------------------
# lazy imports
# ---------------------------------------------------------------------------
_FZ = None


def get_fitz():
    """Return the PyMuPDF module (pymupdf or legacy fitz) or None.
    Set PDF_SKILL_NO_PYMUPDF=1 to force the fallback backends (for testing)."""
    global _FZ
    if os.environ.get("PDF_SKILL_NO_PYMUPDF") == "1":
        return None
    if _FZ is None:
        mod = False
        try:
            import pymupdf as mod  # type: ignore
        except Exception:
            try:
                import fitz as mod  # type: ignore
                if not hasattr(mod, "open"):
                    mod = False
            except Exception:
                mod = False
        if mod:
            try:
                mod.TOOLS.set_small_glyph_heights(True)
            except Exception:
                pass
            try:
                mod.TOOLS.mupdf_display_errors(False)
            except Exception:
                pass
        _FZ = mod
    return _FZ or None


def have_module(name):
    try:
        __import__(name)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def now_iso():
    return _dt.datetime.now(_dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def r1(v):
    return round(float(v), 1)


def rbox(b):
    if not b:
        return None
    return [r1(b[0]), r1(b[1]), r1(b[2]), r1(b[3])]


def ov1(a0, a1, b0, b1):
    return max(0.0, min(a1, b1) - max(a0, b0))


def union(boxes):
    boxes = [b for b in boxes if b]
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def area(b):
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def inter_area(a, b):
    return ov1(a[0], a[2], b[0], b[2]) * ov1(a[1], a[3], b[1], b[3])


def expand(b, d):
    return (b[0] - d, b[1] - d, b[2] + d, b[3] + d)


def contains(outer, inner, tol=1.0):
    return (inner[0] >= outer[0] - tol and inner[1] >= outer[1] - tol and
            inner[2] <= outer[2] + tol and inner[3] <= outer[3] + tol)


def center_in(outer, inner, tol=0.0):
    cx, cy = (inner[0] + inner[2]) / 2, (inner[1] + inner[3]) / 2
    return outer[0] - tol <= cx <= outer[2] + tol and outer[1] - tol <= cy <= outer[3] + tol


def wmedian(pairs):
    pairs = sorted((v, w) for v, w in pairs if w > 0)
    if not pairs:
        return 0.0
    tot = sum(w for _, w in pairs)
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= tot / 2.0:
            return v
    return pairs[-1][0]


def clip_text(s, n):
    s = s or ""
    return s if len(s) <= n else s[: max(0, n - 1)] + "…"


LIG = {"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl",
       "\ufb05": "st", "\ufb06": "st"}
ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"), None)


def clean_text(s):
    if not s:
        return s or ""
    for k, v in LIG.items():
        if k in s:
            s = s.replace(k, v)
    return s.replace("\u00a0", " ").translate(ZERO_WIDTH)


def is_cjk(ch):
    if not ch:
        return False
    o = ord(ch[0])
    return (0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF or 0x3000 <= o <= 0x303F or
            0xFF00 <= o <= 0xFFEF or 0x3040 <= o <= 0x30FF or 0xAC00 <= o <= 0xD7AF or
            0x20000 <= o <= 0x2A6DF or 0xF900 <= o <= 0xFAFF)


MATH_CHARS = set("=<>+±∓×÷·∑∏∐∫∬∭∮√∞≈≠≡≤≥≪≫∈∉∋⊂⊃⊆⊇∪∩∧∨¬∀∃∄∂∇∆→←↔⇒⇐⇔↦⊕⊗⊙⊥∥∠∝∼≃≅⟨⟩‖^_′″∗⋅∘")


def is_mathish(ch):
    o = ord(ch)
    return (ch in MATH_CHARS or 0x0391 <= o <= 0x03C9 or 0x2200 <= o <= 0x22FF or
            0x27C0 <= o <= 0x27EF or 0x2980 <= o <= 0x2AFF or 0x1D400 <= o <= 0x1D7FF or
            0x2190 <= o <= 0x21FF or 0x03D0 <= o <= 0x03F6)


def bad_char(ch):
    o = ord(ch)
    if ch == "\ufffd" or 0xE000 <= o <= 0xF8FF or 0xF0000 <= o:
        return True
    return unicodedata.category(ch) in ("Cc", "Cs") and ch not in "\t\n\r"


BOLD_KEYS = ("bold", "black", "heavy", "semibold", "demi", "medi", "cmbx", "cmb10", "cmb12",
             "cmb9", "cmb8", "-bd", ",bd", "bdit", "sfbx", "lmroman10-bold")
ITALIC_KEYS = ("italic", "ital", "oblique", "cmti", "cmsl", "slant", "sfti")
MONO_KEYS = ("mono", "courier", "cmtt", "consol", "menlo", "inconsolata", "sftt", "txtt", "lmtt",
             "typewriter", "sourcecode", "source code", "firacode", "fira code")
MATH_KEYS = ("cmmi", "cmsy", "cmex", "cmbsy", "msam", "msbm", "math", "symbol", "mtmi", "mtsy",
             "mtex", "txmi", "txsy", "txex", "pxmi", "pxsy", "eufm", "eusm", "rsfs", "euclid",
             "mtextra", "mt extra", "asana", "xits", "ntxmi", "ntxsy", "rtxmi", "zplm", "esint",
             "wasy", "stixmath", "stixsize", "stixint", "stixvar", "stixnonuni", "cambria math",
             "cambriamath", "lmmath", "mathpi", "mathematicalpi")


def classify_font(fontname, flags=0):
    f = (fontname or "").lower()
    if "+" in f:
        f = f.split("+", 1)[1]
    bold = bool(flags & 16) or any(k in f for k in BOLD_KEYS)
    italic = bool(flags & 2) or any(k in f for k in ITALIC_KEYS)
    mono = bool(flags & 8) or any(k in f for k in MONO_KEYS)
    mathf = any(k in f for k in MATH_KEYS)
    return bold, italic, mono, mathf


# ---------------------------------------------------------------------------
# regexes for structure
# ---------------------------------------------------------------------------
RE_CAPTION = re.compile(
    r"^\s*(?P<kind>(?:Supplementary|Supp\.?|Extended\s+Data|Appendix)\s+(?:Figure|Fig\.?|Table|Tab\.?)"
    r"|Figure|FIGURE|Fig\.|FIG\.|Fig|FIG|Table|TABLE|Tab\.|Algorithm|ALGORITHM|Listing|LISTING"
    r"|Scheme|Chart|Plate|图|表|算法)\s*"
    r"(?P<num>(?:[A-Z]\.?)?\d{1,3}(?:[.\-–]\d{1,3})?[a-z]?|[IVXLC]{1,6}|[A-Z])(?![\w])\s*(?P<rest>.*)$",
    re.S)
CAPTION_KIND = {"figure": "Figure", "fig.": "Figure", "fig": "Figure", "图": "Figure",
                "table": "Table", "tab.": "Table", "表": "Table", "algorithm": "Algorithm",
                "算法": "Algorithm", "listing": "Listing", "scheme": "Scheme", "chart": "Chart",
                "plate": "Plate"}

RE_SEC = re.compile(
    r"^(?P<num>(?:\d{1,2}(?:\.\d{1,2}){0,4})\.?"
    r"|(?:[IVXLC]{1,6})\."
    r"|(?:[A-Z](?:\.\d{1,2}){1,4})\.?"
    r"|(?:[A-Z])\."
    r"|(?:Appendix|APPENDIX|Annex)\s+[A-Z0-9]{1,3}[.:]?"
    r"|第[一二三四五六七八九十百零〇\d]{1,4}[章节部篇]"
    r"|[一二三四五六七八九十]{1,3}[、.．]"
    r"|[（(][一二三四五六七八九十\d]{1,3}[)）])"
    r"\s*(?P<title>\S.*)$")
RE_APPX_LETTER = re.compile(r"^(?P<num>[A-Z])\s+(?P<title>[A-Z][A-Za-z].*)$")
KNOWN_HEADINGS = {
    "abstract", "introduction", "related work", "related works", "background", "preliminaries",
    "method", "methods", "methodology", "approach", "materials and methods", "methods and materials",
    "experiments", "experiment", "experimental setup", "experimental results", "experimental",
    "results", "results and discussion", "discussion", "evaluation", "analysis", "conclusion",
    "conclusions", "conclusion and future work", "conclusions and future work", "limitations",
    "future work", "acknowledgments", "acknowledgements", "acknowledgment", "acknowledgement",
    "references", "bibliography", "literature cited", "references and notes", "appendix",
    "appendices", "supplementary material", "supplementary materials", "supplementary information",
    "broader impact", "broader impacts", "ethics statement", "reproducibility statement",
    "author contributions", "data availability", "code availability", "competing interests",
    "funding", "declarations", "summary", "overview", "notation", "online methods",
    "摘要", "引言", "绪论", "前言", "相关工作", "方法", "实验", "结果", "讨论", "结论", "致谢",
    "参考文献", "附录", "结果与讨论", "材料与方法", "总结", "展望", "结论与展望"}
RE_REFS = re.compile(r"^(?:\d{1,2}\.?\s*|[IVX]{1,4}\.\s*)?(references|bibliography|literature cited|"
                     r"references and notes|works cited|参考文献|参 考 文 献)\s*:?$", re.I)
RE_ABSTRACT = re.compile(r"^\s*(abstract|summary|摘\s*要)\s*[—–\-:.：]?\s*", re.I)
RE_KEYWORDS = re.compile(r"^\s*(keywords?|key\s+words|index\s+terms|ccs\s+concepts|关键词|关键字)\s*[—–\-:.：]?",
                         re.I)
RE_PAGENUM = re.compile(r"^(?:[-–—]\s*)?(?:page\s*)?(?:\d{1,4}|[ivxlcdm]{1,7})(?:\s*(?:/|of)\s*\d{1,4})?"
                        r"(?:\s*[-–—])?$", re.I)
RE_EQNUM = re.compile(r"^\(\s*(?:[A-Z]{1,3}[.\-]?)?\d{1,3}(?:[.\-]\d{1,3})?[a-z]?\s*\)$|^\(\s*[ivx]{1,5}\s*\)$")
RE_BULLET = re.compile(r"^(?:[•◦▪▫●○■□►▸‣⁃–—\-*·]\s+|\(?[a-z]\)\s+|\(?[ivx]{1,4}\)\s+|\(\d{1,2}\)\s+|\d{1,2}\)\s+)")
RE_DOI = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>]+)", re.I)
RE_ARXIV = re.compile(r"arXiv[:\s]*(\d{4}\.\d{4,5}(?:v\d+)?)", re.I)
RE_YEAR = re.compile(r"\b(19[5-9]\d|20[0-4]\d)[a-z]?\b")
RE_REF_NUM = re.compile(r"^\s*(\[\d{1,4}\]|\d{1,3}\.(?=\s)|\(\d{1,3}\))\s*")
RE_INSTITUTION = re.compile(
    r"(universit|institut|college|school|department|dept\.|faculty|laborator|\blab\b|academy|"
    r"cent(er|re)|hospital|corporation|\binc\.|ltd|gmbh|research|@|大学|学院|研究所|研究院|实验室|医院|公司|中心)",
    re.I)
TERMINAL_CHARS = ".!?。！？:："
COMPOUND_PREFIX = {"high", "low", "mid", "multi", "self", "well", "cross", "long", "short", "large", "small", "fine",
                   "coarse", "end", "real", "two", "three", "one", "single", "double", "zero", "few", "semi", "top",
                   "bottom", "left", "right", "state", "data", "task", "time", "open", "closed", "first", "second",
                   "third", "full", "half", "non", "post", "pre", "fast", "slow", "hand", "hard", "soft", "deep",
                   "wide", "max", "min", "word", "sentence", "token", "image", "pixel", "patch", "layer", "model",
                   "class", "label", "domain", "graph", "node", "edge", "user", "item"}


def ends_sentence(text):
    t = (text or "").rstrip()
    t = re.sub(r"[\"'”’)\]]+$", "", t)
    t = re.sub(r"\[\d+(?:[,–\-]\s*\d+)*\]$", "", t).rstrip()
    return bool(t) and t[-1] in TERMINAL_CHARS


def starts_lower(text):
    t = (text or "").lstrip()
    return bool(t) and (t[0].islower() or t[0] in ",;)]")


# ---------------------------------------------------------------------------
# core containers
# ---------------------------------------------------------------------------
class Word:
    __slots__ = ("text", "x0", "y0", "x1", "y1", "size", "font", "bold", "italic", "mono",
                 "mathf", "base", "lid", "segs", "conf", "rot")

    def __init__(self, text, x0, y0, x1, y1, size, font="", bold=False, italic=False, mono=False,
                 mathf=False, base=None, lid=None, segs=None, conf=None, rot=0):
        self.text = text
        self.x0, self.y0, self.x1, self.y1 = float(x0), float(y0), float(x1), float(y1)
        self.size = max(1.0, float(size or (y1 - y0) or 1.0))
        self.font = font or ""
        self.bold, self.italic, self.mono, self.mathf = bold, italic, mono, mathf
        self.base = float(base) if base is not None else self.y1 - 0.22 * (self.y1 - self.y0)
        self.lid = lid
        self.segs = segs
        self.conf = conf
        self.rot = rot

    def bbox(self):
        return (self.x0, self.y0, self.x1, self.y1)

    def marked(self):
        if not self.segs:
            return self.text
        out = []
        for t, s in self.segs:
            out.append(t if not s else ("^{%s}" % t if s == "^" else "_{%s}" % t))
        return "".join(out)

    def script_only(self):
        return bool(self.segs) and all(s for _, s in self.segs)


def join_words(ws, marked=False):
    out = []
    prev = None
    for w in ws:
        t = w.marked() if marked else w.text
        if prev is not None:
            a, b = prev.text[-1:], w.text[:1]
            if not (is_cjk(a) and is_cjk(b)):
                out.append(" ")
        out.append(t)
        prev = w
    return "".join(out)


class Line:
    __slots__ = ("words", "x0", "y0", "x1", "y1", "size", "base", "text", "bold", "italic", "mono",
                 "mathr", "kind", "used", "meta")

    def __init__(self, words):
        self.words = sorted(words, key=lambda w: w.x0)
        self.kind = None
        self.used = False
        self.meta = {}
        self.recompute()

    def recompute(self):
        ws = self.words
        self.x0 = min(w.x0 for w in ws)
        self.y0 = min(w.y0 for w in ws)
        self.x1 = max(w.x1 for w in ws)
        self.y1 = max(w.y1 for w in ws)
        main = [w for w in ws if not w.script_only()] or ws
        self.size = wmedian([(w.size, len(w.text)) for w in main]) or main[0].size
        self.base = wmedian([(w.base, len(w.text)) for w in main]) or main[0].base
        self.text = join_words(ws)
        n = float(sum(len(w.text) for w in ws)) or 1.0
        self.bold = sum(len(w.text) for w in ws if w.bold) / n
        self.italic = sum(len(w.text) for w in ws if w.italic) / n
        self.mono = sum(len(w.text) for w in ws if w.mono) / n
        self.mathr = sum(len(w.text) for w in ws if w.mathf) / n

    def bbox(self):
        return (self.x0, self.y0, self.x1, self.y1)

    @property
    def w(self):
        return self.x1 - self.x0

    def marked(self):
        return join_words(self.words, marked=True)

    def conf(self):
        cs = [w.conf for w in self.words if w.conf is not None]
        return (sum(cs) / len(cs)) if cs else None


class Unit:
    """A layout unit on a page: text block, table, figure, equation, caption."""
    __slots__ = ("lines", "x0", "y0", "x1", "y1", "type", "meta", "paras")

    def __init__(self, lines=None, typ="text", box=None, meta=None):
        self.lines = list(lines or [])
        self.type = typ
        self.meta = dict(meta or {})
        self.paras = None
        if box is not None:
            self.x0, self.y0, self.x1, self.y1 = box
        else:
            self.refresh()

    def refresh(self):
        if self.lines:
            b = union([l.bbox() for l in self.lines])
            self.x0, self.y0, self.x1, self.y1 = b

    def bbox(self):
        return (self.x0, self.y0, self.x1, self.y1)

    @property
    def size(self):
        if not self.lines:
            return 0.0
        return wmedian([(l.size, len(l.text)) for l in self.lines])


class PageData:
    def __init__(self, pno, width, height):
        self.pno = pno
        self.width = float(width)
        self.height = float(height)
        self.words = []
        self.rot_words = []
        self.images = []
        self.hrules = []
        self.vrules = []
        self.gboxes = []
        self.label = ""
        self.rotation = 0
        self.source = "text_layer"
        self.ocr = None
        self.garbled = 0.0
        self.nchars = 0
        self.warnings = []
        self.xf = None
        self.lines = []
        self.units = []
        self.frames = []
        self.tables = []
        self.figures = []
        self.furniture = []
        self.bbox_ok = True
        self.printed = None
        self.columns = 1


# ---------------------------------------------------------------------------
# backend: PyMuPDF
# ---------------------------------------------------------------------------
def mupdf_words(page, pd, fz):
    flags = getattr(fz, "TEXT_PRESERVE_WHITESPACE", 2) | getattr(fz, "TEXT_MEDIABOX_CLIP", 64)
    try:
        rd = page.get_text("rawdict", flags=flags)
    except Exception:
        rd = page.get_text("rawdict")
    lid = 0
    nchars = nbad = 0
    for b in rd.get("blocks", []):
        if b.get("type", 0) != 0:
            continue
        for l in b.get("lines", []):
            lid += 1
            d = l.get("dir", (1.0, 0.0))
            dx, dy = float(d[0]), float(d[1])
            horiz = dx > 0.98 and abs(dy) < 0.05
            rot = 0 if horiz else int(round(math.degrees(math.atan2(-dy, dx)) % 360))
            spans = [s for s in l.get("spans", []) if s.get("chars")]
            if not spans:
                continue
            cnt = collections.Counter()
            for s in spans:
                k = sum(1 for ch in s["chars"] if not ch["c"].isspace())
                if k:
                    cnt[round(float(s["size"]), 1)] += k
            if not cnt:
                continue
            main_size = max(cnt.items(), key=lambda kv: (kv[1], kv[0]))[0]
            bases = [ch["origin"][1] for s in spans if s["size"] >= 0.9 * main_size
                     for ch in s["chars"] if not ch["c"].isspace()]
            main_base = statistics.median(bases) if bases else spans[0]["chars"][0]["origin"][1]
            cur = None

            def flush():
                nonlocal cur
                if cur is None:
                    return
                text = "".join(cur["t"])
                if text:
                    segs = []
                    for t, sc in cur["segs"]:
                        if segs and segs[-1][1] == sc:
                            segs[-1][0] += t
                        else:
                            segs.append([t, sc])
                    has_script = any(sc for _, sc in segs)
                    n = len(text)
                    size = cur["sizes"].most_common(1)[0][0]
                    font = cur["fonts"].most_common(1)[0][0]
                    allscript = has_script and all(sc for _, sc in segs)
                    base = statistics.median(cur["bases"]) if (allscript or not horiz) else main_base
                    w = Word(text, cur["x0"], cur["y0"], cur["x1"], cur["y1"], size, font,
                             bold=cur["bold"] * 2 > n, italic=cur["italic"] * 2 > n,
                             mono=cur["mono"] * 2 > n, mathf=cur["math"] * 2 > n, base=base,
                             lid=lid, segs=[tuple(s) for s in segs] if has_script else None, rot=rot)
                    (pd.words if rot == 0 else pd.rot_words).append(w)
                cur = None

            for s in spans:
                size = float(s["size"])
                font = s.get("font", "")
                fl = int(s.get("flags", 0))
                script = ""
                if horiz:
                    oy = s["chars"][0]["origin"][1]
                    if size <= 0.86 * main_size:
                        if (fl & 1) or oy < main_base - 0.15 * main_size:
                            script = "^"
                        elif oy > main_base + 0.08 * main_size:
                            script = "_"
                    elif (fl & 1) and size < 0.97 * main_size:
                        script = "^"
                bold, italic, mono, mathf = classify_font(font, fl)
                for ch in s["chars"]:
                    c = ch["c"]
                    x0, y0, x1, y1 = ch["bbox"]
                    if c.isspace() or c in "\u200b\ufeff\u00ad" and c != "\u00ad":
                        flush()
                        continue
                    nchars += 1
                    if bad_char(c):
                        nbad += 1
                    c = LIG.get(c, c)
                    if cur is not None and horiz:
                        gap = x0 - cur["x1"]
                        if gap > 0.42 * max(size, cur["lastsize"]) or gap < -1.5 * size:
                            flush()
                    if cur is None:
                        cur = {"t": [], "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                               "sizes": collections.Counter(), "fonts": collections.Counter(),
                               "segs": [], "bold": 0, "italic": 0, "mono": 0, "math": 0,
                               "bases": [], "lastsize": size}
                    cur["t"].append(c)
                    cur["segs"].append((c, script))
                    cur["x0"] = min(cur["x0"], x0)
                    cur["y0"] = min(cur["y0"], y0)
                    cur["x1"] = max(cur["x1"], x1)
                    cur["y1"] = max(cur["y1"], y1)
                    k = len(c)
                    cur["sizes"][round(size, 1)] += k
                    cur["fonts"][font] += k
                    cur["bold"] += k * bold
                    cur["italic"] += k * italic
                    cur["mono"] += k * mono
                    cur["math"] += k * mathf
                    cur["bases"].append(ch["origin"][1])
                    cur["lastsize"] = size
            flush()
    pd.nchars = nchars
    pd.garbled = (nbad / nchars) if nchars else 0.0


def mupdf_graphics(page, pd):
    W, H = pd.width, pd.height
    try:
        for info in page.get_image_info():
            bb = info.get("bbox")
            if bb and (bb[2] - bb[0]) > 3 and (bb[3] - bb[1]) > 3:
                b = (max(0, bb[0]), max(0, bb[1]), min(W, bb[2]), min(H, bb[3]))
                if area(b) > 0:
                    pd.images.append(b)
    except Exception:
        pass
    try:
        paths = page.get_cdrawings() if hasattr(page, "get_cdrawings") else page.get_drawings()
    except Exception:
        try:
            paths = page.get_drawings()
        except Exception:
            paths = []
    if len(paths) > 40000:
        pd.warnings.append({"code": "many_vector_paths", "message": "页面矢量路径过多（%d），仅分析前 40000 条" % len(paths)})
        paths = paths[:40000]
    for p in paths:
        r = p.get("rect")
        if r is None:
            continue
        try:
            x0, y0, x1, y1 = float(r[0]), float(r[1]), float(r[2]), float(r[3])
        except Exception:
            continue
        w, h = x1 - x0, y1 - y0
        if w * h > 0.85 * W * H:
            continue
        typ = p.get("type") or ""
        fill = p.get("fill")
        if typ == "f" and fill is not None:
            try:
                if all(float(c) > 0.97 for c in list(fill)[:3]):
                    continue
            except Exception:
                pass
        if x1 < 0 or y1 < 0 or x0 > W or y0 > H:
            continue
        x0, y0, x1, y1 = max(0.0, x0), max(0.0, y0), min(W, x1), min(H, y1)
        w, h = x1 - x0, y1 - y0
        if h <= 2.0 and w >= 6:
            pd.hrules.append((x0, (y0 + y1) / 2, x1))
            continue
        if w <= 2.0 and h >= 6:
            pd.vrules.append(((x0 + x1) / 2, y0, y1))
            continue
        items = p.get("items") or []
        if items and len(items) <= 600 and all(it and it[0] in ("l", "re") for it in items):
            rest = False
            for it in items:
                try:
                    if it[0] == "l":
                        a, b = it[1], it[2]
                        ax, ay, bx, by = float(a[0]), float(a[1]), float(b[0]), float(b[1])
                        if abs(ay - by) <= 1.0 and abs(ax - bx) >= 6:
                            pd.hrules.append((min(ax, bx), (ay + by) / 2, max(ax, bx)))
                        elif abs(ax - bx) <= 1.0 and abs(ay - by) >= 6:
                            pd.vrules.append(((ax + bx) / 2, min(ay, by), max(ay, by)))
                        else:
                            rest = True
                    else:
                        rr = it[1]
                        rx0, ry0, rx1, ry1 = float(rr[0]), float(rr[1]), float(rr[2]), float(rr[3])
                        rw, rh = rx1 - rx0, ry1 - ry0
                        if rh <= 2.0 and rw >= 6:
                            pd.hrules.append((rx0, (ry0 + ry1) / 2, rx1))
                        elif rw <= 2.0 and rh >= 6:
                            pd.vrules.append(((rx0 + rx1) / 2, ry0, ry1))
                        elif typ == "s":   # stroked rectangle outline = four rules
                            pd.hrules.append((rx0, ry0, rx1))
                            pd.hrules.append((rx0, ry1, rx1))
                            pd.vrules.append((rx0, ry0, ry1))
                            pd.vrules.append((rx1, ry0, ry1))
                        else:
                            rest = True
                except Exception:
                    rest = True
            if not rest:
                continue
        pd.gboxes.append((max(0, x0), max(0, y0), min(W, x1), min(H, y1)))


# ---------------------------------------------------------------------------
# backend: pdfplumber
# ---------------------------------------------------------------------------
def plumber_words(ppage, pd):
    try:
        words = ppage.extract_words(x_tolerance=1.5, y_tolerance=2.5, keep_blank_chars=False,
                                    use_text_flow=False, extra_attrs=["fontname", "size"])
    except TypeError:
        words = ppage.extract_words()
    nchars = nbad = 0
    lid = 0
    for w in words:
        t = clean_text(w.get("text", ""))
        if not t.strip():
            continue
        bad = len(re.findall(r"\(cid:\d+\)", t))
        nchars += len(t)
        nbad += bad * 6 + sum(1 for c in t if bad_char(c))
        fn = w.get("fontname", "")
        size = float(w.get("size") or (w["bottom"] - w["top"]))
        bold, italic, mono, mathf = classify_font(fn, 0)
        lid += 1
        word = Word(t, w["x0"], w["top"], w["x1"], w["bottom"], size, fn, bold, italic, mono, mathf,
                    base=w["bottom"] - 0.2 * (w["bottom"] - w["top"]), lid=None,
                    rot=0 if w.get("upright", True) else 90)
        (pd.words if word.rot == 0 else pd.rot_words).append(word)
    pd.nchars = nchars
    pd.garbled = nbad / nchars if nchars else 0.0
    W, H = pd.width, pd.height
    for im in getattr(ppage, "images", []) or []:
        try:
            pd.images.append((max(0, im["x0"]), max(0, im["top"]), min(W, im["x1"]), min(H, im["bottom"])))
        except Exception:
            pass
    for ln in getattr(ppage, "lines", []) or []:
        try:
            x0, x1, t, b = ln["x0"], ln["x1"], ln["top"], ln["bottom"]
            if b - t <= 2 and x1 - x0 >= 6:
                pd.hrules.append((x0, (t + b) / 2, x1))
            elif x1 - x0 <= 2 and b - t >= 6:
                pd.vrules.append(((x0 + x1) / 2, t, b))
        except Exception:
            pass
    for rc in (getattr(ppage, "rects", []) or []) + (getattr(ppage, "curves", []) or []):
        try:
            x0, x1, t, b = rc["x0"], rc["x1"], rc["top"], rc["bottom"]
            if b - t <= 2 and x1 - x0 >= 6:
                pd.hrules.append((x0, (t + b) / 2, x1))
            elif x1 - x0 <= 2 and b - t >= 6:
                pd.vrules.append(((x0 + x1) / 2, t, b))
            elif (x1 - x0) * (b - t) < 0.85 * W * H:
                pd.gboxes.append((x0, t, x1, b))
        except Exception:
            pass


# ---------------------------------------------------------------------------
# backend: poppler pdftotext -bbox-layout
# ---------------------------------------------------------------------------
RE_BBOX_PAGE = re.compile(r'<page width="([\d.]+)" height="([\d.]+)">(.*?)</page>', re.S)
RE_BBOX_LINE = re.compile(r"<line[^>]*>(.*?)</line>", re.S)
RE_BBOX_WORD = re.compile(r'<word xMin="([\d.\-]+)" yMin="([\d.\-]+)" xMax="([\d.\-]+)" yMax="([\d.\-]+)">(.*?)</word>', re.S)


def pdftotext_pages(path, password=None):
    cmd = ["pdftotext", "-bbox-layout", "-enc", "UTF-8"]
    if password:
        cmd += ["-upw", password]
    cmd += [path, "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=180).stdout
    except subprocess.TimeoutExpired:
        raise RuntimeError("pdftotext timed out") from None
    pages = []
    for i, m in enumerate(RE_BBOX_PAGE.finditer(out)):
        pd = PageData(i + 1, float(m.group(1)), float(m.group(2)))
        lid = 0
        nchars = 0
        for lm in RE_BBOX_LINE.finditer(m.group(3)):
            lid += 1
            for wm in RE_BBOX_WORD.finditer(lm.group(1)):
                x0, y0, x1, y1 = map(float, wm.group(1, 2, 3, 4))
                t = clean_text(_html.unescape(wm.group(5)))
                if not t.strip():
                    continue
                nchars += len(t)
                if (y1 - y0) > 2.2 * (x1 - x0) and (len(t) >= 2 or x1 < 0.08 * pd.width):  # vertical text (arXiv stamp)
                    pd.rot_words.append(Word(t, x0, y0, x1, y1, (x1 - x0) * 0.82, lid=lid, rot=90))
                    continue
                pd.words.append(Word(t, x0, y0, x1, y1, (y1 - y0) * 0.82, base=y1 - 0.2 * (y1 - y0), lid=lid))
        pd.nchars = nchars
        pages.append(pd)
    return pages


# ---------------------------------------------------------------------------
# OCR (tesseract)
# ---------------------------------------------------------------------------
def tesseract_info():
    exe = shutil.which("tesseract")
    if not exe:
        return None
    info = {"exe": exe, "version": "", "langs": []}
    try:
        v = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20)
        info["version"] = (v.stdout or v.stderr).splitlines()[0].strip()
        ls = subprocess.run([exe, "--list-langs"], capture_output=True, text=True, timeout=20)
        info["langs"] = [x.strip() for x in (ls.stdout or "").splitlines()[1:] if x.strip()]
    except Exception:
        pass
    return info


def estimate_skew(gray):
    """Projection-profile skew estimate in degrees (PIL rotate convention, CCW positive)."""
    import numpy as np
    from PIL import Image
    w, h = gray.size
    sc = 900.0 / max(w, h)
    small = gray.resize((max(1, int(w * sc)), max(1, int(h * sc))))
    arr = np.asarray(small, dtype=np.uint8)
    thr = arr.mean() - 0.35 * arr.std()
    binimg = Image.fromarray(((arr < thr) * 255).astype(np.uint8))

    def score(a):
        r = np.asarray(binimg.rotate(a, resample=Image.NEAREST, expand=False, fillcolor=0), dtype=np.float32)
        s = r.sum(axis=1)
        return float(((s[1:] - s[:-1]) ** 2).sum())

    best = max(((score(a), a) for a in [x * 0.5 for x in range(-8, 9)]))[1]
    best = max(((score(best + d), best + d) for d in [x * 0.1 for x in range(-5, 6)]))[1]
    return round(best, 2)


def preprocess_for_ocr(img):
    from PIL import Image, ImageOps
    steps = []
    g = img.convert("L")
    steps.append("grayscale")
    g = ImageOps.autocontrast(g, cutoff=1)
    steps.append("autocontrast")
    angle = 0.0
    try:
        angle = estimate_skew(g)
        if abs(angle) >= 0.15:
            g = g.rotate(angle, resample=Image.BICUBIC, expand=False, fillcolor=255)
            steps.append("deskew(%+.2f°)" % angle)
        else:
            angle = 0.0
    except Exception:
        angle = 0.0
    return g, steps, angle


def run_tesseract(img, lang, dpi, tmpdir, psm=3, timeout=180):
    fd, path = tempfile.mkstemp(suffix=".png", dir=tmpdir)
    os.close(fd)
    try:
        img.save(path, dpi=(dpi, dpi))
        cmd = ["tesseract", path, "stdout", "-l", lang, "--psm", str(psm), "--dpi", str(dpi), "tsv"]
        env = dict(os.environ)
        env.setdefault("OMP_THREAD_LIMIT", "1")
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        rows = []
        lines_box = {}
        for ln in res.stdout.splitlines()[1:]:
            parts = ln.split("\t")
            if len(parts) < 12:
                continue
            try:
                level = int(parts[0])
                key = (int(parts[2]), int(parts[3]), int(parts[4]))
                left, top, wd, ht = int(parts[6]), int(parts[7]), int(parts[8]), int(parts[9])
                conf = float(parts[10])
            except ValueError:
                continue
            text = parts[11] if len(parts) > 11 else ""
            if level == 4:
                lines_box[key] = (left, top, left + wd, top + ht)
            elif level == 5 and text.strip():
                rows.append((key, left, top, left + wd, top + ht, conf, text))
        return rows, lines_box, (res.stderr or "")[-300:]
    finally:
        try:
            os.remove(path)
        except Exception:
            pass


def deskew_inverse(angle, W, H):
    """Map a bbox from the deskewed analysis frame back to original page coordinates."""
    ca, sa = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    cx, cy = W / 2.0, H / 2.0

    def inv(b):
        pts = []
        for x, y in ((b[0], b[1]), (b[2], b[1]), (b[0], b[3]), (b[2], b[3])):
            dx, dy = x - cx, y - cy
            pts.append((cx + ca * dx - sa * dy, cy + sa * dx + ca * dy))
        return (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))
    return inv


def ocr_words_from_rows(rows, lines_box, dpi, angle, img_size, pd):
    """Tesseract TSV rows -> Words in PDF points, in the (deskewed) image frame."""
    s = 72.0 / dpi
    hs = sorted(max(1, b[3] - b[1]) for b in lines_box.values()) or [12]
    med_h = hs[len(hs) // 2]
    # line heights depend on which glyphs occur (ascenders/descenders): use the paragraph median instead
    par_h = collections.defaultdict(list)
    for key, b in lines_box.items():
        par_h[key[:2]].append(max(1, b[3] - b[1]))
    par_med = {k: sorted(v)[len(v) // 2] for k, v in par_h.items()}
    words = []
    margin = collections.defaultdict(list)
    lid_map = {}
    for key, l, t, r, b, conf, text in rows:
        lb = lines_box.get(key, (l, t, r, b))
        lh = max(1, lb[3] - lb[1])
        lw = max(1, lb[2] - lb[0])
        if lh > 3.0 * med_h and lh > 2.5 * lw:
            margin[key].append((l * s, t * s, r * s, b * s, text))
            continue
        ph = max(lh, par_med.get(key[:2], lh)) if lh < 1.6 * par_med.get(key[:2], lh) else lh
        size = (ph * s) / 1.18
        lid = lid_map.setdefault(key, len(lid_map) + 1)
        y1 = lb[3] * s
        words.append(Word(clean_text(text), l * s, y1 - ph * s, r * s, y1, size, "OCR",
                          base=y1 - 0.2 * size, lid=lid, conf=round(conf, 1)))
    for key, ws in margin.items():
        pd.furniture.append({"kind": "margin", "text": " ".join(w[4] for w in ws),
                             "bbox": rbox(union([w[:4] for w in ws]))})
    if angle:
        pd.xf = {"rot": "deskew(%+.2f)" % angle, "inv": deskew_inverse(angle, pd.width, pd.height), "deskew": angle}
    return words


# ---------------------------------------------------------------------------
# geometry: lines
# ---------------------------------------------------------------------------
def build_lines(words, use_lid=True):
    """Group words into visual lines (split at column gutters / table gaps)."""
    if not words:
        return []
    ws = sorted(words, key=lambda w: (w.base, w.x0))
    bands = []
    for w in ws:
        if bands:
            b = bands[-1]
            tol = 0.32 * min(w.size, b["size"])
            if abs(w.base - b["base"]) <= tol:
                b["words"].append(w)
                b["base"] += (w.base - b["base"]) / len(b["words"])
                if not w.script_only():
                    b["size"] = max(b["size"], w.size) if len(b["words"]) < 3 else b["size"]
                continue
        bands.append({"base": w.base, "size": w.size, "words": [w]})
    # attach small raised/lowered word groups (super/subscripts that MuPDF put on their own line)
    # to the horizontally adjacent word of a neighbouring band
    for i, b in enumerate(bands):
        if not b["words"]:
            continue
        nbs = [j for j in (i - 1, i + 1, i - 2, i + 2) if 0 <= j < len(bands) and bands[j]["words"]]
        if not nbs:
            continue
        ref = max((x.size for j in nbs for x in bands[j]["words"]), default=0)
        ws_sorted = sorted(b["words"], key=lambda w: w.x0)
        groups = []
        for w in ws_sorted:
            if groups and w.x0 - groups[-1][-1].x1 <= 0.6 * max(w.size, groups[-1][-1].size):
                groups[-1].append(w)
            else:
                groups.append([w])
        for g in groups:
            gsize = max(w.size for w in g)
            if gsize > 0.88 * ref or len(g) > 6:
                continue
            gx0, gx1 = g[0].x0, max(w.x1 for w in g)
            gy0, gy1 = min(w.y0 for w in g), max(w.y1 for w in g)
            gbase = statistics.median(w.base for w in g)
            best = None
            for j in nbs:
                nb = bands[j]
                if abs(nb["base"] - gbase) > 1.05 * nb["size"]:
                    continue
                for x in nb["words"]:
                    if x.size < gsize * 1.1:
                        continue
                    gap = max(x.x0 - gx1, gx0 - x.x1)
                    vo = ov1(x.y0, x.y1, gy0 - 1, gy1 + 1)
                    if -1.0 <= gap <= 0.5 * nb["size"] and vo > 0:
                        key = (round(gap, 1), -vo)
                        if best is None or key < best[0]:
                            best = (key, j)
            if best is None:
                continue
            j = best[1]
            for w in g:
                b["words"].remove(w)
                if not w.segs:
                    w.segs = [(w.text, "^" if w.base < bands[j]["base"] else "_")]
                bands[j]["words"].append(w)
    bands = [b for b in bands if b["words"]]
    bands.sort(key=lambda b: b["base"])
    band_y = [b["base"] for b in bands]

    def side_covered(i, g0, g1, direction, sz):
        """True if neighbouring lines on this side leave no free vertical channel inside the gap."""
        j = i + direction
        hits = 0
        ivs = []
        while 0 <= j < len(bands) and abs(band_y[j] - band_y[i]) <= 3.2 * sz and hits < 3:
            hits += 1
            for x in bands[j]["words"]:
                if x.x1 > g0 and x.x0 < g1:
                    ivs.append((max(g0, x.x0), min(g1, x.x1)))
            j += direction
        if not ivs:
            return False
        ivs.sort()
        best, cur = 0.0, g0
        for a, b in ivs:
            if a > cur:
                best = max(best, a - cur)
            cur = max(cur, b)
        best = max(best, g1 - cur)
        return best < max(0.45 * sz, 3.0)

    lines = []
    for i, b in enumerate(bands):
        bw = sorted(b["words"], key=lambda w: w.x0)
        frag = [bw[0]]
        fx1 = bw[0].x1
        for w in bw[1:]:
            gap = w.x0 - fx1
            sz = max(1.0, min(frag[-1].size, w.size) if not (w.script_only() or frag[-1].script_only())
                     else b["size"])
            g = gap / sz
            split = False
            secnum = len(frag) == 1 and (
                re.fullmatch(r"(\d{1,2}(\.\d{1,2}){0,3}\.?|[IVX]{1,5}\.|[A-Z]\.|[A-Z](\.\d{1,2})+\.?)", frag[0].text) is not None
                and w.text[:1].isupper() or re.fullmatch(r"\[\d{1,4}\]", frag[0].text) is not None)
            if secnum and g <= 4.0:
                split = False
            elif g > 3.0:
                split = True
            elif g > 0.75:
                up = side_covered(i, fx1, w.x0, -1, sz)
                dn = side_covered(i, fx1, w.x0, +1, sz)
                free = (not up) + (not dn)
                split = (free == 2 and g > 0.9) or (free == 1 and g >= 1.6)
            if split:
                lines.append(Line(frag))
                frag = [w]
                fx1 = w.x1
            else:
                frag.append(w)
                fx1 = max(fx1, w.x1)
        lines.append(Line(frag))
    lines.sort(key=lambda l: (l.y0, l.x0))
    return lines


def group_bands(lines, tol_frac=0.45):
    """Group lines (fragments) that share a baseline into horizontal bands."""
    out = []
    for l in sorted(lines, key=lambda l: l.base):
        if out and abs(l.base - out[-1]["base"]) <= tol_frac * min(l.size, out[-1]["size"]):
            out[-1]["lines"].append(l)
        else:
            out.append({"base": l.base, "size": l.size, "lines": [l]})
    for b in out:
        b["lines"].sort(key=lambda l: l.x0)
        b["y0"] = min(l.y0 for l in b["lines"])
        b["y1"] = max(l.y1 for l in b["lines"])
        b["x0"] = min(l.x0 for l in b["lines"])
        b["x1"] = max(l.x1 for l in b["lines"])
    return out


# ---------------------------------------------------------------------------
# geometry: reading order (Breuel 2003 rules + topological sort)
# ---------------------------------------------------------------------------
def reading_order(units):
    n = len(units)
    if n <= 1:
        return list(units)

    def xover(a, b):
        o = ov1(a.x0, a.x1, b.x0, b.x1)
        return o > max(2.0, 0.12 * min(a.x1 - a.x0, b.x1 - b.x0))

    idx_by_y0 = sorted(range(n), key=lambda k: units[k].y0)
    y0s = [units[k].y0 for k in idx_by_y0]
    succ = [set() for _ in range(n)]
    for i in range(n):
        a = units[i]
        acy = (a.y0 + a.y1) / 2
        for j in range(n):
            if i == j:
                continue
            b = units[j]
            if xover(a, b):
                bcy = (b.y0 + b.y1) / 2
                if acy < bcy - 0.01 or (abs(acy - bcy) <= 0.01 and a.x0 < b.x0):
                    succ[i].add(j)
            elif a.x1 <= b.x0 + 2.0:
                lo = min(a.y1, b.y1) - 2.0
                hi = max(a.y0, b.y0) + 2.0
                blocked = False
                if hi > lo:
                    s = bisect.bisect_left(y0s, lo)
                    for kk in range(s, n):
                        k = idx_by_y0[kk]
                        c = units[k]
                        if c.y0 > hi:
                            break
                        if k == i or k == j:
                            continue
                        if c.y1 <= hi and xover(c, a) and xover(c, b):
                            blocked = True
                            break
                if not blocked:
                    succ[i].add(j)
    indeg = [0] * n
    for i in range(n):
        for j in succ[i]:
            indeg[j] += 1
    heap = [(units[i].y0, units[i].x0, i) for i in range(n) if indeg[i] == 0]
    heapq.heapify(heap)
    done = [False] * n
    order = []
    while len(order) < n:
        if not heap:
            rem = [i for i in range(n) if not done[i]]
            i = min(rem, key=lambda k: (indeg[k], units[k].y0, units[k].x0))
            heap = [(units[i].y0, units[i].x0, i)]
        _, _, i = heapq.heappop(heap)
        if done[i]:
            continue
        done[i] = True
        order.append(units[i])
        for j in succ[i]:
            indeg[j] -= 1
            if indeg[j] <= 0 and not done[j]:
                heapq.heappush(heap, (units[j].y0, units[j].x0, j))
    return order


# ---------------------------------------------------------------------------
# table grid reconstruction
# ---------------------------------------------------------------------------
def build_grid(words, hrules, vrules, region, size, header_hint=None):
    """Rebuild a table grid from word boxes (+ ruling lines) inside region."""
    words = [w for w in words if w.text.strip()]
    if not words:
        return None
    vm = []
    for vx, vy0, vy1 in sorted(vrules, key=lambda v: (round(v[0]), v[1])):
        if vm and abs(vm[-1][0] - vx) <= 1.0 and vy0 <= vm[-1][2] + 2.5:
            vm[-1][2] = max(vm[-1][2], vy1)
        else:
            vm.append([vx, vy0, vy1])
    vrules = [tuple(v) for v in vm]
    x0r, y0r, x1r, y1r = region
    sizes = sorted(w.size for w in words)
    size = max(3.0, sizes[len(sizes) // 2] if sizes else size)
    # --- rows
    ws = sorted(words, key=lambda w: (w.base, w.x0))
    rows = []
    for w in ws:
        if rows and abs(w.base - rows[-1]["base"]) <= 0.38 * min(w.size, rows[-1]["size"]):
            rows[-1]["words"].append(w)
            rows[-1]["base"] += (w.base - rows[-1]["base"]) / len(rows[-1]["words"])
        else:
            rows.append({"base": w.base, "size": w.size, "words": [w]})
    for r in rows:
        r["words"].sort(key=lambda w: w.x0)
        r["y0"] = min(w.y0 for w in r["words"])
        r["y1"] = max(w.y1 for w in r["words"])
        phrases = []
        for w in r["words"]:
            if phrases and w.x0 - phrases[-1]["x1"] <= 0.45 * min(size, w.size) and not (
                    any(phrases[-1]["x1"] - 1 <= vx <= w.x0 + 1 and vy0 <= r["y1"] and vy1 >= r["y0"]
                        for vx, vy0, vy1 in vrules)):
                phrases[-1]["words"].append(w)
                phrases[-1]["x1"] = max(phrases[-1]["x1"], w.x1)
            else:
                phrases.append({"words": [w], "x0": w.x0, "x1": w.x1})
        r["phrases"] = phrases
    # merge script-only rows into neighbours
    rows = [r for r in rows if r["phrases"]]
    # --- header boundary from internal horizontal rules
    inner = sorted([h for h in hrules if y0r + 1.5 < h[1] < y1r - 1.5 and (h[2] - h[0]) >= 0.5 * (x1r - x0r)],
                   key=lambda h: h[1])
    full = [h for h in inner if (h[2] - h[0]) >= 0.88 * (x1r - x0r)]
    if full and rows and full[0][1] < rows[-1]["y0"]:
        inner = full
    header_rows = 0
    if inner:
        yb = inner[0][1]
        header_rows = sum(1 for r in rows if r["y1"] <= yb + 1.0)
        if header_rows >= len(rows):
            header_rows = 0
    if header_rows == 0 and len(rows) >= 3:
        header_rows = 1 if header_hint is None else header_hint
    body = rows[header_rows:] or rows
    # --- column separators: x-runs not covered by phrases in (almost) all body rows
    step = 0.5
    nbin = int((x1r - x0r) / step) + 2
    cov = [0] * nbin
    for r in body:
        mark = bytearray(nbin)
        for ph in r["phrases"]:
            a = max(0, int((ph["x0"] - x0r) / step))
            b = min(nbin - 1, int((ph["x1"] - x0r) / step) + 1)
            for k in range(a, b):
                mark[k] = 1
        for k in range(nbin):
            cov[k] += mark[k]
    allow = max(1 if len(body) >= 6 else 0, int(0.12 * len(body)))
    xs_ph = [ph["x0"] for r in body for ph in r["phrases"]]
    xe_ph = [ph["x1"] for r in body for ph in r["phrases"]]
    lo = max(0, min(nbin - 1, int((min(xs_ph) - x0r) / step))) if xs_ph else 0
    hi = max(0, min(nbin - 1, int((max(xe_ph) - x0r) / step))) if xe_ph else nbin - 1
    seps = []
    runs = []
    k = lo
    while k <= hi:
        if cov[k] <= allow:
            s = k
            while k <= hi and cov[k] <= allow:
                k += 1
            width = (k - s) * step
            if width >= max(1.2, 0.22 * size) and s > lo and k <= hi:
                seps.append(x0r + (s + k) / 2.0 * step)
                runs.append((x0r + s * step, x0r + k * step))
        else:
            k += 1
    for vx, vy0, vy1 in vrules:
        if x0r + 3 < vx < x1r - 3 and (vy1 - vy0) >= 0.4 * (y1r - y0r):
            hit = [i for i, (a, b) in enumerate(runs) if a - 1.5 <= vx <= b + 1.5]
            if hit:
                seps[hit[0]] = vx
            elif all(abs(vx - s) > 0.6 * size for s in seps):
                seps.append(vx)
    # looser runs (a few spanning body cells) confirmed by a break in a header row
    if header_rows and len(body) >= 4:
        allow2 = max(allow + 1, int(0.25 * len(body)))
        k = lo
        while k <= hi:
            if cov[k] <= allow2:
                s0 = k
                while k <= hi and cov[k] <= allow2:
                    k += 1
                a, b = x0r + s0 * step, x0r + k * step
                mid = (a + b) / 2.0
                if (b - a) >= max(1.5, 0.3 * size) and s0 > lo and k <= hi and all(abs(mid - x) > 0.8 * size for x in seps):
                    for r in rows[:header_rows]:
                        phs = r["phrases"]
                        brk = [(p1["x1"], p2["x0"]) for p1, p2 in zip(phs, phs[1:]) if p1["x1"] <= mid <= p2["x0"]]
                        if brk and not any(brk[0][0] - 0.5 <= x <= brk[0][1] + 0.5 for x in seps):
                            seps.append(mid)
                            runs.append((a, b))
                            break
            else:
                k += 1
    seps.sort()
    bounds = [x0r - 1] + seps + [x1r + 1]
    ncol = len(bounds) - 1
    if ncol < 1:
        return None

    def col_span(x0, x1):
        cols = []
        for c in range(ncol):
            a, b = bounds[c], bounds[c + 1]
            o = ov1(x0, x1, a, b)
            if o > max(1.5, 0.1 * min(b - a, x1 - x0 + 0.01)):
                cols.append(c)
        if not cols:
            cx = (x0 + x1) / 2
            cols = [max(0, min(ncol - 1, bisect.bisect_left(bounds, cx) - 1))]
        return cols[0], cols[-1]

    # --- cells
    grid = [[None] * ncol for _ in rows]
    cells = []
    notes = []
    for ri, r in enumerate(rows):
        pieces = []
        for ph in r["phrases"]:
            c0, c1 = col_span(ph["x0"], ph["x1"])
            if c1 > c0 and len(ph["words"]) > 1:
                # split phrase at word gaps that fall on a separator
                cur = [ph["words"][0]]
                for w in ph["words"][1:]:
                    sep_hit = any(cur[-1].x1 - 0.5 <= s <= w.x0 + 0.5 for s in seps) and \
                        (w.x0 - cur[-1].x1) >= 0.3 * size and \
                        not re.search(r"[·×±+\-/=,(]$", cur[-1].text) and not re.match(r"^[·×±+\-/=)]", w.text)
                    if sep_hit:
                        pieces.append(cur)
                        cur = [w]
                    else:
                        cur.append(w)
                pieces.append(cur)
            else:
                pieces.append(ph["words"])
        for pw in pieces:
            px0 = min(w.x0 for w in pw)
            px1 = max(w.x1 for w in pw)
            c0, c1 = col_span(px0, px1)
            text = join_words(pw)
            box = (px0, min(w.y0 for w in pw), px1, max(w.y1 for w in pw))
            if grid[ri][c0] is not None:
                cell = grid[ri][c0]
                cell["text"] += " " + text
                cell["_box"] = union([cell["_box"], box])
                cell["colspan"] = max(cell["colspan"], c1 - c0 + 1)
                cell["_words"].extend(pw)
                continue
            cell = {"r": ri, "c": c0, "rowspan": 1, "colspan": c1 - c0 + 1, "text": text, "_box": box,
                    "header": ri < header_rows, "_words": list(pw)}
            for cc in range(c0, c1 + 1):
                if grid[ri][cc] is None:
                    grid[ri][cc] = cell
            cells.append(cell)
    # --- drop columns that no cell starts in or spans
    used_cols = set()
    for c in cells:
        for cc in range(c["c"], c["c"] + c["colspan"]):
            used_cols.add(cc)
    if len(used_cols) < ncol:
        keep_cols = sorted(used_cols)
        cmap = {old: new for new, old in enumerate(keep_cols)}
        for c in cells:
            cols = [cmap[cc] for cc in range(c["c"], c["c"] + c["colspan"]) if cc in cmap]
            c["c"] = cols[0]
            c["colspan"] = len(cols)
        nb = [bounds[0]]
        for new_i, old_i in enumerate(keep_cols):
            nb.append(bounds[old_i + 1])
        bounds = nb
        ncol = len(keep_cols)
        grid = [[None] * ncol for _ in rows]
        for c in cells:
            for cc in range(c["c"], c["c"] + c["colspan"]):
                grid[c["r"]][cc] = c
    # --- merge wrapped body lines into previous row (conservative)
    merged_rows = set()
    for ri in range(max(1, header_rows + 1), len(rows)):
        r, p = rows[ri], rows[ri - 1]
        if ri - 1 in merged_rows:
            continue
        mine = [c for c in cells if c["r"] == ri]
        prev = [c for c in cells if c["r"] == ri - 1]
        if not mine or not prev or len(mine) > 2 or len(prev) < 2:
            continue
        gap = r["y0"] - p["y1"]
        if gap > 0.45 * size:
            continue
        ok = True
        for c in mine:
            above = grid[ri - 1][c["c"]]
            if above is None or c["c"] == 0 and above is not None and not starts_lower(c["text"]):
                ok = False
                break
            if not (starts_lower(c["text"]) or above["text"].endswith("-") or
                    not re.search(r"[\d%]", c["text"])):
                ok = False
                break
        if ok and grid[ri][0] is None:
            for c in mine:
                above = grid[ri - 1][c["c"]]
                above["text"] = (above["text"][:-1] if above["text"].endswith("-") else above["text"] + " ") + c["text"]
                above["_box"] = union([above["_box"], c["_box"]])
                cells.remove(c)
            merged_rows.add(ri)
    if merged_rows:
        notes.append("合并了 %d 个折行单元格行" % len(merged_rows))
    keep = [ri for ri in range(len(rows)) if ri not in merged_rows]
    remap = {old: new for new, old in enumerate(keep)}
    for c in cells:
        c["r"] = remap[c["r"]]
    nrows = len(keep)
    header_rows = sum(1 for ri in keep if ri < header_rows)
    # --- vertically centred multirow cells: rows with a single cell lying between dense rows
    final = []
    for c in cells:
        final.append(c)
    grid2 = [[None] * ncol for _ in range(nrows)]
    for c in final:
        for cc in range(c["c"], c["c"] + c["colspan"]):
            for rr in range(c["r"], c["r"] + c["rowspan"]):
                if rr < nrows:
                    grid2[rr][cc] = c
    filled = [sum(1 for cc in range(ncol) if grid2[r][cc] is not None) for r in range(nrows)]
    body_rows = range(header_rows, nrows)
    dense = sum(1 for r in body_rows if filled[r] >= max(2, 0.6 * ncol))
    conf = 0.25
    if hrules or vrules:
        conf += 0.25
    if ncol >= 2:
        conf += 0.15
    if len(body_rows):
        conf += 0.35 * dense / float(len(body_rows))
    for c in final:
        c["bbox"] = rbox(c.pop("_box"))
        ws_ = c.pop("_words", [])
        cs = [w.conf for w in ws_ if w.conf is not None]
        if cs:
            c["ocr_conf"] = round(sum(cs) / len(cs), 1)
        c["text"] = c["text"].strip()
    final.sort(key=lambda c: (c["r"], c["c"]))
    return {"n_rows": nrows, "n_cols": ncol, "header_rows": header_rows, "cells": final,
            "col_bounds": [r1(x) for x in bounds], "confidence": round(min(1.0, conf), 2), "notes": notes}


def grid_to_matrix(tab):
    nr, nc = tab["n_rows"], tab["n_cols"]
    m = [["" for _ in range(nc)] for _ in range(nr)]
    for c in tab["cells"]:
        if c["r"] < nr and c["c"] < nc:
            m[c["r"]][c["c"]] = c["text"]
    return m


def table_markdown(tab):
    nr, nc, hr = tab["n_rows"], tab["n_cols"], tab["header_rows"]
    if nr == 0 or nc == 0:
        return ""
    m = grid_to_matrix(tab)
    span_owner = {}
    for c in tab["cells"]:
        for cc in range(c["c"], c["c"] + c.get("colspan", 1)):
            span_owner[(c["r"], cc)] = c["text"]
    esc = lambda s: (s or "").replace("|", "\\|").replace("\n", " ")
    if hr > 0:
        head = []
        for cc in range(nc):
            parts = []
            for r in range(hr):
                t = span_owner.get((r, cc), "")
                if t and (not parts or parts[-1] != t):
                    parts.append(t)
            head.append(" / ".join(parts))
        body = m[hr:]
    else:
        head = ["col%d" % (i + 1) for i in range(nc)]
        body = m
    out = ["| " + " | ".join(esc(h) for h in head) + " |", "|" + "---|" * nc]
    for row in body:
        out.append("| " + " | ".join(esc(x) for x in row) + " |")
    return "\n".join(out)


def table_html(tab):
    nr, nc, hr = tab["n_rows"], tab["n_cols"], tab["header_rows"]
    by_pos = {(c["r"], c["c"]): c for c in tab["cells"]}
    covered = set()
    for c in tab["cells"]:
        for rr in range(c["r"], c["r"] + c.get("rowspan", 1)):
            for cc in range(c["c"], c["c"] + c.get("colspan", 1)):
                if (rr, cc) != (c["r"], c["c"]):
                    covered.add((rr, cc))
    out = ["<table>"]
    for r in range(nr):
        if r == 0 and hr:
            out.append("<thead>")
        if r == hr:
            out.append("<tbody>")
        cells = []
        for c in range(nc):
            if (r, c) in covered:
                continue
            cell = by_pos.get((r, c))
            tag = "th" if r < hr else "td"
            if cell is None:
                cells.append("<%s></%s>" % (tag, tag))
                continue
            attrs = ""
            if cell.get("colspan", 1) > 1:
                attrs += ' colspan="%d"' % cell["colspan"]
            if cell.get("rowspan", 1) > 1:
                attrs += ' rowspan="%d"' % cell["rowspan"]
            cells.append("<%s%s>%s</%s>" % (tag, attrs, _html.escape(cell["text"]), tag))
        out.append("<tr>" + "".join(cells) + "</tr>")
        if r == hr - 1:
            out.append("</thead>")
    if nr > hr:
        out.append("</tbody>")
    out.append("</table>")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# the parser
# ---------------------------------------------------------------------------
class PDFParser:
    def __init__(self, path, out_dir=None, ocr="auto", lang="auto", pages=None, password=None,
                 dpi=300, crops=True, time_budget=480.0, work_dir=None, quiet=False):
        self.path = os.path.abspath(path)
        self.out_dir = out_dir
        self.ocr_mode = ocr
        self.lang = lang
        self.page_sel = pages
        self.password = password
        self.dpi = int(dpi)
        self.want_crops = crops
        self.time_budget = float(time_budget)
        self.work_dir = work_dir
        self.quiet = quiet
        self.t0 = time.time()
        self.doc = None
        self.backend = None
        self.backend_version = ""
        self.pages = []
        self.warnings = []
        self.status = "success"
        self.status_reasons = []
        self.meta = {}
        self.toc = []
        self.is_image = False
        self.encrypted = False
        self.tess = None
        self.ocr_lang_used = None
        self.body_size = 10.0
        self.body_font = ""

    # -- logging / status ---------------------------------------------------
    def log(self, msg):
        if not self.quiet:
            print("[parse_pdf] " + msg, file=sys.stderr, flush=True)

    def warn(self, page, code, msg):
        self.warnings.append({"page": page, "code": code, "message": msg})

    def downgrade(self, status, reason):
        rank = {"success": 0, "partial": 1, "failed": 2}
        if rank.get(status, 0) > rank.get(self.status, 0):
            self.status = status
        if reason not in self.status_reasons:
            self.status_reasons.append(reason)

    # -- opening --------------------------------------------------------------
    def open(self):
        with open(self.path, "rb") as f:
            head = f.read(2048)
        if not head:
            raise RuntimeError("空文件")
        img_magic = head[:4] in (b"\x89PNG", b"II*\x00", b"MM\x00*") or head[:3] == b"\xff\xd8\xff"
        img_ext = os.path.splitext(self.path)[1].lower() in (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp")
        self.is_image = b"%PDF" not in head[:1024] and (img_magic or img_ext)
        if self.is_image:
            self.backend = "image"
            return True
        if b"%PDF" not in head[:1024]:
            self.warn(None, "not_pdf_header", "文件头不含 %PDF，仍尝试按 PDF 打开")
        forced = os.environ.get("PDF_SKILL_BACKEND", "").strip().lower()
        fz = get_fitz() if forced in ("", "pymupdf") else None
        if forced in ("pdftotext", "pypdf"):
            if forced == "pdftotext" and shutil.which("pdftotext"):
                self.backend = "pdftotext"
                return True
            if forced == "pypdf" and have_module("pypdf"):
                self.backend = "pypdf"
                return True
        if fz:
            try:
                doc = fz.open(self.path)
                if doc.needs_pass:
                    self.encrypted = True
                    if not doc.authenticate(self.password or ""):
                        raise PermissionError("encrypted")
                    self.warn(None, "encrypted_opened", "PDF 已加密，已用%s打开" % ("提供的密码" if self.password else "空用户密码"))
                elif getattr(doc, "is_encrypted", False):
                    self.encrypted = True
                self.doc = doc
                self.backend = "pymupdf"
                self.backend_version = getattr(fz, "VersionBind", "") or getattr(fz, "version", ("",))[0]
                try:
                    self.meta = {k: v for k, v in (doc.metadata or {}).items() if v}
                except Exception:
                    self.meta = {}
                try:
                    self.toc = doc.get_toc(simple=True)
                except Exception:
                    self.toc = []
                return True
            except PermissionError:
                raise
            except Exception as e:
                self.warn(None, "pymupdf_open_failed", "PyMuPDF 打开失败：%r，尝试其他后端" % (e,))
        if have_module("pdfplumber"):
            try:
                import pdfplumber
                self.doc = pdfplumber.open(self.path, password=self.password or "")
                _ = len(self.doc.pages)
                self.backend = "pdfplumber"
                self.backend_version = getattr(pdfplumber, "__version__", "")
                try:
                    self.meta = {k: str(v) for k, v in (self.doc.metadata or {}).items() if v}
                except Exception:
                    pass
                return True
            except Exception as e:
                msg = repr(e)
                if "password" in msg.lower() or "encrypt" in msg.lower():
                    raise PermissionError("encrypted")
                self.warn(None, "pdfplumber_open_failed", "pdfplumber 打开失败：%s" % msg)
        if shutil.which("pdftotext"):
            self.backend = "pdftotext"
            return True
        if have_module("pypdf"):
            self.backend = "pypdf"
            return True
        raise RuntimeError("没有可用的 PDF 解析后端（需要 PyMuPDF、pdfplumber、pdftotext 或 pypdf 之一）")

    def page_count(self):
        if self.backend == "pymupdf":
            return len(self.doc)
        if self.backend == "pdfplumber":
            return len(self.doc.pages)
        if self.backend == "image":
            return 1
        if self.backend == "pdftotext":
            cmd = ["pdfinfo"]
            if self.password:
                cmd.extend(["-upw", self.password])
            try:
                info = subprocess.run(cmd + [self.path], capture_output=True, encoding="utf-8",
                                      errors="replace", timeout=30)
            except subprocess.TimeoutExpired:
                raise RuntimeError("pdfinfo timed out") from None
            if info.returncode:
                if "password" in info.stderr.casefold():
                    raise PermissionError("PDF password required or incorrect")
                return 0
            if re.search(r"^Encrypted:\s+yes\b", info.stdout, re.M | re.I):
                self.encrypted = True
            pages = re.search(r"^Pages:\s+(\d+)", info.stdout, re.M)
            return int(pages[1]) if pages else 0
        if self.backend == "pypdf":
            import pypdf
            return len(pypdf.PdfReader(self.path).pages)
        return 0

    def selected(self, n):
        if not self.page_sel:
            return list(range(1, n + 1))
        out = set()
        for part in str(self.page_sel).split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                a, b = part.split("-", 1)
                a = int(a) if a.strip() else 1
                b = int(b) if b.strip() else n
                out.update(range(max(1, a), min(n, b) + 1))
            else:
                k = int(part)
                if 1 <= k <= n:
                    out.add(k)
        return sorted(out)

    # -- rendering ----------------------------------------------------------
    def render(self, pno, dpi, clip=None):
        """Return a PIL image of a page (or region, in PDF points)."""
        from PIL import Image
        if self.backend == "image":
            img = Image.open(self.path)
            img.load()
            img = img.convert("RGB")
            if clip:
                s = self.img_dpi / 72.0
                img = img.crop((int(clip[0] * s), int(clip[1] * s), int(clip[2] * s), int(clip[3] * s)))
                if dpi != self.img_dpi:
                    f = dpi / float(self.img_dpi)
                    img = img.resize((max(1, int(img.width * f)), max(1, int(img.height * f))))
            elif dpi != self.img_dpi:
                f = dpi / float(self.img_dpi)
                img = img.resize((max(1, int(img.width * f)), max(1, int(img.height * f))))
            return img
        fz = get_fitz()
        if fz:
            try:
                doc = self.doc if self.backend == "pymupdf" else self._render_doc()
                page = doc[pno - 1]
                kw = {"matrix": fz.Matrix(dpi / 72.0, dpi / 72.0), "alpha": False}
                if clip:
                    kw["clip"] = fz.Rect(*clip)
                pix = page.get_pixmap(**kw)
                return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            except Exception:
                pass
        if have_module("pypdfium2"):
            try:
                import pypdfium2 as pdfium
                pdf = pdfium.PdfDocument(self.path, password=self.password)
                img = pdf[pno - 1].render(scale=dpi / 72.0).to_pil().convert("RGB")
                if clip:
                    s = dpi / 72.0
                    img = img.crop((int(clip[0] * s), int(clip[1] * s), int(clip[2] * s), int(clip[3] * s)))
                return img
            except Exception:
                pass
        if shutil.which("pdftoppm"):
            with tempfile.TemporaryDirectory() as td:
                pre = os.path.join(td, "pg")
                cmd = ["pdftoppm", "-r", str(dpi), "-f", str(pno), "-l", str(pno), "-png", "-singlefile"]
                if self.password:
                    cmd += ["-upw", self.password]
                subprocess.run(cmd + [self.path, pre], capture_output=True, timeout=120)
                if os.path.exists(pre + ".png"):
                    img = Image.open(pre + ".png").convert("RGB")
                    if clip:
                        s = dpi / 72.0
                        img = img.crop((int(clip[0] * s), int(clip[1] * s), int(clip[2] * s), int(clip[3] * s)))
                    return img
        raise RuntimeError("无法渲染页面（需要 PyMuPDF、pypdfium2 或 pdftoppm）")

    def _render_doc(self):
        if not hasattr(self, "_rdoc"):
            fz = get_fitz()
            self._rdoc = fz.open(self.path)
            if self._rdoc.needs_pass:
                self._rdoc.authenticate(self.password or "")
        return self._rdoc

    # -- extraction -----------------------------------------------------------
    def extract(self):
        n = self.page_count()
        if n <= 0:
            raise RuntimeError("PDF 没有页面或无法读取页数")
        sel = self.selected(n)
        self.n_total = n
        if self.backend == "pymupdf":
            fz = get_fitz()
            for pno in sel:
                page = self.doc[pno - 1]
                r = page.rect
                pd = PageData(pno, r.width, r.height)
                pd.rotation = int(getattr(page, "rotation", 0) or 0)
                try:
                    pd.label = page.get_label() or ""
                except Exception:
                    pd.label = ""
                try:
                    mupdf_words(page, pd, fz)
                    mupdf_graphics(page, pd)
                    W, H = pd.width, pd.height
                    pd.hrules = [(max(0, a), y, min(W, b)) for a, y, b in pd.hrules if 0 <= y <= H and b > 0 and a < W]
                    pd.vrules = [(x, max(0, a), min(H, b)) for x, a, b in pd.vrules if 0 <= x <= W and b > 0 and a < H]
                except Exception as e:
                    pd.warnings.append({"code": "extract_error", "message": repr(e)})
                self.pages.append(pd)
        elif self.backend == "pdfplumber":
            for pno in sel:
                pp = self.doc.pages[pno - 1]
                pd = PageData(pno, pp.width, pp.height)
                try:
                    plumber_words(pp, pd)
                except Exception as e:
                    pd.warnings.append({"code": "extract_error", "message": repr(e)})
                self.pages.append(pd)
            self._labels_from_pypdf()
        elif self.backend == "pdftotext":
            allp = pdftotext_pages(self.path, self.password)
            self.pages = [p for p in allp if p.pno in set(sel)]
            self._labels_from_pypdf()
        elif self.backend == "pypdf":
            import pypdf
            rd = pypdf.PdfReader(self.path)
            if rd.is_encrypted:
                self.encrypted = True
                if not rd.decrypt(self.password or ""):
                    raise PermissionError("encrypted")
            for pno in sel:
                pg = rd.pages[pno - 1]
                W = float(pg.mediabox.width)
                H = float(pg.mediabox.height)
                pd = PageData(pno, W, H)
                pd.bbox_ok = False
                txt = clean_text(pg.extract_text() or "")
                y = 20.0
                for k, ln in enumerate(txt.splitlines()):
                    if ln.strip():
                        pd.words.append(Word(ln.strip(), 20, y, 20 + 5 * len(ln), y + 10, 10, lid=k))
                        y += 12
                pd.nchars = len(txt)
                self.pages.append(pd)
            self.warn(None, "no_bbox_backend", "只有 pypdf 可用：无坐标信息，只能给出页码级定位")
            self.downgrade("partial", "仅文本后端（pypdf），无 bbox；阅读顺序与结构识别能力受限")
        elif self.backend == "image":
            from PIL import Image
            im = Image.open(self.path)
            dpi = im.info.get("dpi", (300, 300))
            self.img_dpi = int(round(float(dpi[0]))) if dpi and dpi[0] else 300
            if self.img_dpi < 50:
                self.img_dpi = 300
            pd = PageData(1, im.width * 72.0 / self.img_dpi, im.height * 72.0 / self.img_dpi)
            pd.source = "image"
            self.pages.append(pd)

    def _labels_from_pypdf(self):
        if not have_module("pypdf"):
            return
        try:
            import pypdf
            rd = pypdf.PdfReader(self.path)
            labels = list(rd.page_labels)
            for pd in self.pages:
                if pd.pno - 1 < len(labels):
                    lb = labels[pd.pno - 1]
                    pd.label = "" if lb == str(pd.pno) else lb
        except Exception:
            pass

    # -- OCR ---------------------------------------------------------------
    def need_ocr(self, pd):
        if self.ocr_mode == "off":
            return None
        if self.ocr_mode == "force" or pd.source == "image":
            return "forced" if pd.source != "image" else "image_input"
        # Text-only backends cannot use image boxes to detect image-only pages.
        if self.backend in ("pdftotext", "pypdf") and not pd.nchars:
            return "no_text_layer"
        big_img = any(area(b) >= 0.45 * pd.width * pd.height for b in pd.images)
        if pd.nchars < 25 and (big_img or pd.images):
            return "no_text_layer"
        if pd.nchars >= 25 and pd.garbled > 0.25:
            return "garbled_text_layer"
        if big_img and pd.nchars < 200 and sum(area(b) for b in pd.images) > 0.6 * pd.width * pd.height:
            return "mostly_image"
        return None

    def run_ocr(self):
        todo = [(pd, self.need_ocr(pd)) for pd in self.pages]
        todo = [(pd, why) for pd, why in todo if why]
        if not todo:
            return
        self.tess = tesseract_info()
        if not self.tess or not have_module("PIL"):
            for pd, why in todo:
                pd.warnings.append({"code": "ocr_unavailable",
                                    "message": "该页需要 OCR（%s），但未找到 tesseract/Pillow" % why})
                if pd.nchars < 25:
                    pd.source = "none"
            self.downgrade("partial", "有 %d 页需要 OCR 但 OCR 工具不可用（页：%s）" %
                           (len(todo), ",".join(str(p.pno) for p, _ in todo)))
            return
        langs = self.tess.get("langs") or ["eng"]
        tmpdir = self.work_dir or tempfile.gettempdir()
        os.makedirs(tmpdir, exist_ok=True)
        if self.lang and self.lang != "auto":
            lang = self.lang
            parts = [l for l in lang.split("+") if l in langs]
            if not parts:
                self.warn(None, "ocr_lang_missing", "OCR 语言 %s 未安装，改用 eng" % lang)
                lang = "eng" if "eng" in langs else langs[0]
            else:
                lang = "+".join(parts)
        else:
            lang = None
        import concurrent.futures as cf
        deadline = self.t0 + self.time_budget
        workers = max(1, min(3, (os.cpu_count() or 2)))
        jobs = {}
        with cf.ThreadPoolExecutor(max_workers=workers) as ex:
            for pd, why in todo:
                if time.time() > deadline:
                    pd.warnings.append({"code": "ocr_skipped_time", "message": "超出时间预算，未 OCR"})
                    self.downgrade("partial", "时间预算内未完成全部 OCR")
                    continue
                try:
                    img = self.render(pd.pno, self.dpi)
                    g, steps, angle = preprocess_for_ocr(img)
                except Exception as e:
                    pd.warnings.append({"code": "render_failed", "message": repr(e)})
                    self.downgrade("partial", "第 %d 页渲染失败，无法 OCR" % pd.pno)
                    continue
                if lang is None:
                    lang = self._pick_lang(g, langs, tmpdir)
                    self.ocr_lang_used = lang
                pd.ocr = {"reason": why, "lang": lang, "dpi": self.dpi, "preprocess": steps, "angle": angle}
                jobs[ex.submit(run_tesseract, g, lang, self.dpi, tmpdir)] = (pd, angle, g.size)
                while len(jobs) >= workers + 1:
                    self._collect_ocr(jobs, cf, wait_one=True)
            while jobs:
                self._collect_ocr(jobs, cf, wait_one=True)
        if self.ocr_lang_used is None:
            self.ocr_lang_used = lang

    def _pick_lang(self, g, langs, tmpdir):
        base = "eng" if "eng" in langs else langs[0]
        try:
            w, h = g.size
            crop = g.crop((0, int(h * 0.1), w, int(h * 0.45)))
            rows, _, _ = run_tesseract(crop, base, self.dpi, tmpdir, timeout=90)
            confs = [r[5] for r in rows if r[5] >= 0]
            mc = sum(confs) / len(confs) if confs else 0
            if mc >= 62 or "chi_sim" not in langs:
                return base
            rows2, _, _ = run_tesseract(crop, "chi_sim+eng", self.dpi, tmpdir, timeout=120)
            confs2 = [r[5] for r in rows2 if r[5] >= 0]
            mc2 = sum(confs2) / len(confs2) if confs2 else 0
            cjk = sum(1 for r in rows2 for ch in r[6] if is_cjk(ch))
            if mc2 > mc + 5 and cjk >= 10:
                return "chi_sim+eng"
        except Exception:
            pass
        return base

    def _collect_ocr(self, jobs, cf, wait_one=True):
        done, _ = cf.wait(list(jobs.keys()), return_when=cf.FIRST_COMPLETED)
        for fut in done:
            pd, angle, size = jobs.pop(fut)
            try:
                rows, lboxes, err = fut.result()
            except Exception as e:
                pd.warnings.append({"code": "ocr_failed", "message": repr(e)})
                self.downgrade("partial", "第 %d 页 OCR 失败" % pd.pno)
                continue
            words = ocr_words_from_rows(rows, lboxes, self.dpi, angle, size, pd)
            confs = [w.conf for w in words if w.conf is not None and w.conf >= 0]
            pd.words = words
            pd.rot_words = []
            pd.source = "ocr"
            pd.nchars = sum(len(w.text) for w in words)
            mc = round(sum(confs) / len(confs), 1) if confs else None
            low = [w for w in words if w.conf is not None and 0 <= w.conf < 60]
            pd.ocr.update({"mean_conf": mc, "n_words": len(words), "n_low_conf": len(low),
                           "low_conf_words": [{"text": w.text, "conf": w.conf, "bbox": rbox(w.bbox())}
                                              for w in low[:60]]})
            if not words:
                pd.warnings.append({"code": "ocr_empty", "message": "OCR 未识别出文字"})
            elif mc is not None and mc < 70:
                pd.warnings.append({"code": "low_ocr_confidence", "message": "OCR 平均置信度 %.1f，结果需人工核对" % mc})
                self.downgrade("partial", "第 %d 页 OCR 置信度低（%.1f）" % (pd.pno, mc))

    # -- page-level analysis --------------------------------------------------
    def remove_line_numbers(self, pd):
        cands = [w for w in pd.words if w.text.isdigit() and len(w.text) <= 4]
        if len(cands) < 8 or len(pd.words) < 40:
            return
        groups = collections.defaultdict(list)
        for w in cands:
            groups[int(round(((w.x0 + w.x1) / 2) / 6.0))].append(w)
        removed = set()
        keys = sorted(groups)
        for k in keys:
            g = groups[k] + groups.get(k + 1, [])
            if len(g) < 8:
                continue
            g = sorted(set(g), key=lambda w: w.y0)
            spread = (g[-1].y0 - g[0].y0) / pd.height
            if spread < 0.3:
                continue
            nums = [int(w.text) for w in g]
            inc = sum(1 for a, b in zip(nums, nums[1:]) if 0 < b - a <= 5)
            if inc < 0.7 * (len(nums) - 1):
                continue
            iso = 0
            for w in g:
                near = [x for x in pd.words if x is not w and abs(x.base - w.base) < 0.4 * w.size and
                        max(x.x0 - w.x1, w.x0 - x.x1) < 0.55 * w.size]
                if not near:
                    iso += 1
            if iso < 0.8 * len(g):
                continue
            removed.update(id(w) for w in g)
            pd.furniture.append({"kind": "line_numbers", "text": "%s…%s" % (g[0].text, g[-1].text),
                                 "bbox": rbox(union([w.bbox() for w in g]))})
            self.lineno_cols.append(statistics.median((w.x0 + w.x1) / 2 for w in g))
        if removed:
            pd.words = [w for w in pd.words if id(w) not in removed]

    def remove_line_numbers_doc(self):
        """Second pass: strip isolated integers sitting in a confirmed line-number column on any page."""
        cols = getattr(self, "lineno_cols", [])
        if not cols:
            return
        for pd in self.pages:
            rm = []
            for w in pd.words:
                if not (w.text.isdigit() and len(w.text) <= 4):
                    continue
                cx = (w.x0 + w.x1) / 2
                if not any(abs(cx - c) <= 5 for c in cols):
                    continue
                near = [x for x in pd.words if x is not w and abs(x.base - w.base) < 0.4 * w.size and
                        max(x.x0 - w.x1, w.x0 - x.x1) < 0.55 * w.size]
                if not near:
                    rm.append(w)
            if rm:
                ids = set(id(w) for w in rm)
                pd.words = [w for w in pd.words if id(w) not in ids]
                pd.furniture.append({"kind": "line_numbers", "text": "%s…%s" % (rm[0].text, rm[-1].text),
                                     "bbox": rbox(union([w.bbox() for w in rm]))})

    def dedupe_words(self, pd):
        """Drop words printed twice at (almost) the same place (fake bold / overprinting)."""
        seen = collections.defaultdict(list)
        keep = []
        dropped = 0
        for w in pd.words:
            boxes = seen[w.text]
            b = w.bbox()
            if any(inter_area(b, o) > 0.7 * max(1e-6, min(area(b), area(o))) for o in boxes):
                dropped += 1
                continue
            boxes.append(b)
            keep.append(w)
        if dropped:
            pd.words = keep
            if dropped >= 5:
                pd.warnings.append({"code": "overprinted_text", "message": "去除了 %d 个重复绘制的词（伪粗体/叠印）" % dropped})

    def handle_rotated(self, pd):
        W = pd.width
        keep = []
        margin = []
        for w in pd.rot_words:
            if w.x1 < 0.1 * W or w.x0 > 0.9 * W:
                margin.append(w)
            else:
                keep.append(w)
        if margin:
            groups = collections.defaultdict(list)
            for w in margin:
                groups[(int(w.x0 // 20), w.rot)].append(w)
            for g in groups.values():
                g.sort(key=lambda w: (w.y1 if w.rot == 90 else -w.y0), reverse=(g[0].rot == 90))
                pd.furniture.append({"kind": "margin", "text": " ".join(w.text for w in g),
                                     "bbox": rbox(union([w.bbox() for w in g]))})
        pd.rot_words = keep

    def maybe_rotate_page(self, pd):
        """Pages whose text is mostly rotated 90°: analyse in a rotated frame."""
        nrot = sum(len(w.text) for w in pd.rot_words if w.rot in (90, 270))
        nh = sum(len(w.text) for w in pd.words)
        if nrot < 200 or nh > 0.25 * nrot:
            return
        rot = collections.Counter(w.rot for w in pd.rot_words if w.rot in (90, 270)).most_common(1)[0][0]
        W, H = pd.width, pd.height
        if rot == 90:      # text runs bottom->top
            fwd = lambda b: (H - b[3], b[0], H - b[1], b[2])
            inv = lambda b: (b[1], H - b[2], b[3], H - b[0])
        else:              # text runs top->bottom
            fwd = lambda b: (b[1], W - b[2], b[3], W - b[0])
            inv = lambda b: (W - b[3], b[0], W - b[1], b[2])
        new_words = []
        for w in pd.rot_words:
            if w.rot != rot:
                continue
            x0, y0, x1, y1 = fwd(w.bbox())
            nw = Word(w.text, x0, y0, x1, y1, w.size, w.font, w.bold, w.italic, w.mono, w.mathf,
                      base=None, lid=w.lid, segs=w.segs, conf=w.conf)
            nw.base = y1 - 0.22 * (y1 - y0)
            new_words.append(nw)
        pd.xf = {"rot": rot, "inv": inv, "fwd": fwd}
        pd.words = new_words
        pd.rot_words = []
        pd.width, pd.height = H, W
        pd.images = [fwd(b) for b in pd.images]
        pd.gboxes = [fwd(b) for b in pd.gboxes]
        hr, vr = [], []
        for x0, y, x1 in pd.hrules:
            b = fwd((x0, y, x1, y))
            vr.append(((b[0] + b[2]) / 2, b[1], b[3]))
        for x, y0, y1 in pd.vrules:
            b = fwd((x, y0, x, y1))
            hr.append((b[0], (b[1] + b[3]) / 2, b[2]))
        pd.hrules, pd.vrules = hr, vr
        pd.warnings.append({"code": "rotated_content", "message": "页面内容旋转 %d°，已在旋转坐标系中分析，bbox 已换回原页坐标" % rot})

    def rotated_lines(self, pd):
        """Non-margin rotated text (axis titles, rotated table headers) as standalone lines."""
        out = []
        groups = collections.defaultdict(list)
        for w in pd.rot_words:
            groups[(w.lid, w.rot)].append(w)
        for (lid, rot), ws in groups.items():
            if rot in (90,) or 45 <= rot <= 135:
                ws.sort(key=lambda w: -w.y1)
            elif 225 <= rot <= 315:
                ws.sort(key=lambda w: w.y0)
            else:
                ws.sort(key=lambda w: -w.x1)
            ln = Line(ws)
            ln.words = ws
            ln.text = " ".join(w.text for w in ws)
            ln.meta["rotated"] = rot
            out.append(ln)
        return out

    def compute_frames(self, pd):
        body = self.body_size
        prose = [l for l in pd.lines if not l.used and len(l.text) >= 25 and abs(l.size - body) <= 0.18 * body]
        frames = []
        if len(prose) >= 4:
            xs = sorted(prose, key=lambda l: l.x0)
            clusters = [[xs[0]]]
            for l in xs[1:]:
                if l.x0 - clusters[-1][-1].x0 <= 6.0:
                    clusters[-1].append(l)
                else:
                    clusters.append([l])
            for c in clusters:
                if len(c) < max(3, 0.1 * len(prose)):
                    continue
                x0c = min(l.x0 for l in c)
                sub = collections.Counter(int(round(l.x1 / 6.0)) for l in c if l.x1 - x0c > 60)
                for key, cnt in sub.most_common(3):
                    if cnt >= max(2, 0.22 * len(c)):
                        xx = [l.x1 for l in c if int(round(l.x1 / 6.0)) in (key - 1, key, key + 1)]
                        frames.append((x0c, max(xx)))
        frames = sorted(set((round(a, 1), round(b, 1)) for a, b in frames))
        merged = []
        for f in frames:
            if merged and abs(f[0] - merged[-1][0]) < 8 and abs(f[1] - merged[-1][1]) < 12:
                merged[-1] = (min(f[0], merged[-1][0]), max(f[1], merged[-1][1]))
            else:
                merged.append(f)
        pd.frames = merged
        disjoint = []
        for f in sorted(merged, key=lambda f: f[1] - f[0]):
            if all(ov1(f[0], f[1], g[0], g[1]) < 0.1 * (f[1] - f[0]) for g in disjoint):
                disjoint.append(f)
        pd.columns = max(1, len(disjoint))

    def frame_for(self, pd, box, frames=None):
        if frames is None:
            frames = list(pd.frames or []) + [f for f in getattr(self, "doc_frames", []) if f not in (pd.frames or [])]
        cx = (box[0] + box[2]) / 2
        best = None
        for group in ((pd.frames or []), frames):
            for f in group:
                if f[0] - 6 <= box[0] and box[2] <= f[1] + 6:
                    if best is None or (f[1] - f[0]) < (best[1] - best[0]):
                        best = f
            if best is not None:
                return best
        if best is None:
            for f in frames:
                if f[0] - 4 <= cx <= f[1] + 4:
                    if best is None or (f[1] - f[0]) > (best[1] - best[0]):
                        best = f
        return best

    # caption detection on lines ------------------------------------------
    def caption_match(self, text):
        m = RE_CAPTION.match(text or "")
        if not m:
            return None
        kind_raw = m.group("kind")
        rest = m.group("rest") or ""
        k = kind_raw.lower().split()[-1] if not is_cjk(kind_raw[:1]) else kind_raw
        kind = CAPTION_KIND.get(k.rstrip(".") if k.rstrip(".") in CAPTION_KIND else k, None)
        if kind is None:
            kind = CAPTION_KIND.get(k, "Figure" if "fig" in kind_raw.lower() else
                                    ("Table" if "tab" in kind_raw.lower() else kind_raw.title()))
        if kind_raw.lower().startswith(("supplementary", "supp", "extended", "appendix")):
            kind = "Table" if "tab" in kind_raw.lower() else "Figure"
        num = m.group("num")
        r = rest.lstrip()
        if not r:
            delim = "eol"
        elif r[0] in ":.：|—–-":
            delim = r[0]
            if delim == "." and re.match(r"^\.\s*[a-z]", r):
                return None
        elif r[0].isupper() or is_cjk(r[0]) or r[0] in "(（“\"":
            delim = "space"
            after = re.sub(r"^[(（][^)）]{0,40}[)）]\s*", "", r)
            if after[:1].islower() or re.match(r"^(and|or|to|in|of|is|are|was|were|shows?|presents?)\b", after):
                return None
        else:
            return None
        if kind in ("Figure", "Table") and delim == "space" and not is_cjk(r[:1]) and re.match(r"^[A-Z][a-z]+s\b", r) \
                and r.split()[0].lower() in ("shows", "presents", "lists", "summarizes", "reports", "compares",
                                             "illustrates", "depicts", "gives", "provides", "contains"):
            return None
        return {"kind": kind, "num": num, "label": "%s %s" % (kind, num), "delim": delim}

    def detect_captions(self, pd):
        caps = []
        lines = sorted([l for l in pd.lines if not l.used], key=lambda l: (l.y0, l.x0))
        for i, l in enumerate(lines):
            m = self.caption_match(l.text)
            if not m:
                continue
            # previous line directly above, continuing a sentence -> inline reference
            prev = None
            for p in reversed(lines[:i]):
                if p.y1 <= l.y0 + 1 and ov1(p.x0, p.x1, l.x0, l.x1) > 0.3 * min(p.w, l.w) and l.y0 - p.y1 < 0.9 * l.size:
                    prev = p
                    break
            if prev is not None:
                same_row = [x for x in lines if abs(x.base - prev.base) < 0.4 * prev.size and
                            ov1(x.x0, x.x1, prev.x0 - 15, prev.x1 + 15) > 0]
                prose_prev = (len(same_row) == 1 and -3 < prev.x0 - l.x0 < 2.5 * l.size and len(prev.words) >= 5 and
                              abs(prev.size - l.size) < 0.1 * l.size)
                if prose_prev and not ends_sentence(prev.text) and m["delim"] not in (":", "|", "eol") \
                        and not l.words[0].bold:
                    continue
            if m["delim"] == "eol" and len(l.text) > 14:
                continue
            caps.append((l, m))
        groups = []
        used = set()
        for l, m in caps:
            if id(l) in used:
                continue
            grp = [l]
            used.add(id(l))
            last = l
            for c in sorted([x for x in pd.lines if not x.used and x.y0 >= l.y1 - 1 and id(x) not in used],
                            key=lambda x: (x.y0, x.x0)):
                gap = c.y0 - last.y1
                if gap > 0.75 * max(c.size, last.size):
                    if c.y0 - last.y1 > 2.0 * last.size:
                        break
                    continue
                if gap < -0.4 * c.size:
                    continue
                if not (ov1(c.x0, c.x1, l.x0 - 4, max(x.x1 for x in grp) + 4) > 0.5 * min(c.w, l.w) or
                        (abs(c.x0 - l.x0) < 3 * c.size and c.x0 < max(x.x1 for x in grp))):
                    continue
                if abs(c.size - last.size) > 0.18 * last.size:
                    break
                if self.caption_match(c.text) and any(c is x for x, _ in caps):
                    break
                # same band has several fragments in caption range -> table rows start
                band = [x for x in pd.lines if not x.used and abs(x.base - c.base) < 0.4 * c.size and x is not c
                        and ov1(x.x0, x.x1, l.x0 - 4, max(g.x1 for g in grp) + 4) > 0]
                if band and m["kind"] == "Table" and m["delim"] != "eol" and len(grp) >= 1 and not grp[-1].text.endswith("-"):
                    if gap > 0.4 * c.size or (len(grp) == 1 and len(l.text) < 25):
                        break
                if band:
                    break
                grp.append(c)
                used.add(id(c))
                last = c
            for x in grp:
                x.used = True
                x.kind = "caption"
            u = Unit(grp, "caption", meta=dict(m))
            groups.append(u)
        return groups

    # tables -------------------------------------------------------------------
    def line_is_prose(self, l, width_ref, body):
        nw = len(l.words)
        return (nw >= 7 and l.w >= 0.35 * width_ref and abs(l.size - body) <= 0.15 * body and
                sum(1 for w in l.words if re.fullmatch(r"[a-z][a-z\-]{2,}[,.;:]?", w.text)) >= 4)

    def band_is_prose(self, b, xr0, xr1, body):
        ls = b["lines"]
        if len(ls) == 1:
            return self.line_is_prose(ls[0], 0.5 * (xr1 - xr0), body)
        return any(self.line_is_prose(l, 0.5 * (xr1 - xr0), body) and l.w >= 0.3 * (xr1 - xr0) for l in ls)

    def band_is_parallel_prose(self, band, pd, body):
        """Recognize independent short sentences aligned with separate body columns."""
        if pd.columns < 2 or len(band["lines"]) < 2:
            return False
        occupied = set()
        for line in band["lines"]:
            if len(line.words) < 6 or not line.text.rstrip().endswith((".", "?", "!", "。", "？", "！")):
                continue
            if abs(line.size - body) > 0.15 * body:
                continue
            if sum(bool(re.fullmatch(r"[a-z][a-z-]{2,}[,.!?;:]?", word.text, re.I)) for word in line.words) < 4:
                continue
            frame = self.frame_for(pd, line.bbox(), pd.frames)
            if frame and abs(line.x0 - frame[0]) <= 8 and line.w >= 0.65 * (frame[1] - frame[0]):
                occupied.add(frame)
        ordered = sorted(occupied)
        return any(right[0] - left[1] > 6 for left, right in zip(ordered, ordered[1:]))

    def grow_table_region(self, pd, cap, direction, xr0, xr1, avoid):
        body = self.body_size
        H = pd.height
        start = cap.y1 if direction == "below" else cap.y0
        rules = [r for r in pd.hrules if ov1(r[0], r[2], xr0 - 20, xr1 + 20) >= 0.5 * min(r[2] - r[0], xr1 - xr0)
                 and (r[2] - r[0]) >= 0.25 * (xr1 - xr0)]
        if direction == "below":
            rd = sorted([r for r in rules if r[1] >= start - 2 and r[1] <= start + 0.75 * H], key=lambda r: r[1])
        else:
            rd = sorted([r for r in rules if r[1] <= start + 2 and r[1] >= start - 0.75 * H], key=lambda r: -r[1])
        if rd and abs(rd[0][1] - start) <= 3.2 * body:
            xr0 = min(rd[0][0], cap.x0) - 2
            xr1 = max(rd[0][2], cap.x1) + 2
        cand = [l for l in pd.lines if not l.used and id(l) not in avoid and
                ov1(l.x0, l.x1, xr0, xr1) > 0.6 * max(0.5, l.w)]
        bands = group_bands(cand)
        if direction == "below":
            bands = sorted([b for b in bands if b["y0"] >= start - 1.5], key=lambda b: b["y0"])
        else:
            bands = sorted([b for b in bands if b["y1"] <= start + 1.5], key=lambda b: -b["y1"])
        # rule-bounded extent
        bound = None
        if rd and abs(rd[0][1] - start) <= 3.2 * body:
            r0 = rd[0]
            rd = [r0] + [r for r in rd[1:] if ov1(r[0], r[2], r0[0], r0[2]) >= 0.8 * max(r[2] - r[0], r0[2] - r0[0]) or
                         (ov1(r[0], r[2], r0[0], r0[2]) >= 0.8 * (r[2] - r[0]) and (r[2] - r[0]) >= 0.25 * (r0[2] - r0[0]))]
        if rd and abs(rd[0][1] - start) <= 3.2 * body and len(rd) >= 2:
            first = rd[0][1]
            last_ok = None
            for r in rd[1:]:
                lo, hi = sorted((first if last_ok is None else last_ok, r[1]))
                inside = [b for b in bands if b["y0"] >= lo - 1 and b["y1"] <= hi + 1]
                prose_inside = [b for b in inside if self.band_is_prose(b, xr0, xr1, body)]
                if prose_inside and len(prose_inside) >= max(2, 0.6 * len(inside)):
                    break
                if abs(r[1] - (first if last_ok is None else last_ok)) > 0.6 * H:
                    break
                last_ok = r[1]
            if last_ok is not None:
                bound = tuple(sorted((first, last_ok)))
        stops = [c for c in getattr(pd, "captions", []) if c is not cap and ov1(c.x0, c.x1, xr0, xr1) > 0]
        if direction == "below":
            stop_y = min([c.y0 for c in stops if c.y0 >= start - 1] or [1e9])
            bands = [b for b in bands if b["y1"] <= stop_y + 1]
        else:
            stop_y = max([c.y1 for c in stops if c.y1 <= start + 1] or [-1e9])
            bands = [b for b in bands if b["y0"] >= stop_y - 1]
        if bound:
            bound = (max(bound[0], stop_y) if direction == "above" else bound[0],
                     min(bound[1], stop_y) if direction == "below" else bound[1])
            if bound[1] - bound[0] < 4:
                bound = None
        region = []
        last = start
        for b in bands:
            if bound and bound[0] - 1.5 <= b["y0"] and b["y1"] <= bound[1] + 1.5:
                region.append(b)
                last = b["y1"] if direction == "below" else b["y0"]
                continue
            if bound:
                # beyond the bounded table: only accept table notes right after it
                break
            gap = (b["y0"] - last) if direction == "below" else (last - b["y1"])
            if region and gap > 2.6 * body:
                break
            if not region and gap > 4.0 * body:
                break
            if any(self.caption_match(l.text) for l in b["lines"]):
                break
            if self.band_is_parallel_prose(b, pd, body):
                break
            if self.band_is_prose(b, xr0, xr1, body) and (not region or gap > 0.45 * body):
                break
            if len(b["lines"]) == 1 and self.heading_like(b["lines"][0]) and not region:
                break
            region.append(b)
            last = b["y1"] if direction == "below" else b["y0"]
        if not region:
            return None
        multi = sum(1 for b in region if len(b["lines"]) >= 2)
        lines = [l for b in region for l in b["lines"]]
        box = union([l.bbox() for l in lines])
        if bound:
            box = (min(box[0], xr0 if rd else box[0]), min(box[1], bound[0]), max(box[2], xr1 if rd else box[2]),
                   max(box[3], bound[1]))
            rx = [r for r in rd if bound[0] - 1 <= r[1] <= bound[1] + 1]
            if rx:
                box = (min(r[0] for r in rx), box[1], max(r[2] for r in rx), box[3])
        inner_rules = [r for r in pd.hrules if box[1] - 2 <= r[1] <= box[3] + 2 and ov1(r[0], r[2], box[0], box[2]) > 0]
        score = multi * 2 + len(inner_rules) + (3 if bound else 0)
        if multi < 2 and not (bound and len(region) >= 2):
            return None
        gap = (box[1] - cap.y1) if direction == "below" else (cap.y0 - box[3])
        return {"box": box, "lines": lines, "bands": region, "score": score, "rules": inner_rules,
                "direction": direction, "bounded": bool(bound), "gap": gap}

    def table_xrange(self, pd, cap):
        fr = self.frame_for(pd, cap.bbox())
        if cap.x1 - cap.x0 > 0.62 * pd.width or fr is None:
            xr0 = min([f[0] for f in (pd.frames or self.doc_frames)] or [cap.x0])
            xr1 = max([f[1] for f in (pd.frames or self.doc_frames)] or [cap.x1])
            return min(xr0, cap.x0), max(xr1, cap.x1), fr
        return fr[0], fr[1], fr

    def decide_caption_sides(self):
        """Vote, over the whole document, whether table bodies sit below or above their captions."""
        votes = collections.Counter()
        for pd in self.pages:
            for cap in getattr(pd, "captions", []):
                if cap.meta.get("kind") != "Table":
                    continue
                xr0, xr1, fr = self.table_xrange(pd, cap)
                rb = self.grow_table_region(pd, cap, "below", xr0, xr1, set())
                ra = self.grow_table_region(pd, cap, "above", xr0, xr1, set())
                if rb and ra:
                    if rb["gap"] + 2 < ra["gap"]:
                        votes["below"] += 1
                    elif ra["gap"] + 2 < rb["gap"]:
                        votes["above"] += 1
                elif rb:
                    votes["below"] += 0.5
                elif ra:
                    votes["above"] += 0.5
        self.table_dir = "above" if votes["above"] > votes["below"] else "below"
        self.caption_votes = dict(votes)

    def detect_tables(self, pd, captions):
        body = self.body_size
        tables = []
        avoid = set(id(l) for c in captions for l in c.lines)
        pref = getattr(self, "table_dir", "below")
        order = (pref, "above" if pref == "below" else "below")
        for cap in sorted([c for c in captions if c.meta.get("kind") == "Table"], key=lambda c: c.y0):
            xr0, xr1, fr = self.table_xrange(pd, cap)
            cands = []
            for d in order:
                reg = self.grow_table_region(pd, cap, d, xr0, xr1, avoid)
                if reg:
                    cands.append(reg)
            if not cands and pd.frames and fr is not None and (xr1 - xr0) < 0.6 * pd.width:
                xr0 = min(f[0] for f in pd.frames)
                xr1 = max(f[1] for f in pd.frames)
                for d in order:
                    reg = self.grow_table_region(pd, cap, d, xr0, xr1, avoid)
                    if reg:
                        cands.append(reg)
            if not cands:
                # image table?
                img = None
                for b in pd.images + pd.gboxes:
                    if ov1(b[0], b[2], cap.x0, cap.x1) > 0.3 * min(b[2] - b[0], cap.x1 - cap.x0):
                        d = min(abs(b[1] - cap.y1), abs(cap.y0 - b[3]))
                        if d < 4 * body and area(b) > 3000:
                            img = b
                            break
                t = {"caption_unit": cap, "box": img, "lines": [], "grid": None, "image_table": bool(img),
                     "method": "image" if img else "none", "notes": []}
                if img:
                    t["notes"].append("表格为图片，未在文字层找到单元格文本")
                    self._ocr_image_table(pd, t)
                else:
                    t["notes"].append("找到表题注，但未能定位表格区域（可能在其他页或为非常规版式）")
                tables.append(t)
                continue
            reg = cands[0] if cands[0]["direction"] == pref else max(cands, key=lambda r: r["score"])
            words = [w for l in reg["lines"] for w in l.words]
            grid = build_grid(words, reg["rules"], [v for v in pd.vrules if reg["box"][1] - 2 <= (v[1] + v[2]) / 2 <= reg["box"][3] + 2],
                              reg["box"], body)
            for l in reg["lines"]:
                l.used = True
                l.kind = "table"
            # table notes directly after the table
            notes_lines = []
            last_y = reg["box"][3]
            for l in sorted([l for l in pd.lines if not l.used and l.y0 >= last_y - 1], key=lambda l: l.y0):
                if l.y0 - last_y > 1.3 * body or l.size > 0.95 * body:
                    break
                if ov1(l.x0, l.x1, reg["box"][0], reg["box"][2]) <= 0:
                    continue
                if not notes_lines and not re.match(r"^\s*(note|notes|source|\*|†|‡|§|[a-z]\s|注)", l.text, re.I):
                    break
                notes_lines.append(l)
                last_y = l.y1
            for l in notes_lines:
                l.used = True
                l.kind = "table_note"
            tables.append({"caption_unit": cap, "box": reg["box"], "lines": reg["lines"], "grid": grid,
                           "image_table": False, "method": ("rules+" if reg["rules"] else "") + "text-gaps",
                           "notes": (grid or {}).get("notes", []), "note_lines": notes_lines,
                           "direction": reg["direction"]})
        # captionless ruled tables (e.g. continuation pages)
        tables.extend(self._captionless_tables(pd))
        return tables

    def _captionless_tables(self, pd):
        body = self.body_size
        out = []
        rules = sorted([r for r in pd.hrules if (r[2] - r[0]) >= 0.25 * pd.width], key=lambda r: r[1])
        if len(rules) < 2:
            return out
        i = 0
        while i < len(rules) - 1:
            a = rules[i]
            j = i + 1
            best = None
            while j < len(rules) and rules[j][1] - a[1] < 0.7 * pd.height:
                b = rules[j]
                if ov1(a[0], a[2], b[0], b[2]) < 0.7 * min(a[2] - a[0], b[2] - b[0]):
                    j += 1
                    continue
                inside = [l for l in pd.lines if not l.used and a[1] - 1 <= l.y0 and l.y1 <= b[1] + 1 and
                          ov1(l.x0, l.x1, a[0], a[2]) > 0.6 * l.w]
                bands = group_bands(inside)
                multi = [bd for bd in bands if len(bd["lines"]) >= 3]
                prose = [bd for bd in bands if self.band_is_prose(bd, a[0], a[2], body)]
                if len(multi) >= 2 and len(prose) <= 0.2 * len(bands):
                    best = (j, inside, bands)
                elif prose and len(prose) > 0.3 * len(bands):
                    break
                j += 1
            if best:
                j, inside, bands = best
                b = rules[j]
                box = (min(a[0], b[0]), a[1], max(a[2], b[2]), b[1])
                words = [w for l in inside for w in l.words]
                rr = [r for r in pd.hrules if box[1] - 2 <= r[1] <= box[3] + 2]
                grid = build_grid(words, rr, [v for v in pd.vrules if box[1] - 2 <= (v[1] + v[2]) / 2 <= box[3] + 2], box, body)
                if grid and grid["n_cols"] >= 2 and grid["n_rows"] >= 2:
                    for l in inside:
                        l.used = True
                        l.kind = "table"
                    out.append({"caption_unit": None, "box": box, "lines": inside, "grid": grid, "image_table": False,
                                "method": "rules+text-gaps (no caption)", "notes": ["未找到表题注（可能是续表或无题表格）"]})
                i = j + 1
            else:
                i += 1
        return out

    def _ocr_image_table(self, pd, t):
        if self.ocr_mode == "off" or not t.get("box"):
            return
        if self.tess is None:
            self.tess = tesseract_info()
        if not self.tess or time.time() > self.t0 + self.time_budget:
            t["notes"].append("OCR 不可用或超时，图片表格未识别")
            return
        try:
            box = t["box"]
            dpi = 400
            img = self.render(pd.pno, dpi, clip=box)
            g, steps, angle = preprocess_for_ocr(img)
            lang = self.ocr_lang_used or ("eng" if "eng" in (self.tess.get("langs") or []) else "eng")
            rows, lboxes, _ = run_tesseract(g, lang, dpi, self.work_dir or tempfile.gettempdir(), psm=6)
            saved_xf = pd.xf
            words = ocr_words_from_rows(rows, lboxes, dpi, 0.0, g.size, pd)
            pd.xf = saved_xf
            for w in words:
                w.x0 += box[0]
                w.x1 += box[0]
                w.y0 += box[1]
                w.y1 += box[1]
                w.base += box[1]
            grid = build_grid(words, [], [], box, statistics.median([w.size for w in words]) if words else 8)
            if grid:
                t["grid"] = grid
                t["method"] = "image+ocr"
                confs = [w.conf for w in words if w.conf is not None and w.conf >= 0]
                t["ocr_conf"] = round(sum(confs) / len(confs), 1) if confs else None
                t["notes"].append("图片表格经 OCR 识别（平均置信度 %s），请按 ocr_conf 复核" % t.get("ocr_conf"))
        except Exception as e:
            t["notes"].append("图片表格 OCR 失败：%r" % (e,))

    # figures ------------------------------------------------------------------
    def detect_figures(self, pd, captions, tables):
        body = self.body_size
        W, H = pd.width, pd.height
        tboxes = [t["box"] for t in tables if t.get("box")]
        boxes = []
        rule_boxes = [(x0, y - 0.5, x1, y + 0.5) for x0, y, x1 in pd.hrules] + \
                     [(x - 0.5, y0, x + 0.5, y1) for x, y0, y1 in pd.vrules]
        for b in pd.gboxes + pd.images + rule_boxes:
            if any(inter_area(expand(b, 1), tb) > 0.5 * area(expand(b, 1)) for tb in tboxes):
                continue
            if area(b) > 0.9 * W * H:
                continue
            boxes.append(b)
        regions = cluster_boxes(boxes, 7.0)
        fr_all = pd.frames or self.doc_frames
        if fr_all:
            lo_x = min(f[0] for f in fr_all) - 24
            hi_x = max(f[1] for f in fr_all) + 24
            regions = [(max(r[0], lo_x), r[1], min(r[2], hi_x), r[3]) for r in regions if min(r[2], hi_x) - max(r[0], lo_x) > 4]
        good = []
        tabular_regs = set()
        for r in regions:
            wd, ht = r[2] - r[0], r[3] - r[1]
            if wd < 12 or ht < 12 or area(r) < 700:
                continue
            inside = [l for l in pd.lines if not l.used and center_in(expand(r, 2), l.bbox())]
            prose = [l for l in inside if len(l.words) >= 7 and abs(l.size - body) <= 0.12 * body]
            tcov = sum(area(l.bbox()) for l in inside) / max(1.0, area(r))
            if len(prose) >= 3 and tcov > 0.2:
                continue
            bands = group_bands(inside)
            tabular = False
            if not any(inter_area(r, im) > 0.3 * area(r) for im in pd.images):
                if sum(1 for b in bands if len(b["lines"]) >= 3) >= 3 and len(prose) == 0 and tcov > 0.15:
                    tabular = True
            good.append(r)
            if tabular:
                tabular_regs.add(r)
        figcaps = sorted([c for c in captions if c.meta.get("kind") in ("Figure", "Scheme", "Chart", "Plate")],
                         key=lambda c: c.y0)
        figures = []
        assigned = set()
        for cap in figcaps:
            fr = self.frame_for(pd, cap.bbox())
            cx0, cx1 = (fr if (fr and cap.x1 - cap.x0 < 0.62 * W) else (0, W))
            cx0, cx1 = min(cx0, cap.x0), max(cx1, cap.x1)
            # regions that run past the caption (invisible clip/background paths) are clipped at it
            for i, r in enumerate(good):
                if i in assigned or ov1(r[0], r[2], cap.x0, cap.x1) <= 0.3 * (cap.x1 - cap.x0):
                    continue
                if r[1] < cap.y0 - 20 and r[3] > cap.y0 + 1 and (cap.y0 - r[1]) > 0.5 * (r[3] - r[1]):
                    good[i] = (r[0], r[1], r[2], cap.y0 - 1.0)
                elif r[3] > cap.y1 + 20 and r[1] < cap.y1 - 1 and (r[3] - cap.y1) > 0.5 * (r[3] - r[1]):
                    good[i] = (r[0], cap.y1 + 1.0, r[2], r[3])
            above = [r for i, r in enumerate(good) if i not in assigned and r[3] <= cap.y0 + 6 and
                     ov1(r[0], r[2], cx0, cx1) > 0.3 * (r[2] - r[0]) and cap.y0 - r[3] < 0.6 * H]
            below = [r for i, r in enumerate(good) if i not in assigned and r[1] >= cap.y1 - 6 and
                     ov1(r[0], r[2], cx0, cx1) > 0.3 * (r[2] - r[0]) and r[1] - cap.y1 < 0.35 * H]
            pick = []
            for cand, d in ((above, "above"), (below, "below")):
                if not cand:
                    continue
                cand = sorted(cand, key=lambda r: (cap.y0 - r[3]) if d == "above" else (r[1] - cap.y1))
                near = cand[0]
                dist = (cap.y0 - near[3]) if d == "above" else (near[1] - cap.y1)
                if dist > 5.5 * body + 0.05 * H:
                    continue
                stack = [near]
                for r in cand[1:]:
                    if ov1(r[1], r[3], near[1], near[3]) > 0.3 * min(r[3] - r[1], near[3] - near[1]):
                        stack.append(r)
                rowbox = union(stack)
                top = rowbox[1] if d == "above" else rowbox[3]
                for r in cand[1:]:
                    if r in stack:
                        continue
                    # no prose lines between r and the current stack
                    lo, hi = (r[3], top) if d == "above" else (top, r[1])
                    between = [l for l in pd.lines if not l.used and lo - 1 <= l.y0 and l.y1 <= hi + 1 and
                               ov1(l.x0, l.x1, cx0, cx1) > 0 and len(l.words) >= 7]
                    if between or abs(lo - hi) > 0.25 * H:
                        continue
                    stack.append(r)
                    top = min(top, r[1]) if d == "above" else max(top, r[3])
                pick = stack
                break
            for r in pick:
                assigned.add(good.index(r))
            region = union(pick) if pick else None
            figures.append({"caption_unit": cap, "box": region, "notes": [] if region else
                            ["找到图题注但未检测到图形区域（可能是纯文字图或位于其他页）"]})
        for i, r in enumerate(good):
            if i in assigned or r in tabular_regs:
                continue
            if area(r) >= 0.02 * W * H:
                figures.append({"caption_unit": None, "box": r, "notes": ["未匹配到题注的图形区域"]})
        # absorb label-like lines around / inside each figure region (no cascading into body text)
        for f in figures:
            r = f["box"]
            if not r:
                continue
            cap = f.get("caption_unit")
            if cap is not None:
                fr = self.frame_for(pd, cap.bbox())
                xs = (min(r[0], cap.x0, fr[0] if fr and cap.x1 - cap.x0 < 0.62 * W else r[0]) - 3,
                      max(r[2], cap.x1, fr[1] if fr and cap.x1 - cap.x0 < 0.62 * W else r[2]) + 3)
            else:
                xs = (r[0] - 3, r[2] + 3)
            inside = []
            box = r
            for it in range(6):
                changed = False
                for l in pd.lines:
                    if l.used or l in inside:
                        continue
                    if not (xs[0] <= l.x0 and l.x1 <= xs[1]):
                        continue
                    prose = (len(l.words) >= 6 and abs(l.size - body) < 0.15 * body and len(l.text) > 30 and
                             sum(1 for w in l.words if re.fullmatch(r"[a-z]{3,}[,.;:]?", w.text)) >= 3)
                    if prose:
                        continue
                    if center_in(expand(r, 2.0), l.bbox()):
                        inside.append(l)
                        changed = True
                        continue
                    if cap is not None and ov1(l.x0, l.x1, box[0], box[2]) > 0.5 * l.w and len(l.words) <= 8 and (
                            (box[3] - 1 <= l.y0 and l.y1 <= cap.y0 + 1) or (cap.y1 - 1 <= l.y0 and l.y1 <= box[1] + 1)):
                        inside.append(l)
                        box = union([box, l.bbox()])
                        changed = True
                        continue
                    gapx = max(box[0] - l.x1, l.x0 - box[2], 0.0)
                    gapy = max(box[1] - l.y1, l.y0 - box[3], 0.0)
                    gap = max(gapx, gapy)
                    small = l.size <= 0.9 * body
                    if len(l.words) <= 6 and len(l.text) <= 40 and (
                            (small and gap <= 1.6 * max(l.size, 0.8 * body)) or gap <= 0.5 * l.size) \
                            and not (self.heading_like(l) and len(l.words) > 3):
                        inside.append(l)
                        box = union([box, l.bbox()])
                        changed = True
                if not changed:
                    break
            for l in inside:
                l.used = True
                l.kind = "figure_text"
            f["box"] = union([r] + [l.bbox() for l in inside])
            f["text_lines"] = sorted(inside, key=lambda l: (l.y0, l.x0))
        return figures

    # equations ----------------------------------------------------------------
    def detect_equations(self, pd):
        body = self.body_size
        frames = pd.frames or self.doc_frames
        extra = []
        for l in pd.lines:
            if l.used or len(l.words) < 2:
                continue
            last, prev = l.words[-1], l.words[-2]
            if RE_EQNUM.match(last.text.strip()) and last.x0 - prev.x1 >= 0.5 * l.size and \
                    self.math_score(Line(l.words[:-1])) >= 0.45:
                l.words = l.words[:-1]
                l.recompute()
                extra.append(Line([last]))
        pd.lines.extend(extra)
        cand = [l for l in pd.lines if not l.used]
        nums = [l for l in cand if RE_EQNUM.match(l.text.strip())]
        eq_lines = set()
        attach = {}
        for n in nums:
            same = [l for l in cand if l is not n and abs(l.base - n.base) < 0.6 * max(l.size, n.size) and l.x1 < n.x0]
            if same:
                body_l = max(same, key=lambda l: l.x1)
                if n.x0 - body_l.x1 < 0.5 * pd.width:
                    eq_lines.add(id(body_l))
                    attach.setdefault(id(body_l), []).append(n)
                    n.used = True
                    n.kind = "eqnum"
                    continue
            # number on its own line (multi-line equations): attach to the closest math line above
            above = [l for l in cand if l is not n and l.y1 <= n.y0 + 2 and n.y0 - l.y1 < 1.6 * n.size and
                     l.x1 < n.x0 + 2 and self.math_score(l) >= 0.3]
            if above:
                body_l = max(above, key=lambda l: l.y1)
                eq_lines.add(id(body_l))
                attach.setdefault(id(body_l), []).append(n)
                n.used = True
                n.kind = "eqnum"
        for l in cand:
            if l.used or id(l) in eq_lines:
                continue
            ms = self.math_score(l)
            if ms < 0.45:
                continue
            if re.search(r"https?:|www\.|doi|\.(com|org|edu|html?)\b", l.text, re.I):
                continue
            if self.doc_has_math_fonts and l.mathr < 0.1 and not any(
                    is_mathish(c) and c not in "=+-<>|^_" for c in l.text) and not any(w.segs for w in l.words):
                continue
            core = re.sub(r"[\s•·∙◦▪●○■□\-–—*]", "", l.text)
            if len(core) < 2:
                continue
            fr = self.frame_for(pd, l.bbox(), frames)
            if fr:
                lm = l.x0 - fr[0]
                if lm < 1.2 * max(l.size, 0.8 * body) or l.w > 0.9 * (fr[1] - fr[0]):
                    continue
            elif ms < 0.7:
                continue
            eq_lines.add(id(l))
        eqs = [l for l in cand if id(l) in eq_lines]
        eqs.sort(key=lambda l: (l.y0, l.x0))
        groups = []
        for l in eqs:
            if groups:
                g = groups[-1]
                last = g["lines"][-1]
                gb = union([x.bbox() for x in g["lines"]])
                fl = self.frame_for(pd, l.bbox(), frames)
                fg = self.frame_for(pd, gb, frames)
                if (l.y0 - gb[3] < 0.9 * max(l.size, last.size) and ov1(l.x0, l.x1, gb[0] - 6, gb[2] + 6) > 0
                        and (fl == fg or fl is None or fg is None) and not g["closed"]):
                    g["lines"].append(l)
                    g["nums"].extend(attach.get(id(l), []))
                    if attach.get(id(l)):
                        g["closed"] = True
                    continue
            groups.append({"lines": [l], "nums": list(attach.get(id(l), [])), "closed": bool(attach.get(id(l)))})
        units = []
        for g in groups:
            ls = g["lines"]
            # stacked lines within a fraction etc: pull in small unused lines overlapping the bbox
            gb = union([x.bbox() for x in ls] + [n.bbox() for n in g["nums"]])
            for l in cand:
                if l.used or id(l) in eq_lines:
                    continue
                zone = (gb[0] - 0.3 * body, gb[1] - 0.9 * body, gb[2] + 0.3 * body, gb[3] + 0.9 * body)
                if center_in(zone, l.bbox()) and len(l.words) <= 8 and len(l.text) <= 40 and \
                        not (len(l.words) >= 4 and self.math_score(l) < 0.1):
                    ls.append(l)
                    eq_lines.add(id(l))
            ls.sort(key=lambda l: (l.y0, l.x0))
            for l in ls:
                l.used = True
                l.kind = "equation"
            numtxt = [n.text.strip()[1:-1].strip() for n in g["nums"]]
            text = " ".join(l.text for l in ls)
            marked = " ".join(l.marked() for l in ls)
            box = union([l.bbox() for l in ls] + [n.bbox() for n in g["nums"]])
            layout2d = any(ov1(a.x0, a.x1, b.x0, b.x1) > 0 and b.y0 >= a.y1 - 1 for a in ls for b in ls if a is not b)
            fonts = sorted(set(w.font for l in ls for w in l.words if w.font))[:8]
            bad = sum(1 for ch in text if bad_char(ch))
            meta = {"numbers": numtxt, "text": text, "text_marked": marked, "layout_2d": layout2d, "fonts": fonts,
                    "num_lines": [n for n in g["nums"]]}
            if bad:
                meta["notes"] = ["公式中有 %d 个无法映射的字形（字体无 Unicode 映射），见 crop 图片核对" % bad]
            u = Unit(ls, "equation", box=box, meta=meta)
            units.append(u)
        return units

    def math_score(self, l):
        txt = "".join(w.text for w in l.words)
        if not txt:
            return 0.0
        n = len(txt)
        sym = sum(1 for c in txt if is_mathish(c)) / n
        mathf = l.mathr if not any(self.body_font and w.font == self.body_font for w in l.words if w.mathf) else 0.0
        scripts = sum(1 for w in l.words if w.segs) / max(1, len(l.words))
        prose = sum(1 for w in l.words if re.fullmatch(r"[A-Za-z][a-z]{2,}[,.;:]?", w.text) and not w.mathf)
        pr = prose / max(1, len(l.words))
        score = 0.55 * min(1.0, mathf * 1.4) + 0.9 * min(1.0, sym * 3.0) + 0.35 * min(1.0, scripts * 2)
        if "=" in txt or "≤" in txt or "≥" in txt or "∈" in txt:
            score += 0.15
        if pr > 0.5 and prose >= 4:
            score -= 0.6
        elif pr > 0.35 and prose >= 3:
            score -= 0.3
        if re.match(r"^(where|with|and|for|here|which|then|thus|s\.t\.)\b", l.text.strip(), re.I) and prose >= 2:
            score -= 0.3
        return score

    def heading_like(self, l):
        t = l.text.strip()
        if not t or len(t) > 120 or len(l.words) > 16:
            return False
        if t[-1] in ",;" or starts_lower(t):
            return False
        m = RE_SEC.match(t)
        styled = l.size >= 1.08 * self.body_size or l.bold >= 0.6 or (t.isupper() and len(t) > 3)
        if m and styled:
            return not re.fullmatch(r"[\d.\s]+", t)
        name = re.sub(r"^[\dIVX.\s]+", "", t).strip(" :.").lower()
        if name in KNOWN_HEADINGS and (styled or len(l.words) <= 3):
            return True
        return styled and l.bold >= 0.85 and len(l.words) <= 10 and not t.endswith(".")

    # blocks ------------------------------------------------------------------
    def build_blocks(self, pd):
        body = self.body_size
        lines = sorted([l for l in pd.lines if not l.used], key=lambda l: (l.y0, l.x0))
        front_y = -1.0
        if pd is self.pages[0]:
            for l in lines:
                t = l.text.strip()
                if (len(l.words) >= 9 and abs(l.size - body) < 0.15 * body) or RE_ABSTRACT.match(t) and len(t) < 40 \
                        or re.match(r"^(1\.?|I\.)?\s*introduction$", t, re.I):
                    front_y = l.y0 - 0.5
                    break
        nfrag = {}
        if front_y > 0:
            for b in group_bands([l for l in lines if l.y1 <= front_y + 1]):
                for l in b["lines"]:
                    nfrag[id(l)] = len(b["lines"])
        blocks = []
        for ln in lines:
            best = None
            if ln.meta.get("rotated") is not None:
                blocks.append(Unit([ln], "text", meta={"rotated": ln.meta["rotated"]}))
                continue
            for b in reversed(blocks[-60:]):
                if b.meta.get("rotated") is not None:
                    continue
                last = b.lines[-1]
                s = max(ln.size, last.size)
                gap = ln.y0 - last.y1
                if gap < -0.45 * s:
                    continue
                gaps = [y.y0 - x.y1 for x, y in zip(b.lines, b.lines[1:])]
                typical = statistics.median(gaps) if gaps else None
                maxgap = 0.62 * s if typical is None else max(0.5 * s, min(1.0 * s, typical * 1.7 + 1.0))
                if gap > maxgap:
                    continue
                if not (0.84 <= ln.size / max(0.1, last.size) <= 1.19):
                    continue
                o = ov1(ln.x0, ln.x1, b.x0, b.x1)
                if not (o >= 0.5 * min(ln.w, b.x1 - b.x0) or (abs(ln.x0 - b.x0) <= 2 * s and ln.x0 < b.x1 and
                                                               (o > 0 or ln.w > 3 * s))):
                    continue
                if len(b.lines) >= 2 and (ln.x1 > b.x1 + 3 * s or ln.x0 < b.x0 - 3 * s):
                    continue
                if self.heading_like(last) or self.heading_like(ln):
                    cont_head = (self.heading_like(last) and not RE_SEC.match(ln.text.strip() or "x") and
                                 abs(ln.size - last.size) <= 0.06 * last.size and (ln.bold >= 0.6) == (last.bold >= 0.6) and
                                 gap <= 0.5 * s and len(ln.words) <= 10 and len(b.lines) <= 2 and
                                 (last.text.rstrip().endswith("-") or not ends_sentence(last.text)) and
                                 abs(ln.x0 - b.x0) <= 2.5 * s)
                    if not cont_head:
                        continue
                if ln.y1 <= front_y + 1 and (nfrag.get(id(ln), 1) != nfrag.get(id(last), 1) or nfrag.get(id(ln), 1) > 1):
                    continue
                if (last.mono > 0.7) != (ln.mono > 0.7):
                    continue
                if RE_BULLET.match(ln.text) and not RE_BULLET.match(b.lines[0].text):
                    continue
                score = (gap, -o)
                if best is None or score < best[0]:
                    best = (score, b)
            if best is None:
                blocks.append(Unit([ln], "text"))
            else:
                b = best[1]
                b.lines.append(ln)
                b.refresh()
        return blocks

    def split_paragraphs(self, u):
        ls = sorted(u.lines, key=lambda l: (l.base, l.x0))
        # merge same-baseline fragments into rows (keeps order left->right)
        rows = []
        for l in ls:
            if rows and abs(l.base - rows[-1][-1].base) < 0.3 * l.size:
                rows[-1].append(l)
            else:
                rows.append([l])
        if len(rows) <= 1:
            return [ls]
        if len(rows) <= 3 and self.heading_like(Line([w for l in rows[0] for w in l.words])):
            return [ls]
        size = u.size or self.body_size
        lefts = [r[0].x0 for r in rows]
        left = min(lefts)
        right = max(r[-1].x1 for r in rows)
        centers = [(r[0].x0 + r[-1].x1) / 2 for r in rows]
        centered = (statistics.pstdev(centers) < 0.6 * size and statistics.pstdev(lefts) > 1.5 * size)
        if centered:
            return [ls]
        ind = [x - left for x in lefts]
        n_ind = sum(1 for d in ind[1:] if d > 0.6 * size)
        n_flush = len(rows) - 1 - n_ind
        hanging = len(rows) >= 3 and n_ind > n_flush and ind[0] <= 0.3 * size
        paras = [list(rows[0])]
        for i in range(1, len(rows)):
            r, p = rows[i], rows[i - 1]
            d = ind[i]
            new = False
            if hanging:
                new = d <= 0.3 * size
            else:
                nxt_flush = (i + 1 >= len(rows)) or ind[i + 1] <= 0.6 * size
                if 0.6 * size < d < 5.0 * size and nxt_flush and ind[i - 1] <= 0.6 * size + 0.01:
                    new = True
                elif (p[-1].x1 < right - 2.5 * size and ends_sentence(p[-1].text) and d <= 0.3 * size
                      and r[0].text[:1].isupper() and i > 0):
                    new = True
                elif RE_BULLET.match(r[0].text) and d <= 2.5 * size:
                    new = True
            if new:
                paras.append(list(r))
            else:
                paras[-1].extend(r)
        return paras

    def detect_footnotes(self, pd, blocks):
        body = self.body_size
        H = pd.height
        rules = [r for r in pd.hrules if r[1] > 0.45 * H and 20 <= (r[2] - r[0]) <= 0.55 * pd.width]
        foot = []
        for b in blocks:
            if b.type != "text" or b.y0 < 0.5 * H:
                continue
            if b.size > 0.93 * body:
                continue
            below = [o for o in blocks if o is not b and o.type == "text" and o.y0 > b.y1 and
                     ov1(o.x0, o.x1, b.x0, b.x1) > 0 and o.size > 0.93 * body]
            if below:
                continue
            first = sorted(b.lines, key=lambda l: (l.y0, l.x0))[0]
            t = first.text.strip()
            fw = first.words[0]
            if re.match(r"^\[\d{1,4}\]", t) or (len(b.lines) >= 3 and RE_YEAR.search(b.lines[-1].text or "")
                                                 and not re.match(r"^(\d{1,2}|[*†‡§¶])\s", t)):
                continue
            marker = bool(fw.segs and fw.segs[0][1] == "^") or t[:1] in "*†‡§¶‖#" or \
                re.match(r"^\d{1,2}\s*[A-Za-z\u4e00-\u9fff]", t) is not None
            rule_above = any(0 <= b.y0 - r[1] <= 14 and ov1(r[0], r[2], b.x0 - 4, b.x1) > 0 for r in rules)
            if marker or rule_above or b.y0 > 0.86 * H:
                b.type = "footnote"
                b.meta["subtype"] = "footnote" if (marker or rule_above) else "page_note"
                foot.append(b)
        return foot

    def gutters(self, pd):
        fr = sorted(pd.frames or [], key=lambda f: f[0])
        disjoint = []
        for f in sorted(fr, key=lambda f: f[1] - f[0]):
            if all(ov1(f[0], f[1], g[0], g[1]) < 0.1 * (f[1] - f[0]) for g in disjoint):
                disjoint.append(f)
        disjoint.sort()
        return [(a[1] + b[0]) / 2.0 for a, b in zip(disjoint, disjoint[1:]) if b[0] > a[1]]

    def order_units(self, pd, units):
        """Cut the page into horizontal bands where a gutter-spanning element starts/ends,
        then order each band with the Breuel rules."""
        if len(units) <= 1:
            return list(units)
        gut = self.gutters(pd)
        if not gut:
            return reading_order(units)
        body = self.body_size

        def spanning(u):
            return any(u.x0 < g - 4 and u.x1 > g + 4 for g in gut)

        ys = sorted(units, key=lambda u: u.y0)
        gaps = []
        bottom = ys[0].y1
        for u in ys[1:]:
            if u.y0 > bottom + 0.3:
                gaps.append((bottom, u.y0))
            bottom = max(bottom, u.y1)
        cuts = []
        for g0, g1 in gaps:
            A = [u for u in units if g0 - 3.5 * body <= u.y1 <= g0 + 0.5]
            B = [u for u in units if g1 - 0.5 <= u.y0 <= g1 + 3.5 * body]
            if any(spanning(u) for u in A + B):
                cuts.append((g0 + g1) / 2.0)
        if not cuts:
            return reading_order(units)
        bands = [[] for _ in range(len(cuts) + 1)]
        for u in units:
            k = bisect.bisect_left(cuts, (u.y0 + u.y1) / 2.0)
            bands[k].append(u)
        out = []
        for b in bands:
            out.extend(reading_order(b))
        return out

    # page driver -----------------------------------------------------------
    def _stage(self, pd, name, fn, default):
        try:
            return fn()
        except Exception as e:
            import traceback
            pd.warnings.append({"code": "stage_error_" + name, "message": "%s 阶段出错：%r（本页该类元素可能缺失）" % (name, e),
                                "trace": traceback.format_exc()[-900:]})
            self.downgrade("partial", "第 %d 页 %s 识别出错" % (pd.pno, name))
            return default

    def analyse_page(self, pd):
        captions = getattr(pd, "captions", None)
        if captions is None:
            captions = pd.captions = self._stage(pd, "captions", lambda: self.detect_captions(pd), [])
        tables = self._stage(pd, "tables", lambda: self.detect_tables(pd, captions), [])
        figures = self._stage(pd, "figures", lambda: self.detect_figures(pd, captions, tables), [])
        equations = self._stage(pd, "equations", lambda: self.detect_equations(pd), [])
        blocks = self.build_blocks(pd)
        foot = self.detect_footnotes(pd, blocks)
        units = [b for b in blocks if b.type == "text"] + captions + equations
        for t in tables:
            if t.get("box"):
                u = Unit(t["lines"], "table", box=t["box"], meta={"table": t})
                t["unit"] = u
                units.append(u)
        for f in figures:
            if f.get("box"):
                u = Unit(f.get("text_lines", []), "figure", box=f["box"], meta={"figure": f})
                f["unit"] = u
                units.append(u)
        ordered = self.order_units(pd, units)
        foot.sort(key=lambda b: (b.x0 > pd.width / 2, b.y0))
        pd.units = ordered + foot
        pd.tables = tables
        pd.figures = figures
        # table notes become their own small units after the table
        for t in tables:
            if t.get("note_lines"):
                nu = Unit(t["note_lines"], "table_note", meta={})
                idx = pd.units.index(t["unit"]) + 1 if t.get("unit") in pd.units else len(pd.units)
                pd.units.insert(idx, nu)
                t["note_unit"] = nu

    # doc-level steps ------------------------------------------------------------
    def compute_body_font(self, use_lines=False):
        """Body text size = most common size (by characters) among prose-like lines of readable size."""
        cnt = collections.Counter()
        fonts = collections.Counter()
        if use_lines:
            for pd in self.pages:
                for l in pd.lines:
                    if len(l.words) >= 6 and l.size >= 4.5 and l.meta.get("rotated") is None:
                        n = len(l.text)
                        cnt[round(l.size * 2) / 2] += n
                        for w in l.words:
                            fonts[w.font] += len(w.text)
        if not cnt:
            for pd in self.pages:
                for w in pd.words:
                    if len(w.text) >= 2 and not w.script_only() and w.size >= 4.5:
                        cnt[round(w.size * 2) / 2] += len(w.text)
                        fonts[w.font] += len(w.text)
        if cnt:
            self.body_size = cnt.most_common(1)[0][0]
        if fonts:
            self.body_font = fonts.most_common(1)[0][0]

    def detect_furniture(self):
        pages = [p for p in self.pages if p.lines]
        n = len(pages)
        sigs = collections.defaultdict(set)
        cands = []
        for pd in pages:
            H = pd.height
            for ln in pd.lines:
                t = ln.text.strip()
                if not t:
                    continue
                if ln.y1 <= 0.105 * H:
                    zone = "top"
                elif ln.y0 >= 0.9 * H:
                    zone = "bottom"
                else:
                    continue
                sig = zone + "|" + re.sub(r"\s+", " ", re.sub(r"\d+", "#", t.lower()))[:90]
                sigs[sig].add(pd.pno)
                cands.append((pd, ln, zone, sig))
        min_rep = max(2, int(math.ceil(0.3 * n)))
        for pd, ln, zone, sig in cands:
            t = ln.text.strip()
            kind = None
            if RE_PAGENUM.match(t):
                kind = "page_number"
            elif n >= 2 and len(sigs[sig]) >= min_rep:
                kind = "header" if zone == "top" else "footer"
            elif (ln.y1 <= 0.07 * pd.height or ln.y0 >= 0.935 * pd.height) and len(t) < 160:
                others = [o for o in pd.lines if o is not ln and not o.used]
                if zone == "top":
                    nxt = [o.y0 - ln.y1 for o in others if o.y0 > ln.y1]
                else:
                    nxt = [ln.y0 - o.y1 for o in others if o.y1 < ln.y0]
                if not nxt or min(nxt) > 1.2 * ln.size:
                    kind = "header" if zone == "top" else "footer"
            if kind:
                ln.used = True
                ln.kind = "furniture"
                pd.furniture.append({"kind": kind, "text": t, "bbox": rbox(ln.bbox())})
                if kind == "page_number" and re.fullmatch(r"\d{1,4}", re.sub(r"[^\dA-Za-z]", "", t) or "x"):
                    pd.printed = re.sub(r"\D", "", t)
        # printed page numbers vs physical order
        seq = [(pd.pno, int(pd.printed)) for pd in self.pages if pd.printed and pd.printed.isdigit()]
        if len(seq) >= 3:
            offs = collections.Counter(b - a for a, b in seq)
            off, cnt = offs.most_common(1)[0]
            bad = [a for a, b in seq if b - a != off]
            if bad:
                self.warn(None, "page_number_disorder",
                          "印刷页码与物理页序不一致（物理页 %s），引用证据时以物理页 page 为准，page_label/printed_page 仅供参考" %
                          ",".join(map(str, bad[:12])))

    def run(self):
        try:
            self.open()
        except PermissionError:
            self.status = "failed"
            self.status_reasons.append("PDF 已加密且需要密码（未提供或密码错误）；可用 --password 提供")
            self.encrypted = True
            return self.finish()
        except Exception as e:
            self.status = "failed"
            self.status_reasons.append("无法打开文件：%r" % (e,))
            return self.finish()
        try:
            self.extract()
        except PermissionError:
            self.status = "failed"
            self.encrypted = True
            self.status_reasons.append("PDF 已加密且需要密码（未提供或密码错误）；可用 --password 提供")
            return self.finish()
        except Exception as e:
            self.status = "failed"
            self.status_reasons.append("文本提取失败：%r" % (e,))
            return self.finish()
        self.log("backend=%s, pages=%d" % (self.backend, self.n_total))
        self.run_ocr()
        self.lineno_cols = []
        for pd in self.pages:
            try:
                self.dedupe_words(pd)
                self.handle_rotated(pd)
                self.maybe_rotate_page(pd)
                self.remove_line_numbers(pd)
            except Exception as e:
                pd.warnings.append({"code": "preprocess_error", "message": repr(e)})
        try:
            self.remove_line_numbers_doc()
        except Exception as e:
            self.warn(None, "lineno_error", repr(e))
        self.compute_body_font()
        self.doc_has_math_fonts = sum(len(w.text) for pd in self.pages for w in pd.words if w.mathf and w.font != self.body_font) > 30
        for pd in self.pages:
            pd.lines = build_lines(pd.words, use_lid=True)
            pd.lines.extend(self.rotated_lines(pd))
        self.compute_body_font(use_lines=True)
        self.doc_has_math_fonts = sum(len(w.text) for pd in self.pages for w in pd.words if w.mathf and w.font != self.body_font) > 30
        self.detect_furniture()
        for pd in self.pages:
            self.compute_frames(pd)
        fr = collections.Counter()
        for pd in self.pages:
            for f in pd.frames:
                fr[(round(f[0] / 4) * 4, round(f[1] / 4) * 4)] += 1
        self.doc_frames = [f for f, c in fr.most_common(4)] or [(0.0, 612.0)]
        for pd in self.pages:
            pd.captions = self._stage(pd, "captions", lambda: self.detect_captions(pd), [])
        try:
            self.decide_caption_sides()
        except Exception as e:
            self.table_dir = "below"
            self.warn(None, "caption_side_vote_failed", repr(e))
        for pd in self.pages:
            try:
                self.analyse_page(pd)
            except Exception as e:
                import traceback
                pd.warnings.append({"code": "analysis_error", "message": repr(e),
                                    "trace": traceback.format_exc()[-800:]})
                self.downgrade("partial", "第 %d 页版面分析出错，已退化为按行输出" % pd.pno)
                rest = [l for l in pd.lines if not l.used]
                pd.units = [Unit([l], "text") for l in sorted(rest, key=lambda l: (l.y0, l.x0))]
                pd.tables, pd.figures = [], []
            if pd.source in ("none",) or (not pd.words and not pd.images):
                if not pd.words:
                    pd.warnings.append({"code": "empty_page", "message": "本页无可提取文字" +
                                        ("（有图像但未 OCR）" if pd.images else "")})
        return self.finish()

    # -- assemble result ---------------------------------------------------------
    def finish(self):
        res = Assembler(self).build()
        if self.out_dir:
            write_outputs(self, res)
        return res


def cluster_boxes(boxes, gap):
    boxes = [tuple(b) for b in boxes if b and area(b) > 0 or (b and (b[2] - b[0]) > 0 and (b[3] - b[1]) > 0)]
    n = len(boxes)
    if n == 0:
        return []
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    cell = 40.0
    grid = collections.defaultdict(list)
    for i, b in enumerate(boxes):
        for gx in range(int((b[0] - gap) // cell), int((b[2] + gap) // cell) + 1):
            for gy in range(int((b[1] - gap) // cell), int((b[3] + gap) // cell) + 1):
                grid[(gx, gy)].append(i)
    for idxs in grid.values():
        if len(idxs) > 400:
            idxs = idxs[:400]
        for a in range(len(idxs)):
            ia = idxs[a]
            ba = expand(boxes[ia], gap)
            for b in range(a + 1, len(idxs)):
                ib = idxs[b]
                if find(ia) == find(ib):
                    continue
                if inter_area(ba, boxes[ib]) > 0 or (ov1(ba[0], ba[2], boxes[ib][0], boxes[ib][2]) > 0 and
                                                       ov1(ba[1], ba[3], boxes[ib][1], boxes[ib][3]) > 0):
                    parent[find(ia)] = find(ib)
    groups = collections.defaultdict(list)
    for i in range(n):
        groups[find(i)].append(boxes[i])
    regs = [union(g) for g in groups.values()]
    # merge overlapping regions repeatedly
    changed = True
    while changed:
        changed = False
        out = []
        for r in regs:
            for k, o in enumerate(out):
                if inter_area(expand(r, gap), o) > 0:
                    out[k] = union([r, o])
                    changed = True
                    break
            else:
                out.append(r)
        regs = out
    return regs


# ---------------------------------------------------------------------------
# assembling the document model
# ---------------------------------------------------------------------------
class Assembler:
    def __init__(self, p):
        self.p = p
        self.vocab = None

    def unbox(self, pd, b):
        if b is None:
            return None
        if pd is not None and pd.xf:
            b = pd.xf["inv"](tuple(b))
        if pd is not None and not pd.bbox_ok:
            return None
        return rbox(b)

    def build_vocab(self):
        v = set()
        for pd in self.p.pages:
            for w in pd.words:
                t = re.sub(r"[^\w\-]", "", w.text.lower())
                if t:
                    v.add(t)
        self.vocab = v

    def join_lines(self, lines):
        """Join lines of a paragraph; repair end-of-line hyphenation."""
        out = ""
        for l in lines:
            t = l.text.strip()
            if not out:
                out = t
                continue
            if out.endswith(("-", "\u00ad")) and t[:1].islower():
                prev_word = re.findall(r"([A-Za-z]+)[-\u00ad]$", out)
                nxt = re.findall(r"^([a-z]+)", t)
                if prev_word and nxt:
                    joined = (prev_word[0] + nxt[0]).lower()
                    hyph = (prev_word[0] + "-" + nxt[0]).lower()
                    pa, pb = prev_word[0].lower(), nxt[0]
                    both = (len(pa) >= 3 and len(pb) >= 3 and pa in self.vocab and pb in self.vocab)
                    last_tok = out.split()[-1] if out.split() else ""
                    if pa in COMPOUND_PREFIX or last_tok[:-1].count("-") >= 1:
                        both = True
                    if (hyph in self.vocab or both) and joined not in self.vocab:
                        out = out[:-1] + "-" + t if out.endswith("\u00ad") else out + t
                    else:
                        out = out[:-1] + t
                    continue
            if out.endswith("\u00ad"):
                out = out[:-1] + t
                continue
            if is_cjk(out[-1:]) and is_cjk(t[:1]):
                out += t
            else:
                out += " " + t
        return out

    def build(self):
        p = self.p
        self.build_vocab()
        blocks = []
        tables = []
        figures = []
        equations = []
        pages_out = []
        for pd in p.pages:
            k = 0
            for u in pd.units:
                if u.type == "text":
                    paras = p.split_paragraphs(u) if u.lines else [[]]
                elif u.type in ("caption", "footnote", "table_note"):
                    paras = [sorted(u.lines, key=lambda l: (l.base, l.x0))]
                else:
                    paras = [None]
                for para in paras:
                    k += 1
                    bid = "p%d:b%d" % (pd.pno, k)
                    b = {"id": bid, "page": pd.pno, "type": u.type if u.type != "text" else "paragraph"}
                    if para:
                        rows = []
                        for l in para:
                            if rows and abs(l.base - rows[-1][-1].base) < 0.3 * l.size:
                                rows[-1].append(l)
                            else:
                                rows.append([l])
                        line_objs = []
                        for r in rows:
                            r.sort(key=lambda l: l.x0)
                            words = [w for l in r for w in l.words]
                            fake = Line(words)
                            line_objs.append(fake)
                        b["_lines"] = line_objs
                        b["text"] = self.join_lines(line_objs)
                        b["bbox"] = self.unbox(pd, union([l.bbox() for l in line_objs]))
                        b["_box"] = union([l.bbox() for l in line_objs])
                        b["font_size"] = r1(wmedian([(l.size, len(l.text)) for l in line_objs]))
                        nchar = sum(len(l.text) for l in line_objs) or 1
                        b["bold"] = round(sum(l.bold * len(l.text) for l in line_objs) / nchar, 2)
                        b["lines"] = [{"text": l.text, "bbox": self.unbox(pd, l.bbox())} for l in line_objs]
                        confs = [w.conf for l in line_objs for w in l.words if w.conf is not None and w.conf >= 0]
                        if confs:
                            b["ocr_conf"] = round(sum(confs) / len(confs), 1)
                            low = [w.text for l in line_objs for w in l.words if w.conf is not None and 0 <= w.conf < 60]
                            if low:
                                b["low_conf_words"] = low[:30]
                        if any(w.segs for l in line_objs for w in l.words):
                            b["text_marked"] = " ".join(l.marked() for l in line_objs)
                    else:
                        b["text"] = ""
                        b["bbox"] = self.unbox(pd, u.bbox())
                        b["_box"] = u.bbox()
                        b["_lines"] = []
                    b["_unit"] = u
                    b["_pd"] = pd
                    if u.type == "caption":
                        b.update({"caption_kind": u.meta.get("kind"), "label": u.meta.get("label"),
                                  "number": u.meta.get("num")})
                    if u.type == "footnote":
                        b["subtype"] = u.meta.get("subtype", "footnote")
                    blocks.append(b)
                    u.meta.setdefault("_block_ids", []).append(bid)
            pages_out.append(pd)
        self.blocks = blocks
        self.classify(blocks)
        front = self.front_matter(blocks)
        self.join_continuations(blocks)
        sections = self.sections(blocks)
        refs = self.references(blocks)
        tables = self.collect_tables(blocks)
        figures = self.collect_figures(blocks)
        equations = self.collect_equations(blocks)
        res = self.serialize(blocks, sections, refs, tables, figures, equations, front)
        return res

    # -- classification ----------------------------------------------------------
    def classify(self, blocks):
        p = self.p
        body = p.body_size
        # headings
        toc = [(lvl, re.sub(r"\s+", " ", t).strip(), pg) for lvl, t, pg in (p.toc or []) if t]
        for b in blocks:
            if b["type"] != "paragraph" or not b.get("_lines"):
                continue
            t = b["text"].strip()
            ls = b["_lines"]
            if len(ls) > 3 or len(t) > 160 or len(t.split()) > 18 or not t:
                continue
            if starts_lower(t) or t[-1] in ",;" or RE_BULLET.match(t) or t[:1] in "•◦▪●○■□►▸‣⁃→":
                continue
            size = b["font_size"]
            bold = b["bold"]
            caps = t.upper() == t and sum(c.isalpha() for c in t) >= 4
            styled = size >= 1.08 * body or bold >= 0.6 or caps
            m = RE_SEC.match(t)
            name = re.sub(r"^([\dIVXA-Z]+(\.\d+)*\.?)\s+", "", t).strip(" :.").lower() if m else t.strip(" :.").lower()
            level = None
            number = None
            title = t
            ok = False
            if m and not re.fullmatch(r"[\d.\s]+", t):
                num = m.group("num").strip()
                ttl = m.group("title").strip()
                plausible = True
                if re.match(r"^\d", num):
                    top = int(re.match(r"\d+", num).group(0))
                    plausible = top <= 30 and not re.match(r"^\d", ttl) or re.match(r"^\d+[A-Za-z]", ttl) is not None
                    if re.fullmatch(r"\d{1,2}", num.rstrip(".")) and not (styled or len(ls) == 1):
                        plausible = False
                if ttl.endswith(".") and len(ttl.split()) > 6:
                    plausible = False
                if not (ttl[:1].isupper() or is_cjk(ttl[:1]) or ttl[:1].isdigit()):
                    plausible = False
                letter_num = re.fullmatch(r"[A-Z]\.?", num) is not None
                if letter_num and (not styled or size < 0.98 * body or "," in ttl[:40]):
                    plausible = False
                if plausible and (styled or (len(ls) == 1 and len(t.split()) <= 10)):
                    ok = True
                    number = num.rstrip(".:")
                    title = ttl
                    level = self.num_level(number)
            if not ok and name in KNOWN_HEADINGS and len(t.split()) <= 6 and (styled or len(ls) == 1):
                ok = True
                level = 1
            if not ok and styled and bold >= 0.85 and (len(t.split()) <= 12 or (size >= 1.1 * body and len(t.split()) <= 20)) \
                    and not t.endswith(".") and len(ls) <= 2 and b["page"] > 0 and not RE_CAPTION.match(t):
                ok = True
                level = None
            if not ok and p.backend != "pymupdf" and RE_APPX_LETTER.match(t) and styled:
                ok = True
            if ok:
                b["type"] = "heading"
                b["level"] = level
                b["number"] = number
                b["title"] = title
        # level for unnumbered headings: by style signature of numbered ones
        sig_level = {}
        for b in blocks:
            if b["type"] == "heading" and b.get("level"):
                sig = (round(b["font_size"]), b["bold"] >= 0.6)
                sig_level.setdefault(sig, collections.Counter())[b["level"]] += 1
        for b in blocks:
            if b["type"] == "heading" and not b.get("level"):
                sig = (round(b["font_size"]), b["bold"] >= 0.6)
                if sig in sig_level:
                    b["level"] = sig_level[sig].most_common(1)[0][0]
                else:
                    b["level"] = 1 if b["font_size"] >= 1.15 * body else 2
        # TOC correction
        if toc:
            for b in blocks:
                if b["type"] not in ("heading", "paragraph") or len(b.get("text", "")) > 200:
                    continue
                tt = re.sub(r"^([\dIVX]+(\.\d+)*\.?|[A-Z](\.\d+)*\.?)\s+", "", b["text"]).strip().lower()
                for lvl, title, pg in toc:
                    if pg != b["page"]:
                        continue
                    tl = re.sub(r"^([\dIVX]+(\.\d+)*\.?|[A-Z](\.\d+)*\.?)\s+", "", title).strip().lower()
                    if tl and (tl == tt or (len(tl) > 8 and difflib.SequenceMatcher(None, tl, tt).ratio() > 0.9)):
                        if b["type"] == "paragraph" and len(b.get("_lines", [])) <= 3:
                            b["type"] = "heading"
                            b["title"] = b["text"]
                            mm = RE_SEC.match(b["text"])
                            b["number"] = mm.group("num").rstrip(".:") if mm else None
                        if b["type"] == "heading":
                            b["level"] = lvl
                            b["toc_confirmed"] = True
                        break
        # IEEE-style letter subsections under roman sections
        romans = any(b["type"] == "heading" and b.get("number") and re.fullmatch(r"[IVXLC]+", b["number"]) for b in blocks)
        if romans:
            for b in blocks:
                if b["type"] == "heading" and b.get("number") and re.fullmatch(r"[A-Z]", b["number"]) and not b.get("toc_confirmed"):
                    b["level"] = 2
        # lists, code, run-in headings, captions already typed
        for b in blocks:
            if b["type"] != "paragraph":
                continue
            t = b["text"]
            ls = b.get("_lines") or []
            if RE_BULLET.match(t):
                b["type"] = "list_item"
            elif ls and sum(l.mono * len(l.text) for l in ls) / max(1, sum(len(l.text) for l in ls)) > 0.7:
                b["type"] = "code"
            elif ls:
                ws = ls[0].words
                k = 0
                while k < len(ws) and ws[k].bold:
                    k += 1
                if 0 < k < len(ws) and k <= 12:
                    lead = join_words(ws[:k])
                    if re.search(r"[.:：]$", lead) or ws[k].text[:1] in ".:":
                        b["run_in_heading"] = lead.rstrip(" .:：")
        # abstract / keywords / references
        in_refs = False
        in_abs = False
        ref_sizes = []
        for b in blocks:
            t = b.get("text", "")
            if in_refs and b["type"] in ("paragraph", "list_item") and len(ref_sizes) >= 3:
                rs = statistics.median(ref_sizes)
                if b.get("font_size", 0) > 1.08 * rs and not RE_YEAR.search(t) and not RE_REF_NUM.match(t):
                    in_refs = False
            if b["type"] == "heading" and in_refs and not RE_REFS.match(t.strip()):
                styled_h = b.get("font_size", 0) >= 1.02 * body and (b.get("bold", 0) >= 0.5 or t.isupper()) \
                    or re.match(r"^(appendix|supplementary|[A-Z]\s+[A-Z][a-z]+)", t, re.I)
                if not styled_h:
                    b["type"] = "paragraph"
                    b.pop("level", None)
                    b["role"] = "reference_text"
                    continue
            if b["type"] == "heading":
                name = re.sub(r"^([\dIVX]+(\.\d+)*\.?)\s*", "", t).strip(" :.").lower()
                in_refs = bool(RE_REFS.match(t.strip()))
                in_abs = name in ("abstract", "summary", "摘要", "摘 要")
                if in_refs:
                    b["role"] = "references_heading"
                if in_abs:
                    b["role"] = "abstract_heading"
                continue
            if b["type"] == "paragraph" and RE_REFS.match(t.strip()) and len(t) < 40:
                b["type"] = "heading"
                b["level"] = 1
                b["title"] = t.strip()
                b["role"] = "references_heading"
                in_refs = True
                continue
            if in_refs and b["type"] in ("paragraph", "list_item"):
                b["role"] = "reference_text"
                if b.get("font_size"):
                    ref_sizes.append(b["font_size"])
            if in_abs and b["type"] == "paragraph":
                b["role"] = "abstract"
            if b["type"] == "paragraph" and RE_ABSTRACT.match(t) and b["page"] <= 2 and \
                    re.match(r"^\s*(abstract|摘\s*要)", t, re.I):
                b["role"] = "abstract"
                in_abs = True
            if b["type"] == "paragraph" and RE_KEYWORDS.match(t) and b["page"] <= 2:
                b["role"] = "keywords"
                in_abs = False
        self.infer_reference_run(blocks)

    def infer_reference_run(self, blocks):
        """Reference lists without a heading (e.g. PRL): a dense run of '[n] ...' / 'n. ...' entries near the end."""
        if any(b.get("role") == "references_heading" for b in blocks):
            return
        n = len(blocks)
        start = None
        k = int(n * 0.4)
        while k < n:
            b = blocks[k]
            if b["type"] in ("paragraph", "list_item") and b.get("_lines"):
                run = []
                j = k
                while j < n and len(run) < 6:
                    x = blocks[j]
                    if x["type"] in ("paragraph", "list_item", "equation") and x.get("_lines"):
                        hits = sum(1 for l in x["_lines"] if RE_REF_NUM.match(l.text) or re.search(r"\[\d{1,3}\]\s+[A-Z]", l.text))
                        run.append(hits)
                    elif x["type"] in ("heading", "title"):
                        break
                    j += 1
                if len(run) >= 3 and run[0] > 0 and sum(1 for h in run if h) >= 3 and sum(run) >= 5:
                    start = k
                    break
            k += 1
        if start is None:
            return
        for b in blocks[start:]:
            if b["type"] in ("heading", "title"):
                break
            if b["type"] in ("paragraph", "list_item"):
                b["role"] = "reference_text"
            elif b["type"] == "equation":
                b["type"] = "paragraph"
                b["role"] = "reference_text"
                b["text"] = b["_unit"].meta.get("text", "")
                b["_lines"] = sorted(b["_unit"].lines, key=lambda l: (l.y0, l.x0))
        self.p.warn(None, "references_without_heading", "参考文献无标题，按“[n] 作者…”条目密度从 %s 起推断" % blocks[start]["id"])

    def num_level(self, num):
        if re.fullmatch(r"\d+(\.\d+)*", num):
            return min(6, num.count(".") + 1)
        if re.fullmatch(r"[IVXLC]+", num):
            return 1
        if re.fullmatch(r"[A-Z](\.\d+)+", num):
            return min(6, num.count(".") + 1)
        if re.fullmatch(r"[A-Z]", num):
            return 1
        if num.lower().startswith(("appendix", "annex")):
            return 1
        if num.startswith("第"):
            return 1 if num.endswith(("章", "部", "篇")) else 2
        if re.match(r"^[一二三四五六七八九十]+", num):
            return 1
        if num.startswith(("(", "（")):
            return 2
        return 2

    def join_continuations(self, blocks):
        body_types = ("paragraph", "list_item")
        seq = [b for b in blocks if b["type"] in body_types + ("heading", "equation", "title")]
        for a, b in zip(seq, seq[1:]):
            if a["type"] not in body_types or b["type"] not in body_types:
                continue
            if a.get("role") != b.get("role") or a.get("role") in ("authors", "affiliation", "front_matter", "title"):
                continue
            if len(a.get("_lines") or []) < 2 and len(a.get("text", "")) < 80:
                continue
            ua, ub = a["_unit"], b["_unit"]
            pa, pb = a["_pd"], b["_pd"]
            if ua is ub:
                continue
            new_col = pa is not pb or ub.x0 > ua.x1 - 2 or ub.y0 < ua.y0
            if not new_col:
                continue
            ta, tb = a["text"].rstrip(), b["text"].lstrip()
            if not ta or not tb:
                continue
            la = a["_lines"][-1] if a.get("_lines") else None
            lb = b["_lines"][0] if b.get("_lines") else None
            if la is None or lb is None:
                continue
            indented = lb.x0 - ub.x0 > 0.6 * (lb.size or 10)
            full_last = la.x1 >= ua.x1 - 2.5 * (la.size or 10)
            hyph = ta.endswith("-")
            if indented and not hyph:
                continue
            if hyph or (not ends_sentence(ta) and (starts_lower(tb) or full_last)):
                a["continues_to"] = b["id"]
                b["continued_from"] = a["id"]

    def sections(self, blocks):
        secs = []
        stack = []
        cur = None
        k = 0
        for b in blocks:
            if b["type"] == "heading":
                k += 1
                lvl = b.get("level") or 1
                while stack and stack[-1]["level"] >= lvl:
                    stack.pop()
                s = {"id": "S%d" % k, "number": b.get("number"), "title": b.get("title") or b["text"],
                     "level": lvl, "page": b["page"], "block_id": b["id"], "bbox": b.get("bbox"),
                     "parent": stack[-1]["id"] if stack else None}
                if b.get("toc_confirmed"):
                    s["toc_confirmed"] = True
                secs.append(s)
                stack.append(s)
                cur = s
                b["section"] = s["id"]
            else:
                b["section"] = cur["id"] if cur else None
        self.sec_by_id = {s["id"]: s for s in secs}
        return secs

    def references(self, blocks):
        refs = []
        rb = [b for b in blocks if b.get("role") == "reference_text"]
        if not rb:
            return refs
        lines = []
        for b in rb:
            for l in b.get("_lines") or []:
                lines.append((b, l))
        if not lines:
            return refs
        numbered = sum(1 for _, l in lines if RE_REF_NUM.match(l.text)) >= max(2, 0.15 * len(lines))
        style = None
        if numbered:
            st = collections.Counter()
            for _, l in lines:
                m = RE_REF_NUM.match(l.text)
                if m:
                    tok = m.group(1)
                    st["[" if tok.startswith("[") else ("(" if tok.startswith("(") else ".")] += 1
            style = st.most_common(1)[0][0]
        entries = []
        for b, l in lines:
            start = False
            if numbered:
                m = RE_REF_NUM.match(l.text)
                tok = m.group(1) if m else ""
                start = bool(m) and (("[" if tok.startswith("[") else ("(" if tok.startswith("(") else ".")) == style)
            else:
                bl = b.get("_lines") or []
                left = min(x.x0 for x in bl) if bl else l.x0
                hanging = sum(1 for x in bl if x.x0 - left > 0.6 * x.size) >= 0.4 * max(1, len(bl) - 1) and len(bl) > 1
                if hanging:
                    start = l.x0 - left <= 0.6 * l.size
                else:
                    start = l is bl[0]
                if entries and entries[-1]["_lines"] and entries[-1]["_lines"][-1][0] is not b and l is bl[0] and hanging:
                    start = l.x0 - left <= 0.6 * l.size
            if start or not entries:
                entries.append({"_lines": [(b, l)]})
            else:
                entries[-1]["_lines"].append((b, l))
        for i, e in enumerate(entries, 1):
            ls = [l for _, l in e["_lines"]]
            text = self.join_lines(ls)
            m = RE_REF_NUM.match(text)
            label = m.group(1) if m else None
            pages = sorted(set(b["page"] for b, _ in e["_lines"]))
            b0 = e["_lines"][0][0]
            pd = b0["_pd"]
            boxes = [l.bbox() for b, l in e["_lines"] if b["_pd"] is pd]
            r = {"id": "R%d" % i, "label": label, "text": text, "page": pages[0], "pages": pages,
                 "bbox": self.unbox(pd, union(boxes)), "block_ids": sorted(set(b["id"] for b, _ in e["_lines"]))}
            d = RE_DOI.search(text)
            if d:
                r["doi"] = d.group(1).rstrip(".,;")
            a = RE_ARXIV.search(text)
            if a:
                r["arxiv"] = a.group(1)
            y = RE_YEAR.findall(text)
            if y:
                r["year"] = y[-1] if len(y) == 1 else y[0]
            refs.append(r)
        for b in rb:
            b["type"] = "reference"
        return refs

    def collect_tables(self, blocks):
        out = []
        by_unit = {}
        for b in blocks:
            by_unit.setdefault(id(b["_unit"]), []).append(b)
        k = 0
        for pd in self.p.pages:
            for t in pd.tables:
                k += 1
                cap = t.get("caption_unit")
                capb = by_unit.get(id(cap), [None])[0] if cap else None
                tb = by_unit.get(id(t.get("unit")), [None])[0] if t.get("unit") else None
                g = t.get("grid")
                entry = {"id": "T%d" % k, "label": cap.meta.get("label") if cap else None,
                         "number": cap.meta.get("num") if cap else None, "page": pd.pno,
                         "block_id": tb["id"] if tb else None, "bbox": self.unbox(pd, t.get("box")),
                         "caption": {"block_id": capb["id"], "text": capb["text"], "bbox": capb.get("bbox")} if capb else None,
                         "method": t.get("method"), "image_table": t.get("image_table", False),
                         "notes": list(t.get("notes") or [])}
                if g:
                    cells = []
                    for c in g["cells"]:
                        cc = dict(c)
                        if pd.xf and c.get("bbox"):
                            cc["bbox"] = self.unbox(pd, c["bbox"])
                        cells.append(cc)
                    entry.update({"n_rows": g["n_rows"], "n_cols": g["n_cols"], "header_rows": g["header_rows"],
                                  "confidence": g["confidence"], "cells": cells})
                    entry["markdown"] = table_markdown(g)
                    entry["html"] = table_html(g)
                    if t.get("ocr_conf") is not None:
                        entry["ocr_conf"] = t["ocr_conf"]
                else:
                    entry.update({"n_rows": 0, "n_cols": 0, "header_rows": 0, "confidence": 0.0, "cells": [],
                                  "markdown": "", "html": ""})
                if t.get("note_unit") is not None:
                    nb = by_unit.get(id(t["note_unit"]), [])
                    entry["table_notes"] = [{"block_id": x["id"], "text": x["text"]} for x in nb]
                if tb:
                    tb["table_id"] = entry["id"]
                    tb["text"] = "\n".join(" | ".join(r) for r in grid_to_matrix(g)) if g else ""
                    tb["label"] = entry["label"]
                if capb:
                    capb["table_id"] = entry["id"]
                entry["_box"] = t.get("box")
                entry["_pd"] = pd
                out.append(entry)
        # cross-page continuation: same label, or captionless table at top of next page
        for a, b in zip(out, out[1:]):
            if b["page"] != a["page"] + 1 or not a.get("_box") or not b.get("_box"):
                continue
            pa = a["_pd"]
            same_label = a.get("label") and a.get("label") == b.get("label")
            cont_caption = b.get("caption") and re.search(r"continu|cont\.|续", b["caption"]["text"] or "", re.I)
            bottom = a["_box"][3] > 0.7 * pa.height
            top = b["_box"][1] < 0.35 * b["_pd"].height
            if same_label or cont_caption or (b.get("label") is None and bottom and top and a["n_cols"] == b["n_cols"]):
                a["continues_to"] = b["id"]
                b["continued_from"] = a["id"]
                if b.get("label") is None:
                    b["label"] = a.get("label")
                    b["notes"].append("判定为 %s 的跨页续表" % (a.get("label") or a["id"]))
        return out

    def collect_figures(self, blocks):
        out = []
        by_unit = {}
        for b in blocks:
            by_unit.setdefault(id(b["_unit"]), []).append(b)
        k = 0
        for pd in self.p.pages:
            for f in pd.figures:
                k += 1
                cap = f.get("caption_unit")
                capb = by_unit.get(id(cap), [None])[0] if cap else None
                fb = by_unit.get(id(f.get("unit")), [None])[0] if f.get("unit") else None
                txt = " ".join(l.text for l in f.get("text_lines", []))
                e = {"id": "F%d" % k, "label": cap.meta.get("label") if cap else None,
                     "number": cap.meta.get("num") if cap else None, "page": pd.pno,
                     "block_id": fb["id"] if fb else None, "bbox": self.unbox(pd, f.get("box")),
                     "caption": {"block_id": capb["id"], "text": capb["text"], "bbox": capb.get("bbox")} if capb else None,
                     "internal_text": clip_text(txt, 600), "notes": f.get("notes", [])}
                if fb:
                    fb["figure_id"] = e["id"]
                    fb["text"] = txt
                    fb["label"] = e["label"]
                if capb:
                    capb["figure_id"] = e["id"]
                e["_box"] = f.get("box")
                e["_pd"] = pd
                out.append(e)
        return out

    def collect_equations(self, blocks):
        out = []
        k = 0
        for b in blocks:
            if b["type"] != "equation":
                continue
            k += 1
            u = b["_unit"]
            m = u.meta
            b["text"] = m.get("text", "")
            b["text_marked"] = m.get("text_marked", "")
            nums = m.get("numbers") or []
            e = {"id": "E%d" % k, "number": nums[0] if nums else None, "numbers": nums, "page": b["page"],
                 "block_id": b["id"], "bbox": b.get("bbox"), "text": m.get("text", ""),
                 "text_marked": m.get("text_marked", ""), "layout_2d": m.get("layout_2d", False),
                 "fonts": m.get("fonts", [])}
            if m.get("notes"):
                e["notes"] = m["notes"]
            b["equation_id"] = e["id"]
            b["label"] = "Eq. (%s)" % nums[0] if nums else None
            e["_box"] = u.bbox()
            e["_pd"] = b["_pd"]
            out.append(e)
        return out

    def front_matter(self, blocks):
        p = self.p
        body = p.body_size
        fm = {"title": None, "authors": [], "affiliations": [], "abstract": None, "keywords": None, "other": []}
        first = [b for b in blocks if b["page"] == min([pd.pno for pd in p.pages] or [1])]
        if not first:
            return fm
        pd = first[0]["_pd"]
        cand = [b for b in first if b["type"] in ("paragraph", "heading") and b.get("_box") and
                b["_box"][1] < 0.5 * pd.height and len(b["text"]) >= 6 and 2 <= len(b["text"].split()) <= 40 and
                not re.search(r"@|https?:|www\.|arxiv|doi\b|\bvol\.|journal|proceedings|preprint", b["text"], re.I) and
                (b.get("font_size", 0) >= 1.12 * body or (b.get("bold", 0) >= 0.8 and b.get("font_size", 0) >= body and
                                                         abs((b["_box"][0] + b["_box"][2]) / 2 - pd.width / 2) < 0.08 * pd.width))]
        title = None
        if cand:
            mx = max(b["font_size"] for b in cand)
            tb = [b for b in cand if b["font_size"] >= mx - 0.6]
            tb.sort(key=lambda b: b["_box"][1])
            title = [tb[0]]
            for b in tb[1:]:
                if b["_box"][1] - title[-1]["_box"][3] < 1.2 * b["font_size"]:
                    title.append(b)
        if title:
            for b in title:
                b["type"] = "title"
                b["role"] = "title"
                b.pop("level", None)
            fm["title"] = {"text": " ".join(b["text"] for b in title), "block_ids": [b["id"] for b in title],
                           "page": title[0]["page"], "bbox": rbox(union([self.unbox(pd, b["_box"]) for b in title]))}
        elif p.meta.get("title") and not re.match(r"^(microsoft word|untitled|\s*$)", p.meta.get("title", ""), re.I):
            fm["title"] = {"text": p.meta["title"], "source": "pdf_metadata", "page": None, "bbox": None,
                           "note": "未在版面中识别到标题，取自 PDF 元数据"}
        # blocks between title and abstract / first heading
        stop = None
        for i, b in enumerate(blocks):
            if b.get("role") in ("abstract", "abstract_heading", "keywords") or (b["type"] == "heading" and b["page"] == first[0]["page"]
                                                                                and not (title and b in title)):
                stop = i
                break
        start = blocks.index(title[-1]) + 1 if title else 0
        region = blocks[start:stop] if stop is not None else [b for b in blocks[start:] if b["page"] == first[0]["page"]][:8]
        for b in region:
            if b["type"] not in ("paragraph", "heading", "footnote"):
                continue
            t = b["text"]
            entry = {"text": t, "block_id": b["id"], "page": b["page"], "bbox": b.get("bbox")}
            if len(t.split()) >= 40 and not any(x.get("role") == "abstract" for x in blocks) and b["type"] == "paragraph":
                b["role"] = "abstract"
                b["abstract_inferred"] = True
                continue
            if re.search(r"\b(doi|arxiv|received|accepted|published|copyright|©|preprint|submitted)\b", t, re.I) and len(t) < 300:
                fm["other"].append(entry)
                b["role"] = "front_matter"
                continue
            if RE_INSTITUTION.search(t):
                fm["affiliations"].append(entry)
                b["role"] = "affiliation"
            elif b["type"] != "footnote" and len(t) < 400 and (re.search(r",| and |，|、", t) or len(t.split()) <= 6):
                fm["authors"].append(entry)
                b["role"] = "authors"
            else:
                fm["other"].append(entry)
                b["role"] = b.get("role") or "front_matter"
            if b["type"] == "heading":
                b["type"] = "paragraph"
        abs_blocks = [b for b in blocks if b.get("role") == "abstract"]
        if abs_blocks:
            fm["abstract"] = {"text": " ".join(b["text"] for b in abs_blocks), "block_ids": [b["id"] for b in abs_blocks],
                              "page": abs_blocks[0]["page"]}
            if any(b.get("abstract_inferred") for b in abs_blocks):
                fm["abstract"]["note"] = "无“Abstract”标题，按版式推断（标题后、第一节前的长段落）"
        kw = [b for b in blocks if b.get("role") == "keywords"]
        if kw:
            fm["keywords"] = {"text": kw[0]["text"], "block_id": kw[0]["id"], "page": kw[0]["page"]}
        return fm

    # -- serialization -------------------------------------------------------------
    def serialize(self, blocks, sections, refs, tables, figures, equations, front):
        p = self.p
        pages = []
        for pd in p.pages:
            swapped = bool(pd.xf) and not pd.xf.get("deskew")
            e = {"page": pd.pno, "label": pd.label or None, "printed_page": pd.printed, "width": r1(pd.width if not swapped else pd.height),
                 "height": r1(pd.height if not swapped else pd.width), "rotation": pd.rotation, "text_source": pd.source,
                 "columns": pd.columns, "n_blocks": sum(1 for b in blocks if b["page"] == pd.pno),
                 "garbled_ratio": round(pd.garbled, 3)}
            if pd.ocr:
                e["ocr"] = pd.ocr
            if pd.warnings:
                e["warnings"] = pd.warnings
            if pd.xf:
                e["content_rotation"] = pd.xf["rot"]
            pages.append(e)
        furn = []
        for pd in p.pages:
            for f in pd.furniture:
                ff = dict(f)
                ff["page"] = pd.pno
                if pd.xf and ff.get("bbox"):
                    ff["bbox"] = self.unbox(pd, ff["bbox"])
                furn.append(ff)
        footnotes = [{"id": b["id"], "page": b["page"], "text": b["text"], "bbox": b.get("bbox"),
                      "subtype": b.get("subtype", "footnote")} for b in blocks if b["type"] == "footnote"]
        out_blocks = []
        for b in blocks:
            ob = {k: v for k, v in b.items() if not k.startswith("_")}
            pd = b["_pd"]
            if pd.label:
                ob["page_label"] = pd.label
            out_blocks.append(ob)
        warnings_ = list(p.warnings)
        for pd in p.pages:
            for w in pd.warnings:
                ww = dict(w)
                ww["page"] = pd.pno
                ww.pop("trace", None)
                warnings_.append(ww)
        captions_unmatched = [b["id"] for b in blocks if b["type"] == "caption" and not b.get("table_id") and not b.get("figure_id")
                              and b.get("caption_kind") in ("Figure", "Table")]
        if captions_unmatched:
            warnings_.append({"page": None, "code": "caption_without_region",
                              "message": "以下题注未匹配到图/表区域：%s" % ", ".join(captions_unmatched[:20])})
        status = p.status
        if status == "success" and not any(b["text"] for b in blocks):
            status = "failed"
            p.status_reasons.append("未提取到任何文字（可能是扫描件且 OCR 不可用）")
        ocr_pages = [pd.pno for pd in p.pages if pd.source == "ocr"]
        if ocr_pages:
            warnings_.append({"page": None, "code": "ocr_structure_approximate",
                              "message": "第 %s 页为 OCR 结果：文字按置信度标注（ocr_conf / low_conf_words），公式与表格结构仅为近似，"
                                         "关键数值请对照 crops/ 或原页图像核对" % ",".join(map(str, ocr_pages[:20]))})
        res = {
            "schema": SCHEMA,
            "parser": {"name": "parse_pdf.py", "version": VERSION, "backend": p.backend,
                       "backend_version": str(p.backend_version), "ocr_engine": (p.tess or {}).get("version") if ocr_pages else None,
                       "ocr_lang": p.ocr_lang_used if ocr_pages else None,
                       "options": {"ocr": p.ocr_mode, "lang": p.lang, "pages": p.page_sel, "dpi": p.dpi},
                       "elapsed_s": round(time.time() - p.t0, 2), "created": now_iso()},
            "source": {"path": p.path, "file_name": os.path.basename(p.path),
                       "sha256": sha256_file(p.path) if os.path.exists(p.path) else None,
                       "bytes": os.path.getsize(p.path) if os.path.exists(p.path) else None,
                       "pages_total": getattr(p, "n_total", len(p.pages)), "pages_parsed": [pd.pno for pd in p.pages],
                       "encrypted": p.encrypted, "metadata": p.meta},
            "coordinate_system": COORDS,
            "status": status,
            "status_reasons": p.status_reasons,
            "stats": {"body_font_size": p.body_size, "body_font": p.body_font, "n_blocks": len(blocks),
                      "n_sections": len(sections), "n_tables": len(tables), "n_figures": len(figures),
                      "n_equations": len(equations), "n_references": len(refs), "n_footnotes": len(footnotes),
                      "ocr_pages": ocr_pages},
            "warnings": warnings_,
            "pages": pages,
            "front_matter": front,
            "outline_pdf": [{"level": l, "title": t, "page": pg} for l, t, pg in (p.toc or [])],
            "sections": sections,
            "blocks": out_blocks,
            "tables": [{k: v for k, v in t.items() if not k.startswith("_")} for t in tables],
            "figures": [{k: v for k, v in f.items() if not k.startswith("_")} for f in figures],
            "equations": [{k: v for k, v in e.items() if not k.startswith("_")} for e in equations],
            "footnotes": footnotes,
            "references": refs,
            "furniture": furn,
        }
        self.res = res
        self.tables_int, self.figures_int, self.eq_int = tables, figures, equations
        return res


# ---------------------------------------------------------------------------
# writing outputs
# ---------------------------------------------------------------------------
def render_markdown(res):
    out = []
    src = res["source"]
    out.append("<!-- source: %s | pages: %s | parser: parse_pdf.py %s (%s) | status: %s -->" %
               (src.get("file_name"), src.get("pages_total"), VERSION, res["parser"]["backend"], res["status"]))
    out.append("<!-- anchors like [p3:b12] = block id in document.json (page 3, block 12); "
               "'python3 parse_pdf.py show --block p3:b12' prints its bbox and lines -->")
    tables = {t["id"]: t for t in res["tables"]}
    eqs = {e["id"]: e for e in res["equations"]}
    figs = {f["id"]: f for f in res["figures"]}
    by_id = {b["id"]: b for b in res["blocks"]}
    cur_page = None
    skip = set()
    for b in res["blocks"]:
        if b["id"] in skip:
            continue
        if b["page"] != cur_page:
            cur_page = b["page"]
            lab = next((p.get("label") for p in res["pages"] if p["page"] == cur_page), None)
            out.append("\n<!-- page %d%s -->" % (cur_page, (' (label "%s")' % lab) if lab else ""))
        t = b["type"]
        a = "[%s]" % b["id"]
        text = b.get("text", "")
        if t == "title":
            out.append("\n# %s %s\n" % (text, a))
        elif t == "heading":
            lvl = min(6, (b.get("level") or 1) + 1)
            out.append("\n%s %s %s\n" % ("#" * lvl, text, a))
        elif t == "paragraph" or t == "list_item" or t == "code":
            chain = [b]
            nb = b
            while nb.get("continues_to") and nb["continues_to"] in by_id:
                nb = by_id[nb["continues_to"]]
                chain.append(nb)
                skip.add(nb["id"])
            if len(chain) > 1:
                aa = "[%s]" % "+".join(x["id"] for x in chain)
                txt = chain[0]["text"]
                for x in chain[1:]:
                    if txt.endswith("-") and x["text"][:1].islower():
                        txt = txt[:-1] + x["text"]
                    else:
                        txt = txt + " " + x["text"]
                out.append("%s %s\n" % (aa, txt))
            else:
                role = b.get("role")
                pre = {"authors": "(authors) ", "affiliation": "(affiliation) ", "abstract": "", "keywords": "",
                       "front_matter": "(front matter) "}.get(role, "")
                if t == "list_item":
                    out.append("- %s %s" % (a, text))
                elif t == "code":
                    out.append("%s\n```\n%s\n```\n" % (a, "\n".join(l["text"] for l in b.get("lines", []))))
                else:
                    out.append("%s %s%s\n" % (a, pre, text))
        elif t == "caption":
            out.append("%s (caption) %s\n" % (a, text))
        elif t == "table":
            tt = tables.get(b.get("table_id"))
            if tt:
                out.append("%s (table %s%s, %d×%d, conf %.2f)\n" % (a, tt["id"], (": " + tt["label"]) if tt.get("label") else "",
                                                               tt.get("n_rows", 0), tt.get("n_cols", 0), tt.get("confidence", 0)))
                if tt.get("markdown"):
                    out.append(tt["markdown"] + "\n")
            else:
                out.append("%s (table)\n" % a)
        elif t == "table_note":
            out.append("%s (table note) %s\n" % (a, text))
        elif t == "figure":
            ff = figs.get(b.get("figure_id"))
            lab = ff.get("label") if ff else None
            out.append("%s (figure%s; bbox %s; internal text: %s)\n" % (a, (" " + lab) if lab else "",
                                                                       b.get("bbox"), clip_text(text, 200) or "—"))
        elif t == "equation":
            e = eqs.get(b.get("equation_id"))
            num = (" (%s)" % ", ".join(e["numbers"])) if e and e.get("numbers") else ""
            out.append("%s (equation%s) $$ %s $$\n" % (a, num, b.get("text_marked") or text))
        elif t == "footnote":
            out.append("%s (%s) %s\n" % (a, b.get("subtype", "footnote"), text))
        elif t == "reference":
            out.append("%s (reference block) %s\n" % (a, text))
        else:
            out.append("%s %s\n" % (a, text))
    if res.get("references"):
        out.append("\n<!-- parsed reference entries -->")
        for r in res["references"]:
            out.append("- [%s] (p%d) %s" % (r["id"], r["page"], r["text"]))
    return "\n".join(out) + "\n"


def render_summary(res, max_items=40):
    L = []
    src = res["source"]
    st = res["stats"]
    L.append("FILE: %s  (%s pages, sha256 %s…)" % (src["file_name"], src["pages_total"], (src.get("sha256") or "")[:12]))
    L.append("STATUS: %s%s" % (res["status"], ("  — " + "; ".join(res["status_reasons"])) if res["status_reasons"] else ""))
    L.append("BACKEND: %s %s | OCR pages: %s | body font %.1fpt" % (res["parser"]["backend"], res["parser"]["backend_version"],
                                                                  st["ocr_pages"] or "none", st["body_font_size"]))
    cols = collections.Counter(p["columns"] for p in res["pages"])
    L.append("LAYOUT: " + ", ".join("%d page(s) with %d column(s)" % (n, c) for c, n in sorted(cols.items())))
    L.append("COUNTS: %d blocks, %d sections, %d tables, %d figures, %d equations, %d references, %d footnotes, %d furniture items removed" %
             (st["n_blocks"], st["n_sections"], st["n_tables"], st["n_figures"], st["n_equations"], st["n_references"],
              st["n_footnotes"], len(res["furniture"])))
    fm = res["front_matter"]
    if fm.get("title"):
        L.append("TITLE: %s  [%s]" % (clip_text(fm["title"]["text"], 200), ",".join(fm["title"].get("block_ids", [])) or fm["title"].get("source")))
    for a in fm.get("authors", [])[:4]:
        L.append("AUTHORS: %s [%s]" % (clip_text(a["text"], 200), a["block_id"]))
    for a in fm.get("affiliations", [])[:4]:
        L.append("AFFIL: %s [%s]" % (clip_text(a["text"], 200), a["block_id"]))
    if fm.get("abstract"):
        L.append("ABSTRACT: %s [%s]" % (clip_text(fm["abstract"]["text"], 300), ",".join(fm["abstract"]["block_ids"][:4])))
    if fm.get("keywords"):
        L.append("KEYWORDS: %s [%s]" % (clip_text(fm["keywords"]["text"], 200), fm["keywords"]["block_id"]))
    L.append("OUTLINE:")
    for s in res["sections"][:80]:
        L.append("  %s%s %s  (p%d, %s, %s)" % ("  " * (s["level"] - 1), s.get("number") or "", clip_text(s["title"], 90),
                                             s["page"], s["block_id"], s["id"]))
    if len(res["sections"]) > 80:
        L.append("  … %d more" % (len(res["sections"]) - 80))
    L.append("TABLES:")
    for t in res["tables"][:max_items]:
        L.append("  %s %s p%d %dx%d conf=%.2f %s caption=%s" % (t["id"], t.get("label") or "(no caption)", t["page"], t.get("n_rows", 0),
                                                              t.get("n_cols", 0), t.get("confidence", 0), t.get("block_id"),
                                                              clip_text((t.get("caption") or {}).get("text", ""), 90)))
    L.append("FIGURES:")
    for f in res["figures"][:max_items]:
        L.append("  %s %s p%d bbox=%s caption=%s" % (f["id"], f.get("label") or "(no caption)", f["page"], f.get("bbox"),
                                                   clip_text((f.get("caption") or {}).get("text", ""), 90)))
    L.append("EQUATIONS: " + ", ".join("%s%s@p%d" % (e["id"], ("(" + e["number"] + ")") if e.get("number") else "", e["page"])
                                       for e in res["equations"][:60]))
    if res["references"]:
        L.append("REFERENCES: %d entries, first: %s" % (len(res["references"]), clip_text(res["references"][0]["text"], 120)))
    if res["warnings"]:
        L.append("WARNINGS:")
        for w in res["warnings"][:25]:
            L.append("  [p%s] %s: %s" % (w.get("page") if w.get("page") is not None else "-", w["code"], clip_text(w["message"], 200)))
    return "\n".join(L) + "\n"


def structure_view(res):
    fm = res["front_matter"]
    return {
        "schema": SCHEMA + "/structure",
        "source": {k: res["source"][k] for k in ("file_name", "sha256", "pages_total")},
        "status": res["status"], "status_reasons": res["status_reasons"],
        "title": fm.get("title"), "authors": fm.get("authors"), "affiliations": fm.get("affiliations"),
        "abstract": fm.get("abstract"), "keywords": fm.get("keywords"),
        "sections": res["sections"],
        "figures": [{k: f.get(k) for k in ("id", "label", "page", "bbox", "caption", "block_id")} for f in res["figures"]],
        "tables": [{k: t.get(k) for k in ("id", "label", "page", "bbox", "caption", "n_rows", "n_cols", "header_rows",
                                          "confidence", "block_id", "markdown", "continued_from", "continues_to")}
                   for t in res["tables"]],
        "equations": [{k: e.get(k) for k in ("id", "number", "page", "bbox", "text_marked", "block_id")} for e in res["equations"]],
        "footnotes": res["footnotes"],
        "references": [{k: r.get(k) for k in ("id", "label", "text", "page", "doi", "arxiv", "year")} for r in res["references"]],
        "furniture_removed": res["furniture"],
        "warnings": res["warnings"],
    }


def write_outputs(parser, res):
    out = parser.out_dir
    os.makedirs(out, exist_ok=True)
    tdir = os.path.join(out, "tables")
    cdir = os.path.join(out, "crops")
    if os.path.isdir(tdir):
        shutil.rmtree(tdir, ignore_errors=True)
    if res["tables"]:
        os.makedirs(tdir, exist_ok=True)
        import csv
        for t in res["tables"]:
            base = os.path.join(tdir, t["id"])
            with open(base + ".md", "w", encoding="utf-8") as f:
                f.write("%s %s (page %d, bbox %s)\n\n" % (t["id"], t.get("label") or "", t["page"], t.get("bbox")))
                if t.get("caption"):
                    f.write("Caption [%s]: %s\n\n" % (t["caption"]["block_id"], t["caption"]["text"]))
                f.write((t.get("markdown") or "(no cells recovered)") + "\n")
                for n in t.get("notes", []):
                    f.write("\n> note: %s" % n)
            with open(base + ".html", "w", encoding="utf-8") as f:
                f.write(t.get("html") or "<table></table>")
            if t.get("n_rows"):
                m = grid_to_matrix(t)
                with open(base + ".csv", "w", encoding="utf-8", newline="") as f:
                    csv.writer(f).writerows(m)
    # crops for tables / figures / equations
    if parser.want_crops and parser.backend in ("pymupdf", "image") or (parser.want_crops and have_module("pypdfium2")):
        try:
            if os.path.isdir(cdir):
                shutil.rmtree(cdir, ignore_errors=True)
            os.makedirs(cdir, exist_ok=True)
            items = []
            for t in res["tables"]:
                if t.get("bbox"):
                    items.append(("table", t))
            for f in res["figures"]:
                if f.get("bbox"):
                    items.append(("figure", f))
            for e in res["equations"]:
                if e.get("bbox"):
                    items.append(("equation", e))
            for kind, it in items[:120]:
                bb = it["bbox"]
                pad = 3
                clip = (max(0, bb[0] - pad), max(0, bb[1] - pad), bb[2] + pad, bb[3] + pad)
                dpi = 150 if kind != "equation" else 200
                img = parser.render(it["page"], dpi, clip=clip)
                name = "%s_p%d_%s.png" % (kind, it["page"], it["id"])
                img.save(os.path.join(cdir, name))
                it["crop"] = "crops/" + name
        except Exception as e:
            res["warnings"].append({"page": None, "code": "crop_failed", "message": "裁剪预览图失败：%r" % (e,)})
    with open(os.path.join(out, "document.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    with open(os.path.join(out, "document.md"), "w", encoding="utf-8") as f:
        f.write(render_markdown(res))
    with open(os.path.join(out, "summary.txt"), "w", encoding="utf-8") as f:
        f.write(render_summary(res))
    with open(os.path.join(out, "structure.json"), "w", encoding="utf-8") as f:
        json.dump(structure_view(res), f, ensure_ascii=False, indent=1)


def parse_file(path, out_dir=None, **kw):
    p = PDFParser(path, out_dir=out_dir, **kw)
    return p.run()


# ---------------------------------------------------------------------------
# loading parsed docs (search / show / verify)
# ---------------------------------------------------------------------------
def default_out_dir():
    env = os.environ.get("PDF_SKILL_OUT")
    if env:
        return env
    if os.path.isdir("/app/output") and os.access("/app/output", os.W_OK):
        return "/app/output"
    return os.path.abspath("pdf_skill_output")


def default_work_dir():
    env = os.environ.get("PDF_SKILL_WORK")
    if env:
        return env
    if os.path.isdir("/app/work") and os.access("/app/work", os.W_OK):
        return "/app/work"
    return os.path.abspath("pdf_skill_work")


def find_docs(doc_arg=None):
    paths = []
    if doc_arg:
        for d in doc_arg.split(","):
            d = d.strip()
            if os.path.isfile(d) and d.endswith(".json"):
                paths.append(d)
            elif os.path.isdir(d) and os.path.isfile(os.path.join(d, "document.json")):
                paths.append(os.path.join(d, "document.json"))
            else:
                paths += glob.glob(os.path.join(default_out_dir(), "parsed", "*%s*" % d, "document.json"))
    else:
        paths = sorted(glob.glob(os.path.join(default_out_dir(), "parsed", "*", "document.json")))
        if not paths and os.path.isfile("document.json"):
            paths = ["document.json"]
    docs = []
    for pth in paths:
        try:
            with open(pth, encoding="utf-8") as f:
                d = json.load(f)
            d["_path"] = pth
            d["_name"] = os.path.basename(os.path.dirname(os.path.abspath(pth)))
            docs.append(d)
        except Exception as e:
            print("无法读取 %s: %r" % (pth, e), file=sys.stderr)
    return docs


def doc_units(d):
    """Searchable text units: blocks (+ table rows)."""
    units = []
    for b in d["blocks"]:
        units.append({"id": b["id"], "page": b["page"], "type": b["type"], "text": b.get("text", ""),
                      "bbox": b.get("bbox"), "section": b.get("section")})
    for t in d.get("tables", []):
        rows = collections.defaultdict(list)
        for c in t.get("cells", []):
            rows[c["r"]].append(c)
        for r, cs in sorted(rows.items()):
            cs.sort(key=lambda c: c["c"])
            units.append({"id": "%s:r%d" % (t["id"], r), "page": t["page"], "type": "table_row",
                          "text": " | ".join(c["text"] for c in cs), "bbox": rbox(union([c.get("bbox") for c in cs])),
                          "section": None, "table": t["id"], "block": t.get("block_id")})
    return units


def norm_match(s):
    s = unicodedata.normalize("NFKC", clean_text(s or "")).lower()
    s = re.sub(r"[‐‑‒–—―−]", "-", s)
    s = re.sub(r"[‘’‚‛′]", "'", s)
    s = re.sub(r"[“”„‟″]", '"', s)
    s = s.replace("\u00ad", "")
    s = re.sub(r"(\w)-\s+(\w)", r"\1\2", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"(?<=[\u4e00-\u9fff]) (?=[\u4e00-\u9fff])", "", s)
    return s


def tokenize(s):
    s = norm_match(s)
    toks = re.findall(r"[a-z0-9]+(?:[.\-][a-z0-9]+)*|[\u4e00-\u9fff]", s)
    out = []
    cjk = [t for t in toks if is_cjk(t)]
    for t in toks:
        if not is_cjk(t):
            out.append(t)
    for a, b in zip(cjk, cjk[1:]):
        out.append(a + b)
    out.extend(cjk)
    return out


def cmd_search(args):
    docs = find_docs(args.doc)
    if not docs:
        print("没有找到已解析文档；先运行 parse_pdf.py case 或 parse。")
        return 2
    q = args.query
    results = []
    for d in docs:
        units = doc_units(d)
        if args.type:
            types = set(args.type.split(","))
            units = [u for u in units if u["type"] in types or (u["type"] == "table_row" and "table" in types)]
        if args.page:
            units = [u for u in units if u["page"] == args.page]
        if args.regex:
            rx = re.compile(q, re.I)
            for u in units:
                m = rx.search(u["text"])
                if m:
                    results.append((10.0, d, u, m.start(), m.end()))
            continue
        qt = tokenize(q)
        if not qt:
            continue
        N = len(units) or 1
        df = collections.Counter()
        toks = []
        for u in units:
            tt = tokenize(u["text"])
            toks.append(tt)
            for t in set(tt):
                df[t] += 1
        avg = sum(len(t) for t in toks) / float(N) or 1.0
        nq = norm_match(q)
        for u, tt in zip(units, toks):
            if not tt:
                continue
            tf = collections.Counter(tt)
            sc = 0.0
            for t in set(qt):
                if t in tf:
                    idf = math.log(1 + (N - df[t] + 0.5) / (df[t] + 0.5))
                    sc += idf * tf[t] * 2.2 / (tf[t] + 1.2 * (0.25 + 0.75 * len(tt) / avg))
            nt = norm_match(u["text"])
            pos = nt.find(nq) if nq else -1
            if pos >= 0:
                sc += 6.0
            if sc > 0:
                hl = len(nq)
                if pos < 0:
                    for t in sorted(set(qt), key=lambda t: -len(t)):
                        pos = nt.find(t)
                        if pos >= 0:
                            hl = len(t)
                            break
                results.append((sc, d, u, max(0, pos), max(0, pos) + hl))
    results.sort(key=lambda r: -r[0])
    if not results:
        print("无匹配。可换同义词/英文原词，或用 --regex。")
        return 1
    multi = len(docs) > 1
    for sc, d, u, a, b in results[: args.k]:
        t = norm_match(u["text"]) if not args.regex else u["text"]
        lo = max(0, a - args.context)
        hi = min(len(t), b + args.context)
        snip = ("…" if lo > 0 else "") + t[lo:a] + "«" + t[a:b] + "»" + t[b:hi] + ("…" if hi < len(t) else "")
        sec = u.get("section")
        print("%s%s | p%d | %s | bbox=%s%s | score=%.1f" % ((d["_name"] + ":") if multi else "", u["id"], u["page"], u["type"],
                                                         u.get("bbox"), (" | " + sec) if sec else "", sc))
        print("    " + snip.replace("\n", " "))
    return 0


def find_block(d, bid):
    for b in d["blocks"]:
        if b["id"] == bid:
            return b
    return None


def cmd_show(args):
    docs = find_docs(args.doc)
    if not docs:
        print("没有找到已解析文档。")
        return 2
    rc = 1
    for d in docs:
        pre = ("== %s ==\n" % d["_name"]) if len(docs) > 1 else ""
        if args.block:
            for bid in args.block.split(","):
                bid = bid.strip().split(":", 1)[-1] if bid.count(":") == 2 else bid.strip()
                b = find_block(d, bid)
                if b:
                    rc = 0
                    print(pre + json.dumps({k: v for k, v in b.items()}, ensure_ascii=False, indent=1)[: args.max_chars])
        elif args.page:
            blocks = [b for b in d["blocks"] if b["page"] == args.page]
            if blocks:
                rc = 0
                print(pre + "page %d (%d blocks)" % (args.page, len(blocks)))
                for b in blocks:
                    print("[%s] %s%s bbox=%s :: %s" % (b["id"], b["type"], ("/" + b["role"]) if b.get("role") else "",
                                                      b.get("bbox"), clip_text(b.get("text", ""), args.width)))
                fur = [f for f in d.get("furniture", []) if f["page"] == args.page]
                for f in fur:
                    print("  (removed %s) %s bbox=%s" % (f["kind"], clip_text(f["text"], 100), f.get("bbox")))
        elif args.section:
            key = args.section.strip().lower()
            secs = [s for s in d["sections"] if (s.get("number") or "").lower() == key or s["id"].lower() == key] or \
                   [s for s in d["sections"] if key in (s["title"] or "").lower()]
            if secs:
                rc = 0
                s = secs[0]
                ids = set([s["id"]])
                for x in d["sections"]:
                    if x.get("parent") in ids:
                        ids.add(x["id"])
                total = 0
                print(pre + "SECTION %s %s %s (p%d)" % (s["id"], s.get("number") or "", s["title"], s["page"]))
                for b in d["blocks"]:
                    if b.get("section") in ids and b["id"] != s["block_id"]:
                        line = "[%s] (%s) %s" % (b["id"], b["type"], b.get("text", ""))
                        total += len(line)
                        if total > args.max_chars:
                            print("… (truncated; use --max-chars)")
                            break
                        print(line)
        elif args.table:
            key = args.table.strip()
            ts = [t for t in d["tables"] if t["id"].lower() == key.lower() or (t.get("number") or "") == key or
                  (t.get("label") or "").lower() == key.lower()]
            for t in ts:
                rc = 0
                print(pre + "%s %s p%d bbox=%s block=%s conf=%.2f method=%s" % (t["id"], t.get("label"), t["page"], t.get("bbox"),
                                                                                t.get("block_id"), t.get("confidence", 0), t.get("method")))
                if t.get("caption"):
                    print("caption [%s]: %s" % (t["caption"]["block_id"], t["caption"]["text"]))
                print(t.get("markdown") or "(no cells)")
                if args.cells:
                    for c in t.get("cells", []):
                        print("  r%d c%d rs%d cs%d %s bbox=%s" % (c["r"], c["c"], c.get("rowspan", 1), c.get("colspan", 1),
                                                                  json.dumps(c["text"], ensure_ascii=False), c.get("bbox")))
                for n in t.get("notes", []):
                    print("note:", n)
                if t.get("continues_to") or t.get("continued_from"):
                    print("continuation:", t.get("continued_from"), "->", t.get("continues_to"))
        elif args.figure:
            key = args.figure.strip()
            for f in d["figures"]:
                if f["id"].lower() == key.lower() or (f.get("number") or "") == key:
                    rc = 0
                    print(pre + json.dumps(f, ensure_ascii=False, indent=1))
        elif args.equation:
            key = args.equation.strip().strip("()")
            for e in d["equations"]:
                if e["id"].lower() == key.lower() or key in (e.get("numbers") or []):
                    rc = 0
                    print(pre + json.dumps(e, ensure_ascii=False, indent=1))
        elif args.refs:
            rc = 0
            for r in d["references"]:
                print("[%s] p%d %s" % (r["id"], r["page"], r["text"]))
        elif args.outline:
            rc = 0
            for s in d["sections"]:
                print("%s%s %s (p%d, %s)" % ("  " * (s["level"] - 1), s.get("number") or "", s["title"], s["page"], s["block_id"]))
        elif args.footnotes:
            rc = 0
            for fn in d.get("footnotes", []):
                print("[%s] p%d %s" % (fn["id"], fn["page"], fn["text"]))
        else:
            print(open(os.path.join(os.path.dirname(d["_path"]), "summary.txt"), encoding="utf-8").read())
            rc = 0
    if rc:
        print("未找到对应内容。")
    return rc


# ---------------------------------------------------------------------------
# verify evidence
# ---------------------------------------------------------------------------
QUOTE_KEYS = ("quote", "evidence_text", "source_text", "excerpt", "original_text", "原文", "引文", "text_span", "snippet")
PAGE_KEYS = ("page", "page_number", "page_no", "页码")


def best_match(quote, texts):
    """texts: list of (key, text). Return (score, key, kind)."""
    nq = norm_match(quote)
    if not nq:
        return 0.0, None, "empty"
    nq_ns = nq.replace(" ", "")
    best = (0.0, None, "not_found")
    exact = []
    loose = []
    for key, t in texts:
        nt = norm_match(t)
        if nq in nt:
            exact.append((len(nt), key))
        elif nq_ns and nq_ns in nt.replace(" ", ""):
            loose.append((len(nt), key))
    if exact:                       # most specific container wins (table row/cell over whole table)
        return 1.0, min(exact)[1], "exact"
    if loose:
        return 0.99, min(loose)[1], "exact_ignoring_spaces"
    L = len(nq)
    for key, t in texts:
        nt = norm_match(t)
        if not nt:
            continue
        if len(nt) <= L * 1.3:
            r = difflib.SequenceMatcher(None, nq, nt, autojunk=False).ratio()
            if r > best[0]:
                best = (r, key, "fuzzy")
            continue
        sm = difflib.SequenceMatcher(None, nt, nq, autojunk=False)
        for blk in sm.get_matching_blocks():
            if blk.size < max(4, min(12, L // 6)):
                continue
            start = max(0, blk.a - blk.b - 5)
            for s in (start, max(0, start - L // 4), start + L // 4):
                win = nt[s: s + L + 10]
                r = difflib.SequenceMatcher(None, nq, win, autojunk=False).ratio()
                if r > best[0]:
                    best = (r, key, "fuzzy")
    if best[2] == "fuzzy" and best[0] < 0.75:
        return best[0], best[1], "not_found"
    return best


def quote_line_bbox(block, quote):
    """Smallest run of lines in the block whose text contains the quote -> union bbox (precise evidence box)."""
    ls = block.get("lines") or []
    if not ls:
        return None
    nq = norm_match(quote).replace(" ", "")
    if not nq:
        return None
    best = None
    for i in range(len(ls)):
        acc = ""
        for j in range(i, min(len(ls), i + 14)):
            acc += norm_match(ls[j]["text"]).replace(" ", "")
            if nq in acc or nq.replace("-", "") in acc.replace("-", ""):
                if best is None or (j - i) < (best[1] - best[0]):
                    best = (i, j)
                break
    if best is None:
        return None
    return rbox(union([ls[k]["bbox"] for k in range(best[0], best[1] + 1) if ls[k].get("bbox")]))


def walk_evidence(obj, path="$"):
    if isinstance(obj, dict):
        qk = next((k for k in QUOTE_KEYS if isinstance(obj.get(k), str) and obj.get(k).strip()), None)
        if qk or ("block_id" in obj and isinstance(obj.get("block_id"), str)):
            yield path, obj, qk
        for k, v in obj.items():
            if k in ("evidence_check", "_verification"):
                continue
            yield from walk_evidence(v, "%s.%s" % (path, k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from walk_evidence(v, "%s[%d]" % (path, i))


def page_texts(d, page=None, block_id=None):
    out = []
    for b in d["blocks"]:
        if page is not None and b["page"] != page:
            continue
        if b.get("text"):
            out.append((b["id"], b["text"]))
            if b.get("lines"):
                out.append((b["id"], " ".join(l["text"] for l in b["lines"])))
    for t in d.get("tables", []):
        if page is not None and t["page"] != page:
            continue
        tid = t.get("block_id") or t["id"]
        for c in t.get("cells", []):
            out.append(("%s#c%d_%d" % (tid, c["r"], c["c"]), c["text"]))
        rows = collections.defaultdict(list)
        for c in t.get("cells", []):
            rows[c["r"]].append(c)
        for r, cs in rows.items():
            cs.sort(key=lambda c: c["c"])
            out.append(("%s#r%d" % (tid, r), " ".join(c["text"] for c in cs)))
            out.append(("%s#r%d" % (tid, r), " | ".join(c["text"] for c in cs)))
    for f in d.get("furniture", []):
        if page is not None and f["page"] != page:
            continue
        out.append(("furniture:p%d" % f["page"], f["text"]))
    for r in d.get("references", []):
        if page is not None and page not in r.get("pages", [r["page"]]):
            continue
        out.append((r["block_ids"][0] if r.get("block_ids") else r["id"], r["text"]))
    if block_id:
        out = [x for x in out if x[0].split("#")[0] == block_id] + [x for x in out if x[0].split("#")[0] != block_id]
    return out


def table_part_bbox(d, key):
    """key like 'p2:b2#r3' or 'p2:b2#c3_1' -> bbox of that table row / cell."""
    if "#" not in key:
        return None
    bid, part = key.split("#", 1)
    t = next((t for t in d.get("tables", []) if t.get("block_id") == bid or t["id"] == bid), None)
    if not t:
        return None
    if part.startswith("r"):
        r = int(part[1:])
        return rbox(union([c.get("bbox") for c in t.get("cells", []) if c["r"] == r]))
    if part.startswith("c"):
        r, c_ = map(int, part[1:].split("_"))
        cell = next((c for c in t.get("cells", []) if c["r"] == r and c["c"] == c_), None)
        return cell.get("bbox") if cell else None
    return None


def cmd_verify(args):
    rpath = args.result or os.path.join(default_out_dir(), "result.json")
    if not os.path.isfile(rpath):
        print("找不到 %s" % rpath)
        return 2
    with open(rpath, encoding="utf-8") as f:
        try:
            res = json.load(f)
        except Exception as e:
            print("result.json 不是合法 JSON：%r" % (e,))
            return 2
    docs = find_docs(args.doc)
    if not docs:
        print("没有找到已解析文档（document.json），无法核验。")
        return 2
    report = {"checked_at": now_iso(), "n_evidence": 0, "verified": 0, "located": 0, "not_found": [],
              "page_mismatch": [], "missing_fields": [], "previews": []}
    pages_to_render = collections.defaultdict(list)
    for path, ev, qk in walk_evidence(res):
        quote = ev.get(qk) if qk else None
        doc = docs[0]
        fname = ev.get("file") or ev.get("source") or ev.get("doc") or ev.get("pdf")
        if isinstance(fname, str) and len(docs) > 1:
            for d in docs:
                if d["_name"] in fname or d["source"]["file_name"] in fname:
                    doc = d
        page = None
        for pk in PAGE_KEYS:
            v = ev.get(pk)
            if isinstance(v, int):
                page = v
            elif isinstance(v, str) and v.strip().isdigit():
                page = int(v.strip())
            if page:
                break
        bid = ev.get("block_id") if isinstance(ev.get("block_id"), str) else None
        if not quote:
            if bid:
                b = find_block(doc, bid.split(":", 1)[-1] if bid.count(":") == 2 else bid)
                report["n_evidence"] += 1
                if b:
                    report["verified"] += 1
                    if not args.no_write:
                        ev.setdefault("page", b["page"])
                        ev.setdefault("bbox", b.get("bbox"))
                        ev["verified"] = True
                    pages_to_render[(doc["_path"], b["page"])].append(b.get("bbox"))
                else:
                    report["not_found"].append({"path": path, "block_id": bid, "reason": "block_id 不存在"})
                    if not args.no_write:
                        ev["verified"] = False
            continue
        report["n_evidence"] += 1
        sc, key, kind = (0.0, None, "not_found")
        if page:
            sc, key, kind = best_match(quote, page_texts(doc, page, bid))
        found_page = page
        if kind == "not_found":
            sc2, key2, kind2 = best_match(quote, page_texts(doc, None, bid))
            if kind2 != "not_found":
                sc, key, kind = sc2, key2, kind2
                b = find_block(doc, key.split("#")[0]) if key and not key.startswith("furniture") else None
                found_page = b["page"] if b else (int(key.split(":p")[-1]) if key and key.startswith("furniture:p") else None)
                if page and found_page and found_page != page:
                    report["page_mismatch"].append({"path": path, "given_page": page, "found_page": found_page,
                                                    "block_id": key})
        if kind == "not_found":
            report["not_found"].append({"path": path, "quote": clip_text(quote, 160), "page": page,
                                        "best_score": round(sc, 2)})
            if not args.no_write:
                ev["verified"] = False
                ev["verify_note"] = "引文未在原文中找到（最佳相似度 %.2f）；请核对或改为原文逐字摘录" % sc
            continue
        report["verified"] += 1
        b = find_block(doc, key.split("#")[0]) if key and not key.startswith("furniture") else None
        part_box = table_part_bbox(doc, key) if key else None
        if not args.no_write:
            ev["verified"] = True
            ev["match"] = kind if kind != "fuzzy" else "fuzzy(%.2f)" % sc
            if b is not None:
                if not ev.get("page") and not any(ev.get(k) for k in PAGE_KEYS):
                    ev["page"] = b["page"]
                    report["located"] += 1
                if not ev.get("block_id"):
                    ev["block_id"] = b["id"]
                if not ev.get("bbox") and b.get("bbox"):
                    ev["bbox"] = b["bbox"]
                if found_page and page and found_page != page:
                    ev["verify_note"] = "引文实际位于第 %d 页（给出的是第 %d 页）" % (found_page, page)
                    ev["page_found"] = found_page
                qb = part_box or quote_line_bbox(b, quote)
                if qb:
                    ev["quote_bbox"] = qb
        if b is not None:
            qb = part_box or quote_line_bbox(b, quote)
            pages_to_render[(doc["_path"], b["page"])].append(qb or b.get("bbox"))
    # contract completeness
    contract = None
    case_path = args.case or "/input/case.json"
    case_id = None
    if os.path.isfile(case_path):
        try:
            with open(case_path, encoding="utf-8") as f:
                case = json.load(f)
            contract = find_key(case, ("output_contract", "outputContract", "output_schema", "result_schema"))
            case_id = find_key(case, ("case_id", "caseId", "case-id"))
        except Exception:
            pass
    fields = contract_fields(contract) if contract is not None else []
    for fld in fields:
        if fld not in res or res.get(fld) in (None, "", [], {}):
            report["missing_fields"].append(fld)
    if case_id is not None and res.get("case_id") != case_id:
        report["case_id_problem"] = "result.json 的 case_id=%r 与 case.json 的 %r 不一致" % (res.get("case_id"), case_id)
        if not args.no_write:
            res["case_id"] = case_id
    # previews
    if not args.no_render and pages_to_render and get_fitz():
        try:
            fz = get_fitz()
            pdir = os.path.join(os.path.dirname(os.path.abspath(rpath)), "evidence_previews")
            os.makedirs(pdir, exist_ok=True)
            for (dpath, pg), boxes in list(pages_to_render.items())[:16]:
                d = next(x for x in docs if x["_path"] == dpath)
                src = d["source"]["path"]
                if not os.path.isfile(src):
                    continue
                doc = fz.open(src)
                if doc.needs_pass:
                    continue
                page = doc[pg - 1]
                for bb in boxes:
                    if bb:
                        try:
                            page.draw_rect(fz.Rect(*bb), color=(1, 0, 0), width=1.4)
                        except Exception:
                            pass
                pix = page.get_pixmap(matrix=fz.Matrix(1.4, 1.4), alpha=False)
                name = "%s_p%d.png" % (d["_name"], pg)
                pix.save(os.path.join(pdir, name))
                report["previews"].append("evidence_previews/" + name)
        except Exception as e:
            report["preview_error"] = repr(e)
    nf = len(report["not_found"])
    summary = {"checked_at": report["checked_at"], "evidence_items": report["n_evidence"], "verified": report["verified"],
               "not_found": nf, "page_mismatch": len(report["page_mismatch"]), "missing_contract_fields": report["missing_fields"],
               "previews": report["previews"], "tool": "parse_pdf.py verify %s" % VERSION}
    if not args.no_write:
        res["evidence_check"] = summary
        sr = res.get("status_reason")
        if isinstance(sr, str) and sr.startswith("骨架由 parse_pdf.py case 生成") and not report["missing_fields"]:
            res["status_reason"] = sr.split("；", 1)[1] if "；" in sr else ""
        st = res.get("status")
        if isinstance(st, str) and st.lower() in ("success", "succeeded", "complete", "completed", "ok") and \
                (nf or report["missing_fields"]):
            res["status"] = "partial"
            reason = "verify: %d 条引文未在原文找到；缺失字段：%s" % (nf, ", ".join(report["missing_fields"]) or "无")
            prev = res.get("status_reason")
            res["status_reason"] = (prev + "；" if isinstance(prev, str) and prev else "") + reason
        cl = res.get("change_log")
        if isinstance(cl, list):
            cl.append({"time": now_iso(), "action": "parse_pdf.py verify: %d/%d 条证据核验通过" % (report["verified"], report["n_evidence"])})
        tmp = rpath + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
        os.replace(tmp, rpath)
        with open(os.path.join(os.path.dirname(os.path.abspath(rpath)), "evidence_check.json"), "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
    print("证据核验：%d 条，通过 %d，未找到 %d，页码不符 %d，补全定位 %d" % (report["n_evidence"], report["verified"], nf,
                                                          len(report["page_mismatch"]), report["located"]))
    for x in report["not_found"][:20]:
        print("  未找到: %s  %s" % (x["path"], json.dumps(x.get("quote") or x.get("block_id"), ensure_ascii=False)))
    for x in report["page_mismatch"][:20]:
        print("  页码不符: %s 给出 p%s，实际 p%s" % (x["path"], x["given_page"], x["found_page"]))
    if report["missing_fields"]:
        print("  合同字段缺失或为空: %s" % ", ".join(report["missing_fields"]))
    if report.get("case_id_problem"):
        print("  " + report["case_id_problem"])
    if report["previews"]:
        print("  高亮预览: %s" % ", ".join(report["previews"][:8]))
    return 0 if not nf and not report["missing_fields"] else 1


# ---------------------------------------------------------------------------
# case runner (Harbor contract)
# ---------------------------------------------------------------------------
def find_key(obj, keys):
    if isinstance(obj, dict):
        for k in keys:
            if k in obj:
                return obj[k]
        for v in obj.values():
            r = find_key(v, keys)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, keys)
            if r is not None:
                return r
    return None


def contract_fields(contract):
    if contract is None:
        return []
    if isinstance(contract, str):
        s = contract.strip()
        try:
            return contract_fields(json.loads(s))
        except Exception:
            names = re.findall(r"`([A-Za-z_][\w\-]*)`", s) or re.findall(r"^\s*[-*]\s*([A-Za-z_][\w\-]*)\s*[:：]", s, re.M)
            if not names:
                names = [x.strip() for x in re.split(r"[,，;\n]", s) if re.fullmatch(r"[A-Za-z_][\w\-]*", x.strip())]
            return list(dict.fromkeys(names))
    if isinstance(contract, list):
        names = []
        for it in contract:
            if isinstance(it, str):
                names.append(it)
            elif isinstance(it, dict):
                n = it.get("name") or it.get("field") or it.get("key") or it.get("id")
                if isinstance(n, str):
                    names.append(n)
        return list(dict.fromkeys(names))
    if isinstance(contract, dict):
        if isinstance(contract.get("properties"), dict):
            return list(contract["properties"].keys())
        for k in ("fields", "required_fields", "output_fields", "keys"):
            if k in contract:
                return contract_fields(contract[k])
        if isinstance(contract.get("required"), list) and all(isinstance(x, str) for x in contract["required"]):
            return list(contract["required"])
        return [k for k in contract.keys() if k not in ("type", "description", "additionalProperties", "$schema", "title")]
    return []


def discover_inputs(case, case_path, input_dir):
    found = []
    seen = set()
    bases = [os.path.dirname(os.path.abspath(case_path)) if case_path else None, input_dir, os.getcwd(), "/input", "/app"]
    bases = [b for b in bases if b]

    def add(pth):
        rp = os.path.realpath(pth)
        if rp not in seen and os.path.isfile(rp):
            seen.add(rp)
            found.append(pth)

    def walk(o):
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, str) and len(o) < 600 and re.search(r"\.(pdf|png|jpe?g|tiff?)$", o.strip(), re.I):
            s = o.strip()
            cands = [s] if os.path.isabs(s) else [os.path.join(b, s) for b in bases]
            for c in cands:
                if os.path.isfile(c):
                    add(c)
                    break

    walk(case)
    for root in [input_dir] + ([os.path.dirname(os.path.abspath(case_path))] if case_path else []):
        if root and os.path.isdir(root):
            for dp, dn, fn in os.walk(root):
                for f in sorted(fn):
                    pth = os.path.join(dp, f)
                    if f.lower().endswith(".pdf"):
                        add(pth)
                    elif not os.path.splitext(f)[1] or f.lower().endswith((".bin", ".dat")):
                        try:
                            with open(pth, "rb") as fh:
                                if fh.read(5) == b"%PDF-":
                                    add(pth)
                        except Exception:
                            pass
    pdfs = [f for f in found if f.lower().endswith(".pdf") or not re.search(r"\.(png|jpe?g|tiff?)$", f, re.I)]
    imgs = [f for f in found if re.search(r"\.(png|jpe?g|tiff?)$", f, re.I)]
    return pdfs, imgs


def find_task_md(case_path, input_dir):
    for d in [os.path.dirname(os.path.abspath(case_path)) if case_path else None, input_dir, os.getcwd(), "/input", "/app",
              "/app/work"]:
        if d and os.path.isfile(os.path.join(d, "task.md")):
            return os.path.join(d, "task.md")
    return None


def safe_stem(path, used):
    s = re.sub(r"[^\w.\-]+", "_", os.path.splitext(os.path.basename(path))[0])[:60] or "doc"
    base = s
    k = 2
    while s in used:
        s = "%s_%d" % (base, k)
        k += 1
    used.add(s)
    return s


def cmd_case(args):
    out = args.out or default_out_dir()
    work = args.work or default_work_dir()
    os.makedirs(out, exist_ok=True)
    os.makedirs(work, exist_ok=True)
    case_path = args.case
    case = {}
    if case_path and os.path.isfile(case_path):
        try:
            with open(case_path, encoding="utf-8") as f:
                case = json.load(f)
        except Exception as e:
            print("[case] case.json 无法解析：%r" % (e,))
    else:
        js = sorted(glob.glob(os.path.join(args.input_dir, "*.json")))
        if js:
            case_path = js[0]
            try:
                with open(case_path, encoding="utf-8") as f:
                    case = json.load(f)
            except Exception:
                case = {}
        print("[case] 未找到 %s；使用 %s" % (args.case, case_path or "(无 case.json)"))
    case_id = find_key(case, ("case_id", "caseId", "case-id"))
    if case_id is None and isinstance(case, dict):
        case_id = case.get("id")
    contract = find_key(case, ("output_contract", "outputContract", "output_schema", "result_schema"))
    task_md = find_task_md(case_path, args.input_dir)
    task_text = ""
    if task_md:
        with open(task_md, encoding="utf-8", errors="replace") as f:
            task_text = f.read()
    if contract is None and task_text:
        m = re.search(r"output_contract[\s\S]{0,40}?```(?:json)?\s*([\s\S]+?)```", task_text)
        if m:
            try:
                contract = json.loads(m.group(1))
            except Exception:
                contract = m.group(1)
    fields = contract_fields(contract)
    print("[case] case_id = %r" % (case_id,))
    print("[case] case.json = %s" % (case_path,))
    print("[case] task.md  = %s (%d chars)" % (task_md, len(task_text)))
    print("[case] output_contract fields = %s" % (fields or "(未找到 output_contract，请阅读 task.md/case.json 自行确定)"))
    if contract is not None:
        print("[case] output_contract (raw, truncated):")
        print(clip_text(json.dumps(contract, ensure_ascii=False, indent=1) if not isinstance(contract, str) else contract, 3000))
    if task_text and not args.no_task_print:
        print("------ task.md ------")
        print(clip_text(task_text, 6000))
        print("---------------------")
    pdfs, imgs = discover_inputs(case, case_path, args.input_dir)
    inputs = pdfs or imgs
    print("[case] inputs: %s" % (inputs or "(未找到 PDF/图片输入)"))
    rpath = os.path.join(out, "result.json")
    sources = []
    used = set()
    parsed = []
    for pth in inputs:
        stem = safe_stem(pth, used)
        odir = os.path.join(out, "parsed", stem)
        t1 = time.time()
        try:
            res = parse_file(pth, out_dir=odir, ocr=args.ocr, lang=args.lang, password=args.password, dpi=args.dpi,
                             time_budget=args.time_budget, work_dir=os.path.join(work, "ocr_tmp"), quiet=True, pages=args.pages)
        except Exception as e:
            import traceback
            print("[case] 解析失败 %s: %r" % (pth, e))
            traceback.print_exc()
            sources.append({"file": pth, "parse_status": "failed", "error": repr(e)})
            continue
        parsed.append((pth, odir, res))
        sources.append({"file": pth, "sha256": res["source"].get("sha256"), "pages": res["source"].get("pages_total"),
                        "parse_status": res["status"], "parsed_dir": odir,
                        "artifacts": ["document.json", "document.md", "structure.json", "summary.txt", "tables/", "crops/"],
                        "parser": "parse_pdf.py %s (%s %s)" % (VERSION, res["parser"]["backend"], res["parser"]["backend_version"]),
                        "elapsed_s": round(time.time() - t1, 1)})
    # result.json skeleton (never clobber the agent's content)
    existing = None
    if os.path.isfile(rpath):
        try:
            with open(rpath, encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            shutil.copyfile(rpath, rpath + ".bak")
            existing = None
    r = existing if isinstance(existing, dict) else {}
    r.setdefault("case_id", case_id)
    if case_id is not None:
        r["case_id"] = case_id
    for fld in fields:
        r.setdefault(fld, None)
    parse_failed = [s for s in sources if s.get("parse_status") == "failed"]
    if "status" not in r or r.get("status") in (None, "partial", "pending"):
        r["status"] = "partial"
        r.setdefault("status_reason", "骨架由 parse_pdf.py case 生成，答案字段待填写" +
                     ("；输入解析失败：%s" % [s["file"] for s in parse_failed] if parse_failed else "") +
                     ("" if inputs else "；未找到 PDF 输入"))
    r.setdefault("sources", [])
    known = {s.get("file") for s in r["sources"] if isinstance(s, dict)}
    for s in sources:
        if s["file"] not in known:
            r["sources"].append(s)
    r.setdefault("uncertainty", [])
    r.setdefault("change_log", [])
    r["change_log"].append({"time": now_iso(), "action": "parse_pdf.py case: 解析 %d 个输入，写入/更新骨架" % len(inputs)})
    with open(rpath, "w", encoding="utf-8") as f:
        json.dump(r, f, ensure_ascii=False, indent=2)
    print("[case] wrote %s (status=%s; pending fields: %s)" % (rpath, r["status"], [k for k in fields if r.get(k) is None]))
    for pth, odir, res in parsed:
        print("\n========== SUMMARY: %s ==========" % os.path.basename(pth))
        print(open(os.path.join(odir, "summary.txt"), encoding="utf-8").read())
        print("artifacts: %s/{document.md, document.json, structure.json, tables/, crops/}" % odir)
    print("\nNEXT: search -> show -> fill result.json with evidence {page, block_id, quote} -> verify")
    return 0 if inputs and not parse_failed else 1


# ---------------------------------------------------------------------------
# selftest: synthetic two-column paper with scrambled content stream
# ---------------------------------------------------------------------------
ST_PARAS = [
    ("abstract", "We study how reading order can be recovered from a two column scientific page when the content "
                 "stream is written in an arbitrary order. The method uses only geometry and typography."),
    ("h", "1 Introduction"),
    ("p", "Scientific documents are often typeset in two columns and many extraction tools interleave the lines of the "
          "left and right columns. This corrupts every downstream step such as translation, question answering and "
          "knowledge extraction because sentences are spliced together."),
    ("p", "A reliable parser must therefore decide which block comes first using spatial relations rather than the order "
          "in which glyphs were drawn by the producer application. In this synthetic page the drawing order was shuffled "
          "on purpose so that naive extraction fails while geometric ordering succeeds and the paragraph continues "
          "across the column boundary without losing a single word."),
    ("h", "2 Method"),
    ("p", "We group words into lines, lines into blocks and then sort the blocks with a topological order that respects "
          "column structure. Full width elements such as titles and wide tables act as separators between bands."),
    ("eq", "L = Σ α_i x_i + β (1)"),
    ("p", "Headers, footers and page numbers are detected by their repetition across pages and are excluded from the "
          "body text but kept in a separate list for auditing."),
    ("h", "3 Results"),
    ("p", "Table 1 reports the scores of three configurations on the synthetic benchmark. Every number in the table can "
          "be traced back to its cell and bounding box on the page."),
]
ST_TABLE = [["Method", "Order", "Cells", "Time (s)"], ["Baseline", "0.42", "0.10", "1.2"],
            ["Ours", "0.99", "0.95", "1.9"], ["Ours + OCR", "0.97", "0.91", "6.5"]]
ST_REFS = ["[1] T. M. Breuel. Two geometric algorithms for layout analysis. DAS, 2002.",
           "[2] A. Author and B. Writer. A synthetic benchmark for reading order. arXiv:2101.00001, 2021."]


def _wrap(text, width, font, size, fz):
    words = text.split()
    lines, cur = [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if fz.get_text_length(t, fontname=font, fontsize=size) <= width:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def build_selftest_pdf(path, seed=7):
    fz = get_fitz()
    import random
    rnd = random.Random(seed)
    doc = fz.open()
    W, H = 612, 792
    ops = []   # (page, x, y, text, font, size)
    gt_body = []
    header = "Journal of Synthetic Layout Tests, Vol. 1"
    for pno in (0, 1):
        ops.append((pno, 72, 40, header, "helv", 8))
        ops.append((pno, 300, 760, str(pno + 1), "helv", 9))
    ops.append((0, 72, 82, "Recovering Reading Order in Two-Column Papers", "hebo", 17))
    gt_body.append("Recovering Reading Order in Two-Column Papers")
    ops.append((0, 72, 104, "Alice Zhang, Bob Li", "helv", 10))
    ops.append((0, 72, 117, "Institute of Testing, Example University", "helv", 9))
    y = 140
    ops.append((0, 72, y, "Abstract", "hebo", 10))
    gt_body.append("Abstract")
    y += 13
    for ln in _wrap(ST_PARAS[0][1], 468, "helv", 9.5, fz):
        ops.append((0, 72, y, ln, "helv", 9.5))
        y += 11.5
    gt_body.append(ST_PARAS[0][1])
    cols = [(72, 297), (315, 540)]
    col, yc = 0, y + 18
    ytop = yc
    ybot = 470          # short columns on page 1 force left->right->next-page flow
    pno = 0
    ops.append((0, 315, 735, "1 Footnote: synthetic data generated with PyMuPDF.", "helv", 7))
    for kind, text in ST_PARAS[1:]:
        x0, x1 = cols[col]
        if kind == "h":
            if yc + 30 > ybot:
                col, yc = (col + 1, ytop) if col == 0 else (0, 72)
                if col == 0:
                    pno += 1
                    ytop = 72
                    yc = 72
                    ybot = 700
                x0, x1 = cols[col]
            yc += 6
            ops.append((pno, x0, yc, text, "hebo", 11))
            gt_body.append(text)
            yc += 16
            continue
        if kind == "eq":
            ops.append((pno, x0 + 50, yc + 4, "L = Σ αi xi + β", "china-s", 10))
            ops.append((pno, x1 - 18, yc + 4, "(1)", "helv", 10))
            yc += 22
            continue
        lines = _wrap(text, x1 - x0, "helv", 10, fz)
        first = True
        for ln in lines:
            if yc > ybot:
                if col == 0:
                    col, yc = 1, ytop
                else:
                    col, yc = 0, 72
                    pno += 1
                    ytop = 72
                    ybot = 700
                x0, x1 = cols[col]
            ops.append((pno, x0 + (12 if first else 0), yc, ln, "helv", 10))
            first = False
            yc += 12.5
        gt_body.append(text)
        yc += 4
    # table on page 2 right column
    pno = 1
    tx0, ty = 315, 120
    ops.append((pno, tx0, ty, "Table 1: Scores on the synthetic benchmark.", "helv", 9))
    ty += 10
    rules = [(pno, tx0, ty, 540)]
    ty += 12
    colx = [tx0 + 2, tx0 + 70, tx0 + 120, tx0 + 170]
    for ri, row in enumerate(ST_TABLE):
        for ci, cell in enumerate(row):
            ops.append((pno, colx[ci], ty, cell, "hebo" if ri == 0 else "helv", 9))
        if ri == 0:
            rules.append((pno, tx0, ty + 4, 540))
        ty += 13
    rules.append((pno, tx0, ty - 6, 540))
    ty += 20
    ops.append((pno, tx0, ty, "References", "hebo", 11))
    ty += 16
    gt_refs = []
    for r in ST_REFS:
        first = True
        for ln in _wrap(r, 225 - (0 if first else 10), "helv", 8.5, fz):
            ops.append((pno, tx0 + (0 if first else 10), ty, ln, "helv", 8.5))
            first = False
            ty += 10.5
        gt_refs.append(r)
        ty += 3
    for _ in range(2):
        doc.new_page(width=W, height=H)
    rnd.shuffle(ops)
    for (pn, x, yy, text, font, size) in ops:      # shuffled drawing order: content stream != reading order
        doc[pn].insert_text((x, yy), text, fontname=font, fontsize=size)
    for (pn, a, yy, b) in rules:
        doc[pn].draw_line((a, yy), (b, yy), width=0.6)
    doc.save(path)
    return {"body": gt_body, "header": header, "table": ST_TABLE, "refs": gt_refs}


def _metrics(gt, text):
    nt = norm_match(text)
    paras = [norm_match(p) for p in gt["body"] if len(p.split()) >= 8]
    intact = sum(1 for p in paras if p in nt)
    gw = norm_match(" ".join(gt["body"])).split()
    tw = nt.split()
    sm = difflib.SequenceMatcher(None, gw, tw, autojunk=False)
    lcs = sum(b.size for b in sm.get_matching_blocks())
    leak = nt.count(norm_match(gt["header"]))
    return {"paragraphs_intact": "%d/%d" % (intact, len(paras)), "order_lcs_recall": round(lcs / max(1, len(gw)), 3),
            "header_leaks": leak}


def cmd_selftest(args):
    fz = get_fitz()
    if not fz:
        print("selftest 需要 PyMuPDF 来生成样本 PDF（pip install pymupdf）。")
        return 2
    out = args.out or os.path.abspath("selftest_out")
    os.makedirs(out, exist_ok=True)
    pdf = os.path.join(out, "synthetic_two_column.pdf")
    gt = build_selftest_pdf(pdf)
    report = {"sample": pdf, "note": "合成样本：双栏、内容流顺序被打乱、页眉页脚、跨栏段落、公式、三线表、参考文献。仅为示例，不代表正式案例结果。",
              "systems": {}}
    t = time.time()
    res = parse_file(pdf, out_dir=os.path.join(out, "parsed"), ocr="off", quiet=True)
    el = time.time() - t
    body_types = ("title", "heading", "paragraph", "list_item")
    by_id = {b["id"]: b for b in res["blocks"]}
    texts = []
    skip = set()
    for b in res["blocks"]:
        if b["id"] in skip or (b["type"] not in body_types and b.get("role") != "abstract"):
            continue
        if b.get("role") in ("authors", "affiliation"):
            continue
        txt = b["text"]
        nb = b
        while nb.get("continues_to") in by_id:
            nb = by_id[nb["continues_to"]]
            skip.add(nb["id"])
            txt += " " + nb["text"]
        texts.append(txt)
    m = _metrics(gt, "\n".join(texts))
    cells_ok = 0
    tab = res["tables"][0] if res["tables"] else None
    if tab and tab.get("n_rows"):
        mat = grid_to_matrix(tab)
        for ri, row in enumerate(gt["table"]):
            for ci, cell in enumerate(row):
                if ri < len(mat) and ci < len(mat[ri]) and mat[ri][ci].strip() == cell:
                    cells_ok += 1
    m["table_cells_exact"] = "%d/%d" % (cells_ok, sum(len(r) for r in gt["table"]))
    m["equation_numbers"] = [e.get("number") for e in res["equations"]]
    m["sections"] = [s["title"] for s in res["sections"]]
    m["references"] = len(res["references"])
    m["footnotes"] = len(res["footnotes"])
    m["elapsed_s"] = round(el, 2)
    report["systems"]["parse_pdf.py"] = m
    doc = fz.open(pdf)
    report["systems"]["pymupdf get_text()"] = _metrics(gt, "\n".join(p.get_text() for p in doc))
    report["systems"]["pymupdf get_text(sort=True)"] = _metrics(gt, "\n".join(p.get_text(sort=True) for p in doc))
    if shutil.which("pdftotext"):
        txt = subprocess.run(["pdftotext", pdf, "-"], capture_output=True, text=True).stdout
        report["systems"]["pdftotext (default)"] = _metrics(gt, txt)
        txt = subprocess.run(["pdftotext", "-layout", pdf, "-"], capture_output=True, text=True).stdout
        report["systems"]["pdftotext -layout"] = _metrics(gt, txt)
    if have_module("pdfplumber"):
        import pdfplumber
        with pdfplumber.open(pdf) as pp:
            report["systems"]["pdfplumber extract_text()"] = _metrics(gt, "\n".join((p.extract_text() or "") for p in pp.pages))
    # optional OCR round trip on a degraded rendering of page 1
    if not args.no_ocr and shutil.which("tesseract") and have_module("PIL"):
        try:
            from PIL import Image, ImageFilter
            pix = doc[0].get_pixmap(matrix=fz.Matrix(200 / 72, 200 / 72), alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples).convert("L")
            img = img.rotate(-1.2, resample=Image.BICUBIC, fillcolor=255).filter(ImageFilter.GaussianBlur(0.6))
            scan = os.path.join(out, "synthetic_scan_p1.pdf")
            img.convert("RGB").save(scan, "PDF", resolution=200.0)
            t = time.time()
            rs = parse_file(scan, out_dir=os.path.join(out, "parsed_scan"), ocr="auto", quiet=True)
            body1 = " ".join(b["text"] for b in rs["blocks"] if b["type"] in body_types)
            gtw = norm_match(" ".join(gt["body"][:6])).split()
            ow = norm_match(body1).split()
            sm = difflib.SequenceMatcher(None, gtw, ow, autojunk=False)
            lcs = sum(b.size for b in sm.get_matching_blocks())
            report["ocr_roundtrip"] = {"pages_ocr": rs["stats"]["ocr_pages"],
                                       "mean_conf": (rs["pages"][0].get("ocr") or {}).get("mean_conf"),
                                       "deskew": (rs["pages"][0].get("ocr") or {}).get("preprocess"),
                                       "word_order_recall_vs_gt_first_page": round(lcs / max(1, len(gtw)), 3),
                                       "elapsed_s": round(time.time() - t, 1)}
        except Exception as e:
            report["ocr_roundtrip"] = {"error": repr(e)}
    with open(os.path.join(out, "selftest_report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def cmd_parse(args):
    out = args.out
    if not out:
        out = os.path.join(default_out_dir(), "parsed", safe_stem(args.pdf, set()))
    res = parse_file(args.pdf, out_dir=out, ocr=args.ocr, lang=args.lang, pages=args.pages, password=args.password,
                     dpi=args.dpi, crops=not args.no_crops, time_budget=args.time_budget,
                     work_dir=os.path.join(default_work_dir(), "ocr_tmp"), quiet=args.quiet)
    print(render_summary(res))
    print("artifacts: %s/{document.md, document.json, structure.json, summary.txt, tables/, crops/}" % out)
    return 0 if res["status"] != "failed" else 3


def main(argv=None):
    ap = argparse.ArgumentParser(prog="parse_pdf.py", description="科研 PDF 结构化解析（阅读顺序 + 原文定位 + 证据核验）")
    ap.add_argument("--version", action="version", version="parse_pdf.py " + VERSION)
    sub = ap.add_subparsers(dest="cmd")

    def common_parse(p):
        p.add_argument("--ocr", choices=["auto", "off", "force"], default="auto", help="OCR 策略（默认 auto：无文字层/乱码页才 OCR）")
        p.add_argument("--lang", default="auto", help="tesseract 语言，如 eng、chi_sim+eng；auto 自动判断")
        p.add_argument("--pages", default=None, help="只解析部分页，如 1-3,5")
        p.add_argument("--password", default=None, help="加密 PDF 的用户密码")
        p.add_argument("--dpi", type=int, default=300, help="OCR 渲染分辨率")
        p.add_argument("--time-budget", type=float, default=420.0, help="OCR 时间预算（秒）")

    p = sub.add_parser("parse", help="解析单个 PDF 或页面图片")
    p.add_argument("pdf")
    p.add_argument("-o", "--out", default=None, help="输出目录（默认 <out>/parsed/<文件名>）")
    p.add_argument("--no-crops", action="store_true", help="不输出表/图/公式裁剪图")
    p.add_argument("--quiet", action="store_true")
    common_parse(p)

    p = sub.add_parser("case", help="按 Harbor 合同读取 /input/case.json，解析输入并写 result.json 骨架")
    p.add_argument("--case", default="/input/case.json")
    p.add_argument("--input-dir", default="/input")
    p.add_argument("--out", default=None, help="默认 /app/output")
    p.add_argument("--work", default=None, help="默认 /app/work")
    p.add_argument("--no-task-print", action="store_true")
    common_parse(p)
    p.set_defaults(time_budget=300.0)

    p = sub.add_parser("search", help="检索证据")
    p.add_argument("query")
    p.add_argument("--doc", default=None, help="文档目录 / document.json / 名称片段（默认 <out>/parsed/*）")
    p.add_argument("--type", default=None, help="限定类型：paragraph,heading,caption,table,equation,footnote,reference…")
    p.add_argument("--page", type=int, default=None)
    p.add_argument("-k", type=int, default=8)
    p.add_argument("--context", type=int, default=160)
    p.add_argument("--regex", action="store_true")

    p = sub.add_parser("show", help="查看块 / 页 / 章节 / 表 / 图 / 公式 / 参考文献")
    p.add_argument("--doc", default=None)
    p.add_argument("--block", default=None, help="块 ID，可逗号分隔，如 p3:b12")
    p.add_argument("--page", type=int, default=None)
    p.add_argument("--section", default=None, help="章节编号或标题片段")
    p.add_argument("--table", default=None, help="T2 / 2 / 'Table 2'")
    p.add_argument("--cells", action="store_true", help="--table 时逐单元格输出（含 bbox、跨行跨列）")
    p.add_argument("--figure", default=None)
    p.add_argument("--equation", default=None, help="E3 或公式编号 3")
    p.add_argument("--refs", action="store_true")
    p.add_argument("--outline", action="store_true")
    p.add_argument("--footnotes", action="store_true")
    p.add_argument("--max-chars", type=int, default=12000)
    p.add_argument("--width", type=int, default=160)

    p = sub.add_parser("verify", help="核验 result.json 中的证据引文并补全定位")
    p.add_argument("--result", default=None, help="默认 <out>/result.json")
    p.add_argument("--doc", default=None)
    p.add_argument("--case", default="/input/case.json")
    p.add_argument("--no-write", action="store_true", help="只报告，不回写 result.json")
    p.add_argument("--no-render", action="store_true", help="不生成高亮预览图")

    p = sub.add_parser("selftest", help="生成合成样本并与基线对比（示例，不代表正式案例）")
    p.add_argument("-o", "--out", default=None)
    p.add_argument("--no-ocr", action="store_true")

    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 1
    try:
        return {"parse": cmd_parse, "case": cmd_case, "search": cmd_search, "show": cmd_show,
                "verify": cmd_verify, "selftest": cmd_selftest}[args.cmd](args) or 0
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
