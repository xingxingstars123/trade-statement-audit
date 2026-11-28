#!/usr/bin/env python3
"""把券商导出的**交割单/流水 xlsx** 转成 stmt_audit.py 认得的 stmt_rows.txt。

和 pdf_to_rows.py 的区别：
  PDF 要按坐标重建表格（容易丢行、行会粘连），而 xlsx 是结构化的，
  列名明确、金额自洽。所以这里不做「重建」，只做**列映射**，
  并额外跑三条独立完整性校验——因为 xlsx 路径的风险不在解析，
  而在「有没有整类科目被静默跳过」。

映射（列名 → stmt_audit 内部列序）：
  发生日期 → 业务日期        发生时间 → 发生时间
  证券代码 → 证券代码        证券名称 → 证券名称
  交易类别 → 业务标志        成交数量 → 成交数量
  成交均价 → 成交价格        成交金额 → 成交金额
  佣金+其他费用+印花税+过户费 → 证券交易费用
  发生金额 → 清算金额        资金余额 → 后资金额
  股份余额 → 后证券额

要不要把 R-001 / GC001 这类国债逆回购算进来：
  **算进资金链，不算成股票交易**。它们是现金管理（借出/收回），
  列在资金流水里保证余额链连续，但不进个股归因。

用法：
    python scripts/xlsx_to_rows.py --xlsx 交割单.xlsx --root .
    python scripts/xlsx_to_rows.py --xlsx 交割单.xlsx --root . --check-only
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 只有这两类是「股票成交」，其余都是现金/权益类科目
TRADE_FLAGS = ("证券买入", "证券卖出")
# 外部资金进出的两种叫法（不同券商用词不同）
DEPOSIT_FLAGS = ("银行转存", "银行转证券", "银证转入")
WITHDRAW_FLAGS = ("银行转取", "证券转银行", "银证转出")

COLMAP = {
    "date": ("发生日期", "交收日期"),
    "settle_date": ("交收日期", "发生日期"),
    "time": ("发生时间",),
    "code": ("证券代码",),
    "name": ("证券名称",),
    "flag": ("交易类别", "业务标志", "交易类型"),
    "qty": ("成交数量", "成交股数"),
    "price": ("成交均价", "成交价格"),
    "turnover": ("成交金额",),
    "amount": ("发生金额",),
    "balance": ("资金余额", "后资金额"),
    "share_bal": ("股份余额", "后证券额"),
    "seq": ("流水号", "成交编号", "流水序号"),
}
FEE_COLS = ("佣金", "其他费用", "印花税", "过户费", "经手费", "证管费", "结算费")


def norm_time(v) -> str:
    """发生时间可能是 time 对象、'15:00:00' 或 '150000'。"""
    if v is None:
        return ""
    s = str(v)
    if hasattr(v, "strftime"):
        s = v.strftime("%H:%M:%S")
    digits = "".join(ch for ch in s if ch.isdigit())
    return digits[:6].zfill(6) if digits else ""


def norm_date(v) -> str:
    if v is None:
        return ""
    if hasattr(v, "strftime"):
        return v.strftime("%Y-%m-%d")
    s = str(v).strip().replace("/", "-")
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s[:10]


def fnum(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def load_rows(xlsx: Path):
    import openpyxl

    wb = openpyxl.load_workbook(xlsx, data_only=True, read_only=True)
    ws = wb.worksheets[0]
    raw = list(ws.iter_rows(values_only=True))
    wb.close()
    # 找表头行：含有「交易类别」或「业务标志」的那一行
    hi = None
    for i, r in enumerate(raw[:10]):
        cells = [str(c).strip() if c is not None else "" for c in r]
        if any(k in cells for k in ("交易类别", "业务标志", "交易类型")):
            hi = i
            break
    if hi is None:
        raise SystemExit("✗ 前 10 行里找不到表头（要含「交易类别」或「业务标志」）")
    hdr = [str(c).strip() if c is not None else "" for c in raw[hi]]
    col = {}
    for key, names in COLMAP.items():
        for n in names:
            if n in hdr:
                col[key] = hdr.index(n)
                break
    missing = [k for k in ("date", "flag", "amount", "balance") if k not in col]
    if missing:
        raise SystemExit(f"✗ 缺少必需列：{missing}；实际表头={hdr}")
    recs = []
    for r in raw[hi + 1:]:
        if r is None or all(c is None or str(c).strip() == "" for c in r):
            continue
        rec = {}
        for k, i in col.items():
            rec[k] = r[i] if i < len(r) else None
        rec["date"] = norm_date(rec.get("date"))
        if not rec["date"]:
            continue
        rec["time"] = norm_time(rec.get("time"))
        rec["flag"] = str(rec.get("flag") or "").strip()
        rec["code"] = str(rec.get("code") or "").strip()
        rec["name"] = str(rec.get("name") or "").strip()
        if not (rec["code"].isdigit() and len(rec["code"]) == 6):
            rec["code"] = ""
        rec["qty"] = fnum(rec.get("qty"))
        rec["price"] = fnum(rec.get("price"))
        rec["turnover"] = fnum(rec.get("turnover"))
        rec["amount"] = fnum(rec.get("amount"))
        rec["balance"] = fnum(rec.get("balance"))
        rec["share_bal"] = fnum(rec.get("share_bal"))
        rec["seq"] = str(rec.get("seq") or "").strip()
        rec["fee"] = round(sum(fnum(r[i]) for i, n in enumerate(hdr) if n in FEE_COLS), 2)
        recs.append(rec)
    return hdr, recs


def integrity(recs):
    """三条独立校验。用它们代替 PDF 路径的「汇总页对账」。"""
    out = {}

    # ① 余额链：按券商导出顺序（文件是倒序，反转过来）
    asc = list(reversed(recs))
    breaks, gap, prev = 0, 0.0, None
    for r in asc:
        if prev is not None:
            d = r["balance"] - (prev + r["amount"])
            if abs(d) > 0.05:
                breaks += 1
                gap += d
        prev = r["balance"]
    out["chain_breaks"] = breaks
    out["chain_gap"] = round(gap, 2)

    # ② 发生金额 = ±(成交金额 ∓ 费用)
    bad = []
    for r in recs:
        if r["flag"] not in TRADE_FLAGS:
            continue
        exp = -(r["turnover"] + r["fee"]) if r["flag"] == "证券买入" else (r["turnover"] - r["fee"])
        if abs(r["amount"] - exp) > 0.05:
            bad.append((r["date"], r["flag"], r["turnover"], r["fee"], r["amount"], round(exp, 2)))
    out["amount_mismatch"] = bad

    # ③ 股份余额与逐笔推算是否自洽
    pos, mis = defaultdict(float), []
    for r in asc:
        if r["flag"] not in TRADE_FLAGS or not r["code"]:
            continue
        pos[r["code"]] += r["qty"] if r["flag"] == "证券买入" else -r["qty"]
        if abs(r["share_bal"] - pos[r["code"]]) > 0.5:
            mis.append((r["date"], r["code"], r["name"], r["flag"],
                        r["share_bal"], pos[r["code"]]))
    out["share_mismatch"] = mis
    out["final_pos"] = {k: v for k, v in pos.items() if v > 0}
    return out


def last_close(root: Path, code: str, on_or_before: str):
    """在日K缓存里找 <= on_or_before 的最近一根收盘价。"""
    dd = root / "models" / "cache" / "tushare" / "daily"
    if not dd.exists():
        return None, None
    days = sorted(p.stem.replace("bulk_daily_", "") for p in dd.glob("bulk_daily_*.json"))
    days = [d for d in days if d.isdigit() and d <= on_or_before]
    for d in reversed(days[-12:]):
        try:
            rows = json.loads((dd / f"bulk_daily_{d}.json").read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        for row in rows:
            if str(row["ts_code"]).startswith(code):
                return float(row["close"]), d
    return None, None


def main() -> int:
    ap = argparse.ArgumentParser(description="券商流水 xlsx → stmt_rows.txt")
    ap.add_argument("--xlsx", required=True)
    ap.add_argument("--root", default=".")
    ap.add_argument("--out", default=None)
    ap.add_argument("--check-only", action="store_true")
    a = ap.parse_args()

    xlsx = Path(a.xlsx)
    if not xlsx.exists():
        print(f"✗ 找不到 {xlsx}")
        return 2
    root = Path(a.root).resolve()
    hdr, recs = load_rows(xlsx)
    print(f"读入 {len(recs)} 行｜表头 {len(hdr)} 列")
    print(f"日期区间 {min(r['date'] for r in recs)} ~ {max(r['date'] for r in recs)}")

    cnt = Counter(r["flag"] for r in recs)
    print(f"\n科目分布（必须全部有去处，不能静默丢）:")
    for k, v in cnt.most_common():
        tag = "股票成交" if k in TRADE_FLAGS else "现金/权益（进资金链，不进个股归因）"
        print(f"  {k:<12}{v:>5}   {tag}")

    ig = integrity(recs)
    print(f"\n完整性① 余额链（按导出顺序）：不连续 {ig['chain_breaks']} 处，"
          f"净差 {ig['chain_gap']:+,.2f}")
    print(f"完整性② 发生金额 vs 成交金额±费用：不符 {len(ig['amount_mismatch'])} 笔")
    for b in ig["amount_mismatch"][:5]:
        print(f"    {b}")
    print(f"完整性③ 股份余额 vs 逐笔推算：不符 {len(ig['share_mismatch'])} 笔"
          f"（红股入账/配售缴款这类会正常造成差异）")
    for b in ig["share_mismatch"][:5]:
        print(f"    {b}")

    if a.check_only:
        return 0

    last_date = max(r["date"] for r in recs)
    # 期末持仓估值
    hold = {}
    for r in sorted(recs, key=lambda x: (x["date"], x["time"])):
        if r["code"]:
            hold[r["code"]] = (r["name"], r["share_bal"])
    hold = {c: v for c, v in hold.items() if v[1] > 0}
    mv = 0.0
    hold_rows = []
    for c, (nm, q) in sorted(hold.items()):
        px, pxs = last_close(root, c, last_date.replace("-", ""))
        src = f"日K {pxs}" if px else "缺日K，按 0 计"
        if px is None:
            px = 0.0
        mv += px * q
        hold_rows.append((c, nm, q, px))
        print(f"  持仓 {c} {nm} {q:.0f} 股 × {px} （{src}）= {px * q:,.2f}")
    cash = sorted(recs, key=lambda x: (x["date"], x["time"]))[-1]["balance"]
    total = round(cash + mv, 2)
    print(f"\n期末：资金余额 {cash:,.2f} + 持仓市值 {mv:,.2f} = 资产总值 {total:,.2f}")

    lines = ["===== PAGE 1 ====="]
    lines.append("业务日期 | 货币名称 | 冻结资金 | 资金余额 | 资产总值 | 在途金额")
    lines.append(f"{last_date} | 人民币 | 0.00 | {cash:.2f} | {total:.2f} | 0.00")
    if hold_rows:
        lines.append("业务日期 | 证券代码 | 证券名称 | 当前数量 | 市值 | 收盘价 | 买入均价 | 币种")
        for c, nm, q, px in hold_rows:
            lines.append(f"{last_date} | {c} | {nm} | {q:.0f}.0000 | {px * q:.2f} "
                         f"| {px:.4f} | 0.0000 | 人民币")
    # 资金流水：只保留能进余额链的行，顺序 = 券商导出顺序（倒序还原）
    lines.append("业务日期 | 发生时间 | 流水序号 | 资金账号 | 交易类型 | 货币名称 "
                 "| 业务标志 | 发生金额 | 后资金额 | 备注")
    for r in reversed(recs):
        lines.append(f"{r['date']} | {r['time'] or '000000'} | {r['seq'] or '-'} | XLSX0001 "
                     f"| 资金 | 人民币 | {r['flag']} | {r['amount']:.2f} | {r['balance']:.2f} | ")
    # 证券流水：只有股票成交
    lines.append("业务日期 | 发生时间 | 流水序号 | 资金账号 | 证券代码 | 证券名称 | 业务标志 "
                 "| 成交数量 | 成交价格 | 成交金额 | 净佣金 | 印花税 | 过户费 | 证管费 | 经手费 "
                 "| 其他费 | 证券交易费用 | 清算金额 | 后资金额 | 后证券额")
    for r in reversed(recs):
        if r["flag"] not in TRADE_FLAGS or not r["code"]:
            continue
        lines.append(
            f"{r['date']} | {r['time'] or '000000'} | {r['seq'] or '-'} | XLSX0001 | {r['code']} "
            f"| {r['name']} | {r['flag']} | {r['qty']:.0f}.0000 | {r['price']:.4f} "
            f"| {r['turnover']:.4f} | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 "
            f"| {r['fee']:.2f} | {r['amount']:.2f} | {r['balance']:.2f} | {r['share_bal']:.0f}.0000")

    out = Path(a.out) if a.out else root / "reports" / "stmt_rows.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")

    buys = [r for r in recs if r["flag"] == "证券买入"]
    sells = [r for r in recs if r["flag"] == "证券卖出"]
    # 口径对齐 stmt_audit 的 cash_totals：
    #   buy/sell_turnover = 资金流水 |发生金额| 的合计（含费用，所以取绝对值）
    #   fees              = 证券流水的费用合计 —— 只有股票成交那两类有费用列，
    #                       逆回购的佣金不算在内，否则 verify 会因为多出这一截而不符
    exp = dict(source=dict(
        n_total=len(buys) + len(sells), n_buy=len(buys), n_sell=len(sells),
        buy_turnover=round(sum(abs(r["amount"]) for r in buys), 2),
        sell_turnover=round(sum(abs(r["amount"]) for r in sells), 2),
        fees=round(sum(r["fee"] for r in recs if r["flag"] in TRADE_FLAGS), 2),
        n_sec=len(buys) + len(sells)))
    cfg = out.parent.parent / "statement_expected.json"
    cfg.write_text(json.dumps(dict(
        _说明=["由 scripts/xlsx_to_rows.py 从 xlsx 自身汇出，**不是**对账单上的独立汇总页。",
              "所以 verify 在这里的作用是「解析完整性检查」：确认每一类科目都被读到、",
              "没有整类被静默跳过。真正的独立校验是脚本打印的完整性①②③。"],
        **exp), ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"\n写出 {out}")
    print(f"写出 {cfg}")
    print(f"  股票成交 {len(buys) + len(sells)} 笔"
          f"（买 {len(buys)} / 卖 {len(sells)}）｜费用 {exp['source']['fees']:,.2f}")
    print(f"\n下一步：python scripts/stmt_audit.py verify --root {root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
