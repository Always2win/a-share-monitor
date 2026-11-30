import datetime
import json
import os
import time
import requests

# 北京时间时区
BJT = datetime.timezone(datetime.timedelta(hours=8))

# 宏观政策底与回本闸门
POLICY_FLOORS = {
    "sh000001": {"name": "上证指数", "floor": 3470.0},
    "sz399006": {"name": "创业板指", "floor": 2190.0},
}
PROFIT_GATES = [180000.0, 210000.0, 226000.0, 246943.35]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}


def now_bjt() -> datetime.datetime:
    return datetime.datetime.now(BJT)


def send_feishu_card(webhook: str, title: str, lines: list[str], color: str = "blue"):
    """发送飞书互动卡片（标题自动带关键词「盯盘」以通过安全校验）"""
    if not webhook:
        print(f"[未配置WEBHOOK] {title}\n" + "\n".join(lines))
        return

    safe_title = title if "盯盘" in title else f"盯盘 | {title}"
    payload = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": safe_title},
                "template": color,
            },
            "elements": [
                {"tag": "markdown", "content": "\n".join(lines)},
                {
                    "tag": "note",
                    "elements": [
                        {
                            "tag": "plain_text",
                            "content": f"触发时间：{now_bjt().strftime('%Y-%m-%d %H:%M:%S')} (北京时间)",
                        }
                    ],
                },
            ],
        },
    }
    try:
        resp = requests.post(webhook, json=payload, timeout=10)
        print(f"[飞书推送] {safe_title} -> status={resp.status_code}")
    except Exception as e:
        print(f"[飞书推送失败] {e}")


def fetch_realtime_quotes(symbols: list[str]) -> dict:
    """从腾讯财经批量拉取实时行情"""
    if not symbols:
        return {}
    url = f"https://qt.gtimg.cn/q={','.join(symbols)}"
    result = {}
    for _ in range(3):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=10)
            resp.encoding = "gbk"
            for line in resp.text.strip().splitlines():
                if '="' not in line:
                    continue
                key_part, val_part = line.split('="', 1)
                sym = key_part.replace("v_", "").strip()
                parts = val_part.rstrip('";').split("~")
                if len(parts) < 35:
                    continue
                price = float(parts[3]) if parts[3] else 0.0
                prev_close = float(parts[4]) if parts[4] else 0.0
                open_p = float(parts[5]) if parts[5] else 0.0
                high = float(parts[33]) if parts[33] else price
                low = float(parts[34]) if parts[34] else price
                pct = (
                    ((price - prev_close) / prev_close * 100.0)
                    if prev_close > 0 and price > 0
                    else (float(parts[32]) if parts[32] else 0.0)
                )
                result[sym] = {
                    "name": parts[1],
                    "price": price if price > 0 else prev_close,
                    "prev_close": prev_close,
                    "open": open_p,
                    "high": high if high > 0 else (price if price > 0 else prev_close),
                    "low": low if low > 0 else (price if price > 0 else prev_close),
                    "pct": round(pct, 2),
                    "time_str": parts[30],  # YYYYMMDDHHMMSS
                }
            return result
        except Exception as e:
            print(f"[行情拉取重试] {e}")
            time.sleep(2)
    return result


def fetch_hist_closes(symbol: str, today_dash: str) -> list[float]:
    """拉取历史日线收盘价（剔除当日未收盘K线），腾讯主通道 + 东财备用"""
    # 1. 腾讯财经日线
    try:
        url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,20,qfq"
        resp = requests.get(url, headers=HEADERS, timeout=10)
        data = resp.json().get("data", {}).get(symbol, {})
        klines = data.get("qfqday") or data.get("day") or []
        closes = [float(k[2]) for k in klines if len(k) >= 3 and k[0] < today_dash]
        if len(closes) >= 5:
            return closes
    except Exception as e:
        print(f"[腾讯K线异常] {symbol}: {e}")

    # 2. 东方财富备用通道
    try:
        secid = f"1.{symbol[2:]}" if symbol.startswith("sh") else f"0.{symbol[2:]}"
        url = (
            "https://push2his.eastmoney.com/api/qt/stock/kline/get"
            f"?secid={secid}&fields1=f1,f2,f3&fields2=f51,f52,f53,f54,f55"
            "&klt=101&fqt=1&end=20500101&lmt=20"
        )
        resp = requests.get(url, headers=HEADERS, timeout=10)
        klines = resp.json().get("data", {}).get("klines", [])
        closes = []
        for row in klines:
            cols = row.split(",")
            if len(cols) >= 3 and cols[0] < today_dash:
                closes.append(float(cols[2]))
        return closes
    except Exception as e:
        print(f"[东财K线异常] {symbol}: {e}")
        return []


def calc_dynamic_ma(hist_closes: list[float], cur_price: float, n: int):
    if len(hist_closes) < n - 1 or cur_price <= 0:
        return None
    return round((sum(hist_closes[-(n - 1) :]) + cur_price) / n, 3)


def calc_5d_return(hist_closes: list[float], cur_price: float):
    if len(hist_closes) < 5 or cur_price <= 0 or hist_closes[-5] <= 0:
        return None
    return round((cur_price - hist_closes[-5]) / hist_closes[-5] * 100.0, 2)


def is_trading_day(quotes: dict, today_compact: str) -> bool:
    """通过核心标的实时时间戳确认今日是否为A股真实交易日（自动绕过法定节假日）"""
    for sym in ("sh000001", "sh600584", "sz159915"):
        q = quotes.get(sym)
        if q and str(q.get("time_str", "")).startswith(today_compact):
            return True
    return False


def calc_portfolio_snapshot(cfg: dict, quotes: dict) -> dict:
    stock_mv = 0.0
    etf_mv = 0.0
    day_pnl = 0.0

    for sym, info in cfg.get("legacy_stocks", {}).items():
        shares = int(info.get("shares", 0))
        if shares <= 0 or sym not in quotes:
            continue
        q = quotes[sym]
        stock_mv += q["price"] * shares
        day_pnl += (q["price"] - q["prev_close"]) * shares

    for sym, info in cfg.get("etfs", {}).items():
        shares = int(info.get("shares", 0))
        if shares <= 0 or sym not in quotes:
            continue
        q = quotes[sym]
        etf_mv += q["price"] * shares
        day_pnl += (q["price"] - q["prev_close"]) * shares

    bullet_cash = float(cfg.get("etf_bullet_cash", 0.0))
    defense_cash = float(cfg.get("defense_cash", 0.0))
    total_assets = stock_mv + etf_mv + bullet_cash + defense_cash
    return {
        "stock_mv": stock_mv,
        "etf_mv": etf_mv,
        "bullet_cash": bullet_cash,
        "defense_cash": defense_cash,
        "total_cash": bullet_cash + defense_cash,
        "total_assets": total_assets,
        "day_pnl": day_pnl,
    }


def evaluate_macro(quotes: dict) -> dict:
    sh = quotes.get("sh000001", {})
    cyb = quotes.get("sz399006", {})
    sh_p = sh.get("price", 0.0)
    cyb_p = cyb.get("price", 0.0)
    sh_dist = ((sh_p - 3470.0) / 3470.0 * 100.0) if sh_p > 0 else 99.0
    cyb_dist = ((cyb_p - 2190.0) / 2190.0 * 100.0) if cyb_p > 0 else 99.0

    red_fuse = (sh_dist <= -1.0) or (cyb_dist <= -1.0)
    yellow_alert = (not red_fuse) and ((sh_dist <= 2.0) or (cyb_dist <= 2.0))
    return {
        "sh_p": sh_p,
        "cyb_p": cyb_p,
        "sh_dist": round(sh_dist, 2),
        "cyb_dist": round(cyb_dist, 2),
        "red_fuse": red_fuse,
        "yellow_alert": yellow_alert,
        "allow_buy": not (red_fuse or yellow_alert),
    }


def build_premarket_card(cfg: dict, quotes: dict, hist_map: dict, is_test: bool = False):
    snap = calc_portfolio_snapshot(cfg, quotes)
    macro = evaluate_macro(quotes)
    lines = [
        f"**账户快照**：总资产约 **{snap['total_assets']:,.2f} 元**｜老股 {snap['stock_mv']:,.0f}｜ETF {snap['etf_mv']:,.0f}｜现金 {snap['total_cash']:,.0f}（子弹 {snap['bullet_cash']:,.0f}）",
        f"**政策底安全垫**：上证 {macro['sh_p']:.1f}（距3470 **{macro['sh_dist']:+.2f}%**）｜创业板 {macro['cyb_p']:.1f}（距2190 **{macro['cyb_dist']:+.2f}%**）",
        "---",
        "**🎯 今日双 ETF 回调低吸参考价（盘中触及且拐头+0.3%自动报警）**：",
    ]

    for sym, info in cfg.get("etfs", {}).items():
        q = quotes.get(sym)
        if not q:
            continue
        prev_c = q["prev_close"]
        dip_2pct = prev_c * 0.98
        ma5 = calc_dynamic_ma(hist_map.get(sym, []), q["price"], 5)
        ma5_str = f"{ma5:.3f}" if ma5 else "--"
        lines.append(
            f"- **{info['name']}({sym[2:]})**：昨收 {prev_c:.3f}｜**-2%低吸价 {dip_2pct:.3f}**｜MA5参考 {ma5_str}"
        )

    lines.append("---")
    lines.append("**🛡️ 今日老股冲高减仓 / 破位防守价**：")
    for sym, info in cfg.get("legacy_stocks", {}).items():
        shares = int(info.get("shares", 0))
        if shares <= 0 or sym not in quotes:
            continue
        q = quotes[sym]
        peak = max(float(info.get("peak", 0.0)), q["high"], q["price"])
        dd_rate = 0.07 if info.get("special_protect") else 0.05
        stop_p = peak * (1.0 - dd_rate)
        ma_n = 10 if info.get("special_protect") else 5
        ma_val = calc_dynamic_ma(hist_map.get(sym, []), q["price"], ma_n)
        ma_str = f"MA{ma_n}={ma_val:.2f}" if ma_val else f"MA{ma_n}=--"
        if info.get("group") == "A":
            surge_p = q["prev_close"] * 1.07
            lines.append(
                f"- **{info['name']}**({shares}股)：冲高减价 **{surge_p:.2f}**｜防守价 **{stop_p:.2f}** & 破{ma_str}"
            )
        else:
            tag = " [情绪宽阈值]" if info.get("special_protect") else ""
            lines.append(
                f"- **{info['name']}**({shares}股){tag}：防守价 **{stop_p:.2f}** & 破{ma_str}"
            )

    title = "🧪 盯盘系统联调测试成功" if is_test else "🌅 盯盘｜今日作战价位卡"
    color = "green" if is_test else "blue"
    return title, lines, color


def run_intraday_checks(
    cfg: dict,
    quotes: dict,
    hist_map: dict,
    sent_alerts: set,
    etf_session_low: dict,
    webhook: str,
    now_hm: str,
):
    snap = calc_portfolio_snapshot(cfg, quotes)
    macro = evaluate_macro(quotes)

    # === 引擎 3：宏观政策底 & 盈利退场闸门 ===
    if macro["red_fuse"] and ("macro", "red") not in sent_alerts:
        sent_alerts.add(("macro", "red"))
        send_feishu_card(
            webhook,
            "🚨 盯盘红色熔断｜跌破政策底",
            [
                f"上证指数：{macro['sh_p']:.2f}（距3470 **{macro['sh_dist']:+.2f}%**）",
                f"创业板指：{macro['cyb_p']:.2f}（距2190 **{macro['cyb_dist']:+.2f}%**）",
                "**指令**：冻结一切 ETF 加仓动作，启动防守降仓预案！",
            ],
            color="red",
        )
    elif macro["yellow_alert"] and ("macro", "yellow") not in sent_alerts:
        sent_alerts.add(("macro", "yellow"))
        send_feishu_card(
            webhook,
            "⚠️ 盯盘黄色警戒｜逼近政策底",
            [
                f"上证指数：{macro['sh_p']:.2f}（距3470 **{macro['sh_dist']:+.2f}%**）",
                f"创业板指：{macro['cyb_p']:.2f}（距2190 **{macro['cyb_dist']:+.2f}%**）",
                "**指令**：暂停 ETF 常规买单，普通老股移动防守线自动收紧至 **-3.5%**。",
            ],
            color="orange",
        )

    for gate in PROFIT_GATES:
        if snap["total_assets"] >= gate and ("profit", gate) not in sent_alerts:
            sent_alerts.add(("profit", gate))
            send_feishu_card(
                webhook,
                f"🎉 盯盘里程碑｜总资产突破 {gate/10000:.1f} 万",
                [
                    f"当前估算总资产：**{snap['total_assets']:,.2f} 元**",
                    "**指令**：已触达阶段锁利闸门，建议按计划逐级降仓锁定胜果！",
                ],
                color="green",
            )

    # 避开 09:30~09:33 开盘瞬间毛刺
    if now_hm < "09:33":
        return

    # === 引擎 1：老股「不猜顶、无痛退场」 ===
    for sym, info in cfg.get("legacy_stocks", {}).items():
        shares = int(info.get("shares", 0))
        if shares <= 0 or sym not in quotes:
            continue
        q = quotes[sym]
        price = q["price"]
        pct = q["pct"]
        day_high = max(q["high"], price)
        peak = max(float(info.get("peak", 0.0)), day_high)

        # 信号 1A：A组冲高顺手减仓（涨>=7%，或冲高>=5%后回落>=3%）
        if info.get("group") == "A" and (sym, "surge_trim") not in sent_alerts:
            day_high_pct = (
                (day_high - q["prev_close"]) / q["prev_close"] * 100.0
                if q["prev_close"] > 0
                else 0.0
            )
            intraday_pullback = (
                (day_high - price) / day_high * 100.0 if day_high > 0 else 0.0
            )
            if pct >= 7.0 or (day_high_pct >= 5.0 and intraday_pullback >= 3.0):
                sent_alerts.add((sym, "surge_trim"))
                trim_n = int(info.get("trim_shares", 100))
                reason = (
                    f"盘中大涨 **{pct:+.2f}%**"
                    if pct >= 7.0
                    else f"冲高 +{day_high_pct:.2f}% 后回落 {intraday_pullback:.2f}%"
                )
                send_feishu_card(
                    webhook,
                    f"🟢 盯盘减仓信号｜{info['name']} 冲高顺手落袋",
                    [
                        f"**标的**：{info['name']}（{sym[2:]}）现价 **{price:.2f} 元**（{reason}）",
                        f"**操作指令**：建议顺手卖出 **{trim_n} 股**（约回笼 **{trim_n * price:,.0f} 元**），留底仓继续跑，资金转入 ETF 子弹池。",
                    ],
                    color="orange",
                )

        # 信号 1B：移动防守止盈（高点回撤 + 破均线）
        if (sym, "trailing_stop") not in sent_alerts:
            dd = ((peak - price) / peak * 100.0) if peak > 0 else 0.0
            if info.get("special_protect"):
                dd_thresh, ma_n = 7.0, 10
            else:
                dd_thresh = 3.5 if macro["yellow_alert"] else 5.0
                ma_n = 5
            ma_val = calc_dynamic_ma(hist_map.get(sym, []), price, ma_n)
            if dd >= dd_thresh and ma_val is not None and price < ma_val:
                sent_alerts.add((sym, "trailing_stop"))
                if info.get("group") == "A":
                    sell_n = max(100, (shares // 2 // 100) * 100)
                    action = f"卖出一半剩余仓位（**{sell_n} 股**，约 {sell_n * price:,.0f} 元）"
                else:
                    action = f"清仓了结全部 **{shares} 股**（约 {shares * price:,.0f} 元）"
                send_feishu_card(
                    webhook,
                    f"🟡 盯盘防守信号｜{info['name']} 破位止盈",
                    [
                        f"**标的**：{info['name']}（{sym[2:]}）现价 **{price:.2f} 元**（当日 {pct:+.2f}%）",
                        f"**触发依据**：较反弹高点 {peak:.2f} 回撤 **-{dd:.2f}%**，且跌破 MA{ma_n}（{ma_val:.2f}）",
                        f"**操作指令**：建议{action}，资金归入 ETF 子弹池。",
                    ],
                    color="orange",
                )

    # === 引擎 2：双 ETF「盘中回踩企稳低吸 + 成熟期网格/止损」 ===
    etf_items = []
    for sym, info in cfg.get("etfs", {}).items():
        if sym not in quotes:
            continue
        q = quotes[sym]
        cur_mv = int(info.get("shares", 0)) * q["price"]
        target_mv = snap["total_assets"] * float(info.get("target_weight", 0.3))
        gap_ratio = ((target_mv - cur_mv) / target_mv) if target_mv > 0 else 0.0
        etf_items.append((gap_ratio, sym, info, q, cur_mv, target_mv))
    # 按缺口比例从大到小排序
    etf_items.sort(key=lambda x: x[0], reverse=True)

    for rank, (gap_ratio, sym, info, q, cur_mv, target_mv) in enumerate(etf_items, 1):
        price = q["price"]
        pct = q["pct"]
        low = min(etf_session_low.get(sym, q["low"]), q["low"], price)
        etf_session_low[sym] = low
        rebound = ((price - low) / low * 100.0) if low > 0 else 0.0
        ma5 = calc_dynamic_ma(hist_map.get(sym, []), price, 5)

        # 2A. 过渡期回调低吸（子弹>=5000、允许买入、09:40后、单日只推一次主买点）
        if (
            macro["allow_buy"]
            and snap["bullet_cash"] >= 5000.0
            and gap_ratio > 0.05
            and now_hm >= "09:40"
            and (sym, "etf_dip_buy") not in sent_alerts
        ):
            hit_dip = (pct <= -2.0) or (ma5 is not None and price < ma5 and pct <= 0.5)
            if hit_dip and rebound >= 0.3:
                sent_alerts.add((sym, "etf_dip_buy"))
                buy_amt = 5000.0
                prio = "【当前首选】" if rank == 1 else "【次选】"
                send_feishu_card(
                    webhook,
                    f"🛒 盯盘低吸信号｜{info['name']} 盘中回踩企稳",
                    [
                        f"**标的**：{prio} {info['name']}（{sym[2:]}）现价 **{price:.3f} 元**（当日 {pct:+.2f}%）",
                        f"**企稳确认**：盘中最低 {low:.3f}，已反抽 **+{rebound:.2f}%**｜MA5={ma5 if ma5 else '--'}",
                        f"**操作指令**：建议动用子弹池买入 **{buy_amt:,.0f} 元**（约 {int(buy_amt / price // 100 * 100)} 股），单日最多买 1 笔防接飞刀。",
                    ],
                    color="green",
                )

        # 2B. 成熟期持仓风控（建仓后自动生效）
        shares = int(info.get("shares", 0))
        avg_cost = float(info.get("avg_cost", 0.0))
        if shares > 0 and avg_cost > 0:
            ref_high = max(avg_cost, float(info.get("peak", avg_cost)), q["high"])
            dd_etf = (ref_high - price) / ref_high * 100.0
            if dd_etf >= 12.0 and (sym, "etf_stop_12") not in sent_alerts:
                sent_alerts.add((sym, "etf_stop_12"))
                send_feishu_card(
                    webhook,
                    f"🚨 盯盘硬止损｜{info['name']} 回撤达 -12%",
                    [
                        f"现价 **{price:.3f}**，较参考位 {ref_high:.3f} 回撤 **-{dd_etf:.2f}%**",
                        "**指令**：触发硬防守清退线，请果断减退保本金！",
                    ],
                    color="red",
                )
            elif dd_etf >= 6.0 and (sym, "etf_stop_6") not in sent_alerts:
                sent_alerts.add((sym, "etf_stop_6"))
                send_feishu_card(
                    webhook,
                    f"⚠️ 盯盘止损线｜{info['name']} 回撤达 -6%",
                    [
                        f"现价 **{price:.3f}**，较参考位 {ref_high:.3f} 回撤 **-{dd_etf:.2f}%**",
                        "**指令**：触发紧凑防守线，建议先减半仓防守。",
                    ],
                    color="orange",
                )

            # 深跌网格补仓（动用防守网格池）
            if macro["allow_buy"] and snap["defense_cash"] >= 20000.0:
                if dd_etf >= 14.0 and (sym, "grid_buy_2") not in sent_alerts:
                    sent_alerts.add((sym, "grid_buy_2"))
                    send_feishu_card(
                        webhook,
                        f"🧱 盯盘网格2档｜{info['name']} 深跌 -14%",
                        [
                            f"现价 **{price:.3f}**，建议动用防守池第2档资金补仓 **5,000 元**。"
                        ],
                        color="green",
                    )
                elif dd_etf >= 7.0 and (sym, "grid_buy_1") not in sent_alerts:
                    sent_alerts.add((sym, "grid_buy_1"))
                    send_feishu_card(
                        webhook,
                        f"🧱 盯盘网格1档｜{info['name']} 回调 -7%",
                        [
                            f"现价 **{price:.3f}**，建议动用防守池第1档资金补仓 **5,000 元**。"
                        ],
                        color="green",
                    )

        # 网格高抛落袋（+8%）
        grid_shares = int(info.get("grid_shares", 0))
        grid_cost = float(info.get("grid_cost", 0.0))
        if grid_shares > 0 and grid_cost > 0:
            grid_gain = (price - grid_cost) / grid_cost * 100.0
            if grid_gain >= 8.0 and (sym, "grid_sell") not in sent_alerts:
                sent_alerts.add((sym, "grid_sell"))
                send_feishu_card(
                    webhook,
                    f"💰 盯盘网格止盈｜{info['name']} 网格反弹 +{grid_gain:.2f}%",
                    [
                        f"现价 **{price:.3f}**（网格成本 {grid_cost:.3f}）",
                        f"**指令**：卖出网格仓 **{grid_shares} 股**，现金原路还回 30% 防守池！",
                    ],
                    color="green",
                )


def send_routine_report(
    report_type: str, cfg: dict, quotes: dict, hist_map: dict, webhook: str
):
    snap = calc_portfolio_snapshot(cfg, quotes)
    macro = evaluate_macro(quotes)

    if report_type == "midday":
        # 找出离触发线最近的前2只老股
        ranked = []
        for sym, info in cfg.get("legacy_stocks", {}).items():
            if int(info.get("shares", 0)) <= 0 or sym not in quotes:
                continue
            q = quotes[sym]
            ranked.append((q["pct"], info["name"], q["price"]))
        ranked.sort(key=lambda x: abs(x[0]), reverse=True)
        top_str = "｜".join([f"{n} {p:.2f}({pct:+.2f}%)" for pct, n, p in ranked[:3]])
        lines = [
            f"**估算总资产**：**{snap['total_assets']:,.2f} 元**（当日参考盈亏 **{snap['day_pnl']:+,.0f} 元**）",
            f"**政策底距离**：上证 {macro['sh_dist']:+.2f}%｜创业板 {macro['cyb_dist']:+.2f}%",
            f"**双 ETF 实况**：创业板ETF {quotes.get('sz159915', {}).get('pct', 0):+.2f}%｜半导体ETF {quotes.get('sh512480', {}).get('pct', 0):+.2f}%",
            f"**波动居前老股**：{top_str or '无'}",
        ]
        send_feishu_card(webhook, "🕛 盯盘午报｜盘中极简巡检", lines, color="blue")

    elif report_type == "decision_1430":
        actions = []
        # 1. 弱股同步置换检查
        etf_5d = [
            calc_5d_return(hist_map.get(s, []), quotes[s]["price"])
            for s in cfg.get("etfs", {})
            if s in quotes
        ]
        etf_5d = [x for x in etf_5d if x is not None]
        avg_etf_5d = sum(etf_5d) / len(etf_5d) if etf_5d else None
        etf_dipping = any(
            quotes.get(s, {}).get("pct", 0) <= -2.0 for s in cfg.get("etfs", {})
        )
        if avg_etf_5d is not None and etf_dipping and macro["allow_buy"]:
            for sym, info in cfg.get("legacy_stocks", {}).items():
                if int(info.get("shares", 0)) <= 0 or sym not in quotes:
                    continue
                s_5d = calc_5d_return(hist_map.get(sym, []), quotes[sym]["price"])
                if s_5d is not None and (avg_etf_5d - s_5d) >= 5.0:
                    trim_n = int(info.get("trim_shares", 100))
                    actions.append(
                        f"🟠 **弱股同步置换**：{info['name']} 5日跑输双ETF超5%，可卖 **{trim_n} 股**并等额买入回调中的 ETF"
                    )

        # 2. 防踏空兜底买点检查
        if macro["allow_buy"] and snap["bullet_cash"] >= 15000.0:
            for sym, info in cfg.get("etfs", {}).items():
                q = quotes.get(sym)
                if q and -1.0 <= q["pct"] <= 1.5:
                    actions.append(
                        f"🟢 **防踏空小步试水**：子弹池已满 1.5 万且 {info['name']} 走势温和（{q['pct']:+.2f}%），若连续5日未等到回调可先打入 **5,000 元**底仓"
                    )
                    break

        if not actions:
            actions.append("✅ **尾盘无新增强制操作**：保持现状，安心等待，14:45 记得做逆回购。")

        lines = [
            f"**估算总资产**：**{snap['total_assets']:,.2f} 元**（当日参考盈亏 **{snap['day_pnl']:+,.0f} 元**）",
            f"**双 ETF 尾盘**：创业板ETF {quotes.get('sz159915', {}).get('price', 0):.3f}（{quotes.get('sz159915', {}).get('pct', 0):+.2f}%）｜半导体ETF {quotes.get('sh512480', {}).get('price', 0):.3f}（{quotes.get('sh512480', {}).get('pct', 0):+.2f}%）",
            "---",
            *actions,
        ]
        send_feishu_card(webhook, "⏰ 盯盘｜14:30 核心决策播报", lines, color="blue")

    elif report_type == "repo_1445":
        idle = int(snap["total_cash"] // 1000 * 1000)
        if idle < 1000:
            return
        is_thu = now_bjt().weekday() == 3
        thu_tip = (
            "\n🔥 **今天周四！买 1 天期国债逆回购可享 3 天周末利息，千万别漏！**"
            if is_thu
            else ""
        )
        lines = [
            f"当前可用闲置现金约 **{snap['total_cash']:,.2f} 元**（可挂 **{idle:,} 元**）。",
            "**操作指令**：若今天不再买 ETF，请在 **15:25 前**在兴业证券卖出 1 天期国债逆回购（深市 `131810` 或沪市 `204001`）躺赚隔夜息。"
            + thu_tip,
        ]
        send_feishu_card(webhook, "💸 盯盘｜14:45 逆回购生息提醒", lines, color="blue")


def main():
    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    raw_cfg = os.environ.get("PORTFOLIO_JSON", "").strip()
    run_mode = os.environ.get("RUN_MODE", "test").strip().lower()

    if not raw_cfg:
        send_feishu_card(
            webhook, "⚠️ 盯盘配置缺失", ["未读取到 `PORTFOLIO_JSON` Secret，请检查 GitHub 仓库配置。"], "red"
        )
        return

    try:
        cfg = json.loads(raw_cfg)
    except Exception as e:
        send_feishu_card(
            webhook, "⚠️ 盯盘JSON格式错误", [f"`PORTFOLIO_JSON` 解析失败：`{e}`"], "red"
        )
        return

    all_symbols = (
        list(POLICY_FLOORS.keys())
        + list(cfg.get("etfs", {}).keys())
        + list(cfg.get("legacy_stocks", {}).keys())
    )
    today_dash = now_bjt().strftime("%Y-%m-%d")
    today_compact = now_bjt().strftime("%Y%m%d")

    # 拉取历史收盘价用于 MA5 / MA10 / 5日涨幅
    hist_map = {sym: fetch_hist_closes(sym, today_dash) for sym in all_symbols if sym not in POLICY_FLOORS}

    # === 联调测试模式：立即拉一次行情并推飞书 ===
    if run_mode == "test":
        quotes = fetch_realtime_quotes(all_symbols)
        title, lines, color = build_premarket_card(cfg, quotes, hist_map, is_test=True)
        send_feishu_card(webhook, title, lines, color)
        return

    # 周末直接退出
    if now_bjt().weekday() >= 5:
        print("周末休市，退出。")
        return

    # 设定本场次运行结束时间
    end_hm = "11:32" if run_mode == "morning" else "15:02"
    sent_alerts = set()
    etf_session_low = {}
    premarket_sent = False
    midday_sent = False
    decision_sent = False
    repo_sent = False
    trading_confirmed = False

    print(f"启动盯盘模式：{run_mode}，将持续运行至北京时间 {end_hm}")

    while True:
        cur = now_bjt()
        hm = cur.strftime("%H:%M")
        if hm > end_hm:
            print(f"到达收盘时间 {hm}，安全退出。")
            break

        # 早盘等待到 09:15 后再拉行情；午盘等待到 12:59
        if run_mode == "morning" and hm < "09:15":
            time.sleep(20)
            continue
        if run_mode == "afternoon" and hm < "12:59":
            time.sleep(20)
            continue

        quotes = fetch_realtime_quotes(all_symbols)
        if not quotes:
            time.sleep(30)
            continue

        # 法定节假日自动静默退出校验
        if not trading_confirmed:
            if is_trading_day(quotes, today_compact):
                trading_confirmed = True
            else:
                if (run_mode == "morning" and hm >= "09:32") or (
                    run_mode == "afternoon" and hm >= "13:05"
                ):
                    print("检测到今日为法定节假日休市，静默退出。")
                    break
                time.sleep(30)
                continue

        # 09:15~09:35 盘前作战价位卡
        if run_mode == "morning" and not premarket_sent and "09:15" <= hm <= "09:35":
            title, lines, color = build_premarket_card(cfg, quotes, hist_map)
            send_feishu_card(webhook, title, lines, color)
            premarket_sent = True

        # 交易时段内实时巡检
        in_session = ("09:30" <= hm <= "11:30") or ("13:00" <= hm <= "15:00")
        if in_session:
            run_intraday_checks(
                cfg, quotes, hist_map, sent_alerts, etf_session_low, webhook, hm
            )

        # 固定节点播报
        if run_mode == "morning" and not midday_sent and hm >= "11:25":
            send_routine_report("midday", cfg, quotes, hist_map, webhook)
            midday_sent = True
        if run_mode == "afternoon" and not decision_sent and hm >= "14:30":
            send_routine_report("decision_1430", cfg, quotes, hist_map, webhook)
            decision_sent = True
        if run_mode == "afternoon" and not repo_sent and hm >= "14:45":
            send_routine_report("repo_1445", cfg, quotes, hist_map, webhook)
            repo_sent = True

        time.sleep(60)


if __name__ == "__main__":
    main()
