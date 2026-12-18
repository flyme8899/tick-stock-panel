"""做 T 成本敏感性 5c · 名义口径与档位换算（批次 20261025gcost5c）。

**仅供研究，不构成投资建议；执行须人工确认。**

## 这一层为什么存在

5b（批次 20261025gcost）已经把**契约**钉死：`constants.COST_BP_TIERS` 是唯一白名单，
`complete_round` 按档位校验金额。但闸门**故意不做**「费率 × 名义金额 → 金额」的换算 ——
因为名义取哪个价（成交价 / 均价 / 收盘价 / VWAP）、手续费最低 5 元、印花税卖出单边，
这些口径一旦写进闸门，就变成「闸门顺手替研究选了口径」，而研究结果的好坏会被记在
闸门的账上。

所以换算落在**这一层**（离线跑表侧），闸门只管「档位合法 + 金额不矛盾」。

## 名义口径：唯一一个式子

```text
notional      = ((leg1_price + leg2_price) / 2.0) * qty
cost_amount   = (cost_rate_pct / 100.0) * notional
```

- **两腿成交价的算术平均 × qty**。与 `complete_round` 里的净价差
  `(卖出腿价 - 买入腿价) * qty` **同一个「价 × 量」量纲**，所以扣掉的成本与赚到的
  价差可以直接相减，不需要任何折算。
- **不用**收盘价 / VWAP / 当日均价另起一套。两套名义并行是这一层最危险的失败模式：
  两个数都"有道理"，所以谁也不会去查，最后报告里的成本数字取决于哪段代码先跑。
  本模块只提供 `notional_avg_legs` 这一个实现，并有测例把它钉成唯一入口。

## 档位网格：与白名单逐档对齐，不新增档位

| `cost_bp_tier` | `cost_rate_pct` | 语义 |
|---|---|---|
| `0bp` | 0 | 显式零成本 |
| `5bp` | 0.05 | 5 bp |
| `10bp` | 0.10 | 10 bp（散户假设下沿） |
| `15bp` | 0.15 | 15 bp（散户假设上沿） |
| `20bp` | 0.20 | 20 bp |

**跑表行不用 `design_pending`。** 它是占位（"没按费率扣过成本"），不是一档成本；
把它放进敏感性表会让表里出现一个"没有费率"的行，而那一行的数字与 `0bp` 未必相同
（`0bp` 是"测过、确实是零"，`design_pending` 是"没测"）。`design_pending` 仍保留为
**对照路径**（旧 `_settle` 的 pending + 0），用来回归验证 5b 契约没被这一拍改坏。

## 散户 0.1%–0.15% 是**假设**，不是事实

`10bp` / `15bp` 标成「散户假设下沿/上沿」，指的是**双边合计**成本落在 0.10%–0.15%
这个常见区间。这是**假设口径**，不是唯一真实成本：

- 各家券商佣金不同（万 1.5 到千 3 都有，且有最低 5 元）；
- 印花税只在卖出单边收（当前 0.05%），本身就占了 5 bp；
- 滑点与冲击成本随标的流动性、下单方式变化，常常比显性费率更大；
- 因此精确的**拆分费率表**（佣金/印花税/滑点各占多少）仍标注 `design_pending`（G1），
  本拍**没有**假装测过它。

读这张表时正确的理解是："如果双边成本是 X，期望值会变成多少" —— 是一条**敏感性
曲线**，不是"真实成本是 X"的断言。

## 本层不做的事

- 不改 `constants.COST_BP_TIERS` 成员，不改 `complete_round` 的金额语义（5b 已钉死）。
- 不绕过 `complete_round` 扣成本。本模块只**算**金额，登记一律由调用方走闸门。
- 不宣称成本已经验证或「信号可做」。跑表能回答的是"成本假设变化时期望值怎么走"，
  回答不了"这个策略该不该上"。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Final

from .. import constants as C

# ---------------------------------------------------------------- 档位网格

COST_RATE_PCT_BY_TIER: Final[dict[str, float]] = {
    "0bp": 0.0,
    "5bp": 0.05,
    "10bp": 0.10,
    "15bp": 0.15,
    "20bp": 0.20,
}
"""敏感性档位 → 费率（百分比，**双边合计**）。

键集合必须是 `constants.COST_BP_TIERS` 去掉 `design_pending` 之后的部分 —— 由
`assert_grid_matches_whitelist()` 在导入时校验，不靠人记得同步。

冒烟测例（`test_t_rounds_offline_costs.py`）把这个映射逐键钉住。改这里任何数字都会
让一批断言变红，这是有意的：费率是研究结论的直接输入，改它必须显式面对。
"""

COST_TIERS_SENSITIVITY: Final[tuple[str, ...]] = tuple(COST_RATE_PCT_BY_TIER)
"""敏感性跑表的行顺序（`0bp` → `20bp`）。

用 `tuple(dict)` 而不是另写一份列表：另写一份就可能与 `COST_RATE_PCT_BY_TIER` 的键
不一致，而不一致的表现是"某一档在表里但算不出金额"，或者更糟 —— 静默少一行。
"""

RETAIL_ASSUMPTION_TIERS: Final[tuple[str, ...]] = ("10bp", "15bp")
"""散户假设档位（下沿 / 上沿）。Regime 附报**至少**要给出这两档的 `expectancy_net`。"""

FOOTNOTE_RETAIL_ASSUMPTION: Final = "散户 0.1–0.15% 为假设口径，非唯一真实成本"
"""固定文案，写进每一行跑表与报告元数据。

一字不改地复用：报告、PR、文档三处出现不同措辞时，读者会以为是三个不同的口径。
"""


def assert_grid_matches_whitelist() -> None:
    """导入时自检：档位网格必须与 5b 白名单逐档对齐。

    为什么放在导入期而不是测试里：如果将来有人在 `constants` 里加了 `25bp` 却忘了
    在这里补费率，跑表会因 `KeyError` 崩在一半 —— 那还算好的；更坏的情形是有人
    反过来把这里的某个档位删掉，跑表就静默少一行，而报告看不出少。
    导入期自检让这类不一致**在第一次 import 时就炸**。
    """
    allowed = C.COST_BP_TIERS - {"design_pending"}
    grid = set(COST_RATE_PCT_BY_TIER)
    if grid != allowed:
        missing = sorted(allowed - grid)
        extra = sorted(grid - allowed)
        raise AssertionError(
            "成本档位网格与白名单不一致: "
            f"白名单有但网格缺 {missing}; 网格有但白名单没有 {extra}"
        )
    for tier in RETAIL_ASSUMPTION_TIERS:
        if tier not in grid:
            raise AssertionError(f"散户假设档位 {tier!r} 不在敏感性网格里")


assert_grid_matches_whitelist()


# ---------------------------------------------------------------- 名义 / 换算


def notional_avg_legs(leg1_price: float, leg2_price: float, qty: float) -> float:
    """名义金额 = **两腿成交价算术平均 × qty**（全包唯一实现）。

    为什么用两腿平均而不是卖出腿价或收盘价：

    - 用卖出腿价：卖出腿在正 T 里是 leg1、在倒 T 里是 leg2，成本会随模式换成另一个
      基准价，A/B 对比时"成本"这一项就带上了模式偏置；
    - 用收盘价 / VWAP：与 `complete_round` 赚到的价差不一个量纲，相减没有意义；
    - 两腿平均：两种模式下同一个式子，且与净价差同量纲。

    `qty` 用 float 是为了让「名义金额」这个纯数值函数不挑类型；股数本身在
    `complete_round` 那边仍是正整数校验，这里不重复设卡。
    """
    return ((float(leg1_price) + float(leg2_price)) / 2.0) * float(qty)


def cost_amount_for_tier(
    tier: str,
    *,
    leg1_price: float,
    leg2_price: float,
    qty: float,
) -> float:
    """按档位算出应扣的**绝对金额**。

    `0bp` → `0.0`（精确 0，不是 1e-17 那种浮点残渣）；非零档 → `> 0`。

    这里**不**做「金额是否合法」的判定 —— 那是 `complete_round` 的闸门的事（5b）。
    本函数返回后，调用方必须把结果喂给 `RoundCost` 再走 `complete_round`，由闸门
    复核「非零档必须 > 0」。分两处判断同一个条件看起来重复，但那两处的职责不同：
    这里回答"该扣多少"，闸门回答"这个组合允许存在吗"。把后者也搬进来，闸门就
    又能被绕过了。
    """
    if tier not in COST_RATE_PCT_BY_TIER:
        raise KeyError(
            f"未知成本档位 {tier!r}; 敏感性档位只有 {sorted(COST_RATE_PCT_BY_TIER)}"
            "(跑表行不用 design_pending)"
        )
    rate_pct = COST_RATE_PCT_BY_TIER[tier]
    if rate_pct == 0.0:
        # 显式返回 0.0。这里的作用是**把意图写在代码里**（零费率 → 零金额），
        # 而不是防浮点残渣 —— `(0.0/100)*notional` 本来就是精确 0.0，删掉这个分支
        # 行为不变（变异测试 M4 证实：删了它测试全绿，因为结果确实一样）。
        # 保留它是为了让 `0bp` 的语义在 `costs.py` 里可读，而不是藏在乘法里。
        return 0.0
    return (rate_pct / 100.0) * notional_avg_legs(leg1_price, leg2_price, qty)


# ---------------------------------------------------------------- 真实 A 股成本模型

DEFAULT_NOTIONAL_CNY: Final = 50_000.0
"""固定每轮名义金额（元）。整手股数由它换算，让高低价股的成本拖累可比。"""

DEFAULT_COMMISSION_BP: Final = 2.5
"""券商佣金默认 2.5bp/边（双边各收）。"""

DEFAULT_MIN_COMMISSION_CNY: Final = 5.0
"""单边最低佣金 5 元。"""

DEFAULT_STAMP_BP: Final = 5.0
"""印花税 5bp，**仅卖出单边**。"""

DEFAULT_TRANSFER_BP: Final = 0.1
"""过户费 0.1bp/边。"""

SPREAD_SCENARIO_HALF_SPREAD_BP: Final[dict[str, float]] = {
    "p50": 2.21,
    "p75": 3.90,
    "p90": 7.36,
}
"""半价差情景档（bp，单边）。来源：Item 22 生产只读盘点 depth5_intraday
2026-10-16..2026-12-18 十五只固定做 T 池 1,992,572 条有效盘口的相对价差
分位（p50 4.41 / p75 7.80 / p90 14.72 全价差 → 半价差 ≈ 上述值）。
这是**样本池假设**，不代表全市场；只在报告里作情景敏感性，不宣称实测结论。
"""

SPREAD_SCENARIO_NOTE: Final = (
    "半价差情景档来自 depth5_intraday 2026-10-16..2026-12-18 十五只固定做 T 池"
    " 1,992,572 条有效盘口的相对价差分位（p50/p75/p90），仅为样本池情景假设，"
    "不代表全市场成本；双边合计 = 2 × half_spread_bp"
)

SPREAD_SCENARIO_SLOPE_BP: Final = 2.0
"""每 1bp 单边半价差对应的一轮双边成本 bp 数（买、卖各跨一次）。"""


@dataclass(frozen=True, slots=True)
class CostModel:
    """真实 A 股成本参数（固定名义 + 最低佣金 + 印花税/过户费 + 可接半价差）。"""

    notional_cny: float = DEFAULT_NOTIONAL_CNY
    commission_bp: float = DEFAULT_COMMISSION_BP
    min_commission_cny: float = DEFAULT_MIN_COMMISSION_CNY
    stamp_bp: float = DEFAULT_STAMP_BP
    transfer_bp: float = DEFAULT_TRANSFER_BP
    half_spread_bp: float = 0.0


DEFAULT_COST_MODEL: Final = CostModel()


@dataclass(frozen=True, slots=True)
class CostBreakdown:
    """一轮（买入腿 + 卖出腿）的成本拆解（绝对额与 bp of notional）。"""

    buy_price: float
    sell_price: float
    qty: int
    buy_notional: float
    sell_notional: float
    notional: float
    commission: float
    stamp: float
    transfer: float
    spread: float
    total: float
    total_bp_of_notional: float


def qty_for_notional(price: float, notional_cny: float = DEFAULT_NOTIONAL_CNY) -> int:
    """固定名义 → 整手股数：`max(100, int(notional // (price*100)) * 100)`。"""
    price_f = float(price)
    notional_f = float(notional_cny)
    if not math.isfinite(price_f) or price_f <= 0:
        raise ValueError(f"price 必须为正的有限数, 收到 {price!r}")
    if not math.isfinite(notional_f) or notional_f <= 0:
        raise ValueError(f"notional_cny 必须为正的有限数, 收到 {notional_cny!r}")
    lots = int(notional_f // (price_f * 100.0))
    return max(100, lots * 100)


def cost_model_for_spread_scenario(
    scenario: str, *, base: CostModel = DEFAULT_COST_MODEL
) -> CostModel:
    """按情景档名（`p50`/`p75`/`p90`）生成带半价差的成本模型。"""
    if scenario not in SPREAD_SCENARIO_HALF_SPREAD_BP:
        raise KeyError(
            f"未知半价差情景 {scenario!r}; 可用: {sorted(SPREAD_SCENARIO_HALF_SPREAD_BP)}"
        )
    return replace(base, half_spread_bp=SPREAD_SCENARIO_HALF_SPREAD_BP[scenario])


def real_cost_breakdown(
    leg1_price: float,
    leg2_price: float,
    qty: int,
    *,
    leg1_side: str = "sell",
    model: CostModel = DEFAULT_COST_MODEL,
) -> CostBreakdown:
    """按真实 A 股结构拆解一轮成本（佣金最低 5 元/边 + 卖出印花税 + 过户费 + 半价差）。"""
    if leg1_side not in ("sell", "buy"):
        raise ValueError(f"leg1_side 只能是 'sell'/'buy', 收到 {leg1_side!r}")
    if int(qty) <= 0:
        raise ValueError(f"qty 必须为正整数, 收到 {qty!r}")
    qty_i = int(qty)
    p1, p2 = float(leg1_price), float(leg2_price)
    if not (math.isfinite(p1) and p1 > 0 and math.isfinite(p2) and p2 > 0):
        raise ValueError(f"腿价必须为正的有限数, 收到 {leg1_price!r}/{leg2_price!r}")
    if leg1_side == "sell":
        sell_price, buy_price = p1, p2
    else:
        buy_price, sell_price = p1, p2
    buy_notional = buy_price * qty_i
    sell_notional = sell_price * qty_i
    notional = notional_avg_legs(buy_price, sell_price, qty_i)
    commission = max(
        model.min_commission_cny, buy_notional * model.commission_bp / 10_000.0
    ) + max(model.min_commission_cny, sell_notional * model.commission_bp / 10_000.0)
    stamp = sell_notional * model.stamp_bp / 10_000.0
    transfer = (buy_notional + sell_notional) * model.transfer_bp / 10_000.0
    spread = (buy_notional + sell_notional) * model.half_spread_bp / 10_000.0
    total = commission + stamp + transfer + spread
    return CostBreakdown(
        buy_price=buy_price,
        sell_price=sell_price,
        qty=qty_i,
        buy_notional=buy_notional,
        sell_notional=sell_notional,
        notional=notional,
        commission=commission,
        stamp=stamp,
        transfer=transfer,
        spread=spread,
        total=total,
        total_bp_of_notional=(total / notional * 10_000.0) if notional > 0 else 0.0,
    )


def break_even_half_spread_bp(
    fee_only_expectancy_bp: float,
    *,
    spread_slope_bp: float = SPREAD_SCENARIO_SLOPE_BP,
    n_rounds: int | None = None,
    n_costed_rounds: int | None = None,
) -> float | None:
    """净期望转负的临界单边半价差（bp）。

    全样本均可计价（`n_costed_rounds == n_rounds` 或未传计数）时为
    `fee_only_expectancy_bp / spread_slope_bp`（默认 `/ 2`）。
    若存在 `data_truncated` 等不可计价轮次（`n_costed_rounds < n_rounds`），
    线性关系为 `net_bp(h) = fee_only_net_bp - slope * h * (n_costed_rounds / n_rounds)`，
    精确解析解为 `h* = fee_only_net_bp * n_rounds / (slope * n_costed_rounds)`。
    当 `n_costed_rounds == 0` 或 `n_rounds == 0` 时返回 `None`。
    """
    slope = float(spread_slope_bp)
    if not math.isfinite(slope) or slope <= 0:
        raise ValueError(f"spread_slope_bp 必须为正, 收到 {spread_slope_bp!r}")
    if n_rounds is not None or n_costed_rounds is not None:
        if n_rounds is None or n_costed_rounds is None:
            raise ValueError("n_rounds 与 n_costed_rounds 必须同时提供")
        if n_rounds < 0 or n_costed_rounds < 0 or n_costed_rounds > n_rounds:
            raise ValueError(
                f"n_rounds({n_rounds}) 与 n_costed_rounds({n_costed_rounds}) 非法"
            )
        if n_rounds == 0 or n_costed_rounds == 0:
            return None
        return float(fee_only_expectancy_bp) * n_rounds / (slope * n_costed_rounds)
    return float(fee_only_expectancy_bp) / slope


__all__ = [
    "COST_RATE_PCT_BY_TIER",
    "COST_TIERS_SENSITIVITY",
    "DEFAULT_COMMISSION_BP",
    "DEFAULT_COST_MODEL",
    "DEFAULT_MIN_COMMISSION_CNY",
    "DEFAULT_NOTIONAL_CNY",
    "DEFAULT_STAMP_BP",
    "DEFAULT_TRANSFER_BP",
    "FOOTNOTE_RETAIL_ASSUMPTION",
    "RETAIL_ASSUMPTION_TIERS",
    "SPREAD_SCENARIO_HALF_SPREAD_BP",
    "SPREAD_SCENARIO_NOTE",
    "SPREAD_SCENARIO_SLOPE_BP",
    "CostBreakdown",
    "CostModel",
    "assert_grid_matches_whitelist",
    "break_even_half_spread_bp",
    "cost_amount_for_tier",
    "cost_model_for_spread_scenario",
    "notional_avg_legs",
    "qty_for_notional",
    "real_cost_breakdown",
]
