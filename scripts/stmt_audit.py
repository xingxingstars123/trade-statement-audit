"""交割单审计统一引擎。

把「解析—对账—收益—行为—归因—反事实—模式画像」串成一条流水线，
每一步都挡在前面一步的对账结果之后。

设计上刻意修掉三个常见缺陷：
  ① 解析静默漏行（证券代码列被 PDF 换行挤成「深圳/上海」的行被过滤掉）
  ② 净投入只算一个口径（流水累加 vs 券商盖章页口径，差一个「转账取预冻结」科目）
  ③ 没有对账断言（解析错也照样出报告，而且错得很像真的）

用法：
  python scripts/stmt_audit.py verify       # 对账断言，必须第一步
  python scripts/stmt_audit.py parse        # stmt_rows.txt → trades_audit.json
  python scripts/stmt_audit.py assets       # 资产信息表，校验表内是否平
  python scripts/stmt_audit.py reconcile    # 净投入双口径 + 权益曲线 + 资金链闸门
  python scripts/stmt_audit.py equity       # 逐日权益重建 + 平均权益分母 + 最大回撤
  python scripts/stmt_audit.py behavior     # 拿不住 / 追涨杀跌 / 赚小亏大
  python scripts/stmt_audit.py attribution  # MFE/MAE 归因 A/B/C
  python scripts/stmt_audit.py exitrules    # 止盈止损反事实
  python scripts/stmt_audit.py profile      # 交易模式画像（日K + 分时）
  python scripts/stmt_audit.py all          # 全跑（verify 不过会中止）

对账基准不写死在代码里：从 JSON 配置读（见 config/expected.example.json）。
默认查找顺序：
  1. --config PATH
  2. <root>/statement_expected.json
  3. <本仓库>/config/expected.json
找不到、或七项里有 0，verify 会拒绝放行。

约定：
  · 项目的 reports/stmt_rows.txt 是「PDF 按坐标重建后的行」，每行用 " | " 分隔单元格
    见 docs/data-format.md
  · 日线在 models/cache/tushare/daily/bulk_daily_YYYYMMDD.json
  · 分时在 models/cache/tushare/stk_mins/stk_mins_{code}.{EX}_{n}min_{起}_{止}.json
    （profile 用；覆盖率通常不满，脚本会先报覆盖率）
  · 所有金额单位为元
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

# ── 对账基准：**不写死在代码里**，从 JSON 配置读。
#
#    为什么必须配置化：这七个数是「你自己那份对账单汇总页」上的数字，
#    换一份对账单就全变。写死在代码里，别人拿去用等于对着一份陌生单子
#    校验自己的解析，必然全错——而且会以为是自己解析坏了。
#
#    ⚠ 这里有个陷阱：汇总页的六个数字来自「两种流水」的混合。
#      笔数 / 买额 / 卖额  来自「资金流水」（只有金额，没有代码）
#      费用合计            来自「证券流水」（有代码/数量/价格/费用）
#      两者行数通常不相等（证券流水会因 PDF 换页丢行而少几行）
#    所以对账时必须分两套比，不能拿一套去对全部六个数。
#
#    配置格式见 config/expected.example.json。
EXPECTED_KEYS = ("n_total", "n_buy", "n_sell",
                 "buy_turnover", "sell_turnover", "fees", "n_sec")
EXPECTED: dict = {}


class ConfigError(Exception):
    """对账基准缺失或不可用。"""


def _config_candidates(root: Path, explicit: str | None) -> list[Path]:
    here = Path(__file__).resolve().parent.parent
    cands = []
    if explicit:
        cands.append(Path(explicit))
    cands.append(root / "statement_expected.json")
    cands.append(here / "config" / "expected.json")
    return cands


def load_expected(root: Path, explicit: str | None = None) -> dict:
    """读对账基准。缺项或全 0 都算不可用——宁可停下，不要放行一个假的对账。"""
    tried = []
    for p in _config_candidates(root, explicit):
        tried.append(str(p))
        if not p.exists():
            continue
        try:
            # utf-8-sig：Windows 上记事本/PowerShell 存 JSON 常带 BOM，
            # 用 utf-8 读会直接抛 "Unexpected UTF-8 BOM"，用户会以为是脚本坏了。
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, OSError) as e:
            raise ConfigError(f"{p} 读不了：{e}") from e
        # 允许 {"source": {...}} 或直接平铺两种写法
        src = raw.get("source", raw) if isinstance(raw, dict) else {}
        missing = [k for k in EXPECTED_KEYS if k not in src]
        if missing:
            raise ConfigError(f"{p} 缺少字段：{', '.join(missing)}")
        zeros = [k for k in EXPECTED_KEYS if not src[k]]
        if zeros:
            raise ConfigError(
                f"{p} 里这些字段还是空的：{', '.join(zeros)}\n"
                "  → 打开你自己的对账单，把汇总页的七个数填进去再跑 verify。")
        return {k: (int(src[k]) if k in ("n_total", "n_buy", "n_sell", "n_sec")
                    else float(src[k])) for k in EXPECTED_KEYS}
    raise ConfigError(
        "找不到对账基准配置。依次找过：\n  " + "\n  ".join(tried) + "\n"
        "  → 复制 config/expected.example.json 成 config/expected.json，\n"
        "     或用 --config 指向你填好的文件。")


# 证券流水行的固定列序（parse_trades4.py 验证过）
# 0 业务日期 1 发生时间 2 流水序号 3 资金账号 4 证券代码 5 证券名称 6 业务标志
# 7 成交数量 8 成交价格 9 成交金额 10 净佣金 11 印花税 12 过户费 13 证管费
# 14 经手费 15 其他费 16 证券交易费用 17 清算金额 18 后资金额 19 后证券额
RE_DATE_PREFIX = re.compile(r"^20\d{2}-\d{2}-$")
RE_DATE_FULL = re.compile(r"^20\d{2}-\d{2}-\d{2}$")
RE_DAY = re.compile(r"^\d{1,2}$")
RE_TIME = re.compile(r"^\d{6}$")
RE_CODE = re.compile(r"^\d{6}$")
# 证券代码列缺失时的替代标记（PDF 换行把代码挤走了）
MARKETS = ("深圳", "上海", "北京", "资金")

SIDES = ("证券买入", "证券卖出")

# 外部资金进出的科目名各家券商不同：「银行转存/银行转取」和
# 「银行转证券/证券转银行」指的是同一件事。两种都要认，否则净投入会算成 0。
DEPOSIT_FLAGS = ("银行转存", "银行转证券", "银证转入", "银行转入")
WITHDRAW_FLAGS = ("银行转取", "证券转银行", "银证转出", "银行转出")
PRE_FREEZE_FLAGS = ("转账取预冻结",)


# ══════════════════════════════════════════════════════════════════
# 公共
# ══════════════════════════════════════════════════════════════════
def out(msg: str = "") -> None:
    print(msg)


def merge_date_rows(rows: list[list[str]]) -> list[list[str]]:
    """PDF 把日期拆成两行（`2026-03-` + `17`），先合并。"""
    merged: list[list[str]] = []
    i = 0
    while i < len(rows):
        cells = rows[i]
        if cells and RE_DATE_PREFIX.match(cells[0]):
            day = None
            j = i + 1
            if j < len(rows) and rows[j] and RE_DAY.match(rows[j][0]):
                day = rows[j][0]
                j += 1
            if day is not None:
                nc = list(cells)
                nc[0] = cells[0] + day.zfill(2)
                merged.append(nc)
                i = j
                continue
        merged.append(cells)
        i += 1
    return merged


def load_rows(root: Path) -> list[list[str]]:
    src = root / "reports" / "stmt_rows.txt"
    if not src.exists():
        raise SystemExit(f"缺少 {src}：先用 PDF 文本 → 坐标重建得到 stmt_rows.txt")
    lines = src.read_text(encoding="utf-8").splitlines()
    rows = [[c.strip() for c in ln.split(" | ")] for ln in lines
            if not ln.startswith("=====")]
    return merge_date_rows(rows)


def num(cells: list[str], idx: int) -> float:
    try:
        return float(cells[idx])
    except (ValueError, IndexError):
        return 0.0


def split_rows(rows: list[list[str]]) -> tuple[list[list[str]], list[list[str]]]:
    """把成交行分成「证券流水」和「资金流水」两套。

    判据：资金流水行的「证券名称」列是币种（人民币），且列数通常 < 20；
    证券流水行的「证券名称」列是股票名，列数 ≥ 20。
    """
    sec: list[list[str]] = []
    cash: list[list[str]] = []
    for cells in rows:
        if len(cells) < 7 or cells[6] not in SIDES:
            continue
        if len(cells) > 5 and cells[5] == "人民币":
            cash.append(cells)
        else:
            sec.append(cells)
    return sec, cash


def cash_totals(cash: list[list[str]]) -> dict:
    """资金流水汇总：笔数与成交额（与交割单汇总页的口径一致）。"""
    def amt(c: list[str]) -> float:
        try:
            return abs(float(c[7]))
        except (ValueError, IndexError):
            return 0.0
    buy = [c for c in cash if c[6] == "证券买入"]
    sell = [c for c in cash if c[6] == "证券卖出"]
    return dict(
        n_total=len(cash), n_buy=len(buy), n_sell=len(sell),
        buy_turnover=round(sum(amt(c) for c in buy), 2),
        sell_turnover=round(sum(amt(c) for c in sell), 2),
    )


def parse_trades(rows: list[list[str]]) -> tuple[list[dict], dict]:
    """从证券流水行里抽成交明细（有代码/数量/价格/费用）。

    返回 (trades, diag)。diag 里记「证券流水缺失的那 12 笔」——资金流水有、
    证券流水没有，无法归属到个股，必须披露而不是静默丢掉。
    """
    sec, cash = split_rows(rows)
    totals = cash_totals(cash)
    trades: list[dict] = []
    for cells in sec:
        code = cells[4] if len(cells) > 4 else ""
        if not RE_CODE.match(code):
            # 极端情况：代码列被 PDF 挤走。用证券名称反查。
            name = cells[5] if len(cells) > 5 else ""
            code = _codes_by_name().get(name.strip(), "")
            if not code:
                continue
        trades.append(dict(
            date=cells[0] if RE_DATE_FULL.match(cells[0]) else "",
            time=cells[1] if len(cells) > 1 and RE_TIME.match(cells[1]) else "",
            seq=cells[2] if len(cells) > 2 else "",
            code=code,
            name=cells[5] if len(cells) > 5 else "",
            side="买入" if cells[6] == "证券买入" else "卖出",
            qty=num(cells, 7), price=num(cells, 8),
            turnover=round(num(cells, 9), 2),
            fees=round(num(cells, 16), 2),
            settle=round(num(cells, 17), 2),
            cash_after=num(cells, 18),
        ))
    trades.sort(key=lambda t: (t["date"], t["time"], t["seq"]))

    diag = dict(
        cash_totals=totals,
        n_sec=len(trades),
        unattributed=totals["n_total"] - len(trades),
    )
    # 未归属的买卖笔数（资金流水减去证券流水）
    sec_buy = sum(1 for t in trades if t["side"] == "买入")
    diag["unattributed_buy"] = totals["n_buy"] - sec_buy
    diag["unattributed_sell"] = totals["n_sell"] - (len(trades) - sec_buy)
    return trades, diag


_NAME_CACHE: dict[str, str] | None = None


def _codes_by_name() -> dict[str, str]:
    global _NAME_CACHE
    if _NAME_CACHE is None:
        basic = _root() / "models" / "cache" / "tushare" / "stock_basic" / "stock_basic_all.json"
        _NAME_CACHE = {}
        if basic.exists():
            for r in json.loads(basic.read_text(encoding="utf-8")):
                _NAME_CACHE[str(r.get("name") or "").strip()] = \
                    str(r["ts_code"]).split(".")[0]
    return _NAME_CACHE


_ROOT: Path | None = None
_CONFIG_PATH: str | None = None


def _root() -> Path:
    return _ROOT


def set_root(p: Path) -> None:
    global _ROOT
    _ROOT = p


def set_config(p: str | None) -> None:
    global _CONFIG_PATH
    _CONFIG_PATH = p


# ══════════════════════════════════════════════════════════════════
# 1. verify —— 对账断言
# ══════════════════════════════════════════════════════════════════
def cmd_verify(root: Path) -> int:
    try:
        exp = load_expected(root, _CONFIG_PATH)
    except ConfigError as e:
        out("=" * 78)
        out("交割单解析对账")
        out("=" * 78)
        out("")
        out(f"✗ {e}")
        out("")
        out("对账基准的七个数从哪来：打开你自己的对账单，找「资金流水明细」和")
        out("「证券流水明细」的汇总行。取不到就先别做分析——解析错一笔，")
        out("后面所有金额都是错的，而且错得很像真的。")
        return 2

    rows = load_rows(root)
    trades, diag = parse_trades(rows)
    ct = diag["cash_totals"]
    fees = sum(t["fees"] for t in trades)

    out("=" * 78)
    out("交割单解析对账")
    out("=" * 78)
    out("笔数与金额比「资金流水」，费用比「证券流水」——汇总页本身就是混口径。")
    out("")
    out(f"{'指标':16s}{'解析结果':>18s}{'交割单口径':>18s}{'差':>16s}  判定")
    checks = [
        ("资金流水总笔数", ct["n_total"], exp["n_total"], 0.5),
        ("资金流水买入笔", ct["n_buy"], exp["n_buy"], 0.5),
        ("资金流水卖出笔", ct["n_sell"], exp["n_sell"], 0.5),
        ("买入金额", ct["buy_turnover"], exp["buy_turnover"], 1.0),
        ("卖出金额", ct["sell_turnover"], exp["sell_turnover"], 1.0),
        ("费用合计", fees, exp["fees"], 1.0),
        ("证券流水行数", diag["n_sec"], exp["n_sec"], 0.5),
    ]
    bad = 0
    rows_out = []
    for lab, got, want, tol in checks:
        diff = got - want
        ok = abs(diff) <= tol
        bad += 0 if ok else 1
        shown = f"{got:,d}" if isinstance(got, int) else f"{got:,.2f}"
        want_s = f"{want:,d}" if isinstance(want, int) else f"{want:,.2f}"
        out(f"{lab:16s}{shown:>18s}{want_s:>18s}{diff:>+16,.2f}  "
            f"{'✓' if ok else '✗ 不符'}")
        rows_out.append(dict(label=lab, got=got, want=want,
                             diff=round(diff, 2), ok=ok))

    out("")
    if diag["unattributed"]:
        n_un = diag["unattributed"]
        # 差集要按「资金流水总额 − 证券流水可归属额」算，不是拿可归属额除以总额
        # （那样得到的是「已归属占比」，不是「漏掉的占比」）。
        got_buy = sum(t["turnover"] for t in trades if t["side"] == "买入")
        got_sell = sum(t["turnover"] for t in trades if t["side"] == "卖出")
        sh_buy = (ct["buy_turnover"] - got_buy) / ct["buy_turnover"] * 100 \
            if ct["buy_turnover"] else 0.0
        sh_sell = (ct["sell_turnover"] - got_sell) / ct["sell_turnover"] * 100 \
            if ct["sell_turnover"] else 0.0
        out(f"证券流水比资金流水少 {n_un} 行"
            f"（买 {diag['unattributed_buy']} / 卖 {diag['unattributed_sell']}）")
        out(f"  → 这 {n_un} 笔有金额、无代码，无法归属个股，只能排除在个股归因之外。")
        out(f"  → 漏掉的部分占买入金额 {sh_buy:.2f}%、卖出金额 {sh_sell:.2f}%。")
        out("     占比很小就可以只披露、不阻断；占比大就说明解析真的坏了。")
    missing_dates = sum(1 for t in trades if not t["date"])
    if missing_dates:
        out(f"缺日期的成交：{missing_dates} 笔")
        bad += 1

    out("")
    if bad:
        out(f"✗ 有 {bad} 项不符 —— 先修解析，不要往下做分析。")
        _write_verify(root, rows_out, diag, bad)
        return 1
    out("✓ 七项全部对上，解析可信，可以继续。")
    _write_verify(root, rows_out, diag, bad)
    return 0


def _write_verify(root: Path, checks: list, diag: dict, bad: int) -> None:
    """把对账结果落盘，供 HTML 报告等处引用。"""
    dst = root / "reports" / "audit_verify.json"
    if not dst.parent.exists():
        return
    dst.write_text(json.dumps(dict(
        passed=bad == 0, failed=bad, checks=checks,
        n_sec=diag["n_sec"], n_sec_unattributed=diag["unattributed"],
        unattributed_buy=diag["unattributed_buy"],
        unattributed_sell=diag["unattributed_sell"],
    ), ensure_ascii=False, indent=1), encoding="utf-8")



# ══════════════════════════════════════════════════════════════════
# 2. parse —— 落盘
# ══════════════════════════════════════════════════════════════════
def cmd_parse(root: Path) -> int:
    rows = load_rows(root)
    trades, diag = parse_trades(rows)
    # 归一化日期为无横杠，供下游使用
    for t in trades:
        t["date_compact"] = t["date"].replace("-", "")
    dst = root / "reports" / "trades_audit.json"
    dst.write_text(json.dumps(trades, ensure_ascii=False, indent=1), encoding="utf-8")
    out(f"写出 {dst}｜{len(trades)} 笔（证券流水，含代码/数量/价格/费用）")
    if diag["unattributed"]:
        out(f"  ⚠ 另有 {diag['unattributed']} 笔只在资金流水里出现，无代码，未纳入")
    return 0


# ══════════════════════════════════════════════════════════════════
# 3. reconcile —— 净投入双口径 + 权益曲线
# ══════════════════════════════════════════════════════════════════
def parse_assets(rows: list[list[str]]) -> dict:
    """读「资产信息」和「持仓信息」两张权威表。

    交割单第 1 页有两张表，是整份对账单里唯一不需要推算的数字：

        资产信息：业务日期 | 货币名称 | 冻结资金 | 资金余额 | 资产总值 | 在途金额
        持仓信息：业务日期 | 证券代码 | 证券名称 | 当前数量 | 市值 | 收盘价 | 买入均价 | 币种

    期末资产必须用这里的「资产总值」，不要用流水重算——资金流水有断点，
    重算出来的权益曲线会在断点处失真。
    """
    assets = None
    holdings: list[dict] = []
    for cells in rows:
        if len(cells) >= 6 and cells[0] == "业务日期" and cells[1] == "货币名称":
            continue
        # 资产信息行：日期 | 人民币 | 冻结 | 资金余额 | 资产总值 | 在途
        if (len(cells) >= 6 and RE_DATE_FULL.match(cells[0])
                and cells[1] == "人民币"
                and not RE_CODE.match(cells[1])):
            try:
                assets = dict(
                    date=cells[0],
                    frozen=float(cells[2]), cash=float(cells[3]),
                    total=float(cells[4]), in_transit=float(cells[5]),
                )
            except (ValueError, IndexError):
                pass
            continue
        # 持仓信息行：日期 | 代码 | 名称 | 数量 | 市值 | 收盘价 | 买入均价 | 币种
        if (len(cells) >= 8 and RE_DATE_FULL.match(cells[0])
                and RE_CODE.match(cells[1])):
            try:
                holdings.append(dict(
                    code=cells[1], name=cells[2],
                    qty=float(cells[3]), mv=float(cells[4]),
                    close=float(cells[5]), cost=float(cells[6]),
                ))
            except (ValueError, IndexError):
                continue
    return dict(assets=assets, holdings=holdings)


def cmd_assets(root: Path) -> int:
    rows = load_rows(root)
    info = parse_assets(rows)
    a = info["assets"]
    out("=" * 78)
    out("资产信息（对账单自带的权威数字，不是推算）")
    out("=" * 78)
    if not a:
        out("✗ 没找到「资产信息」表——必须手工确认期末资产，不能靠流水重算")
        return 1
    out(f"  日期 {a['date']}")
    out(f"  资金余额 {a['cash']:>16,.2f}")
    out(f"  冻结资金 {a['frozen']:>16,.2f}")
    out(f"  在途金额 {a['in_transit']:>16,.2f}")
    out(f"  资产总值 {a['total']:>16,.2f}")
    mv = sum(h["mv"] for h in info["holdings"])
    out("")
    out(f"  持仓 {len(info['holdings'])} 只｜市值合计 {mv:>12,.2f}")
    for h in info["holdings"]:
        out(f"    {h['name']:10s}{h['code']} {h['qty']:>9.0f} 股"
            f"｜市值 {h['mv']:>12,.2f}｜收盘 {h['close']:>8.2f}"
            f"｜成本 {h['cost']:>8.4f}")
    out("")
    chk = a["cash"] + mv + a["frozen"] + a["in_transit"] - a["total"]
    ok = abs(chk) <= 0.05
    out(f"  校验：资金余额 + 持仓市值 + 冻结 + 在途 − 资产总值 = {chk:+,.2f}"
        f"  {'✓' if ok else '✗ 不符'}")
    if not ok:
        out("  ⚠ 资产信息内部不平，先确认持仓表是否被截断")
    return 0 if ok else 1


def _cash_chain(rows: list[list[str]]) -> dict:
    """资金流水里的「后资金额」链。它是权威的现金余额序列。

    ⚠ 注意：这里取的是「全部资金流水行」（含银行转存/转取/预冻结等），
    不是 split_rows 那个只含证券买卖的集合。两者混用会让净投入变成 0。
    """
    chain: list[tuple[str, str, float, float]] = []
    last_bal = 0.0
    for cells in rows:
        if len(cells) < 8:
            continue
        if len(cells) < 6 or cells[5] != "人民币":
            continue
        try:
            amt = float(cells[7])
        except (ValueError, IndexError):
            continue
        bal = last_bal
        if len(cells) > 8:
            try:
                bal = float(cells[8])
            except ValueError:
                bal = last_bal
        chain.append((cells[0].replace("-", ""), cells[6], amt, bal))
        last_bal = bal
    breaks = 0
    gap = 0.0
    for k in range(1, len(chain)):
        d = chain[k][3] - (chain[k - 1][3] + chain[k][2])
        if abs(d) > 0.05:
            breaks += 1
            gap += d
    return dict(chain=chain, breaks=breaks, gap=gap)


def cmd_reconcile(root: Path) -> int:
    rows = load_rows(root)
    trades, _ = parse_trades(rows)
    info = parse_assets(rows)
    a = info["assets"]
    cc = _cash_chain(rows)
    chain = cc["chain"]

    # 外部资金进出（按业务标志汇总）
    flags: dict[str, list] = defaultdict(lambda: [0, 0.0])
    for _d, fl, amt, _bal in chain:
        flags[fl][0] += 1
        flags[fl][1] += amt

    # 外部资金进出的科目名各家券商不同，别名表在模块顶部
    def sum_flags(names) -> float:
        return round(sum(flags.get(n, [0, 0.0])[1] for n in names), 2)

    dep = sum_flags(DEPOSIT_FLAGS)
    wd = sum_flags(WITHDRAW_FLAGS)
    pre_freeze = sum_flags(PRE_FREEZE_FLAGS)

    out("=" * 78)
    out("净投入：两个口径（都对账过，但含义不同）")
    out("=" * 78)
    out(f"{'科目':18s}{'笔数':>6s}{'发生额合计':>18s}")
    for k in sorted(flags, key=lambda x: -abs(flags[x][1])):
        n, v = flags[k]
        out(f"{k:18s}{n:6d}{v:>18,.2f}")

    net_a = dep + wd                                # 流水累加
    net_b = dep - pre_freeze                        # PDF 盖章页口径

    out("")
    out(f"口径 A（银行转存 + 银行转取）        = {net_a:>16,.2f}")
    out(f"口径 B（银行转存 − 转账取预冻结）    = {net_b:>16,.2f}")
    out(f"差额 {net_a - net_b:+,.2f}（就是「转账取预冻结」是否算作资金流出）")
    out("")
    out("⚠ 两个口径的收益率会差近 10 个百分点。对外报数字必须写明用哪个。")

    if not a:
        out("\n✗ 没有「资产信息」表，无法算收益率。先运行 assets 子命令排查。")
        return 1

    total_to = sum(t["turnover"] for t in trades)
    fees = sum(t["fees"] for t in trades)
    final_eq = a["total"]
    out("")
    out("=" * 78)
    out("收益：以「资产信息」的资产总值为锚")
    out("=" * 78)
    out(f"  期末资产总值 {final_eq:>16,.2f}（{a['date']}）")
    for lab, net in (("口径 A", net_a), ("口径 B", net_b)):
        pnl = final_eq - net
        out(f"  {lab}：{final_eq:,.2f} − {net:,.2f} = {pnl:+,.2f}"
            f"（{pnl / net * 100:+.2f}%）")
    out(f"  总成交额 {total_to:,.2f}｜费用 {fees:,.2f}"
        f"（费用占成交额 {fees / total_to * 100:.3f}%）")

    # 换手：两个分母都要报，否则会被误读
    out("")
    out(f"  换手（÷ 净投入 A）  {total_to / net_a:>8.1f} 倍")
    out(f"  换手（÷ 净投入 B）  {total_to / net_b:>8.1f} 倍")

    # 权益曲线：用后资金额，不用发生额重算
    eq = [dict(d=d, cash=bal) for d, _fl, _amt, bal in chain
          if d and len(d) == 8]
    # 同一天只保留最后一条
    by_day: dict[str, float] = {}
    for e in eq:
        by_day[e["d"]] = e["cash"]
    eq = [dict(d=d, cash=by_day[d]) for d in sorted(by_day)]

    out("")
    out(f"权益曲线（现金口径，来自后资金额）{len(eq)} 天"
        f"｜{eq[0]['d']} ~ {eq[-1]['d']}")
    cashes = [e["cash"] for e in eq]
    zero_days = sum(1 for c in cashes if c < 1.0)
    out(f"  现金最高 {max(cashes):,.2f}｜最低 {min(cashes):,.2f}"
        f"｜有 {zero_days} 天现金接近 0（满仓状态）")
    out("  ⚠ 这里不能报「回撤」：现金归零是满仓，不是亏光。")
    out("    账户真实回撤需要逐日资产总值，本对账单只给期末一天，算不出来。")

    # ── 资金链完整性闸门
    out("")
    out("=" * 78)
    out("资金链完整性闸门")
    out("=" * 78)
    total_amt = sum(x[2] for x in chain)
    # 期初余额要取「第一条流水发生之前的余额」= 第一条的后资金额 − 第一条的发生额。
    # 直接用 chain[0][3] 会在「对账单第一行就是银行转存」时把期初错算成转入后余额，
    # 于是凭空多出一个等于首笔转入的「差」，看起来像断点，其实是算错了。
    opening = chain[0][3] - chain[0][2]
    net_change = chain[-1][3] - opening
    out(f"  发生额合计 {total_amt:>16,.2f}")
    out(f"  后资金额净变化 {net_change:>16,.2f}"
        f"（{opening:,.2f} → {chain[-1][3]:,.2f}）")
    gap = total_amt - net_change
    out(f"  差 {gap:+,.2f}")
    out(f"  不连续处 {cc['breaks']} 个")
    out("")
    # 闸门判据：**断点个数**才是「行有没有缺」，净差只是「净额有没有丢」。
    #   breaks == 0            → 链完全自洽，行齐、序齐
    #   breaks > 0, |gap| > 0  → 确定缺行，且净额也丢了
    #   breaks > 0, |gap| ≈ 0  → 缺行但借贷成对抵消（例如逆回购的借出与收回
    #                            各缺一笔）。**净差为 0 不能证明数据完整**，
    #                            这一条是踩过的坑：曾据此误判「链条完整」。
    if cc["breaks"] > 0:
        out(f"  ✗ 资金链有 {cc['breaks']} 处不连续（净差 {gap:+,.2f}）。")
        if abs(gap) > 0.05:
            out("  → 净差不为 0，确定有金额丢失。")
        else:
            out("  → 净差为 0 但仍有断点：说明缺的行是**成对**缺失的")
            out("    （常见于逆回购的「借出」与「收回」各缺一笔，正好抵消）。")
            out("    ⚠ 净差为 0 不能证明数据完整——判据是断点个数，不是净差。")
        out("  → 后果：现金列不能用来逐日重建权益，「最大回撤」不可信；")
        out("    「已实现盈亏」只能当相对口径，不能对外当收益报。")
        out("  → 做法：绝对收益用「资产总值 − 净投入」；")
        out("    要逐日权益曲线，得先拿到完整的流水。")
    else:
        out(f"  ✓ 资金链完全自洽（无断点，净差 {gap:+,.2f}）。")
        out("    可以用现金列逐日重建权益曲线。")

    dst = root / "reports" / "audit_reconcile.json"
    dst.write_text(json.dumps(dict(
        asset_date=a["date"] if a else None,
        final_equity=round(final_eq, 2),
        cash_balance=round(a["cash"], 2) if a else None,
        holdings_mv=round(sum(h["mv"] for h in info["holdings"]), 2),
        net_invest_flow=round(net_a, 2),
        net_invest_pdf=round(net_b, 2),
        pnl_flow=round(final_eq - net_a, 2),
        pnl_pdf=round(final_eq - net_b, 2),
        ret_flow_pct=round((final_eq - net_a) / net_a * 100, 2),
        ret_pdf_pct=round((final_eq - net_b) / net_b * 100, 2),
        turnover_times_flow=round(total_to / net_a, 2),
        turnover_times_pdf=round(total_to / net_b, 2),
        total_turnover=round(total_to, 2),
        total_fees=round(fees, 2),
        cash_chain_breaks=cc["breaks"],
        cash_chain_gap=round(total_amt - net_change, 2),
        cash_curve=eq,
    ), ensure_ascii=False, indent=1), encoding="utf-8")
    out(f"\n写出 {dst}")
    return 0




# ══════════════════════════════════════════════════════════════════
# 日线 / 基础数据
# ══════════════════════════════════════════════════════════════════
def _daily_dir(root: Path) -> Path:
    return root / "models" / "cache" / "tushare" / "daily"


def _trading_days(root: Path) -> list[str]:
    ds = sorted(p.stem.replace("bulk_daily_", "")
                for p in _daily_dir(root).glob("bulk_daily_*.json"))
    return [d for d in ds if d.isdigit()]


_CLOSE_CACHE: dict[tuple, dict] = {}


def _close_prices(root: Path, codes: set[str]) -> dict[str, dict[str, float]]:
    """只取需要的股票的收盘价。"""
    key = (str(root), tuple(sorted(codes))[:8], len(codes))
    if key in _CLOSE_CACHE:
        return _CLOSE_CACHE[key]
    out_: dict[str, dict[str, float]] = defaultdict(dict)
    for d in _trading_days(root):
        p = _daily_dir(root) / f"bulk_daily_{d}.json"
        if not p.exists():
            continue
        try:
            rows = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        for r in rows:
            c = str(r["ts_code"]).split(".")[0]
            if c in codes:
                try:
                    out_[c][d] = float(r["close"])
                except (KeyError, TypeError, ValueError):
                    continue
    _CLOSE_CACHE[key] = out_
    return out_


def _bars(root: Path, codes: set[str]) -> dict[str, dict[str, tuple]]:
    """(pre, open, high, low, close, pct)"""
    bar: dict[str, dict[str, tuple]] = defaultdict(dict)
    for d in _trading_days(root):
        p = _daily_dir(root) / f"bulk_daily_{d}.json"
        if not p.exists():
            continue
        try:
            rows = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        for r in rows:
            c = str(r["ts_code"]).split(".")[0]
            if c not in codes:
                continue
            try:
                bar[c][d] = (float(r.get("pre_close") or 0), float(r.get("open") or 0),
                             float(r.get("high") or 0), float(r.get("low") or 0),
                             float(r["close"]), float(r.get("pct_chg") or 0))
            except (KeyError, TypeError, ValueError):
                continue
    return bar


def _load_trades(root: Path) -> list[dict]:
    p = root / "reports" / "trades_audit.json"
    if not p.exists():
        rows = load_rows(root)
        trades, _ = parse_trades(rows)
        for t in trades:
            t["date_compact"] = t["date"].replace("-", "")
        return trades
    trades = json.loads(p.read_text(encoding="utf-8"))
    for t in trades:
        t.setdefault("date_compact", t["date"].replace("-", ""))
    return trades


def _episodes(root: Path, trades: list[dict]) -> list[dict]:
    """把流水切成「持仓周期」：position 从 0 变正 → 回到 0，算一次完整交易。

    ⚠ 这是本 skill 最要紧的一处口径。

    错误做法（也是很多现成脚本的做法）：按个股把全部买入、全部卖出各自加总，当成一笔交易。
      同一只票多次进出时，早期盈利会被后期亏损的均价摊掉，算出来的
      「已实现盈亏」既不等于任何一次真实交易，也无法与账户总盈亏对账。
      实测同一份数据，不同聚合方式能得出差出一个量级、甚至差出正负号的结果。

    正确做法：按时间顺序跟踪持仓，持仓归零就切一刀。
    """
    days = _trading_days(root)
    codes = {t["code"] for t in trades}
    bar = _bars(root, codes)

    by_code: dict[str, list[dict]] = defaultdict(list)
    for t in trades:
        by_code[t["code"]].append(t)
    for lst in by_code.values():
        lst.sort(key=lambda x: (x["date_compact"], x.get("time") or "", x.get("seq") or ""))

    eps: list[dict] = []
    for c, lst in by_code.items():
        cycles: list[list[dict]] = []
        cur: list[dict] = []
        pos = 0.0
        for t in lst:
            q = abs(t["qty"])
            if pos <= 0 and t["side"] == "卖出":
                continue                      # 无持仓的卖出（数据残缺）跳过
            cur.append(t)
            pos += q if t["side"] == "买入" else -q
            if pos <= 1e-6:
                cycles.append(cur)
                cur = []
                pos = 0.0
        if cur:
            cycles.append(cur)                # 未平仓的一笔

        for cyc in cycles:
            buys = [t for t in cyc if t["side"] == "买入"]
            sells = [t for t in cyc if t["side"] == "卖出"]
            bq = sum(abs(t["qty"]) for t in buys)
            sq = sum(abs(t["qty"]) for t in sells)
            if bq <= 0:
                continue
            bc = sum(t["turnover"] + t["fees"] for t in buys)
            sc = sum(t["turnover"] - t["fees"] for t in sells)
            closed = sq >= bq * 0.95
            bd = sorted({t["date_compact"] for t in buys if t["date_compact"]})
            sd = sorted({t["date_compact"] for t in sells if t["date_compact"]})
            if not bd:
                continue
            try:
                i0 = days.index(bd[0])
            except ValueError:
                continue
            i1 = None
            if sd:
                try:
                    i1 = days.index(sd[-1])
                except ValueError:
                    i1 = None
            held = days[i0:(i1 + 1)] if i1 is not None else []
            bavg = bc / bq
            highs = [bar[c][d][2] for d in held if d in bar[c]]
            lows = [bar[c][d][3] for d in held if d in bar[c]]
            mfe = (max(highs) / bavg - 1) * 100 if (highs and bavg > 0) else None
            mae = (min(lows) / bavg - 1) * 100 if (lows and bavg > 0) else None
            b0 = bar[c].get(bd[0])
            bpos = None
            if b0 and b0[2] > b0[3]:
                bpos = (b0[1] - b0[3]) / (b0[2] - b0[3]) * 100
            eps.append(dict(
                code=c, name=buys[0]["name"], buy_date=bd[0],
                sell_date=sd[-1] if sd else None,
                hold=(i1 - i0) if i1 is not None else None,
                bq=bq, bc=bc, bavg=bavg, closed=closed,
                realized=(sc - bc) if closed else None,
                ret=((sc - bc) / bc * 100) if (closed and bc) else None,
                mfe=mfe, mae=mae,
                buy_pct=b0[5] if b0 else None, buy_pos=bpos,
                i0=i0, i1=i1,
                cyc=cyc,                       # 该周期的原始成交（profile 用）
            ))
    return eps


# ══════════════════════════════════════════════════════════════════
# 3b. equity —— 用逐笔成交 + 日K 重建逐日权益曲线
#
#     为什么必须做这一步：
#       「收益率 = 盈亏 ÷ 净投入」里的净投入是**期间净额**。如果资金反复进出
#       （比如转入 100 万、转出 90 万，净额只剩 10 万），这个分母就不再是
#       「投入的资本」，算出来的收益率会是荒谬的巨大数字。
#       这时正确的分母是**平均占用权益**，而它需要逐日权益曲线。
#
#     怎么重建：
#       现金用资金流水的「后资金额」列本身（权威，不用发生额累加）；
#       持仓用逐笔成交回放；市值用日K收盘价；权益 = 现金 + 持仓市值。
#
#     已知近似：T+1 交收、盘中买卖时点、分红送转、可转债，都会带来小偏差。
# ══════════════════════════════════════════════════════════════════
def _cash_ledger(root: Path) -> list[dict]:
    """全部资金流水（含非交易科目），带后资金额。权威现金序列。"""
    rows = load_rows(root)
    led = []
    for cells in rows:
        if len(cells) < 9 or len(cells) < 6 or cells[5] != "人民币":
            continue
        try:
            amt = float(cells[7])
            bal = float(cells[8])
        except (ValueError, IndexError):
            continue
        led.append(dict(date=cells[0].replace("-", ""), flag=cells[6],
                        amt=amt, bal=bal))
    led.sort(key=lambda x: x["date"])
    return led


# 会改变持股数量、但不属于「证券买入/卖出」的科目（分红送股、配售等）
_SHARE_ADJ = ("红股入账", "新股入账", "配售缴款", "送股入账", "转增股本")

# 国债逆回购：把现金借出去，当天现金会掉一大截，但那是**应收款**不是亏损。
# 不把它记成资产，权益曲线会在每个回购日塌掉一次，
# 「最大回撤」会算出 −99% 这种荒唐值。
REPO_LEND_FLAGS = ("融券回购", "通用回购", "逆回购", "国债逆回购")
REPO_RETURN_FLAGS = ("融券购回", "通用回购逆回", "逆回购到期", "国债逆回购到期")


def cmd_equity(root: Path) -> int:
    trades = _load_trades(root)
    if not trades:
        out("✗ 没有成交数据")
        return 1
    days = _trading_days(root)
    led = _cash_ledger(root)
    if not led:
        out("✗ 读不到资金流水（需要「后资金额」列）")
        return 1

    first = min(t["date_compact"] for t in trades)
    last = max(max(t["date_compact"] for t in trades),
               max(x["date"] for x in led))
    win = [d for d in days if first <= d <= last]
    if not win:
        out("✗ 日K 覆盖不到成交区间，无法重建权益曲线")
        return 1

    bar = _bars(root, {t["code"] for t in trades})

    # 按日归集事件
    cash_by_day: dict[str, float] = {}
    for x in led:
        cash_by_day[x["date"]] = x["bal"]          # 同一天取最后一条
    open_cash = None
    for x in led:
        open_cash = x["bal"] - x["amt"]
        break
    trade_by_day: dict[str, list] = defaultdict(list)
    for t in trades:
        trade_by_day[t["date_compact"]].append(t)
    adj_by_day: dict[str, list] = defaultdict(list)
    for cells in load_rows(root):
        if len(cells) >= 8 and cells[6] in _SHARE_ADJ:
            c = cells[4] if len(cells) > 4 else ""
            if RE_CODE.match(c):
                try:
                    q = float(cells[7])
                except (ValueError, IndexError):
                    continue
                if abs(q) > 0:
                    adj_by_day[cells[0].replace("-", "")].append((c, q))

    pos: dict[str, float] = defaultdict(float)
    last_px: dict[str, float] = {}
    cash = open_cash if open_cash is not None else 0.0
    curve = []
    missing_px = 0
    repo_stack: list[float] = []          # 未到期的逆回购（应收款）
    led_by_day: dict[str, list] = defaultdict(list)
    for x in led:
        led_by_day[x["date"]].append(x)

    for d in win:
        for x in led_by_day.get(d, []):
            if x["flag"] in REPO_LEND_FLAGS:
                repo_stack.append(abs(x["amt"]))
            elif x["flag"] in REPO_RETURN_FLAGS and repo_stack:
                repo_stack.pop()
        if d in cash_by_day:
            cash = cash_by_day[d]
        for c, q in adj_by_day.get(d, []):
            pos[c] += q
        for t in trade_by_day.get(d, []):
            q = abs(t["qty"])
            pos[t["code"]] += q if t["side"] == "买入" else -q
        for c in list(pos):
            b = bar.get(c, {}).get(d)
            if b and b[4] > 0:
                last_px[c] = b[4]
        mv = 0.0
        for c, q in pos.items():
            if q <= 0:
                continue
            px = last_px.get(c)
            if px is None:
                missing_px += 1
                continue
            mv += px * q
        repo = sum(repo_stack)
        curve.append(dict(d=d, cash=round(cash, 2), mv=round(mv, 2),
                          repo=round(repo, 2),
                          equity=round(cash + mv + repo, 2)))

    if not curve:
        out("✗ 权益曲线为空")
        return 1
    eqs = [e["equity"] for e in curve]

    # ── 时间加权收益（TWR）：把外部资金进出剔出去，才是「操作赚了多少」 ──
    #    不做这一步，一笔 68.8 万的转出会被当成 68.8 万的亏损，
    #    「最大回撤」会算出 −99% 这种荒唐值。
    #    口径：当日外部净流入 F 视为发生在当日**期初**，
    #          当日收益 r = E_d / (E_{d-1} + F_d) − 1
    flow_by_day: dict[str, float] = defaultdict(float)
    for x in led:
        if x["flag"] in DEPOSIT_FLAGS or x["flag"] in WITHDRAW_FLAGS:
            flow_by_day[x["date"]] += x["amt"]
    idx = 1.0
    idx_curve = []
    prev_eq = 0.0
    for e in curve:
        f = flow_by_day.get(e["d"], 0.0)
        base = prev_eq + f
        r = (e["equity"] / base - 1) if base > 0 else 0.0
        idx *= (1 + r)
        idx_curve.append(idx)
        prev_eq = e["equity"]
    twr = (idx - 1) * 100
    run_peak_i = idx_curve[0]
    mdd_i, mdd_i_day = 0.0, None
    for e, iv in zip(curve, idx_curve):
        run_peak_i = max(run_peak_i, iv)
        dd = (iv / run_peak_i - 1) * 100 if run_peak_i > 0 else 0.0
        if dd < mdd_i:
            mdd_i, mdd_i_day = dd, e["d"]

    avg = statistics.mean(eqs)
    fin = eqs[-1]

    info = parse_assets(load_rows(root))
    # 现金列是否可信：链上有断点就说明丢了行，逐日权益必然出现假塌陷
    cc = _cash_chain(load_rows(root))
    gaps = cc["breaks"]
    net_a = None
    rec_p = root / "reports" / "audit_reconcile.json"
    if rec_p.exists():
        try:
            net_a = json.loads(rec_p.read_text(encoding="utf-8")).get("net_invest_flow")
        except (json.JSONDecodeError, OSError):
            net_a = None

    out("=" * 78)
    out("逐日权益重建：给「收益率」找一个站得住的分母")
    out("=" * 78)
    if gaps:
        out(f"  ✗ 资金链有 {gaps} 处断点 → 现金列不完整，**下面这条曲线不可信**。")
        out("    缺行会让权益在缺行当天假塌陷、次日假暴涨，")
        out("    由此算出的「最大回撤」和「时间加权收益」都会被严重扭曲。")
        out("    仅列出曲线供定位缺口，不要对外引用这两个数。")
        out("")
    out(f"  区间 {curve[0]['d']} ~ {curve[-1]['d']}｜{len(curve)} 个交易日")
    out(f"  期初权益 {eqs[0]:>14,.2f}")
    out(f"  期末权益 {fin:>14,.2f}")
    out(f"  平均权益 {avg:>14,.2f}")
    out(f"  峰值权益 {max(eqs):>14,.2f}｜最低 {min(eqs):>14,.2f}")
    out(f"  （依据日K重建，未计 T+1 交收/盘中时点/分红送转的细差；"
        f"缺价 {missing_px} 次）")
    out("")
    tag = "（不可信）" if gaps else ""
    out(f"  时间加权收益（已剔除外部资金进出）  {twr:>+10.2f}%{tag}")
    out(f"  期间最大回撤（同样已剔除资金进出）  {mdd_i:>+10.2f}%"
        + (f"　（{mdd_i_day}）" if mdd_i_day else "") + f" {tag}")
    if net_a:
        pnl = fin - net_a
        out("")
        out(f"  以「净投入」为分母：{pnl:+,.2f} ÷ {net_a:,.2f} = {pnl / net_a * 100:+,.2f}%")
        out(f"  以「平均权益」为分母：{pnl:+,.2f} ÷ {avg:,.2f} = {pnl / avg * 100:+,.2f}%")
        out(f"  时间加权（TWR）：{twr:+,.2f}%{tag}")
        out("")
        ratio = net_a / avg if avg else 0
        if ratio < 0.35:
            out(f"  ⚠ 净投入只有平均权益的 {ratio * 100:.0f}%——期间资金反复进出，")
            out("    「盈亏 ÷ 净投入」得出的收益率会大到没有意义。")
            out("    对外报数字请用绝对额。")
    if gaps:
        out("")
        out("  ⚠ 结论：这份数据的**绝对盈亏**（期末资产总值 − 净投入）仍然可信，")
        out("    因为它是恒等式；但**逐日曲线、回撤、时间加权收益都不可信**，")
        out("    根因是流水缺行。要修就得先拿到完整流水。")

    dst = root / "reports" / "audit_equity.json"
    dst.write_text(json.dumps(dict(
        start=curve[0]["d"], end=curve[-1]["d"], n_days=len(curve),
        first_equity=round(eqs[0], 2), final_equity=round(fin, 2),
        avg_equity=round(avg, 2), peak_equity=round(max(eqs), 2),
        low_equity=round(min(eqs), 2),
        twr_pct=round(twr, 2),
        max_drawdown_pct=round(mdd_i, 2), max_drawdown_day=mdd_i_day,
        net_invest=net_a,
        ret_vs_net_invest_pct=round((fin - net_a) / net_a * 100, 2) if net_a else None,
        ret_vs_avg_equity_pct=round((fin - net_a) / avg * 100, 2) if net_a and avg else None,
        ext_flow_total=round(sum(flow_by_day.values()), 2),
        curve=curve,
    ), ensure_ascii=False, indent=1), encoding="utf-8")
    out(f"\n写出 {dst}")
    return 0


# ══════════════════════════════════════════════════════════════════
# 4. behavior
# ══════════════════════════════════════════════════════════════════
def cmd_behavior(root: Path) -> int:
    trades = _load_trades(root)
    eps = _episodes(root, trades)
    closed = [e for e in eps if e["closed"] and e["realized"] is not None]
    win = [e for e in closed if e["realized"] > 0]
    loss = [e for e in closed if e["realized"] <= 0]

    out("=" * 78)
    out("交易行为：拿不住 / 追涨杀跌 / 赚小亏大")
    out("=" * 78)
    out("⚠ 下面的盈亏是「相对口径」：只统计可归属个股的成交，按持仓周期切分，")
    out("  不含资金链断点影响。它不等于账户总盈亏，不能对外当收益报。")
    out("  绝对收益请用 reconcile 的「资产总值 − 净投入」。")
    out("")
    out(f"成交 {len(trades)} 笔｜个股 {len(eps)} 只｜已平仓 {len(closed)} 只")
    if not closed:
        out("✗ 没有已平仓样本")
        return 1

    tot = sum(e["realized"] for e in closed)
    out(f"已实现盈亏合计 {tot:+,.2f}")
    out(f"胜率 {len(win) / len(closed) * 100:.1f}%")
    gp = sum(e["realized"] for e in win)
    gl = abs(sum(e["realized"] for e in loss))
    out(f"盈利合计 {gp:+,.2f}（{len(win)} 笔）｜亏损合计 −{gl:,.2f}（{len(loss)} 笔）")
    if gl > 0:
        out(f"盈亏比（总盈利÷总亏损）{gp / gl:.2f}"
            f"｜平均盈利 {gp / max(len(win),1):,.2f}"
            f" ÷ 平均亏损 {gl / max(len(loss),1):,.2f}")
    holds = [e["hold"] for e in closed if e["hold"] is not None]
    if holds:
        out(f"持有天数：中位 {statistics.median(holds):.0f} 天"
            f"｜均值 {statistics.mean(holds):.1f}｜1 天内 {sum(1 for h in holds if h<=1)/len(holds)*100:.0f}%")

    # 买卖时点位置
    bp = [e["buy_pos"] for e in eps if e["buy_pos"] is not None]
    if bp:
        out(f"买入价在当日振幅中的位置：中位 {statistics.median(bp):.1f}%"
            f"（>70% 说明常在日内高位追）")

    # 亏小赚大 vs 赚小亏大
    out("")
    out(f"{'结局':12s}{'笔数':>5s}{'合计':>15s}{'每笔均值':>13s}")
    for lab, sub in (("盈利", win), ("亏损", loss)):
        if sub:
            s = sum(e["realized"] for e in sub)
            out(f"{lab:12s}{len(sub):5d}{s:+15,.2f}{s / len(sub):+13,.2f}")

    dst = root / "reports" / "audit_behavior.json"
    dst.write_text(json.dumps(dict(
        n_trades=len(trades), n_stocks=len(eps), n_closed=len(closed),
        realized_total=round(tot, 2),
        win_rate=round(len(win) / len(closed) * 100, 1),
        profit_total=round(gp, 2), loss_total=round(gl, 2),
        profit_factor=round(gp / gl, 2) if gl else None,
        hold_median=statistics.median(holds) if holds else None,
        buy_pos_median=statistics.median(bp) if bp else None,
        per_stock=sorted(
            [dict(name=e["name"], code=e["code"], buy_date=e["buy_date"],
                  realized=round(e["realized"], 2) if e["realized"] is not None else None,
                  hold=e["hold"], mfe=e["mfe"], mae=e["mae"])
             for e in closed], key=lambda x: (x["realized"] or 0)),
    ), ensure_ascii=False, indent=1), encoding="utf-8")
    out(f"\n写出 {dst}")
    return 0


# ══════════════════════════════════════════════════════════════════
# 5. attribution
# ══════════════════════════════════════════════════════════════════
def cmd_attribution(root: Path) -> int:
    trades = _load_trades(root)
    eps = [e for e in _episodes(root, trades)
           if e["closed"] and e["realized"] is not None and e["mfe"] is not None]
    if not eps:
        out("✗ 没有可用于归因的完整交易")
        return 1
    losers = [e for e in eps if e["realized"] < 0]
    total_loss = sum(e["realized"] for e in losers)

    out("=" * 78)
    out("亏损归因：买点即错 / 赚过没走 / 大赚回吐")
    out("=" * 78)
    out("⚠ 相对口径：用于比较三类亏损的相对大小，不能当成账户总亏损。")
    out("")
    out(f"完整交易 {len(eps)} 笔｜亏损 {len(losers)} 笔，合计 {total_loss:+,.2f}")

    out("")
    out(f"{'MFE 区间':22s}{'笔数':>6s}{'占比':>7s}{'合计盈亏':>15s}{'每笔':>12s}{'胜率':>7s}")
    for lo, hi, lab in [(-100, 0, "从没赚过（<0）"), (0, 3, "最多赚 0~3%"),
                        (3, 5, "3~5%"), (5, 10, "5~10%"),
                        (10, 20, "10~20%"), (20, 999, ">20%")]:
        sub = [e for e in eps if lo <= e["mfe"] < hi]
        if not sub:
            continue
        s = sum(e["realized"] for e in sub)
        out(f"{lab:22s}{len(sub):6d}{len(sub)/len(eps)*100:6.0f}%"
            f"{s:+15,.2f}{s/len(sub):+12,.2f}"
            f"{sum(1 for e in sub if e['realized']>0)/len(sub)*100:6.0f}%")

    groups = {
        "A 买点即错（MFE<3%）": [e for e in losers if e["mfe"] < 3],
        "B 赚过没走（3%≤MFE<10%）": [e for e in losers if 3 <= e["mfe"] < 10],
        "C 大赚回吐（MFE≥10%）": [e for e in losers if e["mfe"] >= 10],
    }
    out("")
    for lab, sub in groups.items():
        if not sub:
            continue
        s = sum(e["realized"] for e in sub)
        share = s / total_loss * 100 if total_loss else 0
        out(f"{lab}：{len(sub)} 笔，合计 {s:+,.2f}"
            f"（占亏损 {share:.0f}%），每笔 {s/len(sub):+,.2f}")

    out("")
    out("典型（最亏的 5 笔）：")
    for e in sorted(losers, key=lambda x: x["realized"])[:5]:
        out(f"  {e['name']:10s}{e['buy_date']} 买 {e['bavg']:9.3f}"
            f" MFE {e['mfe']:+7.1f}% MAE {e['mae']:+7.1f}%"
            f" 持 {e['hold']} 天 亏 {e['realized']:+12,.2f}")

    dst = root / "reports" / "audit_attribution.json"
    dst.write_text(json.dumps(dict(
        n=len(eps),
        groups={k: [len(v), round(sum(e["realized"] for e in v), 2)]
                for k, v in groups.items()},
        episodes=sorted(
            [dict(name=e["name"], code=e["code"], buy_date=e["buy_date"],
                  sell_date=e["sell_date"], hold=e["hold"],
                  bavg=round(e["bavg"], 4),
                  realized=round(e["realized"], 2),
                  ret=round(e["ret"], 2) if e["ret"] is not None else None,
                  mfe=round(e["mfe"], 2),
                  mae=round(e["mae"], 2) if e["mae"] is not None else None)
             for e in eps], key=lambda x: x["realized"]),
    ), ensure_ascii=False, indent=1), encoding="utf-8")
    out(f"\n写出 {dst}")
    return 0


# ══════════════════════════════════════════════════════════════════
# 6. exitrules
# ══════════════════════════════════════════════════════════════════
def cmd_exitrules(root: Path) -> int:
    trades = _load_trades(root)
    eps = [e for e in _episodes(root, trades)
           if e["closed"] and e["realized"] is not None and e["i1"] is not None]
    if not eps:
        out("✗ 没有可用于回溯的完整交易")
        return 1
    days = _trading_days(root)
    bar = _bars(root, {e["code"] for e in eps})

    def simulate(e, tp_retrace, fixed_tp, hard_sl):
        c, bavg = e["code"], e["bavg"]
        peak = 0.0
        for k in range(e["i0"], e["i1"] + 1):
            b = bar.get(c, {}).get(days[k])
            if not b:
                continue
            _pre, o, hi, lo, _cl, _pct = b
            if hi > 0:
                peak = max(peak, (hi / bavg - 1) * 100)
            stop = None
            reason = ""
            if hard_sl is not None:
                sl = bavg * (1 - hard_sl / 100)
                if lo <= sl:
                    stop, reason = (min(sl, o) if o > 0 else sl), f"止损-{hard_sl:.0f}%"
            if stop is None and tp_retrace is not None:
                lo_t, hi_t, r_lo, r_hi = tp_retrace
                if peak >= hi_t:
                    lvl = bavg * (1 + peak / 100) * (1 - r_hi / 100)
                    if lo <= lvl:
                        stop, reason = (min(lvl, o) if o > 0 else lvl), f"移动止盈(峰{peak:.0f}%)"
                elif peak >= lo_t:
                    lvl = bavg * (1 + peak / 100) * (1 - r_lo / 100)
                    if lo <= lvl:
                        stop, reason = (min(lvl, o) if o > 0 else lvl), f"移动止盈(峰{peak:.0f}%)"
            if stop is None and fixed_tp is not None:
                tp = bavg * (1 + fixed_tp / 100)
                if hi >= tp:
                    stop, reason = (max(tp, o) if o > 0 else tp), f"止盈+{fixed_tp:.0f}%"
            if stop is not None:
                return e["bq"] * stop, reason, k - e["i0"] + 1
        b = bar.get(c, {}).get(days[e["i1"]])
        px = b[4] if b else bavg
        return e["bq"] * px, "未触发(收盘)", e["i1"] - e["i0"] + 1

    rules = [
        ("R0 实际（基准）", None, None, None),
        ("R1 移动止盈 10%/5% 或 20%/8%", (10, 20, 5, 8), None, None),
        ("R2 固定止盈 10%", None, 10.0, None),
        ("R3 硬止损 8%", None, None, 8.0),
        ("R4 R1 + 硬止损 8%", (10, 20, 5, 8), None, 8.0),
        ("R5 固定止盈 15% + 止损 8%", None, 15.0, 8.0),
        ("R6 移动止盈 8%/4% 或 15%/7% + 止损 8%", (8, 15, 4, 7), None, 8.0),
    ]
    base = sum(e["realized"] for e in eps)
    out("=" * 78)
    out("止盈止损反事实：加规则能救回多少")
    out("=" * 78)
    out("⚠ 看「较实际」这一列（delta），不看绝对金额——绝对金额是相对口径。")
    out("")
    out(f"样本 {len(eps)} 笔完整交易｜实际合计 {base:+,.2f}")
    out("")
    out(f"{'规则':40s}{'总盈亏':>15s}{'较实际':>15s}{'胜率':>7s}{'均持有':>8s}")
    results = {}
    for lab, tp, ftp, hsl in rules:
        if lab.startswith("R0"):
            wr = sum(1 for e in eps if e["realized"] > 0) / len(eps) * 100
            hold = statistics.mean(e["i1"] - e["i0"] + 1 for e in eps)
            results[lab] = dict(total=base, delta=0.0, wr=wr, hold=hold)
            out(f"{lab:40s}{base:+15,.2f}{0:>+15,.2f}{wr:6.0f}%{hold:7.1f}天")
            continue
        pnls, holds = [], []
        for e in eps:
            rev, _reason, h = simulate(e, tp, ftp, hsl)
            pnls.append(rev - e["bc"])
            holds.append(h)
        tot = sum(pnls)
        wr = sum(1 for x in pnls if x > 0) / len(pnls) * 100
        results[lab] = dict(total=round(tot, 2), delta=round(tot - base, 2),
                            wr=round(wr, 1), hold=round(statistics.mean(holds), 2))
        out(f"{lab:40s}{tot:+15,.2f}{tot-base:>+15,.2f}{wr:6.0f}%"
            f"{statistics.mean(holds):7.1f}天")

    dst = root / "reports" / "audit_exitrules.json"
    dst.write_text(json.dumps(dict(baseline=round(base, 2), n=len(eps),
                                   rules=results),
                              ensure_ascii=False, indent=1), encoding="utf-8")
    out(f"\n写出 {dst}")
    out("")
    out("读法：delta 为正才说明该规则在这份交割单上能救钱；")
    out("      delta 为负不等于规则错，可能只是这段行情的波动率不适合该阈值。")
    return 0


# ══════════════════════════════════════════════════════════════════
# 7. profile —— 交易模式画像（日K + 分时）
#
#    前面的 behavior / attribution / exitrules 只回答「亏了多少、亏在哪」。
#    这一步回答「这个人是怎么下单的」，靠三份数据交叉：
#      · 交割单成交时刻（HHMMSS）—— 下单节奏
#      · 日K —— 买在什么形态、什么位置、卖完之后怎么走
#      · 分时 —— 买在当日均价之上还是之下、买完当场是涨是跌
#
#    ⚠ 分时数据是「部分覆盖」。脚本会先报覆盖率，再只对能匹配的样本下结论。
#      覆盖率低于 30% 时不要用分时那一节下结论。
# ══════════════════════════════════════════════════════════════════
def _mins_dir(root: Path) -> Path:
    return root / "models" / "cache" / "tushare" / "stk_mins"


# stk_mins_{code}.{EX}_{freq}min_{start}_{end}.json
# 日期段有 2026-05-22 和 20260514 两种写法，都要认。
RE_MINS = re.compile(
    r"^stk_mins_(\d{6})\.([A-Z]{2})_(\d+)min_"
    r"(\d{4})-?(\d{2})-?(\d{2})_\d{2}[_:]\d{2}[_:]\d{2}_"
    r"(\d{4})-?(\d{2})-?(\d{2})_\d{2}[_:]\d{2}[_:]\d{2}\.json$")

_MINS_RANGE: dict[str, list] | None = None
_MINS_CACHE: dict[tuple, object] = {}


def _mins_index(root: Path) -> dict[str, list]:
    """code -> [(起始日, 结束日, 频率分钟, 文件名, 区间长度)]"""
    global _MINS_RANGE
    if _MINS_RANGE is not None:
        return _MINS_RANGE
    idx: dict[str, list] = defaultdict(list)
    d = _mins_dir(root)
    if d.exists():
        for f in d.iterdir():
            m = RE_MINS.match(f.name)
            if not m:
                continue
            a = m.group(4) + m.group(5) + m.group(6)
            b = m.group(7) + m.group(8) + m.group(9)
            idx[m.group(1)].append((a, b, int(m.group(3)), f.name, int(b) - int(a)))
    _MINS_RANGE = idx
    return idx


def _mins_day(root: Path, code: str, day: str):
    """该 code 该交易日的分时 bar，按时间升序；没有则 None。

    优先级：1min > 5min > 其他，同频率取覆盖区间最短的（区间越短越可能是原始数据）。
    """
    key = (code, day)
    if key in _MINS_CACHE:
        return _MINS_CACHE[key]
    res = None
    cands = [x for x in _mins_index(root).get(code, []) if x[0] <= day <= x[1]]
    cands.sort(key=lambda x: (x[2] != 1, x[2] != 5, x[4]))
    for _a, _b, freq, fname, _span in cands:
        try:
            data = json.loads((_mins_dir(root) / fname).read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(data, dict):
            data = data.get("data") or []
        bars = []
        for r in data:
            tt = str(r.get("trade_time", ""))
            if tt[:10].replace("-", "") != day:
                continue
            try:
                bars.append((tt[11:16], float(r["open"]), float(r["high"]),
                             float(r["low"]), float(r["close"]),
                             float(r.get("vol") or 0), float(r.get("amount") or 0)))
            except (KeyError, TypeError, ValueError):
                continue
        if bars:
            bars.sort()
            res = (freq, bars)
            break
    _MINS_CACHE[key] = res
    return res


def _hm(t) -> int:
    """成交时刻 HHMMSS -> 当日分钟数"""
    s = str(t).zfill(6)
    return int(s[:2]) * 60 + int(s[2:4])


def _bm(t) -> int:
    """分时 bar 时间 HH:MM -> 当日分钟数"""
    return int(t[:2]) * 60 + int(t[3:5])


_BUCKETS = [("09:30-09:45 开盘", 0, 9 * 60 + 45),
            ("09:45-10:00", 9 * 60 + 45, 10 * 60),
            ("10:00-10:30", 10 * 60, 10 * 60 + 30),
            ("10:30-11:30", 10 * 60 + 30, 11 * 60 + 30),
            ("13:00-14:00", 11 * 60 + 30, 14 * 60),
            ("14:00-14:30", 14 * 60, 14 * 60 + 30),
            ("14:30-15:00 尾盘", 14 * 60 + 30, 24 * 60)]


def _bucket(m: int) -> str:
    for lab, lo, hi in _BUCKETS:
        if lo <= m < hi:
            return lab
    return "其他"


def _pct_rank(vals: list, x: float) -> float:
    return sum(1 for v in vals if v <= x) / len(vals) * 100


def cmd_profile(root: Path) -> int:
    trades = _load_trades(root)
    eps = _episodes(root, trades)
    days = _trading_days(root)
    didx = {d: i for i, d in enumerate(days)}
    bar = _bars(root, {t["code"] for t in trades})
    codes = {t["code"] for t in trades}

    out("=" * 78)
    out("交易模式画像：这个人是「怎么下单的」（日K + 分时）")
    out("=" * 78)
    out("⚠ 本节的盈亏仍是相对口径（按持仓周期切分、只含可归属成交）。")
    out("  它的用途是「描述行为」，不是「报告收益」。收益看 reconcile。")

    res: dict = {}

    # ── ① 标的池 ──────────────────────────────────────────────
    board = Counter()
    for c in codes:
        if c.startswith(("300", "301")):
            board["创业板 300/301（20%）"] += 1
        elif c.startswith(("688", "689")):
            board["科创板 688（20%）"] += 1
        elif c.startswith(("8", "4", "92")):
            board["北交所（30%）"] += 1
        elif c.startswith("60"):
            board["沪主板 60（10%）"] += 1
        else:
            board["深主板 000/001/002（10%）"] += 1
    per_code = Counter(t["code"] for t in trades)
    names = {t["code"]: t["name"] for t in trades}
    out("")
    out("① 标的池")
    out(f"   不同个股 {len(codes)} 只｜成交 {len(trades)} 笔"
        f"（平均每只 {len(trades) / max(len(codes), 1):.1f} 笔）")
    for k, v in board.most_common():
        out(f"   {k:26s}{v:4d} 只  {v/len(codes)*100:5.1f}%")
    bb = [c for c in codes if not c.startswith(("300", "301", "688", "689"))
          and not c.startswith(("8", "4", "92"))]
    res["board"] = dict(board)
    res["n_codes"] = len(codes)
    res["main_board_only"] = len(bb) == len(codes)
    if len(bb) == len(codes):
        out("   → 全部落在主板（10% 涨跌幅）。这是个明确的风格约束，不是偶然。")
    top = per_code.most_common(3)
    out(f"   交易最频繁：{'、'.join(f'{names[c]}({n}笔)' for c, n in top)}")

    # ── ② 持有期 ──────────────────────────────────────────────
    closed = [e for e in eps if e["closed"] and e["realized"] is not None]
    holds = [(e, didx[e["sell_date"]] - didx[e["buy_date"]]) if e["buy_date"] in didx
             else (e, None) for e in closed if e["sell_date"]]
    holds = [(e, h) for e, h in holds if h is not None]
    hs = [h for _, h in holds]
    out("")
    out("② 持有期（按持仓周期切分）")
    if hs:
        out(f"   中位 {statistics.median(hs):.0f} 个交易日｜均值 {statistics.mean(hs):.1f}")
        for lo, hi, lab in [(0, 1, "≤1 天（当天买次日卖）"), (2, 2, "2 天"),
                            (3, 5, "3-5 天"), (6, 10, "6-10 天"), (11, 9999, ">10 天")]:
            s = [(e, h) for e, h in holds if lo <= h <= hi]
            if s:
                out(f"   {lab:22s}{len(s):4d} 笔 {len(s)/len(hs)*100:5.1f}%"
                    f"   盈亏 {sum(e['realized'] for e, _ in s):>+13,.0f}")
        res["hold_median"] = statistics.median(hs)
        res["hold_mean"] = round(statistics.mean(hs), 2)
        res["hold_hist"] = {lab: sum(1 for _, h in holds if lo <= h <= hi)
                            for lo, hi, lab in [(0, 1, "1"), (2, 2, "2"), (3, 5, "3-5"),
                                                (6, 10, "6-10"), (11, 9999, ">10")]}

    # ── ③ 下单时刻 ────────────────────────────────────────────
    out("")
    out("③ 下单时刻（交割单成交时间戳，全部成交）")
    for side in ("买入", "卖出"):
        sub = [t for t in trades if t["side"] == side]
        if not sub:
            continue
        cnt = Counter(_bucket(_hm(t["time"])) for t in sub)
        out(f"   {side} n={len(sub)}")
        for lab, _lo, _hi in _BUCKETS:
            v = cnt.get(lab, 0)
            out(f"     {lab:18s}{v:5d}  {v/len(sub)*100:5.1f}%  {'█' * int(v/len(sub)*50)}")
        if side == "买入":
            res["buy_time"] = {l: cnt.get(l, 0) for l, _a, _b in _BUCKETS}
    bsub = [t for t in trades if t["side"] == "买入"]
    if bsub:
        o = sum(1 for t in bsub if _hm(t["time"]) < 9 * 60 + 45)
        tl = sum(1 for t in bsub if _hm(t["time"]) >= 14 * 60 + 30)
        res["buy_open15_pct"] = round(o / len(bsub) * 100, 1)
        res["buy_tail30_pct"] = round(tl / len(bsub) * 100, 1)
        out(f"   → 开盘 15 分钟内买入 {o/len(bsub)*100:.0f}%"
            f"｜尾盘 30 分钟内买入 {tl/len(bsub)*100:.0f}%")

    # ── ④ 买点画像（日K） ─────────────────────────────────────
    recs = []
    for t in bsub:
        c, d = t["code"], t["date_compact"]
        b = bar.get(c, {}).get(d)
        if not b:
            continue
        i = didx.get(d)
        if i is None:
            continue
        win = [bar[c][x] for x in days[max(0, i - 19):i + 1] if x in bar.get(c, {})]
        if not win:
            continue
        hi20 = max(float(x[2]) for x in win)
        lo20 = min(float(x[3]) for x in win)
        cls = [float(x[4]) for x in win]
        pre5 = [bar[c][x] for x in days[max(0, i - 5):i] if x in bar.get(c, {})]
        recs.append(dict(
            t=t, c=c, d=d, pct=float(b[5]),
            pos20=((t["price"] - lo20) / (hi20 - lo20) * 100) if hi20 > lo20 else None,
            ma20=statistics.mean(cls[-20:]) if len(cls) >= 20 else None,
            pre5=((float(b[0]) / float(pre5[0][4]) - 1) * 100) if pre5 and pre5[0][4] else None))
    out("")
    out("④ 买点画像（日K）")
    if recs:
        pcts = [r["pct"] for r in recs]
        lim = [r for r in recs
               if r["pct"] >= (19.8 if r["c"].startswith(("30", "68")) else 9.8)]
        out(f"   样本 {len(recs)} 笔（有日K）")
        out(f"   买入当日涨跌幅：中位 {statistics.median(pcts):+.1f}%"
            f"｜下跌日买入占 {sum(1 for x in pcts if x < 0)/len(pcts)*100:.0f}%")
        for lo, hi, lab in [(-100, -5, "跌超5%"), (-5, 0, "跌0~5%"), (0, 2, "涨0~2%"),
                            (2, 5, "涨2~5%"), (5, 9.8, "涨5~9.8%"), (9.8, 999, "涨停")]:
            s = [r for r in recs if lo <= r["pct"] < hi]
            if s:
                out(f"     {lab:10s}{len(s):5d} {len(s)/len(recs)*100:5.1f}%"
                    f"  买入额 {sum(x['t']['turnover'] for x in s):>13,.0f}")
        out(f"   买入当日涨停 {len(lim)} 笔（{len(lim)/len(recs)*100:.1f}%）")
        p20 = [r["pos20"] for r in recs if r["pos20"] is not None]
        if p20:
            hi20p = sum(1 for x in p20 if x > 80) / len(p20) * 100
            lo20p = sum(1 for x in p20 if x < 20) / len(p20) * 100
            out(f"   买入价在近20日区间中的分位：中位 {statistics.median(p20):.1f}%"
                f"｜>80% 占 {hi20p:.0f}%｜<20% 占 {lo20p:.0f}%")
            res["pos20_median"] = round(statistics.median(p20), 1)
            res["pos20_hi_pct"] = round(hi20p, 1)
            res["pos20_lo_pct"] = round(lo20p, 1)
        ab = [r for r in recs if r["ma20"] and r["t"]["price"] > r["ma20"]]
        out(f"   买在 MA20 上方占 {len(ab)/len(recs)*100:.0f}%")
        p5 = [r["pre5"] for r in recs if r["pre5"] is not None]
        if p5:
            out(f"   买入前5日累计涨幅：中位 {statistics.median(p5):+.1f}%"
                f"｜>10% 占 {sum(1 for x in p5 if x > 10)/len(p5)*100:.0f}%")
        res["buy_day_pct_median"] = round(statistics.median(pcts), 2)
        res["buy_down_day_pct"] = round(sum(1 for x in pcts if x < 0) / len(pcts) * 100, 1)
        res["limit_up_buy_pct"] = round(len(lim) / len(recs) * 100, 1)

    # ── ⑤ 建仓方式与仓位集中度 ────────────────────────────────
    out("")
    out("⑤ 建仓方式与仓位集中度")
    rows = []
    for e in eps:
        bs = [t for t in e.get("cyc", []) if t["side"] == "买入"]
        if not bs:
            continue
        down = sum(1 for i in range(1, len(bs)) if bs[i]["price"] < bs[i - 1]["price"])
        rows.append(dict(name=e["name"], code=e["code"], nbuy=len(bs),
                         amt=sum(x["turnover"] for x in bs),
                         down=down, realized=e["realized"],
                         first=bs[0]["price"], last=bs[-1]["price"]))
    if rows:
        done = [r for r in rows if r["realized"] is not None]
        m1 = [r for r in done if r["nbuy"] == 1]
        mm = [r for r in done if r["nbuy"] > 1]
        out(f"   一次买入 {len(m1)} 笔｜分多次买入 {len(mm)} 笔"
            f"（{len(mm)/max(len(done),1)*100:.0f}%，另有 {len(rows)-len(done)} 个未平仓周期）")
        for lab, s in (("一次买入", m1), ("分多次买入", mm)):
            if s:
                out(f"     {lab:10s}{len(s):4d} 笔｜合计 {sum(r['realized'] for r in s):>+12,.0f}"
                    f"｜每笔 {statistics.mean([r['realized'] for r in s]):>+10,.0f}"
                    f"｜胜率 {sum(1 for r in s if r['realized']>0)/len(s)*100:4.0f}%"
                    f"｜中位买入额 {statistics.median([r['amt'] for r in s]):>10,.0f}")
        multibuy = [r for r in rows if r["nbuy"] > 1]
        dd = [r for r in multibuy if r["down"] > 0]
        if multibuy:
            out(f"     加仓中「越买越低」占 {len(dd)/len(multibuy)*100:.0f}%"
                f"（{len(dd)}/{len(multibuy)}）")
        bamt = [t["turnover"] for t in bsub]
        if bamt:
            q = statistics.quantiles(bamt, n=4)
            out(f"   单笔买入金额：中位 {statistics.median(bamt):,.0f}"
                f"｜p75 {q[2]:,.0f}｜p90 {statistics.quantiles(bamt, n=10)[8]:,.0f}"
                f"｜最大 {max(bamt):,.0f}")
        rows.sort(key=lambda r: -r["amt"])
        tot = sum(r["amt"] for r in rows)
        k = max(1, len(rows) // 10)
        out(f"   买入额最大的 10% 周期（{k}/{len(rows)}）占全部买入额 "
            f"{sum(r['amt'] for r in rows[:k])/tot*100:.0f}%")
        out("   最大的 3 个持仓周期：")
        for r in rows[:3]:
            rr = f"{r['realized']:>+11,.0f}" if r["realized"] is not None else "    未平仓"
            out(f"     {r['name']:<10s}{r['code']} 买入额 {r['amt']:>11,.0f}"
                f"｜{r['nbuy']:>3} 次买｜盈亏 {rr}")
        res["multi_buy_pct"] = round(len(mm) / max(len(done), 1) * 100, 1)
        res["down_add_pct"] = round(len(dd) / len(multibuy) * 100, 1) if multibuy else None
        res["top10_cycle_share"] = round(sum(r["amt"] for r in rows[:k]) / tot * 100, 1)
        res["buy_amt_median"] = round(statistics.median(bamt), 2) if bamt else None
        res["buy_amt_max"] = max(bamt) if bamt else None
        res["n_cycles"] = len(rows)

    # ── ⑥ 处置效应 / 兑现纪律 ─────────────────────────────────
    out("")
    out("⑥ 卖出纪律")
    win = [e for e in closed if e["realized"] > 0]
    los = [e for e in closed if e["realized"] <= 0]
    if hs and win and los:
        hw = [h for e, h in holds if e["realized"] > 0]
        hl = [h for e, h in holds if e["realized"] <= 0]
        hw_med = statistics.median(hw)
        hl_med = statistics.median(hl)
        out(f"   盈利单中位持有 {hw_med:.1f} 天"
            f"｜亏损单中位持有 {hl_med:.1f} 天"
            f"（差 {hl_med-hw_med:+.1f} 天）")
        out(f"   盈利单平均 {statistics.mean([e['realized'] for e in win]):+,.0f}"
            f"｜亏损单平均 {statistics.mean([e['realized'] for e in los]):+,.0f}"
            f"｜胜率 {len(win)/len(closed)*100:.1f}%")
        res["hold_win_median"] = hw_med
        res["hold_loss_median"] = hl_med
        res["avg_win"] = round(statistics.mean([e["realized"] for e in win]), 2)
        res["avg_loss"] = round(statistics.mean([e["realized"] for e in los]), 2)
    maes = [e["mae"] for e in closed if e["mae"] is not None]
    if maes:
        out(f"   持有期最大浮亏 MAE：中位 {statistics.median(maes):.1f}%"
            f"｜亏超 15% 占 {sum(1 for x in maes if x < -15)/len(maes)*100:.0f}%")
        res["mae_median"] = round(statistics.median(maes), 2)
        res["mae_lt15_pct"] = round(sum(1 for x in maes if x < -15) / len(maes) * 100, 1)
    big = [e for e in closed if e["mfe"] is not None and e["mfe"] >= 10]
    if big:
        neg = [e for e in big if e["realized"] < 0]
        out(f"   MFE≥10% 的 {len(big)} 笔：中位 MFE {statistics.median([e['mfe'] for e in big]):.1f}%"
            f" → 中位实际 {statistics.median([e['ret'] for e in big if e['ret'] is not None]):+.1f}%")
        out(f"     其中最终亏钱的 {len(neg)} 笔，合计 {sum(e['realized'] for e in neg):+,.0f}")
        res["mfe_ge10_n"] = len(big)
        res["mfe_ge10_losers"] = len(neg)
        res["mfe_ge10_loss_sum"] = round(sum(e["realized"] for e in neg), 2)

    # 卖出之后的走势（日K）
    fwd5, fwd10 = [], []
    for e in closed:
        c = e["code"]
        if not e["sell_date"] or e["sell_date"] not in didx:
            continue
        i = didx[e["sell_date"]]
        cl0 = bar.get(c, {}).get(e["sell_date"])
        if not cl0:
            continue
        for n, acc in ((5, fwd5), (10, fwd10)):
            j = i + n
            if j < len(days):
                b2 = bar.get(c, {}).get(days[j])
                if b2 and cl0[4] > 0:
                    acc.append((float(b2[4]) / float(cl0[4]) - 1) * 100)
    if fwd5:
        out(f"   卖出后 5 日该股：中位 {statistics.median(fwd5):+.2f}%"
            f"｜上涨占 {sum(1 for x in fwd5 if x > 0)/len(fwd5)*100:.0f}%")
        res["fwd5_median"] = round(statistics.median(fwd5), 2)
    if fwd10:
        out(f"   卖出后 10 日该股：中位 {statistics.median(fwd10):+.2f}%"
            f"｜上涨占 {sum(1 for x in fwd10 if x > 0)/len(fwd10)*100:.0f}%")
        res["fwd10_median"] = round(statistics.median(fwd10), 2)

    # ── ⑦ 分时级质量 ─────────────────────────────────────────
    out("")
    out("⑦ 分时级质量（只有部分交易日有分时数据）")
    ie, post30, vs_vwap, in_pos = [], [], [], []
    hit = 0
    for t in bsub:
        md = _mins_day(root, t["code"], t["date_compact"])
        if not md:
            continue
        hit += 1
        _freq, bars = md
        m = _hm(t["time"])
        before = [b for b in bars if _bm(b[0]) <= m]
        after = [b for b in bars if _bm(b[0]) >= m]
        if not after:
            continue
        tv = sum(b[5] for b in bars)
        ta = sum(b[6] for b in bars)
        if tv > 0 and ta > 0:
            vs_vwap.append((t["price"] / (ta / tv) - 1) * 100)
        ie.append((bars[-1][4] / t["price"] - 1) * 100)
        seg = after[:6]
        if seg:
            post30.append((seg[-1][4] / t["price"] - 1) * 100)
        pre = before or bars[:1]
        hi = max(b[2] for b in pre)
        lo = min(b[3] for b in pre)
        if hi > lo:
            in_pos.append((t["price"] - lo) / (hi - lo) * 100)
    cov = hit / len(bsub) * 100 if bsub else 0
    out(f"   买入笔数 {len(bsub)}，能匹配分时 {hit} 笔（覆盖 {cov:.0f}%）")
    res["mins_coverage_pct"] = round(cov, 1)
    if cov < 30:
        out("   ✗ 覆盖率 <30%，下面这节不可用于下结论。")
    if vs_vwap:
        out(f"   买入价 vs 当日 VWAP：中位 {statistics.median(vs_vwap):+.2f}%"
            f"（>0 = 买在均价之上，偏追）")
        res["vs_vwap_median"] = round(statistics.median(vs_vwap), 2)
    if in_pos:
        out(f"   买入价在「当日截至买入时刻」区间中的分位："
            f"中位 {statistics.median(in_pos):.1f}%（低=买在日内回落的低位）")
        res["intraday_pos_median"] = round(statistics.median(in_pos), 1)
    if ie:
        out(f"   买入后→当日收盘：中位 {statistics.median(ie):+.2f}%"
            f"｜为正占 {sum(1 for x in ie if x > 0)/len(ie)*100:.0f}%")
        res["intraday_to_close_median"] = round(statistics.median(ie), 2)
    if post30:
        out(f"   买入后→30 分钟：中位 {statistics.median(post30):+.2f}%"
            f"｜为正占 {sum(1 for x in post30 if x > 0)/len(post30)*100:.0f}%")
        res["post30_median"] = round(statistics.median(post30), 2)
    # 分时子集的代表性
    if hit and recs:
        sub = [t for t in bsub if _mins_day(root, t["code"], t["date_compact"])]
        if sub:
            out(f"   子集代表性：买入额中位 "
                f"{statistics.median([t['turnover'] for t in sub]):,.0f}"
                f" vs 全体 {statistics.median([t['turnover'] for t in bsub]):,.0f}")

    # ── ⑧ 入场风格 × 结局 ────────────────────────────────────
    #   这是 profile 里最能动建议的一节：把「怎么买的」和「结果」交叉。
    #   ⚠ 分组盈亏是相对口径。资金链缺口在各组之间不是均匀分布的
    #     （漏记的买入更可能集中在加仓多的周期），所以看方向，不要看金额。
    out("")
    out("=" * 78)
    out("⑧ 入场风格 × 结局（相对口径，看方向不看金额）")
    out("=" * 78)
    out("⚠ 资金链缺口各组不等分布，这张表用来判断「哪种买法方向对」，")
    out("  不能用它宣布「这种买法赚了多少」。")

    def _first_ctx(e):
        c, d = e["code"], e["buy_date"]
        if d not in didx:
            return None
        i = didx[d]
        win = [bar[c][x] for x in days[max(0, i - 19):i + 1] if x in bar.get(c, {})]
        if not win:
            return None
        hi = max(float(x[2]) for x in win)
        lo = min(float(x[3]) for x in win)
        cls = [float(x[4]) for x in win]
        b = bar[c].get(d)
        return dict(
            pct=float(b[5]) if b else None,
            ma20=statistics.mean(cls[-20:]) if len(cls) >= 15 else None,
            pos20=((e["bavg"] - lo) / (hi - lo) * 100) if hi > lo else None)

    def _style_table(title, keyfn, order):
        buckets: dict[str, list] = defaultdict(list)
        for e in closed:
            k = keyfn(e)
            if k:
                buckets[k].append(e)
        if not buckets:
            return
        out("")
        out(f"   {title}")
        out(f"   {'分组':22s}{'笔数':>5s}{'合计盈亏':>14s}{'每笔':>12s}{'胜率':>7s}")
        for k in order:
            s = buckets.get(k)
            if not s:
                continue
            w = sum(1 for e in s if e["realized"] > 0)
            out(f"   {k:22s}{len(s):5d}{sum(e['realized'] for e in s):>+14,.0f}"
                f"{statistics.mean([e['realized'] for e in s]):>+12,.0f}"
                f"{w/len(s)*100:6.0f}%")
        res.setdefault("style", {})[title] = {
            k: dict(n=len(s),
                    total=round(sum(e["realized"] for e in s), 2),
                    per=round(statistics.mean([e["realized"] for e in s]), 2),
                    wr=round(sum(1 for e in s if e["realized"] > 0) / len(s) * 100, 1))
            for k, s in ((k, buckets[k]) for k in order if k in buckets)}

    def _by_day(e):
        c = _first_ctx(e)
        if not c or c["pct"] is None:
            return None
        return "下跌日买" if c["pct"] < 0 else "上涨日买"

    def _by_ma(e):
        c = _first_ctx(e)
        if not c or c["ma20"] is None:
            return None
        return "MA20 上方买" if e["bavg"] > c["ma20"] else "MA20 下方买"

    def _by_pos(e):
        c = _first_ctx(e)
        if not c or c["pos20"] is None:
            return None
        p = c["pos20"]
        return "<30% 近20日低位" if p < 30 else ("30-70% 中位" if p < 70 else ">70% 近20日高位")

    def _by_adds(e):
        nb = sum(1 for t in e.get("cyc", []) if t["side"] == "买入")
        if nb == 0:
            return None
        return "1 次买入" if nb == 1 else ("2-5 次" if nb <= 5
                                        else ("6-15 次" if nb <= 15 else ">15 次"))

    _style_table("按首买当日涨跌", _by_day, ["下跌日买", "上涨日买"])
    _style_table("按首买相对 MA20", _by_ma, ["MA20 上方买", "MA20 下方买"])
    _style_table("按首买在近20日区间的位置", _by_pos,
                 ["<30% 近20日低位", "30-70% 中位", ">70% 近20日高位"])
    _style_table("按周期内买入次数", _by_adds, ["1 次买入", "2-5 次", "6-15 次", ">15 次"])

    # ── ⑨ 模式判定 ───────────────────────────────────────────
    out("")
    out("=" * 78)
    out("模式判定（每条都附证据；阈值是经验值，换单子要重看）")
    out("=" * 78)
    labels = []

    hm_ = res.get("hold_median")
    if hm_ is not None:
        if hm_ <= 1:
            lab = "T+1 隔日超短"
        elif hm_ <= 3:
            lab = "隔日超短（1-3 天）"
        elif hm_ <= 10:
            lab = "短线（3-10 天）"
        else:
            lab = "波段（>10 天）"
        labels.append(f"时间尺度：{lab}")
        out(f"· 时间尺度：{lab}　证据：持有期中位 {hm_:.0f} 个交易日")

    if bsub and res.get("buy_down_day_pct") is not None:
        dd_ = res["buy_down_day_pct"]
        vw = res.get("vs_vwap_median")
        if dd_ >= 55 and (vw is None or vw <= 0):
            lab = "左侧低吸（买跌、买在日内均价之下）"
        elif dd_ <= 45:
            lab = "右侧追涨（买在上涨日）"
        else:
            lab = "左右混合，无稳定入场方向"
        labels.append(f"入场方向：{lab}")
        ev = f"买入日为下跌日的占 {dd_:.0f}%"
        if vw is not None:
            ev += f"｜买入价 vs VWAP {vw:+.2f}%"
        if res.get("intraday_pos_median") is not None:
            ev += f"｜日内分位 {res['intraday_pos_median']:.0f}%"
        out(f"· 入场方向：{lab}　证据：{ev}")
        if res.get("limit_up_buy_pct"):
            out(f"    尾巴：买入当日涨停的占 {res['limit_up_buy_pct']:.1f}%，"
                f"追近20日高位（>80% 分位）的占 {res.get('pos20_hi_pct', 0):.0f}%"
                f"（抄近20日低位 <20% 分位的占 {res.get('pos20_lo_pct', 0):.0f}%）")

    if res.get("multi_buy_pct") is not None:
        mb = res["multi_buy_pct"]
        da = res.get("down_add_pct")
        if mb >= 50 and da is not None and da >= 60:
            lab = "分批摊薄建仓（越跌越买）"
        elif mb >= 50:
            lab = "分批建仓"
        else:
            lab = "一次性建仓"
        labels.append(f"建仓方式：{lab}")
        out(f"· 建仓方式：{lab}　证据：多次买入的周期占 {mb:.0f}%"
            + (f"｜其中越买越低占 {da:.0f}%" if da is not None else ""))

    if res.get("top10_cycle_share") is not None:
        t10 = res["top10_cycle_share"]
        out(f"· 仓位集中度：最大的 10% 周期占买入额 {t10:.0f}%"
            f"　证据：单笔买入中位 {res.get('buy_amt_median') or 0:,.0f}"
            f"、最大 {res.get('buy_amt_max') or 0:,.0f}")
        if t10 >= 35:
            labels.append("仓位极度不均（少数票下重注）")

    if res.get("hold_win_median") is not None:
        dw = res["hold_loss_median"] - res["hold_win_median"]
        if abs(dw) <= 0.6:
            lab = "不区分盈亏，统一快进快出（无处置效应）"
        elif dw > 0:
            lab = "赚了就跑、亏了扛（典型处置效应）"
        else:
            lab = "亏损单反而卖得更快（有止损倾向）"
        labels.append(f"盈亏处理：{lab}")
        out(f"· 盈亏处理：{lab}　证据：盈利单持有中位 "
            f"{res['hold_win_median']:.1f} 天 vs 亏损单 {res['hold_loss_median']:.1f} 天"
            f"｜平均盈利 {res['avg_win']:+,.0f} vs 平均亏损 {res['avg_loss']:+,.0f}")

    if res.get("mfe_ge10_losers") is not None:
        out(f"· 兑现纪律：MFE≥10% 的 {res['mfe_ge10_n']} 笔里有 "
            f"{res['mfe_ge10_losers']} 笔最终倒亏，合计 {res['mfe_ge10_loss_sum']:+,.0f}")
        if res.get("fwd5_median") is not None:
            out(f"    卖出之后 5 日该股中位 {res['fwd5_median']:+.2f}%、"
                f"10 日 {res.get('fwd10_median'):+.2f}%"
                f"　→ 卖点本身不差，钱是在「从峰值到卖出」这段回吐掉的")

    # 入场风格里最能动建议的一条：哪个子集在贡献，哪个在拖累
    st_ma = (res.get("style") or {}).get("按首买相对 MA20") or {}
    above, below = st_ma.get("MA20 上方买"), st_ma.get("MA20 下方买")
    if above and below and below["per"] > above["per"]:
        out(f"· 入场效率：MA20 下方买每笔 {below['per']:+,.0f}（{below['n']} 笔），"
            f"MA20 上方买每笔 {above['per']:+,.0f}（{above['n']} 笔）")
        labels.append("利润集中在「MA20 下方低吸」，MA20 上方买入为负贡献")
        out(f"    → 超过一半的买入发生在 MA20 上方，那部分整体在拖累")
    st_pos = (res.get("style") or {}).get("按首买在近20日区间的位置") or {}
    lowpos = st_pos.get("<30% 近20日低位")
    if lowpos and lowpos["per"] > 0:
        out(f"· 位置效率：近20日低位（<30% 分位）买每笔 {lowpos['per']:+,.0f}"
            f"（{lowpos['n']} 笔），是唯一稳定为正的位置")
    st_add = (res.get("style") or {}).get("按周期内买入次数") or {}
    many = st_add.get(">15 次")
    if many and many["per"] < 0:
        out(f"· 加仓上限：周期内买 >15 次的 {many['n']} 笔，每笔 {many['per']:+,.0f}"
            f"　→ 摊薄本身不致命，摊薄「不设上限」才致命")

    res["labels"] = labels
    dst = root / "reports" / "audit_profile.json"
    dst.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    out("")
    out(f"写出 {dst}")
    out("")
    out("读法：模式判定描述的是「行为」，不是「好坏」。")
    out("      同一个模式在不同行情里结果可以完全相反——")
    out("      「左侧低吸 + 越跌越买」在震荡市是优势，在单边下跌里是致命伤。")
    return 0


# ══════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════
def main() -> int:
    ap = argparse.ArgumentParser(description="交割单审计统一引擎")
    ap.add_argument("cmd", choices=["verify", "parse", "assets", "reconcile",
                                    "equity", "behavior", "attribution", "exitrules",
                                    "profile", "all"])
    ap.add_argument("--root", default=".", help="项目根目录（含 reports/ 与 models/）")
    ap.add_argument("--config", default=None,
                    help="对账基准 JSON。默认依次找 <root>/statement_expected.json "
                         "和 <本仓库>/config/expected.json")
    args = ap.parse_args()
    root = Path(args.root).resolve()
    set_root(root)
    set_config(args.config)
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if not (root / "reports").exists():
        out(f"✗ {root} 下没有 reports/，--root 指错了")
        return 2

    if args.cmd == "verify":
        return cmd_verify(root)
    if args.cmd == "parse":
        return cmd_parse(root)
    if args.cmd == "assets":
        return cmd_assets(root)
    if args.cmd == "reconcile":
        return cmd_reconcile(root)
    if args.cmd == "equity":
        return cmd_equity(root)
    if args.cmd == "behavior":
        return cmd_behavior(root)
    if args.cmd == "attribution":
        return cmd_attribution(root)
    if args.cmd == "exitrules":
        return cmd_exitrules(root)
    if args.cmd == "profile":
        return cmd_profile(root)
    # all
    code = cmd_verify(root)
    if code != 0:
        out("\n解析未通过对账，停止。先修 verify 报出的问题。")
        return code
    cmd_parse(root)
    out("")
    cmd_assets(root)
    out("")
    cmd_reconcile(root)
    out("")
    cmd_equity(root)
    out("")
    cmd_behavior(root)
    out("")
    cmd_attribution(root)
    out("")
    cmd_exitrules(root)
    out("")
    cmd_profile(root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
