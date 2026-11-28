#!/usr/bin/env python3
"""生成一份**完全合成**的对账单数据集，用于演示与回归测试。

⚠ 这里生成的一切都是假的：代码、名称、金额、成交全部由固定随机种子编出来。
   它的用途只有一个——让工具有一个内容足够丰富、可以公开演示的输入，
   因为真实交割单涉及隐私，而三笔交易的样本又演示不出任何东西。

生成结果（写入 --out 指定的目录）：
    reports/stmt_rows.txt                 对账单行文本（资金流水 + 证券流水 + 资产信息）
    statement_expected.json               与上面完全对应的对账基准
    models/cache/tushare/daily/bulk_daily_*.json   全交易日日K（含建仓前的均线预热期）

刻意植入的行为缺陷（用来让审计报告有东西可讲）：
    · 只买在下跌日（左侧低吸），越跌越加仓
    · 持有期极短，隔日为主
    · 赚钱就跑、亏钱就等（处置效应）
    · 一部分仓位账面赚过两位数又跌回去（回吐）

用法：
    python scripts/make_demo_data.py --out examples/demo
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# ── 合成的“标的名”。主板代码段，名称明显是占位符，不会被误当成真实公司 ──
NAME_PREFIX = ["示例", "样本", "演示", "虚拟", "模拟"]
NAME_SUFFIX = ["科技", "实业", "材料", "重工", "电子", "能源", "医药", "环保", "装备", "物流"]

TRANSFER_LOTS = [80_000, 60_000, 60_000, 50_000, 50_000]   # 期初分笔转入


def trading_days(n: int, warmup: int) -> list[str]:
    """生成 n+warmup 个连续工作日（简化处理，不跳过真实节假日）。"""
    import datetime as dt

    days = []
    d = dt.date(2026, 3, 2)          # 周一
    while len(days) < n + warmup:
        if d.weekday() < 5:
            days.append(d.strftime("%Y%m%d"))
        d += dt.timedelta(days=1)
    return days


def gen_prices(rng: random.Random, days: list[str], codes: list[str]) -> dict:
    """每只票一条随机游走价格路径 = 市场因子 + 个股特质 + 冲高回落脉冲。

    ⚠ 市场因子里是**轻微下行**的（mu_mkt < 0）。
       这不是为了好看，恰恰相反：这份样本要演示的是「下跌行情里抄底会怎样」，
       所以行情本身得是逆风的，否则「左侧低吸」看起来总是对的。
    """
    # ── 市场因子：全市场共同的日收益 ──
    #    刻意设为下行：这份样本演示的正是「逆风行情里左侧低吸 + 越跌越买会怎样」。
    #    如果不把行情设成下行，抄底看起来总是对的，演示也就没有意义了。
    mu_mkt, sigma_mkt = -0.0032, 0.011
    market = [rng.gauss(mu_mkt, sigma_mkt) for _ in days]

    out: dict[str, dict[str, dict]] = {}
    for code in codes:
        p = rng.uniform(6.0, 45.0)
        beta = rng.uniform(0.75, 1.35)
        mu = rng.choice([0.0025, 0.0010, 0.0, -0.0012])
        sigma = rng.uniform(0.018, 0.032)
        # 一半的票在路径中段换一次趋势，制造冲高回落
        flip_at = rng.randrange(len(days) // 3, max(len(days) // 3 + 1, len(days) * 2 // 3))
        mu2 = mu - rng.uniform(0.004, 0.010) if rng.random() < 0.6 else mu
        # 注入口「冲高→回落」脉冲：少数票在随机位置连续两根大阳后接大阴，
        # 这是「大赚回吐」类样本的来源（MFE 上两位数、最终却是亏的）
        spikes: dict[int, list[float]] = {}
        for _ in range(rng.randrange(0, 3)):
            s = rng.randrange(len(days) // 3, len(days) - 2)
            spikes[s] = [rng.uniform(0.06, 0.098), rng.uniform(0.05, 0.098),
                         -rng.uniform(0.05, 0.095)]
        bars = {}
        prev = p
        for i, d in enumerate(days):
            if i in spikes:
                step = spikes[i]
            else:
                m = mu if i < flip_at else mu2
                step = [beta * market[i] + rng.gauss(m, sigma)]
            r = max(-0.098, min(0.098, step[0] if step else 0.0))
            cl = round(max(1.0, prev * (1 + r)), 2)
            gap = rng.gauss(0, 0.008)
            op = round(max(1.0, prev * (1 + gap)), 2)
            # 脉冲日把振幅放大，让 high 真正摸到两位数浮盈
            extra = 0.03 if i in spikes else 0.0
            hi = round(max(op, cl) * (1 + rng.uniform(0.001, 0.018) + extra), 2)
            lo = round(min(op, cl) * (1 - rng.uniform(0.001, 0.018)), 2)
            lo = max(0.5, min(lo, op, cl))
            hi = max(hi, op, cl)
            bars[d] = dict(open=op, high=hi, low=lo, close=cl,
                           pre_close=round(prev, 2),
                           pct_chg=round((cl / prev - 1) * 100, 4),
                           vol=round(rng.uniform(2e6, 6e7), 1),
                           amount=round(rng.uniform(2e7, 9e8), 2))
            if i in spikes and len(spikes[i]) > 1:
                # 把脉冲剩余的步推进队列：改写后续两天的收益
                nxt = spikes[i][1:]
                if nxt:
                    spikes[i + 1] = nxt
            prev = cl
        out[code] = bars
    return out


def fees_of(turnover: float, side: str) -> float:
    comm = max(5.0, turnover * 0.00025)
    stamp = turnover * 0.0005 if side == "卖出" else 0.0
    transfer = turnover * 0.00001
    return round(comm + stamp + transfer, 2)


def build(rng: random.Random, out: Path, n_days: int = 30, warmup: int = 25,
          n_stocks: int = 26) -> None:
    days = trading_days(n_days, warmup)
    trade_days = days[warmup:]
    codes = []
    for i in range(n_stocks):
        # 必须是 6 位代码：交割单解析靠 ^\d{6}$ 认代码列，4 位数会被整行丢掉
        if i % 2 == 0:
            codes.append(f"6{i // 2 + 10:05d}")      # 600010, 600011, ...
        else:
            codes.append(f"0{i // 2 + 10:05d}")      # 000010, 000011, ...
    names = {}
    for i, c in enumerate(codes):
        names[c] = NAME_PREFIX[i % len(NAME_PREFIX)] + NAME_SUFFIX[i % len(NAME_SUFFIX)]

    px = gen_prices(rng, days, codes)

    cash_rows: list[dict] = []
    sec_rows: list[dict] = []
    cash = 0.0
    seq = 1_000_000
    held: dict[str, dict] = {}          # code -> {qty, cost, target_day}
    last_close: dict[str, float] = {}

    def hm(rng: random.Random, kind: str) -> str:
        if kind == "买":
            m = rng.choice([9 * 60 + rng.randrange(31, 59),
                            10 * 60 + rng.randrange(0, 59),
                            11 * 60 + rng.randrange(0, 25),
                            13 * 60 + rng.randrange(30, 59),
                            14 * 60 + rng.randrange(0, 55)])
        else:
            m = rng.choice([9 * 60 + rng.randrange(31, 59),
                            9 * 60 + 60 + rng.randrange(0, 30),
                            10 * 60 + rng.randrange(30, 59),
                            14 * 60 + rng.randrange(0, 57)])
        return f"{m // 60:02d}{m % 60:02d}{rng.randrange(0, 60):02d}"

    def add_cash(d: str, t: str, flag: str, amt: float) -> None:
        nonlocal cash, seq
        seq += 1
        cash = round(cash + amt, 2)
        cash_rows.append(dict(date=d, time=t, seq=seq, flag=flag,
                              amt=round(amt, 2), bal=cash))

    def add_sec(d: str, t: str, code: str, side: str, qty: int, price: float,
                turnover: float, fee: float) -> None:
        nonlocal seq
        seq += 1
        settle = round(turnover + fee, 2) if side == "买入" else round(turnover - fee, 2)
        signed = -settle if side == "买入" else settle
        sec_rows.append(dict(date=d, time=t, seq=seq, code=code, name=names[code],
                             side=f"证券{side}", qty=qty, price=price,
                             turnover=turnover, fee=fee, settle=signed))

    # 期初转入
    for i, lot in enumerate(TRANSFER_LOTS):
        add_cash(trade_days[0], f"0930{i:02d}", "银行转存", float(lot))

    episodes: list[dict] = []

    for di, d in enumerate(trade_days):
        for c in codes:
            last_close[c] = px[c][d]["close"]

        # ── 卖出 ──
        for c in list(held.keys()):
            h = held[c]
            b = px[c][d]
            done = di >= h["target_day"]
            gap_up = b["open"] > b["pre_close"] * 1.03 and di > h["buy_day"]
            # 刻意的处置效应：到日子了如果是亏的，就"再等等"（拖成更大的亏）；
            # 但追涨单不享受这个"宽容"，次日就走
            if done and not gap_up and not h.get("chase"):
                losing = b["close"] < h["avg"]
                if losing and (di - h["buy_day"]) < 14 and rng.random() < 0.55:
                    h["target_day"] = di + rng.choice([2, 3, 5])
                    done = False
            if not (done or gap_up):
                continue
            qty = h["qty"]
            hi, lo, cl = b["high"], b["low"], b["close"]
            if cl >= h["avg"]:
                price = round(min(hi, max(cl, (cl + hi) / 2 + rng.uniform(0, 0.01))), 2)
            else:
                price = round(max(lo, min(cl, (cl + lo) / 2 - rng.uniform(0, 0.01))), 2)
            price = round(min(max(price, lo), hi), 2)
            turnover = round(price * qty, 2)
            if turnover > cash * 50:
                pass
            fee = fees_of(turnover, "卖出")
            add_sec(d, hm(rng, "卖"), c, "卖出", qty, price, turnover, fee)
            add_cash(d, sec_rows[-1]["time"], "证券卖出", round(turnover - fee, 2))
            episodes.append(dict(code=c, buy_day=h["buy_day"], sell_day=di,
                                 avg=h["avg"], sold=price, n_buy=h["n_buy"]))
            del held[c]

        # ── 买入（刻意的缺陷：主仓只挑跌得多的票；已有持仓的票越跌越加；
        #          另外留一小部分追涨单，用来生成「买点即错」类样本） ──
        cands = []
        for c in codes:
            b = px[c][d]
            if c in held:
                continue
            if any(e["code"] == c and di - e["sell_day"] <= 3 for e in episodes):
                continue
            cands.append((b["pct_chg"], c))
        cands.sort()                                     # 跌得最多排前面
        dip_picks = [c for pct, c in cands[:2] if pct < -0.4]
        picks: list[tuple[str, bool]] = [(c, False) for c in dip_picks]

        def above_ma20(c: str) -> bool:
            hist = days[:warmup + di]
            if len(hist) < 20:
                return False
            ma = sum(px[c][x]["close"] for x in hist[-20:]) / 20
            return px[c][d]["close"] > ma

        if rng.random() < 0.32:
            chasers = [(pct, c) for pct, c in cands if pct > 1.5]
            chasers.sort(key=lambda x: -x[0])
            if chasers:
                pool = [c for pct, c in chasers if above_ma20(c)] or [c for _p, c in chasers]
                picks = picks[:1] + [(rng.choice(pool), True)]

        if held:
            # 已有仓位里今天又跌的，加一笔
            adds = [c for c in list(held) if px[c][d]["pct_chg"] < -0.5]
            if adds and rng.random() < 0.75:
                picks = picks[:1] + [(rng.choice(adds), False)]

        for c, is_chase in picks:
            b = px[c][d]
            lo, hi, cl = b["low"], b["high"], b["close"]
            if hi <= lo:
                continue
            # 追涨单刻意买在当日振幅的高位（这是「买完就没赚过」的成因）；
            # 低吸单买在下半区
            frac = rng.uniform(0.82, 1.0) if is_chase else rng.uniform(0.0, 0.45)
            price = round(min(max(lo + (hi - lo) * frac, lo), hi), 2)
            if price <= 0:
                continue
            budget = rng.uniform(12_000, 38_000)
            if cash < budget * 1.05:
                continue
            qty = int(budget / price / 100) * 100
            if qty < 100:
                continue
            turnover = round(price * qty, 2)
            fee = fees_of(turnover, "买入")
            if turnover + fee > cash:
                continue
            add_sec(d, hm(rng, "买"), c, "买入", qty, price, turnover, fee)
            add_cash(d, sec_rows[-1]["time"], "证券买入", -round(turnover + fee, 2))
            if c in held:
                h = held[c]
                tot_q = h["qty"] + qty
                h["avg"] = round((h["avg"] * h["qty"] + turnover + fee) / tot_q, 4)
                h["qty"] = tot_q
                h["n_buy"] += 1
            else:
                # 缺陷：赚了就跑（目标日短），亏了就等（目标日长）；
                # 追涨单则次日不涨就走（死得很快）
                tgt = 1 if is_chase else rng.choices([1, 2, 3, 5, 8],
                                                     weights=[45, 22, 18, 10, 5])[0]
                held[c] = dict(qty=qty, avg=round((turnover + fee) / qty, 4),
                               buy_day=di, target_day=di + tgt, n_buy=1,
                               chase=is_chase)

    # ── 期末资产信息 ──
    hold_rows = []
    mv_total = 0.0
    for c, h in held.items():
        cl = last_close[c]
        mv = round(cl * h["qty"], 2)
        mv_total += mv
        hold_rows.append((c, names[c], h["qty"], mv, cl, round(h["avg"], 4)))
    total_asset = round(cash + mv_total, 2)

    # ── 落盘 ──
    rep = out / "reports"
    rep.mkdir(parents=True, exist_ok=True)
    lines = ["===== PAGE 1 ====="]
    lines.append("业务日期 | 货币名称 | 冻结资金 | 资金余额 | 资产总值 | 在途金额")
    lines.append(f"{trade_days[-1][:4]}-{trade_days[-1][4:6]}-{trade_days[-1][6:]} | 人民币 "
                 f"| 0.00 | {cash:.2f} | {total_asset:.2f} | 0.00")
    if hold_rows:
        lines.append("业务日期 | 证券代码 | 证券名称 | 当前数量 | 市值 | 收盘价 | 买入均价 | 币种")
        for c, nm, q, mv, cl, avg in hold_rows:
            dd = trade_days[-1]
            lines.append(f"{dd[:4]}-{dd[4:6]}-{dd[6:]} | {c} | {nm} | {q}.0000 | {mv:.2f} "
                         f"| {cl:.2f} | {avg:.4f} | 人民币")
    lines.append("业务日期 | 发生时间 | 流水序号 | 资金账号 | 交易类型 | 货币名称 "
                 "| 业务标志 | 发生金额 | 后资金额 | 备注")
    for r in cash_rows:
        dd = r["date"]
        lines.append(f"{dd[:4]}-{dd[4:6]}-{dd[6:]} | {r['time']} | {r['seq']} | DEMO0001 "
                     f"| 资金 | 人民币 | {r['flag']} | {r['amt']:.2f} | {r['bal']:.2f} | ")
    lines.append("业务日期 | 发生时间 | 流水序号 | 资金账号 | 证券代码 | 证券名称 | 业务标志 "
                 "| 成交数量 | 成交价格 | 成交金额 | 净佣金 | 印花税 | 过户费 | 证管费 | 经手费 "
                 "| 其他费 | 证券交易费用 | 清算金额 | 后资金额 | 后证券额")
    for r in sec_rows:
        dd = r["date"]
        lines.append(
            f"{dd[:4]}-{dd[4:6]}-{dd[6:]} | {r['time']} | {r['seq']} | DEMO0001 | {r['code']} "
            f"| {r['name']} | {r['side']} | {r['qty']}.0000 | {r['price']:.4f} "
            f"| {r['turnover']:.4f} | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 "
            f"| {r['fee']:.2f} | {r['settle']:.2f} | 0.00 | 0.0000")
    (rep / "stmt_rows.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    buys = [r for r in cash_rows if r["flag"] == "证券买入"]
    sells = [r for r in cash_rows if r["flag"] == "证券卖出"]
    exp = dict(source=dict(
        n_total=len(buys) + len(sells), n_buy=len(buys), n_sell=len(sells),
        buy_turnover=round(sum(abs(r["amt"]) for r in buys), 2),
        sell_turnover=round(sum(abs(r["amt"]) for r in sells), 2),
        fees=round(sum(r["fee"] for r in sec_rows), 2),
        n_sec=len(sec_rows)))
    (out / "statement_expected.json").write_text(
        json.dumps(dict(_说明="由 scripts/make_demo_data.py 生成的合成数据，非真实业绩",
                        **exp), ensure_ascii=False, indent=1), encoding="utf-8")

    ddir = out / "models" / "cache" / "tushare" / "daily"
    ddir.mkdir(parents=True, exist_ok=True)
    for d in days:
        rows = []
        for c in codes:
            b = px[c][d]
            rows.append(dict(ts_code=(c + ".SH" if c.startswith("6") else c + ".SZ"),
                             trade_date=d, open=b["open"], high=b["high"], low=b["low"],
                             close=b["close"], pre_close=b["pre_close"],
                             change=round(b["close"] - b["pre_close"], 4),
                             pct_chg=b["pct_chg"], vol=b["vol"], amount=b["amount"]))
        (ddir / f"bulk_daily_{d}.json").write_text(
            json.dumps(rows, ensure_ascii=False), encoding="utf-8")

    invested = sum(TRANSFER_LOTS)
    print(f"标的 {len(codes)} 只｜交易日 {len(trade_days)} 天（另有 {warmup} 天预热）")
    print(f"成交 {len(sec_rows)} 笔（买 {len(buys)} / 卖 {len(sells)}）"
          f"｜完整交易 {len(episodes)} 个周期")
    print(f"投入 {invested:,}｜期末资产 {total_asset:,.2f}"
          f"｜盈亏 {total_asset - invested:+,.2f}"
          f"（{(total_asset - invested) / invested * 100:+.2f}%）")
    print(f"写出 {out}")


def main() -> int:
    ap = argparse.ArgumentParser(description="生成合成的演示数据集")
    ap.add_argument("--out", default="examples/demo")
    # 这个种子产出的情形最典型：B+C 占亏损 98%、加仓周期每笔 −2,341（一次买入只 −111）、
    # 盈利单持 2 天 vs 亏损单 3.5 天。换种子会变，但结构类似。
    ap.add_argument("--seed", type=int, default=2026)
    ap.add_argument("--days", type=int, default=45)
    ap.add_argument("--stocks", type=int, default=30)
    a = ap.parse_args()
    build(random.Random(a.seed), Path(a.out), n_days=a.days, n_stocks=a.stocks)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
