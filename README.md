# trade-statement-audit · 券商交割单审计

把一份券商对账单（PDF）变成三个能回答问题的数字：

1. **账户到底亏了多少**（不是「已实现盈亏」那个数）
2. **亏在哪**（买点即错 / 赚过没走 / 大赚回吐）
3. **这个人是哪种打法**（用日K和分时给交易模式画像）

然后再回答「如果加个止盈/止损能救回多少」，最后渲染成一页可以直接看的 HTML 报告。

![报告预览](examples/demo/report_top.png)

> 上面这张图来自 [`examples/demo/`](examples/demo/)——**全部是脚本生成的合成数据，
> 不是任何人的实盘业绩**。用它演示是因为真实交割单涉及隐私。
> 完整长图见 [examples/demo/report.png](examples/demo/report.png)。

---

## 这个工具和现成脚本的区别

大部分「交割单分析」脚本会在解析出错时安静地出一份看起来很真的报告。
这个项目把**对账当成闸门**：七项数字对不上就拒绝往下走。

三个最容易出错、也最容易被忽略的地方，这里专门处理了：

| 坑 | 常见后果 | 本项目的做法 |
|---|---|---|
| 解析漏行（PDF 换行把代码列挤掉） | 静默少算几笔，**而且费用还能对上**，更像对的 | 断言笔数与金额，并把「两套流水行数不等」当成必须披露的事实 |
| 净投入只算一个口径 | 收益率能差近 10 个百分点 | 两个口径都算、都报，并说明差额来自哪个科目 |
| 按个股加总当一笔交易 | 同一只票多次进出时，早期盈利被后期亏损摊掉，结果可能连正负号都是错的 | 按**持仓周期**切分（持仓归零切一刀） |

---

## 快速开始

**先跑一遍自带样本**，确认环境没问题（不需要任何真实数据）：

```bash
python scripts/stmt_audit.py all --root examples/synthetic
```

应该一路跑完。跑通了再换成你自己的对账单：

```bash
pip install pymupdf          # 或 pdfplumber

# 1. PDF → 坐标重建的文本行
python scripts/pdf_to_rows.py --pdf 对账单.pdf --out reports/stmt_rows.txt

# 2. 填对账基准（打开你自己的对账单汇总页抄七个数）
cp config/expected.example.json config/expected.json
#    然后编辑 config/expected.json

# 3. 对账。不过就别往下做
python scripts/stmt_audit.py verify --root .

# 4. 全跑
python scripts/stmt_audit.py all --root .
```

`verify` 不过时它会告诉你差在哪，而不是继续算。

> ⚠ 配置里的七个数必须**从对账单上读**，不要从脚本输出里抄。
> 抄脚本输出等于自己和自己比，永远全过，也就永远发现不了解析漏行。

---

## 数据准备

| 数据 | 位置 | 必需性 |
|---|---|---|
| 对账单行文本 | `<root>/reports/stmt_rows.txt` | **必需**，由 `pdf_to_rows.py` 生成 |
| 日K | `<root>/models/cache/tushare/daily/bulk_daily_YYYYMMDD.json` | **必需**（归因/持有期/反事实/模式画像都要） |
| 股票基础信息 | `<root>/models/cache/tushare/stock_basic/stock_basic_all.json` | 可选（用于把名称补成代码） |
| 分时 | `<root>/models/cache/tushare/stk_mins/stk_mins_{code}.{EX}_{n}min_{起}_{止}.json` | 可选（只影响模式画像的分时小节） |

日K 与分时的字段格式见 **[docs/data-format.md](docs/data-format.md)**。
数据来源不限 tushare，只要按那个 schema 放文件就行。

---

## 命令

```bash
python scripts/stmt_audit.py verify      # 1. 对账断言，必须第一步
python scripts/stmt_audit.py parse       # 2. 落盘 reports/trades_audit.json
python scripts/stmt_audit.py assets      # 3. 资产信息表 + 表内校验
python scripts/stmt_audit.py reconcile   # 4. 净投入双口径 + 权益曲线 + 资金链闸门
python scripts/stmt_audit.py behavior    # 5. 交易行为
python scripts/stmt_audit.py attribution # 6. 亏损归因
python scripts/stmt_audit.py exitrules   # 7. 止盈止损反事实
python scripts/stmt_audit.py profile     # 8. 交易模式画像（日K + 分时）
python scripts/stmt_audit.py all         # 全跑

python scripts/report_html.py --root .   # 9. 渲染成一页自包含 HTML 报告
```

产出都在 `<root>/reports/audit_*.json`，HTML 报告默认写到 `<root>/reports/report.html`。

`report_html.py` 生成的是**单文件、零外部依赖**的页面（CSS 内联、不发任何网络请求），
可以直接发网页，也可以用浏览器打开截图发帖：

```bash
python scripts/report_html.py --root . --out 报告.html --kind real
```

`--kind` 控制页面顶部的数据来源横幅：`demo` 打上「示例数据 · 非真实业绩」，
`real` 提示「含真实数据，请勿外传」。不传则按路径自动判断。

---

## 四条口径，不先讲清就没法报数字

**① 绝对收益只有一种算法**

```
总盈亏 = 资产总值（对账单「资产信息」页） − 净投入
```

不要用「已实现盈亏」当账户收益。它是相对口径：漏掉未平仓、漏掉资金链断点、
漏掉无法归属的成交。两者可能相差几十万，**甚至差出正负号**。

**② 净投入有两个口径**

```
口径 A = 银行转存 + 银行转取
口径 B = 银行转存 − 转账取预冻结
```

差额来自「转账取预冻结」算不算资金流出。**报数字必须写明用哪个口径。**

**③ 换手率的分母也要报** —— 换个分母能差出十几倍。

**④ 资金链有断点就不能重建权益曲线**

脚本会数「发生额合计」与「后资金额净变化」的差和不连续处个数。有断点时：

- 权益曲线只能用「后资金额」列本身
- **不能**用发生额重算，也不能用发生额解释账户盈亏
- 现金曲线不能算「回撤」——现金归零是满仓，不是亏光

---

## 亏损归因：三类

按持仓周期（不是按个股）切分每笔完整交易，算持有期内的最大浮盈 MFE / 最大浮亏 MAE：

| 类 | 定义 | 含义 |
|---|---|---|
| **A 买点即错** | MFE < 3% | 买进去就没赚过 → 选股/择时问题 |
| **B 赚过没走** | 3% ≤ MFE < 10% | 有浮盈没兑现 → 止盈纪律问题 |
| **C 大赚回吐** | MFE ≥ 10% | 账面两位数浮盈没走，最后倒亏 → 最可惜 |

阈值 3%/10% 是经验值：3% 约等于一次完整买卖成本 + 一个最小可操作利润；
10% 是一根涨停板，散户心理上「已经赚够了」的参照点。换阈值要说明。

---

## 交易模式画像

靠三份数据交叉回答「这个人是怎么下单的」：

| 数据 | 提供什么 | 覆盖 |
|---|---|---|
| 交割单成交时刻 `HHMMSS` | 下单节奏：开盘/尾盘、全天分布 | 100% |
| 日K | 买在什么形态、什么位置；卖完之后怎么走 | 需日K |
| 分时 | 买在当日均价之上还是之下、买完当场涨跌 | 通常不满，脚本先报覆盖率 |

测七个维度（标的池、时间尺度、入场方向、建仓方式、仓位集中度、盈亏处理、兑现纪律），
外加**入场风格 × 结局**的四张交叉表。

**两条读法纪律**：

1. 模式标签描述行为，不评价好坏。「左侧低吸 + 越跌越买」在震荡市是优势，在单边下跌里是致命伤。
2. 交叉表只看方向、不看金额，而且它是**同一样本上的分组，不是样本外验证**。
   用途是找出现在明显无效的动作，不是产出一个可以加仓的策略。

---

## 算不出来的东西

| 指标 | 为什么 |
|---|---|
| 账户逐日权益 | 对账单只给期末一天的资产总值 |
| 账户最大回撤 | 同上。现金曲线回撤 ≠ 账户回撤 |
| 融资负债 | 普通账户对账单不含信用账户明细 |
| 模式归因 | 画像只说「他是这么下单的」，说不出「为什么」 |
| 挂单纪律 | 只有成交，看不到撤单 |

---

## 输出原则

给结论时必须包含：

1. 对账七项是否全过
2. 绝对收益：期末资产总值、净投入（写明口径）、盈亏、收益率
3. 一句话说明「已实现盈亏是相对口径，不等于账户收益」
4. 归因三类的笔数与占比
5. 资金链断点数（如有）及其对结论的限制

**先给结论，再给明细。** 不要把八步输出原样贴出来。

---

## 目录

```
.
├── README.md
├── SKILL.md                      # 作为 agent skill 使用时的入口
├── config/
│   └── expected.example.json     # 对账基准模板（复制成 expected.json 再填）
├── docs/
│   ├── data-format.md            # 三类输入文件的字段格式
│   ├── methodology.md            # 指标定义与口径（最详细的一份）
│   ├── parse-quirks.md           # PDF 解析会踩的坑
│   └── pitfalls.md               # 方法论踩坑记录
├── examples/
│   ├── synthetic/                # 最小样本：3 笔交易，验证安装是否正确
│   └── demo/                     # 演示数据：合成的完整账户，带成品 HTML 报告
└── scripts/
    ├── pdf_to_rows.py            # 对账单 PDF → 坐标重建的文本行
    ├── make_demo_data.py         # 生成合成演示数据（固定种子，可复现）
    ├── report_html.py            # audit_*.json → 自包含 HTML 报告
    └── stmt_audit.py             # 主引擎（8 个阶段）
```

---

## 隐私

这个工具只在本地读你自己的对账单和行情缓存，不联网、不上传。
但请注意：

- `reports/` 下会写出成交流水（含证券代码、数量、价格、时间）；
- `.gitignore` 已默认忽略 `reports/`、`models/` 和 `config/expected.json`；
- **不要把自己账户的 `reports/` 提交到公开仓库**。要贡献样本请先脱敏。

---

## 免责

这是事后统计工具，不是投资建议，也不预测行情。
所有回测（止盈止损反事实）都是「完美执行」下的上限，不是可达收益。

---

## 许可证

**本仓库目前未指定许可证**，因此默认保留全部权利（All rights reserved）：
你可以阅读和参考代码，但严格来说**没有**复制、修改、再分发的授权。

作者目前选择暂不添加许可证。如果你希望在自己的项目里复用这里的代码，
请先开一个 issue 说明用途。需要的话作者可以补上 MIT 或 Apache-2.0。
