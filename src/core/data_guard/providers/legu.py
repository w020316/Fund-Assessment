# -*- coding: utf-8 -*-
"""乐咕乐股(legulegu.com)取数+解析体 —— QF-DataGuard Provider 层。

M6(2026-12-01):东财 push2 从 Render 出口不可达(实测 2026-11-30),涨跌家数
ulist 聚合字段随之失效 → market_sentiment 长期降级 index_proxy。本 Provider
提供**独立于东财**的全市场涨跌家数源(乐咕"赚钱效应分析"),供
``data_source_v2.get_market_sentiment`` 在 EM 网络级失败时回退。

口径说明(实测 2026-12-01):
- 页面给 全市场 上涨/下跌/平盘/停牌/涨停/跌停(含 ST),另有 真实涨停/真实跌停。
- 乐咕本身就是全市场统计,没有可用的外部分母做 coverage 校验;自洽校验只做
  「三数齐全 + 合计 ≥1000 + 非负」。
- 数据为当日实时(盘中更新),统计日期随行返回。
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# 全市场家数的下限自洽校验: A 股沪深京合计常年 >5000, 远小于此值说明解析错位
_MIN_TOTAL = 1000

# item 名 → 输出键(乐咕页面用中文行名)
_ITEM_KEYS = {
    "上涨": "rise",
    "下跌": "fall",
    "平盘": "flat",
    "涨停": "limit_up",
    "跌停": "limit_down",
}


def fetch_market_activity_legu_raw() -> dict[str, Any] | None:
    """乐咕"赚钱效应分析"页 → 全市场涨跌家数。

    Returns:
        {"rise", "fall", "flat", "limit_up", "limit_down", "stat_date"}(int/str),
        解析失败 / 自洽校验不过 → None(调用方按"数据缺失"处理,绝不伪造)。
    """
    try:
        import akshare as ak  # 延迟导入: akshare 拖 pandas/bs4/lxml,非必要不加载
    except Exception as e:  # pragma: no cover - 依赖缺失属环境问题
        logger.warning(f"legu provider: akshare 不可用: {e}")
        return None

    try:
        df = ak.stock_market_activity_legu()
    except Exception as e:
        logger.warning(f"legu provider: stock_market_activity_legu failed: {e}")
        return None

    if df is None or df.empty:
        logger.warning("legu provider: 返回空表")
        return None

    values: dict[str, Any] = {}
    try:
        for _, row in df.iterrows():
            item = str(row.get("item", "")).strip()
            key = _ITEM_KEYS.get(item)
            if key is None:
                if item == "统计日期":
                    values["stat_date"] = str(row.get("value", "")).strip()
                continue
            # value 形如 "1391.0"; 个别行可能带 "%" 活跃度等,这里只收数字行
            raw = str(row.get("value", "")).strip().rstrip("%")
            try:
                values[key] = int(float(raw))
            except (ValueError, TypeError):
                logger.warning(f"legu provider: 非数值行 {item}={raw!r}, 跳过")
    except Exception as e:
        logger.warning(f"legu provider: 解析失败: {e}")
        return None

    rise, fall, flat = values.get("rise"), values.get("fall"), values.get("flat")
    if rise is None or fall is None or flat is None:
        logger.warning(f"legu provider: 关键家数缺失 rise={rise} fall={fall} flat={flat}")
        return None
    if min(rise, fall, flat) < 0 or (rise + fall + flat) < _MIN_TOTAL:
        logger.warning(
            f"legu provider: 自洽校验不过 合计={rise + fall + flat} "
            f"(rise={rise} fall={fall} flat={flat})"
        )
        return None
    return values
