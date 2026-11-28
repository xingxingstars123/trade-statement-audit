#!/usr/bin/env python3
"""把券商对账单 PDF 按坐标重建成「行 → 单元格」的文本。

这是整条流水线的第一步：PDF 里的表格用常规表格抽取（extract_table）读不可靠
（合并单元格 + 自动换行会让结构漂移），所以这里走「词 → 按 y 聚类成行 →
行内按 x 排序 → 用 " | " 连接」。

输出格式：
    ===== PAGE 1 =====
    2026-01-05 | 093015 | <流水号> | <资金账号> | 人民币 | 证券买入 | -8021.0000 | 11979.0800
    ...

`stmt_audit.py` 会跳过 "=====" 开头的行，并把每行按 " | " 切成单元格。

用法：
    python scripts/pdf_to_rows.py --pdf 对账单.pdf --out reports/stmt_rows.txt
    python scripts/pdf_to_rows.py --pdf 对账单.pdf --ytol 2.5      # 行聚类更紧
    python scripts/pdf_to_rows.py --pdf 对账单.pdf --engine pdfplumber

依赖（二选一即可，优先 pymupdf）：
    pip install pymupdf      # 或
    pip install pdfplumber
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PAGE_MARK = "===== PAGE {n} ====="


def rows_pymupdf(pdf: Path, ytol: float) -> list[list[str]]:
    """返回 [(行内单元格, ...), ...]，已按页顺序拼接。"""
    import pymupdf  # type: ignore

    doc = pymupdf.open(str(pdf))
    pages: list[list[str]] = []
    for i, page in enumerate(doc):
        words = page.get_text("words")  # (x0, y0, x1, y1, text, block, line, word)
        pages.append(_cluster([(w[4], w[0], w[1]) for w in words], ytol))
    n = len(doc)
    doc.close()
    return _with_marks(pages), n


def rows_pdfplumber(pdf: Path, ytol: float) -> list[list[str]]:
    import pdfplumber  # type: ignore

    pages: list[list[str]] = []
    with pdfplumber.open(str(pdf)) as f:
        for page in f.pages:
            ws = page.extract_words()  # dict: text, x0, top, ...
            pages.append(_cluster([(w["text"], w["x0"], w["top"]) for w in ws], ytol))
        n = len(f.pages)
    return _with_marks(pages), n


def _cluster(words: list[tuple[str, float, float]], ytol: float) -> list[str]:
    """(文本, x, y) → 行列表。同一行的判据是 y 差 ≤ ytol。"""
    if not words:
        return []
    items = sorted(words, key=lambda t: (round(t[2], 1), t[1]))
    lines: list[list[tuple[float, float, str]]] = []
    for txt, x, y in items:
        if lines and abs(y - lines[-1][0][2]) <= ytol:
            lines[-1].append((txt, x, y))
        else:
            lines.append([(txt, x, y)])
    res = []
    for ln in lines:
        ln.sort(key=lambda t: t[1])
        res.append(" | ".join(t[0] for t in ln))
    return res


def _with_marks(pages: list[list[str]]) -> list[list[str]]:
    out: list[list[str]] = []
    for i, rows in enumerate(pages, 1):
        out.append([PAGE_MARK.format(n=i)])
        out.extend([[c] for c in rows])
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="对账单 PDF → 坐标重建的文本行")
    ap.add_argument("--pdf", required=True, help="对账单 PDF 路径")
    ap.add_argument("--out", default=None,
                    help="输出路径，默认 <root>/reports/stmt_rows.txt（root 由 --root 决定）")
    ap.add_argument("--root", default=".", help="项目根目录")
    ap.add_argument("--ytol", type=float, default=3.0,
                    help="同一行的 y 容差（磅）。行被拆散就调大，两行被粘连就调小")
    ap.add_argument("--engine", choices=["auto", "pymupdf", "pdfplumber"], default="auto")
    args = ap.parse_args()

    pdf = Path(args.pdf)
    if not pdf.exists():
        print(f"✗ 找不到 PDF：{pdf}")
        return 2

    out_path = Path(args.out) if args.out else \
        Path(args.root).resolve() / "reports" / "stmt_rows.txt"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    engines = []
    if args.engine == "auto":
        engines = ["pymupdf", "pdfplumber"]
    else:
        engines = [args.engine]

    rows = None
    npages = 0
    for eng in engines:
        try:
            fn = rows_pymupdf if eng == "pymupdf" else rows_pdfplumber
            rows, npages = fn(pdf, args.ytol)
            print(f"用 {eng} 解析成功")
            break
        except ImportError:
            print(f"  {eng} 没装，跳过")
        except Exception as e:  # 引擎自身报错也换下一个
            print(f"  {eng} 失败：{e}")
    if rows is None:
        print("✗ 两个引擎都不可用。请 pip install pymupdf（或 pdfplumber）后重试。")
        return 2

    body = [r[0] for r in rows]
    out_path.write_text("\n".join(body), encoding="utf-8")

    print(f"页数 {npages}｜写出 {out_path}（{len(body)} 行）")
    print()
    print("下一步（务必先对账，不要直接分析）：")
    print("  1. 打开对账单汇总页，把七个数填进 config/expected.json")
    print(f"  2. python scripts/stmt_audit.py verify --root {Path(args.root).resolve()}")
    print()
    print("如果 verify 报「差」而不是「全过」，多半是下面两类原因：")
    print("  · 行被拆开或粘连 → 调 --ytol 重跑（先看输出的前 40 行像不像表格）")
    print("  · 汇总页数字填错（笔数/金额来自资金流水，费用来自证券流水）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
