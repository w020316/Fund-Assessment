from __future__ import annotations

import base64
import json
import math
import os
import re
import time
from datetime import datetime
from typing import Any

import requests
from dotenv import load_dotenv
from loguru import logger

from src.core.data_validator import get_data_validator

# D11 纠正表(2026-12-01):vision 链路接入,把 env 残留的已下架模型 ID 自动纠正。
# llm_task_tier 是零依赖纯函数模块(不 import src.core 其他模块),无循环导入风险。
from src.core.llm_task_tier import correct_model_id

from src.core.data_source_v2 import (
    _parallel_fetch,
    get_capital_flow_detail,
    get_company_info,
    get_dragon_tiger,
    get_financial_snapshot,
    get_global_news,
    get_index_realtime,
    get_kline_mootdx,
    get_margin_trading,
    get_northbound_flow_realtime,
    get_realtime_quote_tencent,
    get_research_reports,
    get_sector_ranking,
    get_shareholder_count,
    get_stock_news,
)

load_dotenv()

# 集中配置管理(借鉴 pydantic/pydantic-settings)
# 优先用 settings 单例,降级用 os.getenv 保持向后兼容
from src.utils.config import settings

# P2 修复(2026-07-29):原模块级常量在 import 时固化 API Key,
# 导致 Render Dashboard 修改 key 后需重启进程才生效,且测试 patch.dict 无效
# 改为:_get_*_api_key() 实时读取函数,所有使用点均改为调用函数
# P3 修复(2026-07-29):env 优先于 settings(与 auth._get_admin_token 一致),
# 确保 Render Dashboard 修改环境变量后无需重启即生效(settings 在 import 时缓存)
# P4 清理(2026-07-29):移除已废弃的模块级常量(原 _TTAPI/_TAVILY/_TINYFISH/_AGNES_API_KEY)
# 经全仓 grep 确认无外部引用,统一通过 _get_*_api_key() 函数获取


def _get_ttapi_api_key() -> str:
    """实时读取 TTAPI API Key(支持 Render Dashboard 热更新)

    env 优先于 settings:settings 在 import 时从 .env/env 缓存,
    Render Dashboard 修改 env 后 os.getenv 立即反映新值。
    """
    return os.getenv("TTAPI_API_KEY", "") or settings.ttapi_api_key


def _get_tavily_api_key() -> str:
    """实时读取 Tavily API Key(env 优先)"""
    return os.getenv("TAVILY_API_KEY", "") or settings.tavily_api_key


def _get_tinyfish_api_key() -> str:
    """实时读取 TinyFish API Key(env 优先)"""
    return os.getenv("TINYFISH_API_KEY", "") or settings.tinyfish_api_key


def _get_agnes_api_key() -> str:
    """实时读取 Agnes API Key(env 优先)"""
    return os.getenv("AGNES_API_KEY", "") or settings.agnes_api_key


def _get_zhipu_api_key() -> str:
    """实时读取智谱 API Key

    2026-12-01 新增:持仓截图识别的跨供应商终极兜底需要独立的智谱凭证。
    镜像 _get_agnes_api_key 的写法,但 settings(Settings.from_env)没有
    zhipu_api_key 字段,llm_router._parse_api_keys 也是直接读
    ZHIPU_API_KEY/ZHIPU_API_KEYS env,故此处仅读 env,保持读取方式一致。
    """
    return os.getenv("ZHIPU_API_KEY", "")


_TTAPI_BASE_URL = "https://ttapi.io/v1"
_TINYFISH_BASE_URL = "https://api.tinyfish.io/v1"

_DEFAULT_MODEL = "gpt-4o"
_TIMEOUT = 60
_SEARCH_TIMEOUT = 15


def _check_api_keys() -> dict[str, bool]:
    """检查API密钥配置状态(实时读取,反映最新配置)"""
    return {
        "ttapi": bool(_get_ttapi_api_key()),
        "tavily": bool(_get_tavily_api_key()),
        "tinyfish": bool(_get_tinyfish_api_key()),
        "agnes": bool(_get_agnes_api_key()),
    }


def _gather_stock_data(stock_code: str, deadline: float | None = None) -> dict[str, Any]:
    """并行抓取股票分析所需的全部数据(原 11 次串行网络请求 → 并行)。

    Args:
        stock_code: 股票代码。
        deadline: **剩余秒数**（不是绝对时刻）。给出时透传给 ``_parallel_fetch``，
            到点即放弃未完成的维度并记为 None；None 保持旧语义"等全部完成"
            （既有调用方零回归）。
    """

    def _try(fn, key: str) -> Any:
        try:
            return fn()
        except Exception as e:
            logger.warning(f"gather {key} failed: {e}")
            return None

    fetched = _parallel_fetch([
        ("quote", lambda: _try(lambda: get_realtime_quote_tencent([stock_code]), "quote")),
        ("kline", lambda: _try(lambda: get_kline_mootdx(stock_code, period="daily", count=60), "kline")),
        ("capital_flow", lambda: _try(lambda: get_capital_flow_detail(stock_code), "capital_flow")),
        ("financial", lambda: _try(lambda: get_financial_snapshot(stock_code), "financial")),
        ("company", lambda: _try(lambda: get_company_info(stock_code), "company")),
        ("margin", lambda: _try(lambda: get_margin_trading(stock_code), "margin")),
        ("shareholder", lambda: _try(lambda: get_shareholder_count(stock_code), "shareholder")),
        ("research_reports", lambda: _try(lambda: get_research_reports(stock_code, page_size=5), "research_reports")),
        ("news", lambda: _try(lambda: get_stock_news(stock_code, page_size=8), "news")),
        ("dragon_tiger", lambda: _try(lambda: get_dragon_tiger(), "dragon_tiger")),
        ("northbound", lambda: _try(lambda: get_northbound_flow_realtime(), "northbound")),
        ("global_news", lambda: _try(lambda: get_global_news(), "global_news")),
    ], deadline=deadline)

    data: dict[str, Any] = {}

    quotes = fetched.get("quote")
    if quotes:
        data["quote"] = quotes[0]

    kline = fetched.get("kline")
    if kline:
        data["kline_daily"] = kline[-30:]

    if fetched.get("capital_flow"):
        data["capital_flow"] = fetched["capital_flow"]
    if fetched.get("financial"):
        data["financial"] = fetched["financial"]
    if fetched.get("company"):
        data["company"] = fetched["company"]
    if fetched.get("margin"):
        data["margin"] = fetched["margin"]
    if fetched.get("shareholder"):
        data["shareholder"] = fetched["shareholder"]
    if fetched.get("research_reports"):
        data["research_reports"] = fetched["research_reports"]
    if fetched.get("news"):
        data["news"] = fetched["news"]

    dragon_tiger = fetched.get("dragon_tiger")
    if dragon_tiger:
        stock_dt = [d for d in dragon_tiger if d.get("code") == stock_code]
        data["dragon_tiger"] = stock_dt if stock_dt else dragon_tiger[:10]

    if fetched.get("northbound"):
        data["northbound_flow"] = fetched["northbound"]

    global_news = fetched.get("global_news")
    if global_news:
        data["global_news"] = global_news[:10]

    return data


def _prompt_value(mapping: dict[str, Any], key: str, unit: str = "", digits: int | None = None) -> str:
    """把缺失数据显式渲染为“缺失”，禁止用 0 冒充真实数值。

    P1 修复(2026-11-06):原 Prompt 统一用 `.get(key, 0)`，当行情/财务/资金流
    全部缺失时，模型会看到“当前价格 0 / PE 0 / ROE 0”等伪数据并据此给出结论。
    """
    if not isinstance(mapping, dict) or key not in mapping:
        return "缺失"
    val = mapping.get(key)
    if val is None or val == "":
        return "缺失"
    if isinstance(val, bool):
        return "是" if val else "否"
    if isinstance(val, (int, float)):
        num = float(val)
        if not math.isfinite(num):
            return "缺失"
        if digits is not None:
            return f"{num:.{digits}f}{unit}"
        return f"{val}{unit}"
    text = str(val).strip()
    return f"{text}{unit}" if text else "缺失"


# 核心数据完整性权重(总分 100)。低于 40 直接标记 degraded，由路由层返回 503。
_COMPLETENESS_WEIGHTS = {
    "quote_price": 30,
    "kline": 20,
    "financial": 20,
    "capital_flow": 10,
    "company": 5,
    "news": 5,
    "margin": 5,
    "shareholder": 5,
}


def _compute_data_completeness(stock_data: dict[str, Any]) -> tuple[int, list[str]]:
    """计算个股数据完整性(0-100)与缺失项清单。只做客观计数，不做推断。"""
    score = 0
    missing: list[str] = []

    quote = stock_data.get("quote") if isinstance(stock_data.get("quote"), dict) else {}
    price = quote.get("price")
    has_price = False
    if isinstance(price, (int, float)) and math.isfinite(float(price)) and float(price) > 0:
        has_price = True
    score += _COMPLETENESS_WEIGHTS["quote_price"] if has_price else 0
    if not has_price:
        missing.append("实时行情/现价")

    kline = stock_data.get("kline_daily")
    has_kline = isinstance(kline, list) and len(kline) >= 5
    score += _COMPLETENESS_WEIGHTS["kline"] if has_kline else 0
    if not has_kline:
        missing.append("K线")

    for key, label in (
        ("financial", "财务指标"),
        ("capital_flow", "资金流"),
        ("company", "公司资料"),
        ("margin", "融资融券"),
        ("shareholder", "股东户数"),
    ):
        value = stock_data.get(key)
        ok = isinstance(value, dict) and bool(value)
        score += _COMPLETENESS_WEIGHTS[key] if ok else 0
        if not ok:
            missing.append(label)

    news = stock_data.get("news")
    has_news = isinstance(news, list) and bool(news)
    score += _COMPLETENESS_WEIGHTS["news"] if has_news else 0
    if not has_news:
        missing.append("个股新闻")

    return score, missing


def _attach_data_quality(result: dict[str, Any], stock_data: dict[str, Any]) -> dict[str, Any]:
    """把数据完整性写入结果；低于阈值时标记 degraded，路由层据此返回 503。

    注意:解析失败/无数据路径已由 `_fallback_result` 标记 degraded，这里不覆盖。
    """
    if not isinstance(result, dict):
        return result
    score, missing = _compute_data_completeness(stock_data)
    result["data_completeness"] = score
    result["missing_fields"] = missing
    if score < 40:
        # 保留已有 degraded 原因(例如 LLM 全失败)，补足数据不足语义
        result.setdefault("degraded", True)
        result.setdefault("error_code", "DATA_INCOMPLETE")
        result.setdefault(
            "degraded_reason",
            f"核心数据不足(完整性{score}/100): " + "、".join(missing),
        )
    return result


def _build_analysis_prompt(stock_code: str, stock_data: dict[str, Any], search_news: list[dict], mode: str) -> str:
    quote = stock_data.get("quote", {})
    financial = stock_data.get("financial", {})
    capital_flow = stock_data.get("capital_flow", {})
    margin = stock_data.get("margin", {})
    shareholder = stock_data.get("shareholder", {})
    kline = stock_data.get("kline_daily", [])
    reports = stock_data.get("research_reports", [])
    stock_news = stock_data.get("news", [])
    dragon_tiger = stock_data.get("dragon_tiger", [])
    northbound_flow = stock_data.get("northbound_flow", {})
    global_news = stock_data.get("global_news", [])

    kline_summary = "  缺失(无K线数据)"
    if kline:
        recent = kline[-5:]
        kline_summary = "\n".join(
            f"  {d['date']}: 开{d['open']:.2f} 收{d['close']:.2f} 高{d['high']:.2f} 低{d['low']:.2f} 量{d['volume']:.0f}"
            for d in recent
        )

    reports_summary = "  缺失(无研报数据)"
    if reports:
        reports_summary = "\n".join(
            f"  [{r.get('publish_date', '')}] {r.get('org_name', '')} - {r.get('title', '')} 评级:{r.get('rating', '')}"
            for r in reports[:5]
        )

    news_summary = "  缺失(无新闻数据)"
    all_news = list(stock_news) + list(search_news)
    if all_news:
        news_summary = "\n".join(
            f"  [{n.get('publish_time', n.get('published_date', ''))}] {n.get('title', '')} - {n.get('source', '')}"
            for n in all_news[:10]
        )

    dragon_tiger_summary = "  缺失(无龙虎榜数据)"
    if dragon_tiger:
        dragon_tiger_summary = "\n".join(
            f"  {d.get('name', '')}({d.get('code', '')}) 涨跌:{d.get('change_pct', 0)}% 买入:{d.get('buy_amount', 0)} 卖出:{d.get('sell_amount', 0)} 净额:{d.get('net_amount', 0)} 原因:{d.get('reason', '')}"
            for d in dragon_tiger[:10]
        )

    northbound_summary = "  缺失(北向净流入自 2024-08 起停止披露)"
    if northbound_flow:
        if northbound_flow.get("sh_sz_split_available") is False:
            northbound_summary = f"  北向合计净流入: {northbound_flow.get('total_net_inflow', 0)}（无沪深拆分）"
        else:
            northbound_summary = f"  沪股通净流入: {northbound_flow.get('sh_net_inflow', 0)}  深股通净流入: {northbound_flow.get('sz_net_inflow', 0)}  北向合计净流入: {northbound_flow.get('total_net_inflow', 0)}"

    global_news_summary = "  缺失(无全球新闻数据)"
    if global_news:
        global_news_summary = "\n".join(
            f"  [{n.get('publish_time', '')}] {n.get('title', '')} - {n.get('source', '')}"
            for n in global_news[:8]
        )

    depth_instruction = ""
    if mode == "deep":
        depth_instruction = """
请进行深度分析，每个分析师需要给出详细论证过程，辩论环节需要多轮交锋。
"""
    else:
        depth_instruction = """
请进行快速分析，每个分析师给出核心结论即可，辩论环节简明扼要。
"""

    prompt = f"""你是一位专业的A股投资研究总监，现在需要对股票 {stock_code} 进行全面的多智能体分析。

> 数据缺失时字段会显示“缺失”。禁止把“缺失”当作 0，禁止在关键数据缺失时编造具体数值；请在 reasoning 中明确说明数据不足，并相应降低置信度。

## 实时行情
- 股票代码: {quote.get('code', stock_code) if isinstance(quote, dict) and quote.get('code') else stock_code}
- 股票名称: {_prompt_value(quote, 'name')}
- 当前价格: {_prompt_value(quote, 'price', digits=2)}
- 涨跌幅: {_prompt_value(quote, 'change_pct', unit='%', digits=2)}
- 成交量: {_prompt_value(quote, 'volume', digits=0)}
- 成交额: {_prompt_value(quote, 'amount', digits=2)}
- 换手率: {_prompt_value(quote, 'turnover', unit='%', digits=2)}
- PE(TTM): {_prompt_value(quote, 'pe_ttm', digits=2)}
- PB: {_prompt_value(quote, 'pb', digits=2)}
- 总市值: {_prompt_value(quote, 'total_market_value', digits=2)}
- 流通市值: {_prompt_value(quote, 'circ_market_value', digits=2)}
- 涨停价: {_prompt_value(quote, 'high_limit', digits=2)}
- 跌停价: {_prompt_value(quote, 'low_limit', digits=2)}

## 基本面数据
- PE(TTM): {_prompt_value(financial, 'pe_ttm', digits=2)}
- PB: {_prompt_value(financial, 'pb', digits=2)}
- ROE: {_prompt_value(financial, 'roe', unit='%', digits=2)}
- 毛利率: {_prompt_value(financial, 'gross_margin', unit='%', digits=2)}
- 净利率: {_prompt_value(financial, 'net_margin', unit='%', digits=2)}
- 营收同比增长: {_prompt_value(financial, 'revenue_yoy', unit='%', digits=2)}
- 净利润同比增长: {_prompt_value(financial, 'profit_yoy', unit='%', digits=2)}

## 资金流向
- 主力净流入: {_prompt_value(capital_flow, 'main_net_inflow', digits=2)}
- 主力流入占比: {_prompt_value(capital_flow, 'main_inflow_pct', unit='%', digits=2)}
- 超大单净流入: {_prompt_value(capital_flow, 'super_large_net_inflow', digits=2)}
- 大单净流入: {_prompt_value(capital_flow, 'large_net_inflow', digits=2)}
- 中单净流入: {_prompt_value(capital_flow, 'medium_net_inflow', digits=2)}
- 小单净流入: {_prompt_value(capital_flow, 'small_net_inflow', digits=2)}

## 融资融券
- 融资余额: {_prompt_value(margin, 'margin_balance', digits=2)}
- 融券余额: {_prompt_value(margin, 'short_balance', digits=2)}

## 股东户数
- 户数: {_prompt_value(shareholder, 'holder_num', digits=0)}
- 变化: {_prompt_value(shareholder, 'change_pct', unit='%', digits=2)}

## 近5日K线
{kline_summary}

## 研报摘要
{reports_summary}

## 新闻动态
{news_summary}

## 龙虎榜数据
{dragon_tiger_summary}

## 北向资金
{northbound_summary}

## 全球宏观新闻
{global_news_summary}

{depth_instruction}

请模拟7位专业分析师分别从各自维度进行分析，然后进行多空辩论、风险辩论，最后由组合经理做出决策。

7位分析师角色：
1. fundamental（基本面分析师）：分析PE/PB/ROE/营收利润增长等财务指标
2. technical（技术面分析师）：分析K线形态、均线系统、量价关系、技术指标
3. sentiment（情绪面分析师）：分析市场情绪、换手率、融资融券、股东户数变化
4. news（新闻面分析师）：分析公司新闻、行业动态、研报评级
5. policy（政策分析师）：分析监管政策、行业政策、窗口指导、宏观政策对标的的影响
6. hot_money（游资追踪师）：分析龙虎榜、大单流向、主力资金动向、北向资金
7. lockup（解禁监控师）：分析限售股解禁、大股东减持、股权质押、融资融券风险

请严格按照以下JSON格式返回分析结果（不要包含任何其他文字，只返回JSON）：

{{
  "opinions": [
    {{
      "role": "fundamental",
      "signal": "BULLISH/BEARISH/NEUTRAL",
      "confidence": 0.0-1.0,
      "reasoning": "基本面分析推理过程",
      "key_points": ["要点1", "要点2", "要点3"],
      "score": 0-100
    }},
    {{
      "role": "technical",
      "signal": "BULLISH/BEARISH/NEUTRAL",
      "confidence": 0.0-1.0,
      "reasoning": "技术面分析推理过程",
      "key_points": ["要点1", "要点2", "要点3"],
      "score": 0-100
    }},
    {{
      "role": "sentiment",
      "signal": "BULLISH/BEARISH/NEUTRAL",
      "confidence": 0.0-1.0,
      "reasoning": "情绪面分析推理过程",
      "key_points": ["要点1", "要点2", "要点3"],
      "score": 0-100
    }},
    {{
      "role": "news",
      "signal": "BULLISH/BEARISH/NEUTRAL",
      "confidence": 0.0-1.0,
      "reasoning": "新闻面分析推理过程",
      "key_points": ["要点1", "要点2", "要点3"],
      "score": 0-100
    }},
    {{
      "role": "policy",
      "signal": "BULLISH/BEARISH/NEUTRAL",
      "confidence": 0.0-1.0,
      "reasoning": "政策面分析推理过程，结合监管政策、行业政策、窗口指导等",
      "key_points": ["要点1", "要点2", "要点3"],
      "score": 0-100
    }},
    {{
      "role": "hot_money",
      "signal": "BULLISH/BEARISH/NEUTRAL",
      "confidence": 0.0-1.0,
      "reasoning": "游资追踪分析推理过程，结合龙虎榜、大单流向、北向资金等",
      "key_points": ["要点1", "要点2", "要点3"],
      "score": 0-100
    }},
    {{
      "role": "lockup",
      "signal": "BULLISH/BEARISH/NEUTRAL",
      "confidence": 0.0-1.0,
      "reasoning": "解禁监控分析推理过程，结合限售解禁、股东减持、股权质押、融资融券等",
      "key_points": ["要点1", "要点2", "要点3"],
      "score": 0-100
    }}
  ],
  "bull_bear_debate": {{
    "topic": "{stock_code}多空辩论",
    "bull_arguments": ["看多论点1", "看多论点2", "看多论点3"],
    "bear_arguments": ["看空论点1", "看空论点2", "看空论点3"],
    "bull_score": 0-100,
    "bear_score": 0-100,
    "consensus": "BULLISH/BEARISH/NEUTRAL",
    "confidence": 0.0-1.0
  }},
  "risk_debate": {{
    "aggressive_position": {{
      "view": "激进方观点：看好后市，建议积极布局",
      "arguments": ["激进论点1", "激进论点2"],
      "suggested_position": 0.5-0.8,
      "risk_tolerance": "HIGH"
    }},
    "conservative_position": {{
      "view": "保守方观点：风险较大，建议谨慎观望",
      "arguments": ["保守论点1", "保守论点2"],
      "suggested_position": 0.0-0.2,
      "risk_tolerance": "LOW"
    }},
    "neutral_position": {{
      "view": "中性方观点：机会与风险并存，建议适度参与",
      "arguments": ["中性论点1", "中性论点2"],
      "suggested_position": 0.2-0.5,
      "risk_tolerance": "MEDIUM"
    }},
    "final_risk_level": "LOW/MEDIUM/HIGH",
    "final_suggested_position": 0.0-0.8
  }},
  "portfolio_decision": {{
    "action": "BUY/HOLD/SELL",
    "position_size": 0.0-0.8,
    "target_price": 目标价格,
    "stop_loss_price": 止损价格,
    "confidence": 0.0-1.0,
    "reasoning": "组合经理决策推理",
    "astock_constraints": {{
      "t_plus_1": "T+1交易约束说明",
      "price_limit": "涨跌停限制说明（主板10%/创业板20%/ST5%）",
      "min_lot": "最小交易单位100股",
      "warnings": ["A股特有风险提示1", "A股特有风险提示2"]
    }}
  }}
}}"""

    return prompt


def _call_llm(messages: list[dict[str, str]], model: str = _DEFAULT_MODEL, temperature: float = 0.7, json_mode: bool = True, task_tier: str = "standard", total_timeout: float | None = None) -> str:
    """调用LLM，优先使用多Provider路由，降级为直接TTAPI调用

    Args:
        messages: 消息列表
        model: 指定模型（覆盖 Provider 默认模型；默认值 _DEFAULT_MODEL 表示"不指定"）
        temperature: 温度参数
        json_mode: 是否要求 JSON 输出
        task_tier: 任务难度档位（deep / standard / light）。默认 "standard" ——
            其链恒等于路由器的 Provider 全链原序，因此**既有调用点不传该参数时
            行为与今日完全一致**（零回归，见设计 §1.1 矛盾 1）。
        total_timeout: 本次调用的**总预算（秒）**，覆盖档位预算（deep 默认 60s）。
            None 表示按档位解析（旧行为）；路由把整个请求的剩余预算传进来，
            保证 LLM 不会吃掉前端 40s 的窗口（此前 deep 档 60s + 数据聚合 =
            实测 31.5s，用户约一半概率被前端 abort）。
    """
    # 优先使用LLM Router
    try:
        from src.core.llm_router import get_llm_router
        router = get_llm_router()
        if router.available_providers:
            response = router.chat(
                messages=messages,
                model=model if model != _DEFAULT_MODEL else None,
                temperature=temperature,
                json_mode=json_mode,
                task_tier=task_tier,
                total_timeout=total_timeout,
            )
            logger.debug(f"LLM Router 使用 Provider: {response.provider}, 耗时: {response.latency_ms:.0f}ms")
            return response.content
    except ImportError:
        logger.debug("LLM Router 不可用，使用直接API调用")
    except RuntimeError as e:
        logger.warning(f"LLM Router 全部失败: {e}，降级为直接TTAPI调用")
    except Exception as e:
        logger.warning(f"LLM Router 异常: {e}，降级为直接TTAPI调用")

    # 降级：直接调用TTAPI
    # 已知失效（P2 backlog，按 B7 方案 A 保留 + WARN，不删不抛）：ttapi.io 已 404 且线上未配置
    # TTAPI_API_KEY，因此该兜底必然失败；删除它会改写 tests/test_ai_service.py 的
    # 2 条既有断言，故留待下一增量处理。_call_ttapi_direct 入口已打 WARN。
    return _call_ttapi_direct(messages, model, temperature, json_mode)


def _call_ttapi_direct(messages: list[dict[str, str]], model: str = _DEFAULT_MODEL, temperature: float = 0.7, json_mode: bool = True) -> str:
    """直接调用TTAPI（降级方案）"""
    # P2 backlog（B7 方案 A：本期保留 + 显式 WARN，不删不抛）：
    # ttapi.io 已 404 返回 HTML、线上也未配置 TTAPI_API_KEY → 本兜底在线上必然失败
    # （无 key 时下方第一步即 raise，成本为 0）。保留的原因是
    # tests/test_ai_service.py 有 2 条断言锁定该路径；已知代价是会掩盖
    # "某一个 Provider 故障"的真实原因，需在 P2 增量里替换为"档位链末位重试"。
    logger.warning(
        "_call_ttapi_direct 被调用：该兜底已知失效（ttapi.io 404 / 线上未配 TTAPI key），"
        "P2 backlog。真实失败原因见上一条 LLM Router 日志。"
    )
    # P2 修复(2026-07-29):实时读取 API Key,支持 Render Dashboard 热更新
    ttapi_api_key = _get_ttapi_api_key()
    if not ttapi_api_key:
        raise ValueError("TTAPI_API_KEY 未配置，请在 .env 文件中设置")

    url = f"{_TTAPI_BASE_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {ttapi_api_key}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        if not content:
            logger.error("TTAPI returned empty content")
            raise ValueError("TTAPI returned empty content")
        return content
    except requests.exceptions.Timeout:
        logger.error("TTAPI request timeout")
        raise
    except requests.exceptions.RequestException as e:
        logger.error(f"TTAPI request failed: {e}")
        raise
    except (KeyError, IndexError, json.JSONDecodeError) as e:
        logger.error(f"TTAPI response parse failed: {e}")
        raise


# ===== 持仓截图识别(agnes-3.0-flash vision,免费多模态) =====
# Bug 修复(2026-12-01):vision 链路此前未接入 D11 纠正表(KNOWN_MODEL_REPLACEMENTS),
# 主模型默认 agnes-2.0-flash 已下架(HTTP 500)、兜底 agnes-2.0-lite 已 404,
# 三模型全挂 → 返回 [] → 上传识别全部失败。现改用 agnes-3.0-flash(实测 vision 正常),
# 并对所有 env 解析出的模型 ID 调用 correct_model_id 做第二道保险。

# 持仓识别 prompt:要求模型从截图提取持仓明细,返回严格 JSON
# P1 改进(2026-08-01):增强 prompt 鲁棒性,支持更多格式,明确输出约束
_HOLDINGS_VISION_PROMPT = """你是专业的基金/股票持仓截图识别助手。请仔细分析图片中的持仓表格或列表,提取每只持仓的详细信息。

## 识别规则
1. **代码(code)**: 提取6位数字基金代码(如161725)或股票代码(如600519/000001)。若图片中代码含小数点(如"161725.0"),去掉小数部分。
2. **名称(name)**: 提取基金或股票的完整名称(如"招商中证白酒指数"、"贵州茅台")。
3. **金额(amount)**: 持仓市值,单位元。识别"市值""持仓金额""持有金额"等列。如"345.28"填345.28。
4. **占比(weight)**: 持仓百分比,不带%号。识别"占比""比例""权重""仓位"等列。如"35.5%"填35.5。
5. 若某字段无法识别,填0。
6. 只返回JSON,不要markdown代码块,不要解释文字。

## 返回格式
{"holdings": [{"code": "161725", "name": "招商中证白酒", "amount": 345.28, "weight": 35.5}]}

## 注意事项
- 图片可能来自支付宝/天天基金/券商APP等不同平台,表格格式各异
- 代码可能是纯数字或带前缀(如"SZ161725"),只保留6位数字部分
- 名称可能含"(LOF)""(ETF)"等后缀,保留完整名称
- 金额可能含千分位逗号(如"1,234.56"),去掉逗号后解析
- 若图片模糊或无持仓数据,返回 {"holdings": []}"""

# 支持的图片 MIME 类型
_IMAGE_MIME_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif"}

# 智谱 vision 的 max_tokens 上限(2026-12-01 QA 实连复现):glm-4v-flash 合法
# 区间为 [1,1024],传 2000 必返回 HTTP 400(错误码 1210「max_tokens参数非法」),
# 导致跨供应商终极兜底在生产上永远失败。Agnes 组保持 2000 不变(大持仓列表
# 输出需要余量,agnes 端无此限制)。
_ZHIPU_VISION_MAX_TOKENS = 1024


def vision_ocr_available() -> bool:
    """视觉 OCR 是否具备调用条件（只查凭证，不发起请求）。

    2026-11-08：供上传路由区分"功能未启用"与"识别失败"。此前
    ``recognize_holdings_from_image`` 在两种情况下都返回空列表，路由统一提示
    "请检查文件格式或截图清晰度"——服务端没配 key 或模型全挂时，用户被告知
    是自己的图有问题，会反复重传。本函数让调用方能给出诚实的失败原因。

    2026-12-01：vision 链路升级为跨供应商兜底(Agnes → 智谱)后,任一供应商
    配置了 key 即可提供 vision 服务,故判定条件从"仅 Agnes"放宽为
    "Agnes 或 智谱 任一有 key"。holdings.py 路由的"ocr_not_configured"
    文案语义不变(两边都没 key 才算未配置)。
    """
    return bool(_get_agnes_api_key()) or bool(_get_zhipu_api_key())


def _vision_chat_once(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    max_tokens: int = 2000,
) -> list[dict[str, Any]] | None:
    """单次 vision 调用:发请求 → 解析 content → 清洗持仓列表。

    OpenAI 兼容 /chat/completions,Agnes 与智谱的 v4 端点均适用。

    Args:
        base_url: 供应商 base_url(如 https://apihub.agnes-ai.com/v1)
        api_key: Bearer 凭证
        model: 模型 ID
        messages: OpenAI 多模态 messages(含 base64 data URI)
        max_tokens: 输出 token 上限;智谱 glm-4v-flash 需传 1024
            (API 上限 [1,1024],见 _ZHIPU_VISION_MAX_TOKENS 注释)

    Returns:
        清洗后的持仓列表(非空);请求失败/解析失败/空结果返回 None,
        由调用方决定是否继续下一个 (供应商, 模型)。
    """
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    # 超时 60s:vision 模型处理图片需要较长时间(P1 修复的既有约定)
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.1,
        "max_tokens": max_tokens,
    }
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=60)
        resp.raise_for_status()
        data = resp.json()
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        if not content:
            logger.warning(f"_vision_chat_once: 模型 {model} 返回空内容")
            return None

        # 清理可能的 markdown 代码块包裹
        content = content.strip()
        if content.startswith("```"):
            content = content.split("\n", 1)[-1] if "\n" in content else content[3:]
            if content.endswith("```"):
                content = content[:-3]
            content = content.strip()

        result = json.loads(content)
        holdings = result.get("holdings", [])
        if not isinstance(holdings, list):
            return None

        # 字段规范化与清洗
        cleaned: list[dict[str, Any]] = []
        for h in holdings:
            if not isinstance(h, dict):
                continue
            code = str(h.get("code", "")).strip()
            # 清理代码:去掉前缀(SZ/SH)和小数(.0)
            code = re.sub(r'^(SZ|SH|sz|sh)', '', code)
            code = re.sub(r'\.\d+$', '', code)
            name = str(h.get("name", "")).strip()
            # 清理名称中的多余空格
            name = re.sub(r'\s+', '', name)
            if not code and not name:
                continue
            try:
                # 处理 LLM 偶发返回带 % 号的字符串(如 "35.5%",2026-12-01 QA
                # 直连探测 glm-4v-flash 出现过):先剥 % 与首尾空白再转 float,
                # 对纯数字(数值或字符串)两家供应商均无副作用
                weight_val = str(h.get("weight", 0) or 0).strip().rstrip('%').strip()
                weight = float(weight_val)
            except (ValueError, TypeError):
                weight = 0.0
            try:
                amount_val = h.get("amount", 0) or 0
                if isinstance(amount_val, str):
                    # 处理千分位逗号 "1,234.56" -> "1234.56";同理剥偶发的 % 号
                    amount_val = amount_val.strip().rstrip('%').strip()
                    amount_val = amount_val.replace(',', '').replace('，', '')
                amount = float(amount_val)
            except (ValueError, TypeError):
                amount = 0.0
            cleaned.append({
                "code": code,
                "name": name,
                "weight": round(weight, 3),
                "amount": round(amount, 2),
            })

        if not cleaned:
            logger.warning(f"_vision_chat_once: 模型 {model} 返回空持仓列表")
            return None
        return cleaned
    except requests.exceptions.Timeout:
        logger.warning(f"_vision_chat_once: 模型 {model} 请求超时(60s)")
        return None
    except json.JSONDecodeError as e:
        logger.warning(f"_vision_chat_once: 模型 {model} 返回非JSON: {e}")
        return None
    except requests.exceptions.HTTPError as e:
        logger.warning(f"_vision_chat_once: 模型 {model} HTTP错误: {e}")
        return None
    except Exception as e:
        logger.warning(f"_vision_chat_once: 模型 {model} 异常: {e}")
        return None


def recognize_holdings_from_image(image_bytes: bytes, mime_type: str = "image/png") -> list[dict[str, Any]]:
    """通过多模态 vision 模型识别持仓截图(跨供应商兜底链)

    直接调用 OpenAI 兼容接口(绕过 llm_router):
    - llm_router 的 _llm_cache 以 messages 为 key,多模态 content 含 base64 不可哈希
    - vision 调用低频且需实时结果,缓存价值低

    兜底链(2026-12-01 普查实测,受控持仓小图实连):
    1. agnes-3.0-flash          主模型(实测 vision 识别正确)
    2. agnes-2.5-flash          同平台兜底1(实测 HTTP 200 识别正确;
       此前 D5 因"文本判题差、慢"排除出 tier 链,但作为仅在主模型挂掉时
       启用的兜底可接受)
    3. glm-4v-flash(智谱)      跨供应商终极兜底(免费 vision,实测 200 识别
       正确)——设计意图:Agnes 平台整体故障(欠费/下架/网络)时智谱接住。
       普查排除项:agnes-2.5-pro/-alpha/-theta 均 403 insufficient_user_quota
       (免费额度不含 pro 系);agnes-sys1-1.0 需独立端点(400)不可用;
       智谱 glm-4.5v / glm-4v-plus 429 余额不足;TTAPI gpt-4o 404 下架。

    Args:
        image_bytes: 图片二进制数据
        mime_type: 图片 MIME 类型(image/png/jpeg/webp/gif)

    Returns:
        [{"code": "161725", "name": "招商中证白酒", "weight": 35.5}, ...]
        失败返回空列表
    """
    if mime_type not in _IMAGE_MIME_TYPES:
        logger.warning(f"recognize_holdings_from_image: 不支持的图片类型 {mime_type}")
        return []

    # base64 编码(data URI 格式,OpenAI vision 标准)
    b64 = base64.b64encode(image_bytes).decode("ascii")
    data_uri = f"data:{mime_type};base64,{b64}"

    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": _HOLDINGS_VISION_PROMPT},
            {"type": "image_url", "image_url": {"url": data_uri}},
        ],
    }]

    # 构建 (供应商, base_url, api_key, model, max_tokens) 尝试链,
    # key 为空的供应商整组跳过
    attempts: list[tuple[str, str, str, str, int]] = []

    # 第一组:Agnes(env 解析出的模型 ID 走 D11 纠正表 correct_model_id)
    agnes_key = _get_agnes_api_key()
    if agnes_key:
        agnes_base_url = os.getenv("AGNES_BASE_URL", "https://apihub.agnes-ai.com/v1")
        primary_model = correct_model_id(
            "agnes", os.getenv("AGNES_VISION_MODEL", "agnes-3.0-flash"), warn=logger.warning
        )
        # 2026-12-01:兜底默认从 agnes-3.0-flash(与主模型去重后单模型链)改为
        # agnes-2.5-flash(实测 HTTP 200、vision 识别正确),消除单模型链的单点。
        # 注:2.5-flash 此前 D5 因"文本判题差、慢"排除出 tier 链,但作为仅在
        # 主模型挂掉时才启用的兜底可接受;不用 agnes-3.0-pro(2026-12-01 实测
        # HTTP 403 insufficient_user_quota,免费额度不含 pro 系列)。
        fallback_model = correct_model_id(
            "agnes", os.getenv("AGNES_VISION_MODEL_FALLBACK", "agnes-2.5-flash"), warn=logger.warning
        )
        # 去重保序,确保主模型优先(沿用现有逻辑)
        agnes_models = list(dict.fromkeys([primary_model, fallback_model]))
        for m in agnes_models:
            attempts.append(("agnes", agnes_base_url, agnes_key, m, 2000))
    else:
        logger.warning("recognize_holdings_from_image: AGNES_API_KEY 未配置,跳过 Agnes 组")

    # 第二组:智谱(跨供应商终极兜底,无 D11 纠正表,直接读 env)
    zhipu_key = _get_zhipu_api_key()
    if zhipu_key:
        zhipu_base_url = os.getenv("ZHIPU_BASE_URL", "https://open.bigmodel.cn/api/paas/v4")
        zhipu_model = os.getenv("ZHIPU_VISION_MODEL", "glm-4v-flash")
        attempts.append(("zhipu", zhipu_base_url, zhipu_key, zhipu_model, _ZHIPU_VISION_MAX_TOKENS))
    else:
        logger.info("recognize_holdings_from_image: ZHIPU_API_KEY 未配置,跳过智谱兜底组")

    # 顺序遍历:任一 (供应商, 模型) 识别出非空结果立即返回
    for provider, base_url, key, model, max_tokens in attempts:
        logger.info(f"recognize_holdings_from_image: 尝试模型 {provider}:{model}")
        cleaned = _vision_chat_once(base_url, key, model, messages, max_tokens=max_tokens)
        if cleaned:
            logger.info(
                f"recognize_holdings_from_image: 模型 {provider}:{model} 识别到 {len(cleaned)} 条持仓"
            )
            return cleaned
        logger.warning(
            f"recognize_holdings_from_image: 模型 {provider}:{model} 未识别到持仓,尝试下一个模型"
        )

    logger.error("recognize_holdings_from_image: 所有供应商/模型均失败")
    return []


def _parse_analysis_response(response_text: str, stock_code: str) -> dict[str, Any]:
    try:
        result = json.loads(response_text)
    except json.JSONDecodeError:
        logger.warning("failed to parse AI response as JSON, attempting extraction")
        start = response_text.find("{")
        end = response_text.rfind("}") + 1
        if start >= 0 and end > start:
            try:
                result = json.loads(response_text[start:end])
            except json.JSONDecodeError as e:
                logger.error(f"JSON extraction failed: {e}")
                return _fallback_result(stock_code, "AI响应解析失败")
        else:
            return _fallback_result(stock_code, "AI响应解析失败")

    now = datetime.now().isoformat()

    opinions = []
    for op in result.get("opinions", []):
        opinions.append({
            "role": op.get("role", "unknown"),
            "stock_code": stock_code,
            "signal": op.get("signal", "NEUTRAL"),
            "confidence": float(op.get("confidence", 0.3)),
            "reasoning": op.get("reasoning", ""),
            "key_points": op.get("key_points", []),
            "score": float(op.get("score", 50)),
            "timestamp": now,
        })

    debate_raw = result.get("bull_bear_debate", result.get("debate", {}))
    debate = {
        "topic": debate_raw.get("topic", f"{stock_code}多空辩论"),
        "bull_arguments": debate_raw.get("bull_arguments", []),
        "bear_arguments": debate_raw.get("bear_arguments", []),
        "bull_score": float(debate_raw.get("bull_score", 50)),
        "bear_score": float(debate_raw.get("bear_score", 50)),
        "consensus": debate_raw.get("consensus", "NEUTRAL"),
        "confidence": float(debate_raw.get("confidence", 0.3)),
    }

    risk_debate_raw = result.get("risk_debate", {})
    risk_debate = {
        "aggressive_position": risk_debate_raw.get("aggressive_position", {
            "view": "激进方观点",
            "arguments": [],
            "suggested_position": 0.6,
            "risk_tolerance": "HIGH",
        }),
        "conservative_position": risk_debate_raw.get("conservative_position", {
            "view": "保守方观点",
            "arguments": [],
            "suggested_position": 0.1,
            "risk_tolerance": "LOW",
        }),
        "neutral_position": risk_debate_raw.get("neutral_position", {
            "view": "中性方观点",
            "arguments": [],
            "suggested_position": 0.3,
            "risk_tolerance": "MEDIUM",
        }),
        "final_risk_level": risk_debate_raw.get("final_risk_level", "MEDIUM"),
        "final_suggested_position": float(risk_debate_raw.get("final_suggested_position", 0.3)),
    }

    decision_raw = result.get("portfolio_decision", result.get("decision", {}))
    action = decision_raw.get("action", "HOLD")
    position_size = float(decision_raw.get("position_size", 0.0))
    confidence = float(decision_raw.get("confidence", 0.3))
    target_price = float(decision_raw.get("target_price", 0))
    stop_loss_price = float(decision_raw.get("stop_loss_price", 0))

    astock_constraints_raw = decision_raw.get("astock_constraints", {})
    astock_constraints = {
        "t_plus_1": astock_constraints_raw.get("t_plus_1", "A股实行T+1交易制度，当日买入次日方可卖出"),
        "price_limit": astock_constraints_raw.get("price_limit", "主板涨跌幅10%，创业板/科创板20%，ST股5%"),
        "min_lot": astock_constraints_raw.get("min_lot", "最小交易单位100股"),
        "warnings": astock_constraints_raw.get("warnings", []),
    }

    risk_level = "LOW"
    warnings: list[str] = []
    adjusted_position = position_size

    avg_confidence = 0.0
    if opinions:
        avg_confidence = sum(op["confidence"] for op in opinions) / len(opinions)

    if avg_confidence < 0.3:
        risk_level = "HIGH"
        warnings.append("分析师置信度普遍较低，建议谨慎")
        adjusted_position *= 0.5
    elif avg_confidence < 0.5:
        risk_level = "MEDIUM"
        warnings.append("分析师置信度中等，建议适度控制仓位")

    if debate["confidence"] < 0.3:
        if risk_level == "LOW":
            risk_level = "MEDIUM"
        warnings.append("多空辩论分歧较大，方向不明确")

    bullish_count = sum(1 for op in opinions if op["signal"] == "BULLISH")
    bearish_count = sum(1 for op in opinions if op["signal"] == "BEARISH")
    if abs(bullish_count - bearish_count) <= 1 and len(opinions) >= 3:
        if risk_level == "LOW":
            risk_level = "MEDIUM"
        warnings.append("分析师意见分歧较大，建议降低仓位")
        adjusted_position *= 0.7

    if risk_debate["final_risk_level"] == "HIGH":
        if risk_level == "LOW":
            risk_level = "MEDIUM"
        adjusted_position = min(adjusted_position, risk_debate["final_suggested_position"])
        warnings.append("风险辩论结论为高风险，建议降低仓位")

    if action == "BUY" and adjusted_position > 0.5:
        adjusted_position = min(adjusted_position, 0.5)
        warnings.append("单只股票买入仓位上限50%")

    if action == "SELL":
        adjusted_position = min(adjusted_position, 0.5)
        warnings.append("卖出仓位上限50%")

    for w in astock_constraints.get("warnings", []):
        if w and w not in warnings:
            warnings.append(w)

    risk_assessment = {
        "risk_level": risk_level,
        "warnings": warnings,
        "adjusted_position": round(adjusted_position, 2),
        "avg_confidence": round(avg_confidence, 2),
    }

    reasoning = decision_raw.get("reasoning", "")
    if warnings:
        reasoning += "；风控提示：" + "；".join(warnings)

    return {
        "stock_code": stock_code,
        "action": action,
        "position_size": round(adjusted_position, 2),
        "confidence": round(confidence, 2),
        "reasoning": reasoning,
        "agent_opinions": opinions,
        "debate_result": debate,
        "risk_debate": risk_debate,
        "risk_assessment": risk_assessment,
        "target_price": target_price,
        "stop_loss_price": stop_loss_price,
        "astock_constraints": astock_constraints,
        "timestamp": now,
    }


def _fallback_result(
    stock_code: str,
    reason: str,
    *,
    error_code: str | None = None,
    degraded_reason: str | None = None,
) -> dict[str, Any]:
    """分析不可用时的兜底结构。

    阶段四修复:显式标记 degraded + error_code,让路由层可以返回 503,
    不再把"全 Provider 失败"伪装成 200 + 置信度 0%。

    Args:
        error_code: 覆盖默认错误码。默认按 reason 推断
            （"无法获取" → DATA_UNAVAILABLE，否则 LLM_ALL_PROVIDERS_FAILED）；
            预算不足时由调用方显式传 ``ANALYZE_TIMEOUT``。
        degraded_reason: 覆盖 degraded_reason（默认同 reason）。
    """
    now = datetime.now().isoformat()
    resolved_code = error_code or (
        "DATA_UNAVAILABLE" if "无法获取" in reason else "LLM_ALL_PROVIDERS_FAILED"
    )
    # 2026-11-08：这里原本会伪造 7 条 agent_opinions（signal=NEUTRAL、confidence=0.1、
    # reasoning="[降级] ..."），让降级结果"看起来像"完整分析。当前 8 个 AI 端点都调了
    # _raise_if_degraded 把它转成 503，所以用户看不到；但任何新增端点漏掉那一行，
    # 前端就会渲染出 7 个假分析师。改为空列表，从根上消除这个地雷。
    fallback_opinions: list[dict[str, Any]] = []
    return {
        "stock_code": stock_code,
        "action": "HOLD",
        "position_size": 0.0,
        "confidence": 0.0,
        "reasoning": f"[降级] {reason}，默认持有观望",
        # 阶段四:诚实失败标记(路由层据此返回 503,不返回 200+置信度0%)
        "degraded": True,
        "error_code": resolved_code,
        "degraded_reason": degraded_reason or reason,
        "agent_opinions": fallback_opinions,
        "debate_result": {
            "topic": f"{stock_code}多空辩论",
            "bull_arguments": [],
            "bear_arguments": [],
            "bull_score": 50.0,
            "bear_score": 50.0,
            "consensus": "NEUTRAL",
            "confidence": 0.1,
        },
        "risk_debate": {
            "aggressive_position": {
                "view": "激进方观点",
                "arguments": [],
                "suggested_position": 0.6,
                "risk_tolerance": "HIGH",
            },
            "conservative_position": {
                "view": "保守方观点",
                "arguments": [],
                "suggested_position": 0.1,
                "risk_tolerance": "LOW",
            },
            "neutral_position": {
                "view": "中性方观点",
                "arguments": [],
                "suggested_position": 0.3,
                "risk_tolerance": "MEDIUM",
            },
            "final_risk_level": "HIGH",
            "final_suggested_position": 0.0,
        },
        "risk_assessment": {
            "risk_level": "HIGH",
            "warnings": [f"分析降级: {reason}"],
            "adjusted_position": 0.0,
            "avg_confidence": 0.1,
        },
        "target_price": 0,
        "stop_loss_price": 0,
        "astock_constraints": {
            "t_plus_1": "A股实行T+1交易制度，当日买入次日方可卖出",
            "price_limit": "主板涨跌幅10%，创业板/科创板20%，ST股5%",
            "min_lot": "最小交易单位100股",
            "warnings": [f"分析降级: {reason}"],
        },
        "timestamp": now,
    }


def _search_tavily(query: str) -> list[dict]:
    # P2 修复(2026-07-29):实时读取 API Key
    tavily_api_key = _get_tavily_api_key()
    url = "https://api.tavily.com/search"
    payload = {
        "api_key": tavily_api_key,
        "query": query,
        "search_depth": "basic",
        "include_answer": False,
        "max_results": 8,
    }
    try:
        resp = requests.post(url, json=payload, timeout=_SEARCH_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        results = data.get("results", [])
        return [
            {
                "title": r.get("title", ""),
                "content": r.get("content", "")[:300],
                "url": r.get("url", ""),
                "source": "tavily",
                "publish_time": r.get("published_date", ""),
            }
            for r in results
        ]
    except Exception as e:
        logger.warning(f"tavily search failed: {e}")
        return []


def _search_tinyfish(query: str) -> list[dict]:
    # P2 修复(2026-07-29):实时读取 API Key
    tinyfish_api_key = _get_tinyfish_api_key()
    url = f"{_TINYFISH_BASE_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {tinyfish_api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": "gpt-4o",
        "messages": [
            {
                "role": "system",
                "content": "你是一个新闻搜索助手。根据用户查询，返回相关的财经新闻。请以JSON数组格式返回，每个元素包含title、content、url、source字段。",
            },
            {"role": "user", "content": f"搜索关于以下主题的最新财经新闻：{query}"},
        ],
        "temperature": 0.3,
        "response_format": {"type": "json_object"},
    }
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=_SEARCH_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        if not content:
            return []
        parsed = json.loads(content)
        items = parsed.get("results", parsed.get("news", []))
        if isinstance(items, list):
            return [
                {
                    "title": item.get("title", ""),
                    "content": item.get("content", "")[:300],
                    "url": item.get("url", ""),
                    "source": f"tinyfish:{item.get('source', '')}",
                    "publish_time": item.get("published_date", ""),
                }
                for item in items
            ]
        return []
    except Exception as e:
        logger.warning(f"tinyfish search failed: {e}")
        return []


def search_news(query: str) -> list[dict]:
    # P2 修复(2026-07-29):实时读取 API Key,避免模块级常量固化
    tavily_api_key = _get_tavily_api_key()
    tinyfish_api_key = _get_tinyfish_api_key()
    if not tavily_api_key and not tinyfish_api_key:
        logger.warning("未配置任何新闻搜索API密钥，跳过新闻搜索")
        return []
    results = _search_tavily(query)
    if results:
        return results

    logger.info("tavily search returned empty, falling back to tinyfish")
    results = _search_tinyfish(query)
    if results:
        return results

    logger.warning("all news search sources failed")
    return []


# ===== P0(2026-11-30)：分析预算 =====
# 根因：deep 档 LLM 预算 60s，加上前置 12 路数据聚合与新闻检索都不计入预算，
# 线上实测 31.5s > 前端 30s → 约一半请求被前端 abort（后端仍在跑，白烧额度）。
# 现在路由把「整个请求的绝对 deadline」（time.monotonic() 基准）传进 ai_service，
# 由这里统一换算成"数据聚合剩余秒数"与"LLM 剩余预算"。
_GATHER_MIN_BUDGET_S = 0.5   # 聚合至少给 0.5s，否则等于直接放弃取数
_LLM_RESERVE_S = 1.0         # 留 1s 给结果解析/组装，别把预算精确用满
_LLM_MIN_REMAINING_S = 3.0   # 少于 3s 不硬调 LLM：必定超时，不如诚实返回降级


def _gather_budget(deadline: float | None) -> float | None:
    """绝对 deadline → 数据聚合剩余秒数（None = 旧语义"等全部完成"）。"""
    if deadline is None:
        return None
    return max(_GATHER_MIN_BUDGET_S, deadline - time.monotonic())


def _llm_budget(deadline: float | None) -> float | None:
    """绝对 deadline → LLM 可用剩余预算（秒，未扣除 1s 保留值前）。"""
    if deadline is None:
        return None
    return deadline - time.monotonic() - _LLM_RESERVE_S


def analyze_stock(stock_code: str, mode: str = "deep", *, deadline: float | None = None) -> dict[str, Any]:
    """个股分析。

    Args:
        deadline: **单调时钟绝对时刻**（``time.monotonic() + N``）。给出时：
            数据聚合受它约束、LLM 的 total_timeout 取剩余预算；剩余 < 3s 时
            直接返回 ``degraded=True, error_code=ANALYZE_TIMEOUT`` 的兜底结构，
            由路由转成结构化 503（而不是 200 + 置信度 0%）。None 保持旧行为。
    """
    logger.info(f"starting {mode} analysis for {stock_code}")

    stock_data = _gather_stock_data(stock_code, deadline=_gather_budget(deadline))
    if not stock_data:
        logger.warning(f"no data gathered for {stock_code}")
        return _fallback_result(stock_code, "无法获取股票数据")

    # 数据质量校验
    validator = get_data_validator()
    validation = validator.validate_analysis_data(stock_data)
    if validation.criticals:
        logger.warning(f"数据质量校验发现严重问题: {validation.criticals}")
    if validation.quality_score < 40:
        logger.warning(f"数据质量评分过低: {validation.quality_score}/100，分析结果可靠性不足")

    search_results = search_news(f"{stock_code} 股票 最新消息")

    prompt = _build_analysis_prompt(stock_code, stock_data, search_results, mode)

    messages = [
        {
            "role": "system",
            "content": "你是一位资深的A股投资研究总监，擅长基本面、技术面、情绪面、新闻面、政策面、游资追踪和解禁监控分析。你的分析客观严谨，所有结论都有数据支撑。请始终以JSON格式返回分析结果。",
        },
        {"role": "user", "content": prompt},
    ]

    try:
        # 按 mode 动态判定档位：deep → 分层链 + 60s 预算；quick → 保底全链（今日行为）
        # 有 deadline 时用「剩余预算」收紧（deep 的 60s 会变成 ≤24s），无则 None(旧行为)
        llm_budget = _llm_budget(deadline)
        if llm_budget is not None and llm_budget < _LLM_MIN_REMAINING_S:
            logger.warning(
                f"analyze {stock_code} 预算不足: 剩余 {llm_budget:.1f}s < {_LLM_MIN_REMAINING_S}s, 不调 LLM"
            )
            return _fallback_result(
                stock_code,
                "分析预算不足(数据聚合耗时过长)",
                error_code="ANALYZE_TIMEOUT",
                degraded_reason="分析预算不足(数据聚合耗时过长)",
            )
        response_text = _call_llm(
            messages,
            temperature=0.5 if mode == "deep" else 0.3,
            task_tier="deep" if mode == "deep" else "standard",
            total_timeout=llm_budget,
        )
        result = _parse_analysis_response(response_text, stock_code)
        result = _attach_data_quality(result, stock_data)
        logger.info(
            f"analysis completed for {stock_code}: action={result['action']}, "
            f"confidence={result['confidence']}, completeness={result.get('data_completeness')}"
        )
        return result
    except Exception as e:
        logger.error(f"AI analysis failed for {stock_code}: {e}")
        return _fallback_result(stock_code, f"AI分析失败: {e}")


def quick_analysis(stock_code: str, *, deadline: float | None = None) -> dict[str, Any]:
    """快速分析（结构同 analyze_stock，deadline 语义一致）。"""
    logger.info(f"starting quick analysis for {stock_code}")

    stock_data = _gather_stock_data(stock_code, deadline=_gather_budget(deadline))
    if not stock_data:
        return _fallback_result(stock_code, "无法获取股票数据")

    search_results = search_news(f"{stock_code} 最新")

    prompt = _build_analysis_prompt(stock_code, stock_data, search_results, "quick")

    messages = [
        {
            "role": "system",
            "content": "你是一位A股投资分析师，请快速给出核心结论。以JSON格式返回，格式与深度分析相同但推理更简洁。",
        },
        {"role": "user", "content": prompt},
    ]

    try:
        # 快速分析属"中等难度结构化抽取" → standard（显式声明，等价于默认值）
        llm_budget = _llm_budget(deadline)
        if llm_budget is not None and llm_budget < _LLM_MIN_REMAINING_S:
            logger.warning(
                f"quick_analysis {stock_code} 预算不足: 剩余 {llm_budget:.1f}s < {_LLM_MIN_REMAINING_S}s, 不调 LLM"
            )
            return _fallback_result(
                stock_code,
                "分析预算不足(数据聚合耗时过长)",
                error_code="ANALYZE_TIMEOUT",
                degraded_reason="分析预算不足(数据聚合耗时过长)",
            )
        response_text = _call_llm(
            messages, temperature=0.3, task_tier="standard", total_timeout=llm_budget
        )
        result = _parse_analysis_response(response_text, stock_code)
        result = _attach_data_quality(result, stock_data)
        logger.info(
            f"quick analysis completed for {stock_code}: action={result['action']}, "
            f"completeness={result.get('data_completeness')}"
        )
        return result
    except Exception as e:
        logger.error(f"quick analysis failed for {stock_code}: {e}")
        return _fallback_result(stock_code, f"快速分析失败: {e}")


def multi_analyze(stock_code: str, mode: str = "deep", *, deadline: float | None = None) -> dict[str, Any]:
    """多智能体分析（deadline 语义同 analyze_stock）。"""
    logger.info(f"starting multi-agent {mode} analysis for {stock_code}")

    stock_data = _gather_stock_data(stock_code, deadline=_gather_budget(deadline))
    if not stock_data:
        logger.warning(f"no data gathered for {stock_code}")
        return _fallback_result(stock_code, "无法获取股票数据")

    search_results = search_news(f"{stock_code} 股票 最新消息 政策")

    prompt = _build_analysis_prompt(stock_code, stock_data, search_results, mode)

    messages = [
        {
            "role": "system",
            "content": "你是一位资深的A股投资研究总监，管理7位专业分析师团队（基本面、技术面、情绪面、新闻面、政策面、游资追踪、解禁监控）。你需要协调多空辩论和风险辩论，最终由组合经理做出A股特有约束下的决策。请始终以JSON格式返回分析结果。",
        },
        {"role": "user", "content": prompt},
    ]

    try:
        # 按 mode 动态判定档位：deep → 分层链 + 60s 预算；否则保底全链（今日行为）
        llm_budget = _llm_budget(deadline)
        if llm_budget is not None and llm_budget < _LLM_MIN_REMAINING_S:
            logger.warning(
                f"multi_analyze {stock_code} 预算不足: 剩余 {llm_budget:.1f}s < {_LLM_MIN_REMAINING_S}s, 不调 LLM"
            )
            return _fallback_result(
                stock_code,
                "分析预算不足(数据聚合耗时过长)",
                error_code="ANALYZE_TIMEOUT",
                degraded_reason="分析预算不足(数据聚合耗时过长)",
            )
        response_text = _call_llm(
            messages,
            temperature=0.5 if mode == "deep" else 0.3,
            task_tier="deep" if mode == "deep" else "standard",
            total_timeout=llm_budget,
        )
        result = _parse_analysis_response(response_text, stock_code)
        result = _attach_data_quality(result, stock_data)
        result["analysis_mode"] = "multi_agent"
        result["analyst_count"] = len(result.get("agent_opinions", []))
        logger.info(
            f"multi-agent analysis completed for {stock_code}: action={result['action']}, "
            f"analysts={result['analyst_count']}, completeness={result.get('data_completeness')}"
        )
        return result
    except Exception as e:
        logger.error(f"multi-agent analysis failed for {stock_code}: {e}")
        return _fallback_result(stock_code, f"多智能体分析失败: {e}")


def analyze_portfolio(positions: list[dict]) -> dict[str, Any]:
    logger.info(f"starting portfolio analysis for {len(positions)} positions")

    from concurrent.futures import ThreadPoolExecutor, as_completed

    # P1 修复(2026-07-29):空持仓时 min(0, 4)=0 会导致 ThreadPoolExecutor 抛 ValueError
    # 空持仓应直接返回空结构,避免无意义的线程池创建
    if not positions:
        return {
            "positions": [],
            "position_weights": {},
            "total_value": 0.0,
            "concentration_risk_level": "LOW",
            "portfolio_analysis": {},
            "timestamp": datetime.now().isoformat(),
        }

    def _analyze_one(pos: dict) -> tuple[str, dict]:
        symbol = pos.get("symbol", pos.get("code", ""))
        if not symbol:
            return ("", {
                "symbol": "", "name": pos.get("name", ""), "quantity": pos.get("quantity", 0),
                "cost_price": pos.get("cost_price", 0), "current_price": pos.get("current_price", 0),
                "profit": pos.get("profit", 0), "profit_pct": pos.get("profit_pct", 0),
                "action": "HOLD", "confidence": 0, "target_price": 0, "stop_loss_price": 0, "risk_level": "HIGH",
            })
        try:
            quotes = get_realtime_quote_tencent([symbol])
            if quotes:
                pos["current_price"] = quotes[0].get("price", pos.get("current_price", 0))
                pos["name"] = quotes[0].get("name", pos.get("name", ""))
            analysis = quick_analysis(symbol)
            return (symbol, {
                "symbol": symbol,
                "name": pos.get("name", ""),
                "quantity": pos.get("quantity", 0),
                "cost_price": pos.get("cost_price", 0),
                "current_price": pos.get("current_price", 0),
                "profit": pos.get("profit", 0),
                "profit_pct": pos.get("profit_pct", 0),
                "action": analysis.get("action", "HOLD"),
                "confidence": analysis.get("confidence", 0),
                "target_price": analysis.get("target_price", 0),
                "stop_loss_price": analysis.get("stop_loss_price", 0),
                "risk_level": analysis.get("risk_assessment", {}).get("risk_level", "MEDIUM"),
            })
        except Exception as e:
            logger.warning(f"portfolio analysis failed for {symbol}: {e}")
            return (symbol, {
                "symbol": symbol, "name": pos.get("name", ""), "quantity": pos.get("quantity", 0),
                "cost_price": pos.get("cost_price", 0), "current_price": pos.get("current_price", 0),
                "profit": pos.get("profit", 0), "profit_pct": pos.get("profit_pct", 0),
                "action": "HOLD", "confidence": 0, "target_price": 0, "stop_loss_price": 0, "risk_level": "HIGH",
            })

    position_analyses: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(len(positions), 4)) as pool:
        futures = {pool.submit(_analyze_one, pos): i for i, pos in enumerate(positions)}
        results = [None] * len(positions)
        for f in as_completed(futures):
            idx = futures[f]
            try:
                _, analysis = f.result(timeout=30)
                if analysis.get("symbol"):
                    results[idx] = analysis
            except Exception as e:
                logger.warning(f"analyze position future result failed: {e}")
    position_analyses = [r for r in results if r is not None]

    total_value = sum(
        p.get("current_price", 0) * p.get("quantity", 0)
        for p in positions
    )
    position_weights: dict[str, float] = {}
    for p in positions:
        symbol = p.get("symbol", p.get("code", ""))
        value = p.get("current_price", 0) * p.get("quantity", 0)
        position_weights[symbol] = round(value / total_value, 4) if total_value > 0 else 0

    concentration_risk = "LOW"
    max_weight = max(position_weights.values()) if position_weights else 0
    if max_weight > 0.4:
        concentration_risk = "HIGH"
    elif max_weight > 0.25:
        concentration_risk = "MEDIUM"

    portfolio_prompt = f"""你是一位专业的A股投资组合经理，现在需要分析用户的持仓组合并给出建议。

## 持仓明细
{json.dumps(position_analyses, ensure_ascii=False, indent=2)}

## 仓位权重
{json.dumps(position_weights, ensure_ascii=False, indent=2)}

## 组合统计
- 总市值: {total_value:.2f}
- 持仓数量: {len(positions)}
- 最大持仓权重: {max_weight:.2%}
- 集中度风险: {concentration_risk}

请分析以下内容并以JSON格式返回：
1. 持仓集中度风险评估
2. 板块暴露分析
3. 再平衡建议
4. 止损/止盈建议
5. 组合整体风险评分

{{
  "concentration_risk": {{
    "level": "LOW/MEDIUM/HIGH",
    "max_weight": {max_weight},
    "overweight_positions": ["权重过高的股票代码"],
    "suggestion": "集中度风险建议"
  }},
  "sector_exposure": {{
    "sectors": [
      {{"name": "板块名", "weight": 0.0-1.0, "risk": "LOW/MEDIUM/HIGH"}}
    ],
    "concentrated_sectors": ["过度集中的板块"],
    "suggestion": "板块暴露建议"
  }},
  "rebalancing": [
    {{"symbol": "股票代码", "action": "REDUCE/INCREASE/EXIT", "reason": "原因", "target_weight": 0.0-1.0}}
  ],
  "stop_loss_take_profit": [
    {{"symbol": "股票代码", "current_price": 当前价, "stop_loss": 止损价, "take_profit": 止盈价, "reason": "原因"}}
  ],
  "overall_risk_score": {{
    "score": 0-100,
    "level": "LOW/MEDIUM/HIGH",
    "summary": "组合整体风险评估",
    "key_risks": ["风险1", "风险2"],
    "suggestions": ["建议1", "建议2"]
  }}
}}"""

    messages = [
        {
            "role": "system",
            "content": "你是一位专业的A股投资组合经理，擅长组合风险管理和资产配置。请以JSON格式返回分析结果。",
        },
        {"role": "user", "content": portfolio_prompt},
    ]

    degraded = False
    try:
        # 组合风险评估属"结构化抽取/中等分析" → standard（显式声明，等价于默认值）
        response_text = _call_llm(messages, temperature=0.3, task_tier="standard")
        try:
            portfolio_result = json.loads(response_text)
        except json.JSONDecodeError:
            start = response_text.find("{")
            end = response_text.rfind("}") + 1
            if start >= 0 and end > start:
                portfolio_result = json.loads(response_text[start:end])
            else:
                portfolio_result = {}
    except Exception as e:
        logger.error(f"portfolio AI analysis failed: {e}")
        portfolio_result = {}
        degraded = True

    return {
        "positions": position_analyses,
        "position_weights": position_weights,
        "total_value": total_value,
        "concentration_risk_level": concentration_risk,
        "portfolio_analysis": portfolio_result,
        "timestamp": datetime.now().isoformat(),
        # 阶段四:诚实失败标记
        "degraded": degraded,
        "error_code": "LLM_ALL_PROVIDERS_FAILED" if degraded else "",
        "degraded_reason": "组合 AI 分析失败,所有 Provider 均不可用" if degraded else "",
    }


def get_market_outlook() -> dict[str, Any]:
    logger.info("starting market outlook analysis")

    from src.core.data_source_v2 import _parallel_fetch

    def _fetch_indices():
        try:
            return get_index_realtime()
        except Exception:
            return None

    def _fetch_northbound():
        try:
            return get_northbound_flow_realtime()
        except Exception:
            return None

    def _fetch_sectors():
        try:
            return get_sector_ranking()
        except Exception:
            return None

    def _fetch_news():
        try:
            return get_global_news()
        except Exception:
            return None

    fetched = _parallel_fetch([
        ("indices", _fetch_indices),
        ("northbound", _fetch_northbound),
        ("sectors", _fetch_sectors),
        ("news", _fetch_news),
    ])

    market_data: dict[str, Any] = {}
    if fetched.get("indices"):
        market_data["indices"] = fetched["indices"]
    if fetched.get("northbound"):
        market_data["northbound_flow"] = fetched["northbound"]
    if fetched.get("sectors"):
        sectors = fetched["sectors"]
        market_data["hot_sectors"] = sectors[:10]
        market_data["cold_sectors"] = sectors[-5:] if len(sectors) > 10 else []
    if fetched.get("news"):
        market_data["global_news"] = fetched["news"][:8]

    if not market_data:
        return {
            "outlook": "UNKNOWN",
            "confidence": 0.0,
            "summary": "无法获取市场数据",
            "timestamp": datetime.now().isoformat(),
        }

    outlook_prompt = f"""你是一位专业的A股市场策略分析师，请根据以下市场数据给出今日市场展望。

## 市场数据
{json.dumps(market_data, ensure_ascii=False, indent=2)}

请以JSON格式返回市场展望：

{{
  "outlook": "BULLISH/BEARISH/NEUTRAL",
  "confidence": 0.0-1.0,
  "summary": "市场整体展望概述",
  "index_analysis": [
    {{"name": "指数名称", "change_pct": 涨跌幅, "trend": "UP/DOWN/FLAT", "comment": "点评"}}
  ],
  "sector_rotation": {{
    "hot_sectors": ["热门板块1", "热门板块2", "热门板块3"],
    "cold_sectors": ["冷门板块1", "冷门板块2"],
    "rotation_signal": "板块轮动信号描述"
  }},
  "capital_flow": {{
    "northbound": "北向资金流向描述",
    "signal": "INFLOW/OUTFLOW/NEUTRAL"
  }},
  "risk_alerts": ["风险提示1", "风险提示2"],
  "opportunities": ["机会1", "机会2"],
  "strategy": "操作策略建议"
}}"""

    messages = [
        {
            "role": "system",
            "content": "你是一位专业的A股市场策略分析师，擅长大盘走势判断和板块轮动分析。请以JSON格式返回分析结果。",
        },
        {"role": "user", "content": outlook_prompt},
    ]

    degraded = False
    try:
        response_text = _call_llm(messages, temperature=0.3, json_mode=True, task_tier="standard")
        try:
            outlook_result = json.loads(response_text)
        except json.JSONDecodeError:
            start = response_text.find("{")
            end = response_text.rfind("}") + 1
            if start >= 0 and end > start:
                outlook_result = json.loads(response_text[start:end])
            else:
                outlook_result = {}
    except Exception as e:
        logger.warning(f"market outlook json_mode failed: {e}, retrying without json_mode")
        try:
            response_text = _call_llm(messages, temperature=0.3, json_mode=False, task_tier="standard")
            start = response_text.find("{")
            end = response_text.rfind("}") + 1
            if start >= 0 and end > start:
                outlook_result = json.loads(response_text[start:end])
            else:
                outlook_result = {}
        except Exception as e2:
            logger.error(f"market outlook AI analysis failed: {e2}")
            outlook_result = {}
            degraded = True

    return {
        "market_data": market_data,
        "outlook_analysis": outlook_result,
        "timestamp": datetime.now().isoformat(),
        # 阶段四:诚实失败标记
        "degraded": degraded,
        "error_code": "LLM_ALL_PROVIDERS_FAILED" if degraded else "",
        "degraded_reason": "市场展望 AI 分析失败,所有 Provider 均不可用" if degraded else "",
    }
