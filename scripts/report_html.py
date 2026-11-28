#!/usr/bin/env python3
"""把 audit_*.json 渲染成一页自包含的 HTML 报告。

设计目标：
  · 单文件、零外部依赖（CSS 内联、不请求任何网络资源）——可以直接发网页、
    也可以用浏览器截图发帖；
  · 自带「数据来源」横幅：真实数据 / 示例数据必须一眼可辨，
    避免报告被误当成实盘业绩；
  · 先结论后明细，口径提醒跟数字放在一起，不塞在脚注里。

用法：
    python scripts/stmt_audit.py all --root <root>       # 先生成 audit_*.json
    python scripts/report_html.py --root <root> --out <root>/reports/report.html
    python scripts/report_html.py --root <root> --kind demo     # 标注为示例数据
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

UP = "#c62828"       # A 股习惯：红涨
DOWN = "#1b7f3b"     # 绿跌
INK = "#1b2430"
MUTED = "#6b7784"
LINE = "#e4e8ee"


def esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def money(v, digits=2, sign=False) -> str:
    if v is None:
        return "—"
    f = f"{v:+,.{digits}f}" if sign else f"{v:,.{digits}f}"
    return f


def pct(v, digits=2, sign=True) -> str:
    if v is None:
        return "—"
    return f"{v:+.{digits}f}%" if sign else f"{v:.{digits}f}%"


def tone(v, invert=False) -> str:
    if v is None:
        return ""
    good = v > 0
    if invert:
        good = not good
    return f' style="color:{UP if good else DOWN}"' if v != 0 else f' style="color:{MUTED}"'


def load(root: Path, name: str):
    p = root / "reports" / name
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, OSError):
        return None


# ── 脱敏：给真实数据公开之前用 ────────────────────────────────
#    ⚠ 说清楚这个遮名的强度：「首字 + XX + 末字」只是让人一眼读不出全名，
#      对熟悉市场的人来说基本等于没遮——首末两字往往就够定位了。
#      它主要防的是平台关键词命中，不是防熟人。
#      真正必须遮掉、也真的有效的，是账户号、姓名、券商和**证券代码**——
#      代码是公开映射，留着代码等于没遮名字。
def mask_name(nm: str) -> str:
    nm = str(nm or "")
    if len(nm) >= 4:
        return nm[0] + "XX" + nm[-1]
    if len(nm) == 3:
        return nm[0] + "XX"
    if len(nm) == 2:
        return nm[0] + "X"
    return nm or "—"


def mask_code(c: str) -> str:
    c = str(c or "")
    # 保留前两位（区分沪/深、主板/创业板），后四位打掉
    return (c[:2] + "****") if len(c) >= 4 else "******"


def shift_date(d: str, days: int) -> str:
    if not days or not d:
        return d
    try:
        t = dt.datetime.strptime(str(d), "%Y%m%d") + dt.timedelta(days=days)
        return t.strftime("%Y%m%d")
    except ValueError:
        return d


class View:
    """把「脱敏/平移」集中在一处，避免散落到各个渲染分支里漏掉。"""

    def __init__(self, anon: bool, shift_days: int = 0):
        self.anon = anon
        self.shift = shift_days

    def name(self, nm: str) -> str:
        return mask_name(nm) if self.anon else str(nm or "—")

    def code(self, c: str) -> str:
        return mask_code(c) if self.anon else str(c or "—")

    def date(self, d: str) -> str:
        return shift_date(d, self.shift) if self.shift else str(d or "")


def kpi(label, value, note="", color=None):
    c = f' style="color:{color}"' if color else ""
    return (f'<div class="kpi"><div class="lab">{esc(label)}</div>'
            f'<div class="val"{c}>{value}</div>'
            f'<div class="note">{note}</div></div>')


def bar(share: float, color: str, width: str = "100%") -> str:
    w = max(0.0, min(100.0, share))
    return (f'<div class="track" style="width:{width}">'
            f'<i style="width:{w:.1f}%;background:{color}"></i></div>')


def build(root: Path, kind: str, title: str, view: "View | None" = None) -> str:
    view = view or View(False)
    V = load(root, "audit_verify.json")
    R = load(root, "audit_reconcile.json")
    B = load(root, "audit_behavior.json")
    A = load(root, "audit_attribution.json")
    E = load(root, "audit_exitrules.json")
    P = load(root, "audit_profile.json")
    Q = load(root, "audit_equity.json")

    demo = kind == "demo"
    parts: list[str] = []
    W = parts.append

    # ── 数据来源横幅：必须一眼可辨 ──
    if demo:
        banner = (
            '<div class="banner demo"><b>示例数据 · 非真实业绩</b>'
            '<span>本页所有代码、名称、金额、成交均由 '
            '<code>scripts/make_demo_data.py</code> 用固定随机种子生成，'
            '仅用于演示工具的输出结构。它不是任何人的实盘记录，'
            '也不能用来评价任何策略的收益能力。</span></div>')
    else:
        extra = ""
        if view.anon:
            extra = ("　证券名称已按「首字+XX+末字」遮名，证券代码已打掉后四位。"
                     "注意：这种遮名只防平台关键词命中，<b>不防熟人辨认</b>。")
        if view.shift:
            extra += f"　<b>所有日期已整体平移 {view.shift} 天</b>，仅用于公开讨论。"
        banner = (
            '<div class="banner real"><b>真实账户数据 · 已脱敏</b>'
            f'<span>本页来自一份真实对账单，{extra}</span></div>')

    W(f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)}</title><style>
:root{{--up:{UP};--down:{DOWN};--ink:{INK};--muted:{MUTED};--line:{LINE};
--bg:#f4f6f9;--card:#fff;--accent:#14406e}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:-apple-system,"Segoe UI","Microsoft YaHei","PingFang SC",sans-serif;
background:var(--bg);color:var(--ink);line-height:1.65;font-size:14px;padding:26px 16px 70px}}
.wrap{{max-width:1120px;margin:0 auto}}
header{{background:linear-gradient(120deg,#0f2440,#14406e 55%,#1f5c9e);color:#fff;
border-radius:18px;padding:32px 36px;box-shadow:0 12px 34px rgba(16,44,80,.20)}}
header h1{{font-size:27px;letter-spacing:.5px;font-weight:700}}
header .sub{{opacity:.88;font-size:13px;margin-top:9px}}
.tag{{display:inline-block;background:rgba(255,255,255,.15);
border:1px solid rgba(255,255,255,.3);border-radius:999px;
padding:3px 13px;font-size:12px;margin:12px 8px 0 0}}
.banner{{display:flex;gap:14px;align-items:flex-start;border-radius:12px;
padding:14px 18px;margin:18px 0 0;font-size:13px;line-height:1.6}}
.banner b{{white-space:nowrap}}
.banner.demo{{background:#fff6e5;border:1px solid #f0c36d;color:#7a4d00}}
.banner.real{{background:#fdecec;border:1px solid #f0a9a9;color:#8d1f1f}}
.banner code{{background:rgba(0,0,0,.06);padding:1px 5px;border-radius:4px}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));
gap:14px;margin-top:20px}}
.kpi{{background:var(--card);border:1px solid var(--line);border-radius:14px;
padding:18px 20px;box-shadow:0 5px 16px rgba(24,44,78,.06)}}
.kpi .lab{{font-size:12px;color:var(--muted);letter-spacing:.4px}}
.kpi .val{{font-size:25px;font-weight:700;margin-top:6px;
font-variant-numeric:tabular-nums;word-break:break-all}}
.kpi .note{{font-size:12px;color:var(--muted);margin-top:5px;line-height:1.5}}
h2{{font-size:17px;margin:36px 0 14px;padding-left:12px;border-left:4px solid var(--accent)}}
h2 small{{font-weight:400;color:var(--muted);font-size:12px;margin-left:10px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;
padding:20px 22px;box-shadow:0 4px 14px rgba(24,44,78,.05)}}
.card+.card{{margin-top:16px}}
table{{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}}
th,td{{padding:9px 11px;text-align:right;border-bottom:1px solid var(--line);font-size:13px}}
th{{background:#eff3f8;color:#48586a;font-weight:600;font-size:12px}}
th:first-child,td:first-child{{text-align:left}}
tbody tr:hover{{background:#f7fafe}}
tfoot td{{font-weight:700;background:#f6f8fc;border-top:2px solid var(--line)}}
.warn{{background:#fff9e8;border-left:3px solid #e0a52a;padding:10px 14px;
border-radius:6px;font-size:12.5px;color:#6b4f10;margin-top:14px;line-height:1.6}}
.ok{{color:var(--down);font-weight:700}}
.no{{color:var(--up);font-weight:700}}
.track{{height:10px;background:#e9eef4;border-radius:6px;overflow:hidden;min-width:70px}}
.track>i{{display:block;height:100%;border-radius:6px}}
.attr{{display:grid;gap:12px;margin-top:4px}}
.arow{{display:grid;grid-template-columns:180px 1fr 120px 74px;gap:14px;align-items:center}}
.arow .nm{{font-size:13px}}
.arow .amt{{text-align:right;font-weight:700;font-variant-numeric:tabular-nums}}
.arow .sh{{text-align:right;color:var(--muted);font-size:12px}}
ul.tips{{margin:6px 0 0 20px}}ul.tips li{{margin:8px 0;line-height:1.6}}
.mono{{font-variant-numeric:tabular-nums}}
footer{{margin-top:40px;color:var(--muted);font-size:12px;text-align:center;line-height:1.9;
border-top:1px solid var(--line);padding-top:18px}}
@media(max-width:760px){{.arow{{grid-template-columns:110px 1fr 96px}}
.arow .sh{{display:none}}}}
@media print{{body{{background:#fff;padding:0}}.card,.kpi,header{{box-shadow:none}}
.banner{{break-inside:avoid}}}}
</style></head><body><div class="wrap">""")

    # ── 头部 ──
    inv = R["net_invest_flow"] if R else None
    fe = R["final_equity"] if R else None
    pnl = R["pnl_flow"] if R else None
    ret = R["ret_flow_pct"] if R else None
    period = ""
    if R and R.get("cash_curve"):
        cc = R["cash_curve"]
        period = f"{view.date(cc[0]['d'])} ~ {view.date(cc[-1]['d'])}"
    W(f'<header><h1>{esc(title)}</h1><div class="sub">'
      f'数据区间 {esc(period or "—")}'
      + (f'　·　成交 {B["n_trades"]} 笔、{B["n_stocks"]} 个持仓周期'
         if B else "")
      + '</div>')
    if B:
        W(f'<span class="tag">总成交额 {money(R["total_turnover"]) if R else "—"}</span>')
        W(f'<span class="tag">换手 {R["turnover_times_flow"]:.1f} 倍（÷净投入A）</span>'
          if R else "")
        W(f'<span class="tag">费用 {money(R["total_fees"]) if R else "—"}</span>')
    W('</header>')
    W(banner)

    # ── 核心 KPI ──
    W('<div class="kpis">')
    W(kpi("期末资产总值", money(fe), "来自对账单「资产信息」页，不推算"))
    W(kpi("净投入（口径 A）", money(inv), "银行转存 + 银行转取"))
    W(kpi("总盈亏", money(pnl, sign=True), "资产总值 − 净投入",
          UP if (pnl or 0) > 0 else DOWN))
    W(kpi("收益率", pct(ret), "口径 A 下的账户真实收益率",
          UP if (ret or 0) > 0 else DOWN))
    W('</div>')

    # ── 对账闸门 ──
    if V:
        rows = "".join(
            f'<tr><td>{esc(c["label"])}</td><td>{money(c["got"])}</td>'
            f'<td>{money(c["want"])}</td><td>{money(c["diff"], sign=True)}</td>'
            f'<td class="{"ok" if c["ok"] else "no"}">{"✓" if c["ok"] else "✗ 不符"}</td></tr>'
            for c in V["checks"])
        st = ('<span class="ok">七项全部对上</span>' if V["passed"]
              else f'<span class="no">{V["failed"]} 项不符</span>')
        W(f'<h2>一、对账闸门 <small>不过就不许往下分析</small></h2><div class="card">'
          f'<p style="font-size:13px;color:{MUTED};margin-bottom:12px">'
          f'笔数与金额比「资金流水」，费用比「证券流水」——汇总页本身就是混口径。'
          f'结果：{st}</p><table><thead><tr><th>指标</th><th>解析结果</th>'
          f'<th>对账单口径</th><th>差</th><th>判定</th></tr></thead>'
          f'<tbody>{rows}</tbody></table>')
        if V.get("n_sec_unattributed"):
            W(f'<div class="warn">另有 {V["n_sec_unattributed"]} 笔只在资金流水里出现、'
              f'没有证券代码，无法归属到个股。这类成交必须披露，不能静默丢弃。</div>')
        W('</div>')

    # ── 口径四件事 ──
    if R:
        W('<h2>二、必须先讲清的四条口径</h2><div class="card"><ul class="tips">')
        W(f'<li><b>绝对收益只有一种算法</b>：总盈亏 = 资产总值 '
          f'{money(fe)} − 净投入 {money(inv)} = <b>{money(pnl, sign=True)}</b>。'
          f'不要用「已实现盈亏」当账户收益——那是相对口径。</li>')
        W(f'<li><b>净投入有两个口径</b>：口径 A（流水累加）= {money(R["net_invest_flow"])}，'
          f'口径 B（券商总资产页常用）= {money(R["net_invest_pdf"])}。'
          f'同一个账户，两者对应的收益率能差近 10 个百分点。本页用<b>口径 A</b>。</li>')
        W(f'<li><b>换手率的分母也要报</b>：总成交额 {money(R["total_turnover"])}，'
          f'÷ 净投入 A 是 {R["turnover_times_flow"]:.1f} 倍，'
          f'÷ 净投入 B 是 {R["turnover_times_pdf"]:.1f} 倍。</li>')
        brk = R.get("cash_chain_breaks", 0)
        if brk:
            W(f'<li><b>资金链有 {brk} 处断点</b>（差 {money(R.get("cash_chain_gap"), sign=True)}）：'
              f'不能用发生额重建权益曲线，也不能用发生额解释账户盈亏。'
              f'有断点时，绝对收益只能信「资产总值 − 净投入」。</li>')
        else:
            W('<li><b>资金链闭合</b>：发生额与后资金额净变化一致，'
              '这份数据可以用发生额重建权益曲线。</li>')
        W('</ul></div>')

    # ── 逐日权益 / 收益率的分母 ──
    if Q:
        brk = (R or {}).get("cash_chain_breaks", 0)
        W('<h2>二、逐日权益重建与「收益率分母」</h2><div class="card">')
        W('<table><thead><tr><th>指标</th><th>数值</th><th>说明</th></tr></thead><tbody>'
          f'<tr><td>区间</td><td>{esc(Q["start"])} ~ {esc(Q["end"])}</td>'
          f'<td style="text-align:left;color:{MUTED};font-size:12px">'
          f'{Q["n_days"]} 个交易日，按逐笔成交 + 日K重建</td></tr>'
          f'<tr><td>期初 / 期末权益</td>'
          f'<td>{money(Q["first_equity"])} → <b>{money(Q["final_equity"])}</b></td>'
          f'<td style="text-align:left;color:{MUTED};font-size:12px">期末与资产总值一致</td></tr>'
          f'<tr><td>平均权益</td><td>{money(Q["avg_equity"])}</td>'
          f'<td style="text-align:left;color:{MUTED};font-size:12px">'
          f'资金反复进出时，它比「净投入」更适合当分母</td></tr>'
          f'<tr><td>外部资金净流入</td><td>{money(Q.get("ext_flow_total"))}</td>'
          f'<td style="text-align:left;color:{MUTED};font-size:12px">'
          f'转入 − 转出，即所谓「净投入」</td></tr>'
          '</tbody></table>')
        W('<h3 style="font-size:13px;color:%s;margin:18px 0 8px">三个分母算出来的收益率</h3>' % MUTED)
        W('<table><thead><tr><th>分母</th><th>收益率</th><th>什么时候能用</th></tr></thead><tbody>')
        rows = [
            ("净投入", Q.get("ret_vs_net_invest_pct"),
             "资金一次性投入、期间不进出时可用"),
            ("平均权益", Q.get("ret_vs_avg_equity_pct"),
             "资金分批投入时的粗略口径"),
            ("时间加权 TWR", Q.get("twr_pct"),
             "资金反复进出时的标准口径"),
        ]
        for lab, val, why in rows:
            bad = "（不可信）" if (lab.startswith("时间加权") and brk) else ""
            W(f'<tr><td>{lab}</td><td{tone(val)}><b>{pct(val)}{bad}</b></td>'
              f'<td style="text-align:left;color:{MUTED};font-size:12px">{why}</td></tr>')
        W('</tbody></table>')
        if brk:
            W(f'<div class="warn"><b>⚠ 这份数据的逐日曲线不可信。</b>'
              f'资金链有 {brk} 处断点——流水缺行会让权益在缺行当天假塌陷、次日假暴涨，'
              f'「最大回撤」和「时间加权收益」都会被严重扭曲。'
              f'<b>绝对盈亏仍然可信</b>（它是「资产总值 − 净投入」的恒等式），'
              f'要用逐日曲线得先拿到完整流水。</div>')
        W('</div>')

    # ── 亏损归因 ──
    if A:
        g = A["groups"]
        order = ["A 买点即错（MFE<3%）", "B 赚过没走（3%≤MFE<10%）",
                 "C 大赚回吐（MFE≥10%）"]
        total_loss = sum(v[1] for k, v in g.items() if k in order) or 1
        cols = {"A": "#8a94a6", "B": "#e08b2a", "C": UP}
        rows = []
        for k in order:
            if k not in g:
                continue
            n, amt = g[k]
            share = abs(amt) / abs(total_loss) * 100
            rows.append(
                f'<div class="arow"><div class="nm">{esc(k)}</div>'
                f'{bar(share, cols[k[0]])}'
                f'<div class="amt" style="color:{DOWN}">{money(amt, sign=True)}</div>'
                f'<div class="sh">{n} 笔 · {share:.0f}%</div></div>')
        bc = 0.0
        for k in order[1:]:
            if k in g:
                bc += abs(g[k][1])
        bcsh = bc / abs(total_loss) * 100
        W(f'<h2>三、亏损归因 <small>按持仓周期切分，不是按个股</small></h2>'
          f'<div class="card"><div class="attr">{"".join(rows)}</div>'
          f'<div class="warn"><b>B + C 合计占亏损 {bcsh:.0f}%</b>——'
          f'也就是「赚过没走」：买点未必错，是浮盈没兑现。'
          f'归因是<b>相对口径</b>，用于比较三类亏损的相对大小，'
          f'不等于账户总亏损 {money(pnl, sign=True)}。</div></div>')

    # ── 交易行为 ──
    if B:
        W('<h2>四、交易行为</h2><div class="card"><table><thead><tr>'
          '<th>指标</th><th>数值</th><th>说明</th></tr></thead><tbody>')
        rows = [
            ("完整交易", f'{B["n_closed"]} 笔', f'覆盖 {B["n_stocks"]} 个持仓周期'),
            ("胜率", pct(B["win_rate"], sign=False), "盈利笔数 ÷ 完整交易"),
            ("盈亏比", f'{B["profit_factor"]:.2f}' if B.get("profit_factor") else "—",
             "总盈利 ÷ 总亏损"),
            ("平均盈利 / 平均亏损",
             f'{money(B["profit_total"] / max(B["n_closed"], 1))} / '
             f'−{money(B["loss_total"] / max(B["n_closed"], 1))}',
             "每笔均值"),
            ("持有期中位", f'{B["hold_median"]} 个交易日', "周期首买到末卖的交易日差"),
            ("买入价日内分位",
             pct(B["buy_pos_median"], sign=False) if B.get("buy_pos_median") is not None else "—",
             "在当日振幅中的位置，>70% 说明常在日内高位追"),
        ]
        for a, b, c in rows:
            W(f'<tr><td>{esc(a)}</td><td><b>{b}</b></td>'
              f'<td style="text-align:left;color:{MUTED};font-size:12px">{esc(c)}</td></tr>')
        W('</tbody></table></div>')

    # ── 模式画像 ──
    if P and P.get("labels"):
        W('<h2>五、交易模式画像 <small>日K + 分时交叉，标签紧挨证据</small></h2>'
          '<div class="card"><ul class="tips">')
        for lab in P["labels"]:
            W(f'<li>{esc(lab)}</li>')
        ev = []
        if P.get("buy_down_day_pct") is not None:
            ev.append(f'买入日为下跌日的占 {P["buy_down_day_pct"]:.0f}%')
        if P.get("hold_median") is not None:
            ev.append(f'持有期中位 {P["hold_median"]} 个交易日')
        if P.get("multi_buy_pct") is not None:
            ev.append(f'多次买入的周期占 {P["multi_buy_pct"]:.0f}%')
        if P.get("down_add_pct") is not None:
            ev.append(f'其中越买越低占 {P["down_add_pct"]:.0f}%')
        if P.get("mins_coverage_pct") is not None:
            ev.append(f'分时覆盖率 {P["mins_coverage_pct"]:.0f}%')
        W(f'</ul><div class="warn">证据：{esc("；".join(ev))}。'
          f'模式标签描述的是<b>行为</b>，不是好坏——同一个模式在不同行情里结果可以完全相反。</div>')
        W('</div>')

    # ── 入场风格 × 结局 ──
    if P and P.get("style"):
        W('<h2>六、入场风格 × 结局 <small>最能动建议的一节</small></h2><div class="card">')
        for name, buckets in P["style"].items():
            W(f'<h3 style="font-size:13px;color:{MUTED};margin:16px 0 8px">{esc(name)}</h3>')
            W('<table><thead><tr><th>分组</th><th>笔数</th><th>合计盈亏</th>'
              '<th>每笔</th><th>胜率</th></tr></thead><tbody>')
            for k, v in buckets.items():
                W(f'<tr><td>{esc(k)}</td><td>{v["n"]}</td>'
                  f'<td{tone(v["total"])}>{money(v["total"], sign=True)}</td>'
                  f'<td{tone(v["per"])}>{money(v["per"], sign=True)}</td>'
                  f'<td>{v["wr"]:.0f}%</td></tr>')
            W('</tbody></table>')
        W('<div class="warn">这张表<b>只看方向，不看金额</b>：分组金额之间不可比'
          '（资金链缺口在各组分布不均）。而且它是<b>同一样本上的分组，'
          '不是样本外验证</b>——用途是找出现在明显无效的动作，'
          '不是产出一个可以加仓的策略。</div></div>')

    # ── 主要盈亏标的（按标的汇总，不是按周期） ──
    if B and B.get("per_stock"):
        agg: dict = {}
        for r in B["per_stock"]:
            if r.get("realized") is None:
                continue
            a = agg.setdefault(r["code"], dict(name=r["name"], code=r["code"],
                                               n=0, pnl=0.0, holds=[]))
            a["n"] += 1
            a["pnl"] += r["realized"]
            if r.get("hold") is not None:
                a["holds"].append(r["hold"])
        rows = sorted(agg.values(), key=lambda x: x["pnl"])
        if rows:
            losers = rows[:6]
            winners = [r for r in reversed(rows) if r["pnl"] > 0][:4]
            tl = sum(abs(r["pnl"]) for r in rows if r["pnl"] < 0) or 1

            def tr(r):
                sh = abs(r["pnl"]) / tl * 100 if r["pnl"] < 0 else 0
                return (f'<tr><td>{esc(view.name(r["name"]))} '
                        f'<span style="color:{MUTED};font-size:12px">{esc(view.code(r["code"]))}</span></td>'
                        f'<td>{r["n"]}</td>'
                        f'<td{tone(r["pnl"])}><b>{money(r["pnl"], sign=True)}</b></td>'
                        f'<td style="text-align:right;color:{MUTED};font-size:12px">'
                        f'{"占亏损 " + format(sh, ".0f") + "%" if r["pnl"] < 0 else ""}</td></tr>')

            top3 = sum(r["pnl"] for r in losers[:3])
            W(f'<h2>七、主要盈亏标的 <small>按标的汇总；一个标的可能有多个持仓周期</small></h2>'
              f'<div class="card"><h3 style="font-size:13px;color:{MUTED};margin:0 0 8px">'
              f'亏损最大的 {len(losers)} 只</h3>'
              f'<table><thead><tr><th>标的</th><th>周期数</th><th>已实现盈亏</th>'
              f'<th>占亏损</th></tr></thead><tbody>{"".join(tr(r) for r in losers)}</tbody></table>')
            if winners:
                W(f'<h3 style="font-size:13px;color:{MUTED};margin:18px 0 8px">'
                  f'盈利最大的 {len(winners)} 只</h3>'
                  f'<table><thead><tr><th>标的</th><th>周期数</th><th>已实现盈亏</th>'
                  f'<th></th></tr></thead><tbody>{"".join(tr(r) for r in winners)}</tbody></table>')
            W(f'<div class="warn">亏损最大的 3 只合计 {money(top3, sign=True)}，'
              f'占全部亏损的 {abs(top3) / tl * 100:.0f}%。'
              f'<b>注意这是按标的汇总的「相对口径」</b>——同一只票的早期盈利会被后期亏损摊平，'
              f'所以它能说明「钱集中在哪里」，不能说明「这一笔做得怎么样」。'
              f'后者要看按持仓周期切分的归因。</div></div>')

    # ── 反事实 ──
    if E:
        base = E["baseline"]
        W('<h2>八、止盈止损反事实</h2><div class="card">'
          '<table><thead><tr><th>规则</th><th>总盈亏</th><th>较实际</th>'
          '<th>胜率</th><th>均持有</th></tr></thead><tbody>')
        for k, v in E["rules"].items():
            d = v["delta"]
            hi = ' style="background:#eef7f0"' if d and d > 0 else ""
            W(f'<tr{hi}><td>{esc(k)}</td>'
              f'<td>{money(v["total"], sign=True)}</td>'
              f'<td{tone(d)}><b>{money(d, sign=True)}</b></td>'
              f'<td>{v["wr"]:.0f}%</td><td>{v["hold"]:.1f} 天</td></tr>')
        W(f'</tbody><tfoot><tr><td>实际（基准）</td>'
          f'<td>{money(base, sign=True)}</td><td>—</td><td colspan="2"></td></tr>'
          f'</tfoot></table>')
        W('<div class="warn">只读「较实际」这一列。<b>delta 为正不等于能拿到</b>——'
          '它是「完美执行」下的上限，回测假设价格一到就成交，实际执行时人会犹豫。'
          '<b>固定止盈常常数字最漂亮但最不能采纳</b>：它会砍掉所有涨超阈值之后的涨幅，'
          '而那部分往往正是账户唯一的利润来源。</div></div>')

    # ── 脚注 ──
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    W(f'<footer>由 <b>trade-statement-audit</b> 生成于 {now}<br>'
      f'github.com/xingxingstars123/trade-statement-audit<br>'
      f'本报告是事后统计，不构成投资建议，也不预测行情。'
      f'{"本页为<b>合成示例数据</b>，非任何人的实盘记录。" if demo else "本页含真实账户数据，请勿外传。"}'
      f'</footer></div></body></html>')
    return "".join(parts)


def main() -> int:
    ap = argparse.ArgumentParser(description="audit_*.json → 自包含 HTML 报告")
    ap.add_argument("--root", default=".")
    ap.add_argument("--out", default=None)
    ap.add_argument("--kind", choices=["demo", "real"], default=None,
                    help="数据来源声明。默认按路径含 examples/ 自动判断")
    ap.add_argument("--title", default="交割单审计报告")
    ap.add_argument("--anonymize", action="store_true",
                    help="脱敏：证券名称按「首字+XX+末字」遮名、代码打掉后四位")
    ap.add_argument("--shift-days", type=int, default=0,
                    help="把显示的日期整体平移 N 天（会在页面上声明）")
    a = ap.parse_args()
    root = Path(a.root).resolve()
    kind = a.kind or ("demo" if "examples" in root.parts else "real")
    out = Path(a.out) if a.out else root / "reports" / "report.html"
    if not (root / "reports").exists():
        print(f"✗ {root}/reports 不存在，先跑 stmt_audit.py all --root {root}")
        return 2
    view = View(a.anonymize, a.shift_days)
    html = build(root, kind, a.title, view)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    print(f"写出 {out}（{len(html):,} 字节，自包含单文件）")
    print(f"数据来源声明：{'示例数据（非真实业绩）' if kind == 'demo' else '真实账户数据'}"
          + ("　·　已脱敏" if view.anon else "")
          + (f"　·　日期平移 {view.shift} 天" if view.shift else ""))
    for bad in ("http://", "https://cdn", "src=\"http", "<script"):
        if bad in html:
            print(f"  ⚠ 报告里出现外部引用：{bad}（应为自包含）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
