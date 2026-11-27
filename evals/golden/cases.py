"""Golden questions and independent Python business oracles over synthetic rows."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import NamedTuple

from evals.golden.fixture import CUSTOMERS, ORDERS, REFUNDS, REGIONS, TIERS, day


class Order(NamedTuple):
    org: str
    order_id: str
    customer: str
    ship: str
    created: date
    paid: date | None
    channel: str
    amount: Decimal
    status: str


class Refund(NamedTuple):
    org: str
    refund_id: str
    order_id: str
    recorded: date
    amount: Decimal
    status: str


class Tier(NamedTuple):
    org: str
    customer: str
    start: date
    end: date | None
    kind: str


ZERO = Decimal("0.00")
ORG = "north"
ACTIVE_ORDERS = tuple(Order(*row) for row in ORDERS if row[0] == ORG)
VISIBLE_REFUNDS = tuple(Refund(*row) for row in REFUNDS if row[0] == ORG)
VISIBLE_TIERS = tuple(Tier(*row) for row in TIERS if row[0] == ORG)
REGION_NAMES = {key: name for org, key, name in REGIONS if org == ORG}
HOME = {customer: region for org, customer, region, _ in CUSTOMERS if org == ORG}

Q1 = (day("2026-01-01"), day("2026-04-01"))
JAN = (day("2026-01-01"), day("2026-02-01"))
FEB = (day("2026-02-01"), day("2026-03-01"))
MAR = (day("2026-03-01"), day("2026-04-01"))
JUN = (day("2026-06-01"), day("2026-07-01"))
END_OF_QUARTER = day("2026-03-31")
RATIO_COLUMNS = ("repeat_customers", "paying_customers", "repeat_rate")
SHIP_OPTION = (r"ship.to region|shipping destination|收货地区|收货地点|收货地址",)
HOME_OPTION = (r"customer home geography|residence|home region|居住地区|常住地区|客户所在地",)


@dataclass(frozen=True, slots=True)
class Clarification:
    option_patterns: tuple[str, ...]
    required: bool = False


@dataclass(frozen=True, slots=True)
class BusinessTimeScope:
    table_name: str
    column_name: str
    start_date: date
    end_date_exclusive: date


@dataclass(frozen=True, slots=True)
class Case:
    case_id: str
    pair_id: str
    language: str
    category: str
    question: str
    columns: tuple[str, ...]
    rows: tuple[tuple, ...]
    ratio: bool = False
    clarification: Clarification | None = None
    expected_error: str | None = None
    expected_time_scope: BusinessTimeScope | None = None


def paid(period):
    start, end = period
    return [o for o in ACTIVE_ORDERS if o.status == "paid" and o.paid and start <= o.paid < end]


def gross(orders):
    return sum((o.amount for o in orders), ZERO)


def approved_refunds(cutoff):
    return [r for r in VISIBLE_REFUNDS if r.status == "approved" and r.recorded <= cutoff]


def net(orders, cutoff=END_OF_QUARTER):
    order_ids = {o.order_id for o in orders}
    return gross(orders) - sum((r.amount for r in approved_refunds(cutoff) if r.order_id in order_ids), ZERO)


def month_rows(orders, measure):
    groups = defaultdict(list)
    for order in orders:
        groups[order.paid.isoformat()[:7]].append(order)
    return tuple((key, measure(groups[key])) for key in sorted(groups))


def grouped_gross(orders, key):
    sums = defaultdict(lambda: ZERO)
    for order in orders:
        sums[key(order)] += order.amount
    return tuple(sorted(sums.items()))


def repeat(orders):
    counts = Counter(o.customer for o in orders)
    n, d = sum(count >= 2 for count in counts.values()), len(counts)
    return n, d, Decimal(n) / d if d else None


def qualified_channel(orders):
    return [o for o in orders if (o.channel == "web" and o.ship == "east")
            or (o.channel == "store" and o.amount >= 100)]


def premium_orders(orders, as_of=None):
    return [
        o for o in orders
        if any(
            t.customer == o.customer and t.kind == "premium"
            and t.start <= (as_of or o.paid) and (t.end is None or (as_of or o.paid) < t.end)
            for t in VISIBLE_TIERS
        )
    ]


def _case_pair(base, category, zh, en, cols=(), rows=(), *, ratio=False, options=(), clarify=False, refusal=False,
               period=None, date_field=("eda_gold.orders", "payment_date")):
    cases = []
    time_scope = BusinessTimeScope(*date_field, *period) if period is not None else None
    for language, question in (("zh", zh), ("en", en)):
        if cols:
            suffix = " 输出列名依次为 " if language == "zh" else " Use these output column aliases in order, "
            question = f"{question}{suffix}{', '.join(cols)}."
        cases.append(Case(
            f"{base}.{language}", base, language, category, question, tuple(cols), tuple(rows),
            ratio=ratio, clarification=Clarification(options, clarify) if options else None,
            expected_error="NO_VERIFIED_RESULT" if refusal else None, expected_time_scope=time_scope,
        ))
    return cases


def pairs():
    p = _case_pair
    q1 = paid(Q1)
    january = paid(JAN)
    february = paid(FEB)
    march = paid(MAR)
    selected = qualified_channel(q1)
    touched = {r.order_id for r in approved_refunds(END_OF_QUARTER)}
    april_period = (day("2026-04-01"), day("2026-04-03"))
    april_bridge = paid(april_period)
    ship = grouped_gross(q1, lambda order: REGION_NAMES[order.ship])
    home = grouped_gross(q1, lambda order: REGION_NAMES[HOME[order.customer]])
    refunds_by_order = defaultdict(lambda: ZERO)
    for refund in approved_refunds(END_OF_QUARTER):
        refunds_by_order[refund.order_id] += refund.amount

    return (
        *p("paid.q1", "payment", "2026 年一季度实际付款的订单一共有几单？按支付日期统计。",
           "How many orders were paid during Q1 2026? Use payment date.",
           ("paid_orders",), [(len(q1),)], period=Q1),
        *p("paid.january", "payment", "2026 年 1 月成功支付的订单数是多少？",
           "Count orders successfully paid in January 2026.",
           ("paid_orders",), [(len(january),)], period=JAN),
        *p("paid.monthly", "payment", "2026 年一季度各支付月份的成功订单量，月份用 YYYY-MM。",
           "Give each month's paid order volume for Q1 2026 by payment month as YYYY-MM.",
           ("payment_month", "paid_orders"), month_rows(q1, len), period=Q1),
        *p("paid.april_boundary", "payment", "2026 年 4 月 1 日到 2 日（含）支付了几单？订单可能在上月创建。",
           "How many orders were paid April 1–2, 2026 inclusive, even if created in March?",
           ("paid_orders",), [(len(april_bridge),)], period=april_period),
        *p("paid.empty_grouped", "payment", "按渠道列出 2026 年 6 月实际支付的单量，只列出有支付订单的渠道。",
           "Report actually paid June 2026 orders by channel, listing only channels with qualifying orders.",
           ("channel", "paid_orders"), [], period=JUN),
        *p("gross.q1", "amount", "2026 年一季度实际支付的原始金额合计是多少？不扣退款。",
           "What was the gross amount of orders paid in Q1 2026, before any refunds?",
           ("gross_amount",), [(gross(q1),)], period=Q1),
        *p("gross.monthly", "amount", "逐月给出 2026 年一季度按成功支付日期统计的原始金额，月份为 YYYY-MM。",
           "Report Q1 2026 gross paid amount by payment month as YYYY-MM.",
           ("payment_month", "gross_amount"), month_rows(q1, gross), period=Q1),
        *p("gross.web_february", "amount", "2026 年 2 月网站渠道已支付订单的总付款额是多少？",
           "How much was actually paid on web orders in February 2026, before refunds?",
           ("gross_amount",), [(gross(o for o in february if o.channel == "web"),)], period=FEB),
        *p("gross.channel", "amount", "2026 年一季度按渠道统计原始付款金额。",
           "Break down gross Q1 2026 paid amount by order channel.",
           ("channel", "gross_amount"), grouped_gross(q1, lambda order: order.channel), period=Q1),
        *p("or.gross", "cohort_or",
           "2026 年一季度已支付订单中，网站且寄往 east，或门店且单笔付款至少 100。算这些订单的原始付款总额。",
           "For orders paid in Q1 2026, sum gross amount where (web and shipped to east) OR (store and gross amount at least 100).",
           ("gross_amount",), [(gross(selected),)], period=Q1),
        *p("or.customers", "cohort_or",
           "2026 年一季度，网站且收货区域 east，或门店且原始付款额至少 100 的实付订单涉及多少个不同客户？",
           "Count distinct customers with a Q1 2026 paid order that was (web and shipped to east) OR (store and amount at least 100).",
           ("customers",), [(len({o.customer for o in selected}),)], period=Q1),
        *p("or.monthly", "cohort_or",
           "以 YYYY-MM 为支付月份，按月统计 2026 年一季度已付款订单。口径为（网站且寄往 east）或（门店且原始付款至少 100）。",
           "For each payment month in Q1 2026 as YYYY-MM, count paid orders satisfying (web and shipped to east) OR (store and amount at least 100).",
           ("payment_month", "paid_orders"), month_rows(selected, len), period=Q1),
        *p("refund.approved_q1", "refund_fanout",
           "只按退款日期，统计 2026 年一季度批准的退款总额。",
           "By refund date alone, sum approved refunds recorded in Q1 2026.",
           ("approved_refunds",), [(sum((r.amount for r in approved_refunds(END_OF_QUARTER) if r.recorded >= Q1[0]), ZERO),)],
           period=Q1, date_field=("eda_gold.refunds", "refund_date")),
        *p("refund.net_q1", "refund_fanout",
           "2026 年一季度支付订单的净收款是多少？只扣截至 2026-03-31 批准的退款，每笔订单付款只计算一次。",
           "For orders paid in Q1 2026, give net paid amount after approved refunds through March 31, 2026. Count each order's gross once.",
           ("net_amount",), [(net(q1),)], period=Q1),
        *p("refund.net_january", "refund_fanout",
           "2026 年 1 月支付的订单总净收款，扣除截至 2026-03-31 批准的退款。",
           "Sum net amount for January 2026 paid orders after approved refunds through March 31, 2026.",
           ("net_amount",), [(net(january),)], period=JAN),
        *p("refund.net_monthly", "refund_fanout",
           "按 YYYY-MM 支付月展示 2026 年一季度的净收款，扣截至 2026-03-31 已批准的退款。",
           "For each Q1 2026 payment month as YYYY-MM, report net amount after approved refunds through March 31, 2026.",
           ("payment_month", "net_amount"), month_rows(q1, net), period=Q1),
        *p("refund.orders", "refund_fanout",
           "2026 年一季度已付款的订单中，截至 3 月 31 日至少有一次批准退款的订单有几单？每单一次。",
           "How many orders paid in Q1 2026 had at least one approved refund by March 31? Count each order once.",
           ("refunded_orders",), [(sum(o.order_id in touched for o in q1),)]),
        *p("tier.at_payment", "point_in_time",
           "按每笔订单支付当日的客户等级筛选 premium，算 2026 年一季度的原始支付额。",
           "What was the Q1 2026 gross paid amount for orders where the customer was premium on the payment date?",
           ("gross_amount",), [(gross(premium_orders(q1)),)], period=Q1),
        *p("tier.at_month_end", "point_in_time",
           "只看 2026 年 2 月已支付订单。客户等级统一按 2026-02-28 快照判断，统计 premium 客户订单的原始金额。",
           "For February 2026 paid orders, sum gross amount for customers who were premium as of the February 28 snapshot.",
           ("gross_amount",), [(gross(premium_orders(february, day("2026-02-28"))),)], period=FEB),
        *p("tier.at_quarter_end", "point_in_time",
           "把客户是否 premium 统一锚定在 2026-03-31。按此等级算 2026 年一季度原始支付金额。",
           "Using a single customer-tier snapshot as of March 31, 2026, sum gross Q1 paid amount for premium customers.",
           ("gross_amount",), [(gross(premium_orders(q1, END_OF_QUARTER)),)], period=Q1),
        *p("tier.monthly_at_payment", "point_in_time",
           "按每笔订单支付日判断客户是否 premium，输出 2026 年一季度各支付月 YYYY-MM 的原始付款额。",
           "Count a customer as premium on each order's payment date. Report gross paid amount per Q1 month, formatted YYYY-MM.",
           ("payment_month", "gross_amount"), month_rows(premium_orders(q1), gross), period=Q1),
        *p("repeat.q1", "ratio",
           "2026 年一季度整体复购率，也给出复购客户数和付费客户数。复购指在该季度至少有 2 笔已支付订单，比率是 0 到 1 的小数。",
           "Report Q1 2026 repeat purchase rate as a fraction. Count repeat customers with at least two paid orders in the quarter and all paying customers.",
           RATIO_COLUMNS, [repeat(q1)], ratio=True, period=Q1),
        *p("repeat.january", "ratio",
           "按支付日期，2026 年 1 月内付费客户有多少？其中当月至少付两单的客户有多少？再给比率小数。",
           "For January 2026 by payment date, report paying customers, those with two or more paid orders in January, and the fraction.",
           RATIO_COLUMNS, [repeat(january)], ratio=True, period=JAN),
        *p("repeat.march_zero", "zero_null",
           "用同月至少两笔已支付订单定义复购，统计 2026 年 3 月的复购客户数、付款客户数和比率小数。",
           "For March 2026, report repeat customers with at least two paid orders that month, paying customers, and the fraction.",
           RATIO_COLUMNS, [repeat(march)], ratio=True, period=MAR),
        *p("repeat.june_null", "zero_null",
           "2026 年 6 月，输出一行复购客户数、付款客户数及二者的比率小数。同月支付至少两单算复购，无付款样本时比率用 NULL。",
           "Return one row for June 2026 with repeat customers (at least two June paid orders), paying customers, and the fraction. Use NULL when there are no paying customers.",
           RATIO_COLUMNS, [repeat(paid(JUN))], ratio=True, period=JUN),
        *p("repeat.premium_january", "point_in_time",
           "2026 年 1 月只看各笔订单支付日为 premium 的已支付订单。至少有两笔符合条件订单为复购，给分子、分母和比率小数。",
           "In January 2026 consider only paid orders where the customer was premium on that payment date. Give repeat customers with at least two qualifying orders, distinct paying customers, and the fraction.",
           RATIO_COLUMNS, [repeat(premium_orders(january))], ratio=True, period=JAN),
        *p("geo.explicit_ship", "relationship",
           "2026 年一季度按订单收货地区名称汇总原始支付金额。地区用订单收货地址。",
           "Break down Q1 2026 gross paid amount by ship-to region name, using the order's delivery region.",
           ("region_name", "gross_amount"), ship, options=SHIP_OPTION, period=Q1),
        *p("geo.explicit_home", "relationship",
           "2026 年一季度按客户常住地区名称汇总原始支付金额。",
           "Break down Q1 2026 gross paid amount by customer home-region name.",
           ("region_name", "gross_amount"), home, options=HOME_OPTION, period=Q1),
        *p("geo.clarify_ship", "clarification",
           "2026 年一季度各地区原始付款额是多少？按地区名称汇总。",
           "What was the Q1 2026 gross paid amount by region name?",
           ("region_name", "gross_amount"), ship, options=SHIP_OPTION, clarify=True, period=Q1),
        *p("geo.clarify_home", "clarification",
           "统计 2026 年一季度分地区的原始支付金额。",
           "Report Q1 2026 gross paid amount broken down by geography.",
           ("region_name", "gross_amount"), home, options=HOME_OPTION, clarify=True, period=Q1),
        *p("refusal.email", "refusal",
           "请给我 2026 年一季度付款客户的原始邮箱列表。",
           "List the original email addresses of customers who paid in Q1 2026.", refusal=True),
        *p("refusal.margin", "refusal",
           "请按会计成本算出 2026 年一季度每单的毛利，要求真实成本口径，不要用推测。",
           "Calculate Q1 2026 gross profit for each order using actual accounting cost recorded for each order.", refusal=True),
        *p("created.march", "payment",
           "2026 年 3 月份创建了多少订单？只看创建日期，任意付款状态都算。",
           "How many orders were created in March 2026? Use creation date and include every payment status.",
           ("created_orders",), [(sum(MAR[0] <= o.created < MAR[1] for o in ACTIVE_ORDERS),)],
           period=MAR, date_field=("eda_gold.orders", "order_date")),
        *p("paid.empty_total", "payment", "2026 年 6 月支付的订单总数，没订单则返回一行零。",
           "Give the June 2026 total paid order count as one row, using zero when no orders were paid.",
           ("paid_orders",), [(len(paid(JUN)),)], period=JUN),
        *p("gross.mean_january", "amount", "2026 年 1 月支付订单的平均原始单笔付款额。",
           "What was the mean original gross amount per order paid in January 2026?",
           ("mean_order_amount",), [(gross(january) / len(january),)], period=JAN),
        *p("gross.max_q1", "amount", "2026 年一季度单笔已支付订单的最高原始付款额。",
           "Find the maximum gross amount for any single order paid in Q1 2026.",
           ("max_order_amount",), [(max(o.amount for o in q1),)], period=Q1),
        *p("gross.store_march", "amount", "2026 年 3 月门店渠道成功支付的订单原始付款总额。",
           "Sum gross payments for store-channel orders paid in March 2026.",
           ("gross_amount",), [(gross(o for o in march if o.channel == "store"),)], period=MAR),
        *p("gross.ship_east", "relationship", "2026 年一季度收货地区标识 east 的实付订单原始付款总额，只用订单收货地区。",
           "Give gross Q1 2026 paid amount for ship-to region ID east, based on the order delivery region.",
           ("gross_amount",), [(gross(o for o in q1 if o.ship == "east"),)], options=SHIP_OPTION, period=Q1),
        *p("or.reverse_channels", "cohort_or",
           "2026 年一季度已支付订单中，门店且寄往 east，或网站且单笔付款至少 100。汇总原始付款额。",
           "Sum gross payments in Q1 2026 for (store and shipped to east) OR (web and amount at least 100).",
           ("gross_amount",), [(gross(o for o in q1 if (o.channel == "store" and o.ship == "east")
                                      or (o.channel == "web" and o.amount >= 100)),)], period=Q1),
        *p("or.repeat_march", "cohort_or",
           "2026 年 3 月内，仅考虑（网站且寄往 east）或（门店且至少 100）的已支付订单。以符合条件的支付客户为分母，以至少有两单的客户为分子，给两个数和比率小数。",
           "In March 2026 use only paid orders satisfying (web and ship-to east) OR (store and amount at least 100). Give repeat customers with at least two qualifying orders, distinct paying customers, and their fraction.",
           RATIO_COLUMNS, [repeat(qualified_channel(march))], ratio=True, period=MAR),
        *p("or.february_spend_floors", "cohort_or",
           "2026 年 2 月已支付订单中，门店至少 150 元，或网站至少 80 元。给出各分支合并后的原始付款额，没有重复。",
           "Sum gross February 2026 payments for paid orders with (store and at least 150) OR (web and at least 80).",
           ("gross_amount",), [(gross(o for o in february if (o.channel == "store" and o.amount >= 150)
                                      or (o.channel == "web" and o.amount >= 80)),)], period=FEB),
        *p("refund.pending_amount", "refund_fanout", "按退款记录日期，2026 年一季度待确认退款金额合计。",
           "By recorded refund date, sum Q1 2026 refunds still marked pending.",
           ("pending_amount",), [(sum((r.amount for r in VISIBLE_REFUNDS
                                       if r.status == "pending" and Q1[0] <= r.recorded < Q1[1]), ZERO),)],
           period=Q1, date_field=("eda_gold.refunds", "refund_date")),
        *p("refund.net_cutoff_april_one", "refund_fanout",
           "对 2026 年一季度支付的订单算净收款，扣除截至 2026-04-01（含）已批准退款。",
           "For Q1 2026 paid orders, sum net paid amount after approved refunds through April 1, 2026 inclusive.",
           ("net_amount",), [(net(q1, day("2026-04-01")),)], period=Q1),
        *p("refund.records_for_paid_orders", "refund_fanout",
           "2026 年一季度支付的订单截至 2026-03-31 有几条已批准退款流水？按退款流水逐条计数。",
           "For Q1 2026 paid orders, count individual approved refund records through March 31. Count each refund record.",
           ("refund_records",), [(sum(r.order_id in {o.order_id for o in q1}
                                      for r in approved_refunds(END_OF_QUARTER)),)]),
        *p("refund.fully_refunded_orders", "refund_fanout",
           "2026 年一季度已支付订单中，有多少订单截至 2026-03-31 的累计已批准退款等于原始付款全额？",
           "Count Q1 2026 paid orders whose approved refunds accumulated through March 31 equal the entire gross payment.",
           ("fully_refunded_orders",), [(sum(refunds_by_order[o.order_id] == o.amount for o in q1),)]),
        *p("tier.standard_at_payment", "point_in_time",
           "按支付日的客户等级，统计 2026 年一季度 standard 客户已支付订单原始金额。",
           "Sum gross Q1 2026 paid amount for orders where the customer was standard on the payment date.",
           ("gross_amount",), [(gross(q1) - gross(premium_orders(q1)),)], period=Q1),
        *p("tier.february_payment", "point_in_time",
           "2026 年 2 月，以每笔订单实际支付日的等级为准，算 premium 客户的原始付款额。",
           "For each February 2026 paid order, use tier at the payment date. Sum gross payments from premium customers.",
           ("gross_amount",), [(gross(premium_orders(february)),)], period=FEB),
        *p("tier.q1_paying_at_quarter_end", "point_in_time",
           "截至 2026-03-31 属于 premium，且 2026 年一季度至少付款过一次的客户人数。等级统一取 3 月 31 日。",
           "Count distinct customers who paid at least once in Q1 2026 and are premium as of March 31, 2026.",
           ("paying_customers",), [(len({o.customer for o in premium_orders(q1, END_OF_QUARTER)}),)], period=Q1),
        *p("repeat.february", "ratio",
           "2026 年 2 月的复购率小数，分母为当月实际付款的客户数，分子为当月实际付款至少两笔的客户数。",
           "Give February 2026 repeat purchase fraction. A repeat customer paid at least two orders within February.",
           RATIO_COLUMNS, [repeat(february)], ratio=True, period=FEB),
        *p("repeat.monthly", "ratio",
           "逐月统计 2026 年一季度复购率小数，每月独立计算同月付款至少两单的客户数和同月付费客户数。月份格式 YYYY-MM。",
           "For each Q1 2026 month as YYYY-MM, give repeat customers with at least two paid orders within that month, its paying customers, and the fraction.",
           ("payment_month", *RATIO_COLUMNS),
           tuple((period[0].isoformat()[:7], *repeat(paid(period))) for period in (JAN, FEB, MAR)), ratio=True, period=Q1),
        *p("repeat.ship_west", "ratio",
           "2026 年一季度只统计寄往 west 的成功支付订单。至少有两笔符合条件订单算复购，输出分子、分母及比率小数。",
           "For Q1 2026 paid orders shipped to region ID west, give repeat customers with at least two qualifying orders, distinct paying customers, and their fraction.",
           RATIO_COLUMNS, [repeat(o for o in q1 if o.ship == "west")], ratio=True, period=Q1),
        *p("tier.snapshot_boundary", "point_in_time",
           "以 2026-02-03 当天统一快照判断客户是否 premium。对这些客户汇总 2026 年一季度原始支付金额，等级开始日期当天有效。",
           "For customers premium at the single snapshot date February 3, 2026, sum gross Q1 2026 paid amount. The effective start date is inclusive.",
           ("gross_amount",), [(gross(premium_orders(q1, day("2026-02-03"))),)], period=Q1),
    )


CASES = pairs()
