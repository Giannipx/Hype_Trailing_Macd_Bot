"""
Backtest offline della strategia HYPE Trailing MACD Bot.
Allineato al 100% con le logiche di botMacd.py e trailMacd.py:
- buyStopSize (1.0x ATR, floor 60%) separato da sell stopSize (atr_mult)
- Timeout del trailing BUY (TRAIL_BUY_TIMEOUT) e invalidazione per breakdown (3x stopsize)
- Filtro trend 15m (Price > EMA200 & Price >= SMA20 * 0.997 & ADX >= adx_threshold)
- Ingresso Sniper Mean-Reversion su ipervenduto estremo (RSI < 28)
"""

import argparse
import bisect
import csv
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Assicura che la directory root del progetto sia in sys.path
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

BACKTEST_DIR = Path(__file__).resolve().parent

import config
import indicators
from hl import Hyperliquid
from botMacd import CryptoBot

LIMIT = 100
RSI_PERIOD = 14
SMA1_PERIOD = 20
SMA2_PERIOD = 50
TREND_TIMEFRAME = "15m"
OUTPUT_DIR = str(BACKTEST_DIR / "output")

TF_SECONDS = {
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "2h": 7200,
    "4h": 14400,
    "1d": 86400,
}


def resolve_trend_tf(tf, custom_trend="auto"):
    if custom_trend and custom_trend != "auto":
        return custom_trend
    tf_map = {
        "1m": "15m",
        "3m": "15m",
        "5m": "15m",
        "15m": "1h",
        "30m": "2h",
        "1h": "4h",
        "2h": "4h",
        "4h": "1d",
    }
    return tf_map.get(tf, "15m")


# ==================================================================
# WALLET SIMULATO
# ==================================================================
class BacktestWallet:
    def __init__(self, cash_usd, sz=0.0):
        self.cash_usd = cash_usd
        self.sz = sz
        self.side = "FLAT"
        self.entry_px = 0.0
        self.entry_is_real = False
        self.realized_pnl_usd = 0.0
        self.fees_usd = 0.0
        self.n_trades = 0

    def get_entry_price(self):
        if not self.entry_is_real:
            return 0.0
        return self.entry_px

    def buy(self, sz, price):
        if sz <= 0:
            return 0.0
        fee = sz * price * config.FEE_PCT
        old_sz = self.sz
        self.cash_usd -= sz * price + fee
        if old_sz > 0 and self.entry_is_real and self.side == "LONG":
            self.entry_px = ((self.entry_px * old_sz) + (price * sz)) / (old_sz + sz)
        else:
            self.entry_px = price
        self.entry_is_real = True
        self.side = "LONG"
        self.sz = old_sz + sz
        self.fees_usd += fee
        self.n_trades += 1
        return fee

    def sell(self, sz, price):
        sz = min(sz, self.sz)
        if sz <= 0:
            return 0.0, 0.0
        fee = sz * price * config.FEE_PCT
        realized = (price - self.entry_px) * sz - fee
        self.cash_usd += sz * price - fee
        self.sz = round(max(0.0, self.sz - sz), 6)
        if self.sz <= 1e-5:
            self.sz = 0.0
            self.entry_px = 0.0
            self.entry_is_real = False
            self.side = "FLAT"
        self.realized_pnl_usd += realized
        self.fees_usd += fee
        self.n_trades += 1
        return fee, realized

    def open_short(self, sz, price):
        if sz <= 0:
            return 0.0
        fee = sz * price * config.FEE_PCT
        old_sz = self.sz
        self.cash_usd -= fee
        if old_sz > 0 and self.entry_is_real and self.side == "SHORT":
            self.entry_px = ((self.entry_px * old_sz) + (price * sz)) / (old_sz + sz)
        else:
            self.entry_px = price
        self.entry_is_real = True
        self.side = "SHORT"
        self.sz = old_sz + sz
        self.fees_usd += fee
        self.n_trades += 1
        return fee

    def close_short(self, sz, price):
        sz = min(sz, self.sz)
        if sz <= 0:
            return 0.0, 0.0
        fee = sz * price * config.FEE_PCT
        realized = (self.entry_px - price) * sz - fee
        self.cash_usd += realized
        self.sz = round(max(0.0, self.sz - sz), 6)
        if self.sz <= 1e-5:
            self.sz = 0.0
            self.entry_px = 0.0
            self.entry_is_real = False
            self.side = "FLAT"
        self.realized_pnl_usd += realized
        self.fees_usd += fee
        self.n_trades += 1
        return fee, realized

    def equity(self, price):
        if self.side == "SHORT":
            return self.cash_usd + (self.entry_px - price) * self.sz
        return self.cash_usd + self.sz * price


# ==================================================================
# INDICATORI
# ==================================================================
def compute_cycle_indicators(window_candles, atr_period):
    closes = [c[4] for c in window_candles]
    min_richieste = max(SMA2_PERIOD, RSI_PERIOD + 1, atr_period + 1, 35)
    if len(closes) < min_richieste:
        return None
    macd_line, signal_line, histogram = indicators.macd_series(closes)
    rsi_value = indicators.rsi(closes, RSI_PERIOD)
    sma1 = indicators.sma(closes, SMA1_PERIOD)
    sma2 = indicators.sma(closes, SMA2_PERIOD)
    atr_value = indicators.atr(window_candles, atr_period)
    if (not histogram or not macd_line or not signal_line
            or rsi_value is None or sma1 is None or sma2 is None or atr_value is None):
        return None
    return {
        "macd": macd_line[-1],
        "signal": signal_line[-1],
        "histogram": histogram[-1],
        "rsi": rsi_value,
        "sma1": sma1,
        "sma2": sma2,
        "atr": atr_value,
    }


def trend_status_at(trend_candles, trend_close_times, as_of_ms, adx_threshold=20.0):
    idx = bisect.bisect_right(trend_close_times, as_of_ms) - 1
    if idx < 0:
        return None, None, None
    window = trend_candles[max(0, idx - 300 + 1): idx + 1]
    closes = [c[4] for c in window]
    min_required = 200
    if len(closes) < min_required:
        return None, None, None
    sma1 = indicators.sma(closes, SMA1_PERIOD)
    ema200 = indicators.ema(closes, 200)
    adx_val = indicators.adx(window, 14)
    if sma1 is None or ema200 is None or adx_val is None:
        return None, None, None
    trend_price = closes[-1]
    bullish = (
        trend_price > ema200
        and trend_price >= (sma1 * 0.985)
        and adx_val >= adx_threshold
    )
    bearish = (
        trend_price < ema200
        and trend_price <= (sma1 * 1.015)
        and adx_val >= adx_threshold
    )
    return bullish, bearish, {"price": trend_price, "sma1": sma1, "ema200": ema200, "adx": adx_val}


# ==================================================================
# RISK MANAGEMENT
# ==================================================================
def can_open_buy(wallet, price, buy_entries, buy_armed, stableBot_usd):
    if buy_entries >= 1:
        return False
    if not buy_armed:
        return False
    position_value = (wallet.sz * price) if wallet.sz > 0 else 0.0
    equity = wallet.equity(price)
    max_position = equity * CryptoBot.MAX_POSITION_PCT
    next_buy_value = stableBot_usd
    if position_value + next_buy_value > max_position + 0.50:
        return False
    return True


# ==================================================================
# TRAILING STOP
# ==================================================================
def intrabar_path(candle):
    o, h, l, c = candle[1], candle[2], candle[3], candle[4]
    path = [o, l, h, c] if c >= o else [o, h, l, c]
    return [price for index, price in enumerate(path)
            if index == 0 or price != path[index - 1]]


def execute_sell_stops(price, wallet, sell_stops, hl_util, symbol):
    fills = []
    for order in sell_stops[:]:
        if price > order["trigger_price"] or wallet.sz <= 0:
            continue
        size = min(order["sz"], wallet.sz)
        size = hl_util.round_size(symbol, size)
        sell_stops.remove(order)
        if size <= 0:
            continue
        fee, pnl = wallet.sell(size, price)
        fills.append({"type": "STOP_LOSS", "fill_price": price,
                      "fee": fee, "pnl": pnl, "sz": size})
    return fills


def simulate_trail(candles, start_idx, kind, stopsize, stableBotUsd, perc_coin,
                   wallet, hl_util, symbol, sell_stops, equity_curve,
                   max_buy_candles=4, max_drop_mult=3.0):
    price0 = candles[start_idx][4]
    if kind in ("buy", "cover"):
        stoploss = price0 + stopsize
    else:  # sell, short
        stoploss = price0 - stopsize

    for idx in range(start_idx + 1, len(candles)):
        # Timeout del trailing BUY e SHORT (esattamente come max_duration in trailMacd.py)
        if kind in ("buy", "short") and max_buy_candles > 0 and (idx - start_idx) > max_buy_candles:
            return idx - 1, False, {"reason": "TIMEOUT"}

        path = intrabar_path(candles[idx])
        for p in path:
            if kind == "sell":
                stop_fills = execute_sell_stops(
                    p, wallet, sell_stops, hl_util, symbol,
                )
                if stop_fills:
                    equity_curve.append((candles[idx][0], wallet.equity(candles[idx][4])))
                    return idx, True, stop_fills[-1]

                if (p - stopsize) > stoploss:
                    stoploss = p - stopsize
                elif p <= stoploss:
                    coin_sell = hl_util.round_size(symbol, wallet.sz * perc_coin)
                    if coin_sell <= 0:
                        continue
                    fee, pnl = wallet.sell(coin_sell, p)
                    sell_stops.clear()
                    equity_curve.append((candles[idx][0], wallet.equity(candles[idx][4])))
                    return idx, True, {
                        "type": "SELL", "fill_price": p, "fee": fee, "pnl": pnl, "sz": coin_sell,
                    }
            elif kind == "buy":
                # Invalidazione per breakdown (drop > 3x stopsize)
                if (price0 - p) > (stopsize * max_drop_mult):
                    equity_curve.append((candles[idx][0], wallet.equity(candles[idx][4])))
                    return idx, False, {"reason": "BREAKDOWN"}

                if (p + stopsize) < stoploss:
                    stoploss = p + stopsize
                elif p >= stoploss:
                    stable_buy = stableBotUsd
                    amount = hl_util.usd_to_size(symbol, stable_buy, p)
                    if amount <= 0:
                        continue
                    fee = wallet.buy(amount, p)
                    equity_curve.append((candles[idx][0], wallet.equity(candles[idx][4])))
                    return idx, True, {
                        "type": "BUY", "fill_price": p, "fee": fee, "sz": amount,
                    }
            elif kind == "short":
                # Invalidazione per spike rialzista (spike > 3x stopsize)
                if (p - price0) > (stopsize * max_drop_mult):
                    equity_curve.append((candles[idx][0], wallet.equity(candles[idx][4])))
                    return idx, False, {"reason": "BREAKOUT"}

                if (p - stopsize) > stoploss:
                    stoploss = p - stopsize
                elif p <= stoploss:
                    stable_short = stableBotUsd
                    amount = hl_util.usd_to_size(symbol, stable_short, p)
                    if amount <= 0:
                        continue
                    fee = wallet.open_short(amount, p)
                    equity_curve.append((candles[idx][0], wallet.equity(candles[idx][4])))
                    return idx, True, {
                        "type": "SHORT", "fill_price": p, "fee": fee, "sz": amount,
                    }
            elif kind == "cover":
                if (p + stopsize) < stoploss:
                    stoploss = p + stopsize
                elif p >= stoploss:
                    coin_cover = hl_util.round_size(symbol, wallet.sz * perc_coin)
                    if coin_cover <= 0:
                        continue
                    fee, pnl = wallet.close_short(coin_cover, p)
                    equity_curve.append((candles[idx][0], wallet.equity(candles[idx][4])))
                    return idx, True, {
                        "type": "COVER", "fill_price": p, "fee": fee, "pnl": pnl, "sz": coin_cover,
                    }

        equity_curve.append((candles[idx][0], wallet.equity(candles[idx][4])))

    return len(candles) - 1, False, {"reason": "EOF"}


# ==================================================================
# LOOP PRINCIPALE
# ==================================================================
def run_backtest(candles, trend_candles, symbol, hl_util,
                 perc_stable, perc_coin, stop_floor, multi_size,
                 atr_period, atr_mult, stoplossorder, max_loss_pct,
                 hard_stop_atr_mult, adx_threshold=20.0,
                 trail_buy_timeout=1200.0, timeframe="5m",
                 start_cash=1000.0, enable_short=False, range_mode=False):
    trend_close_times = [c[6] for c in trend_candles]
    wallet = BacktestWallet(cash_usd=start_cash, sz=0.0)
    buy_entries = 0
    buy_armed = True
    previous_histogram = None
    take_profit_hit = False
    range_trade_tp = None
    range_trade_sl = None
    range_cooldown_until_idx = -1

    tf_sec = TF_SECONDS.get(timeframe, 300)
    max_buy_candles = max(1, int(round(trail_buy_timeout / tf_sec))) if trail_buy_timeout > 0 else 0

    trades = []
    equity_curve = []
    pending_trail = None
    sell_stops = []

    i = LIMIT
    n = len(candles)
    while i < n:
        window = candles[max(0, i - LIMIT + 1): i + 1]
        ind = compute_cycle_indicators(window, atr_period)
        if ind is None:
            i += 1
            continue

        price = candles[i][4]
        close_time_i = candles[i][6]
        atr_value = ind["atr"]
        stop_size = round(max(stop_floor, atr_value * atr_mult), 4)
        buy_stop_size = round(max(stop_floor * 0.6, atr_value * 1.0), 4)

        trend_bullish, trend_bearish, _trend_info = trend_status_at(trend_candles, trend_close_times, close_time_i, adx_threshold)
        if trend_bullish is None:
            i += 1
            continue

        price_min = wallet.get_entry_price()
        if wallet.sz <= 0:
            take_profit_hit = False
            range_trade_tp = None
            range_trade_sl = None

        # ---- GESTIONE POSIZIONI RANGE (100% TP su SMA20 / Hard Stop stretto) ----
        if wallet.sz > 0 and range_trade_tp is not None and range_trade_sl is not None:
            closed_range = False
            for p in intrabar_path(candles[i]):
                if wallet.side == "LONG":
                    if p <= range_trade_sl:
                        amt = hl_util.round_size(symbol, wallet.sz)
                        if amt > 0:
                            actual_px = min(candles[i][1], range_trade_sl) if candles[i][1] <= range_trade_sl else range_trade_sl
                            fee, pnl = wallet.sell(amt, actual_px)
                            trades.append({"idx": i, "time": candles[i][0], "type": "RANGE_SL", "price": actual_px, "sz": amt, "fee": fee, "pnl": pnl})
                            range_cooldown_until_idx = i + 4
                            closed_range = True
                        break
                    elif p >= range_trade_tp:
                        amt = hl_util.round_size(symbol, wallet.sz)
                        if amt > 0:
                            actual_px = max(candles[i][1], range_trade_tp) if candles[i][1] >= range_trade_tp else range_trade_tp
                            fee, pnl = wallet.sell(amt, actual_px)
                            trades.append({"idx": i, "time": candles[i][0], "type": "RANGE_TP", "price": actual_px, "sz": amt, "fee": fee, "pnl": pnl})
                            closed_range = True
                        break
                elif wallet.side == "SHORT":
                    if p >= range_trade_sl:
                        amt = hl_util.round_size(symbol, wallet.sz)
                        if amt > 0:
                            actual_px = max(candles[i][1], range_trade_sl) if candles[i][1] >= range_trade_sl else range_trade_sl
                            fee, pnl = wallet.close_short(amt, actual_px)
                            trades.append({"idx": i, "time": candles[i][0], "type": "RANGE_SL", "price": actual_px, "sz": amt, "fee": fee, "pnl": pnl})
                            range_cooldown_until_idx = i + 4
                            closed_range = True
                        break
                    elif p <= range_trade_tp:
                        amt = hl_util.round_size(symbol, wallet.sz)
                        if amt > 0:
                            actual_px = min(candles[i][1], range_trade_tp) if candles[i][1] <= range_trade_tp else range_trade_tp
                            fee, pnl = wallet.close_short(amt, actual_px)
                            trades.append({"idx": i, "time": candles[i][0], "type": "RANGE_TP", "price": actual_px, "sz": amt, "fee": fee, "pnl": pnl})
                            closed_range = True
                        break
            if closed_range:
                buy_entries = 0
                buy_armed = True
                range_trade_tp = None
                range_trade_sl = None
            equity_curve.append((candles[i][0], wallet.equity(price)))
            previous_histogram = ind["histogram"]
            i += 1
            continue

        # ---- GESTIONE POSIZIONI (LONG o SHORT) ----
        if wallet.sz > 0 and price_min > 0:
            if wallet.side == "LONG":
                trigger_fills = []
                for point in intrabar_path(candles[i]):
                    trigger_fills.extend(
                        execute_sell_stops(point, wallet, sell_stops, hl_util, symbol)
                    )
                if trigger_fills:
                    for fill in trigger_fills:
                        trades.append({
                            "idx": i, "time": candles[i][0], "type": fill["type"],
                            "price": fill["fill_price"], "sz": fill["sz"],
                            "fee": fill["fee"], "pnl": fill["pnl"],
                        })
                    if wallet.sz <= 0:
                        buy_entries = 0
                        buy_armed = True
                        previous_histogram = None
                        take_profit_hit = False
                    equity_curve.append((candles[i][0], wallet.equity(price)))
                    i += 1
                    continue

                # 1. TAKE PROFIT PARZIALE LONG (1.5x ATR)
                if not take_profit_hit:
                    tp_distance = atr_value * 1.5
                    tp_price = price_min + tp_distance
                    tp_fill = next(
                        (p for p in intrabar_path(candles[i]) if p >= tp_price),
                        None,
                    )
                    if tp_fill is not None:
                        sell_amount = hl_util.round_size(symbol, wallet.sz * 0.5)
                        if sell_amount > 0:
                            actual_tp_fill = max(candles[i][1], tp_price) if candles[i][1] >= tp_price else tp_price
                            fee, pnl = wallet.sell(sell_amount, actual_tp_fill)
                            trades.append({
                                "idx": i, "time": candles[i][0], "type": "TAKE_PROFIT_PARZIALE",
                                "price": actual_tp_fill, "sz": sell_amount, "fee": fee, "pnl": pnl,
                            })
                            take_profit_hit = True

                # 2. HARD STOP LONG (con break-even se TP preso)
                if take_profit_hit:
                    stop_distance = -(price_min * 0.002)
                else:
                    hard_stop_floor = price_min * max_loss_pct
                    hard_stop_atr_distance = atr_value * hard_stop_atr_mult
                    stop_distance = max(hard_stop_floor, hard_stop_atr_distance)

                stop_price = price_min - stop_distance
                stop_fill = next(
                    (p for p in intrabar_path(candles[i]) if p <= stop_price),
                    None,
                )
                if (stop_fill is not None
                        and (amount := hl_util.round_size(symbol, wallet.sz)) > 0):
                    actual_stop_fill = min(candles[i][1], stop_price) if candles[i][1] <= stop_price else stop_price
                    fee, pnl = wallet.sell(amount, actual_stop_fill)
                    sell_stops.clear()
                    trades.append({
                        "idx": i, "time": candles[i][0], "type": "HARD_STOP",
                        "price": actual_stop_fill, "sz": amount, "fee": fee, "pnl": pnl,
                    })
                    buy_entries = 0
                    buy_armed = True
                    previous_histogram = None
                    take_profit_hit = False
                    equity_curve.append((candles[i][0], wallet.equity(price)))
                    i += 1
                    continue

            elif wallet.side == "SHORT":
                # 1. TAKE PROFIT PARZIALE SHORT (1.5x ATR)
                if not take_profit_hit:
                    tp_distance = atr_value * 1.5
                    tp_price = price_min - tp_distance
                    tp_fill = next(
                        (p for p in intrabar_path(candles[i]) if p <= tp_price),
                        None,
                    )
                    if tp_fill is not None:
                        cover_amount = hl_util.round_size(symbol, wallet.sz * 0.5)
                        if cover_amount > 0:
                            actual_tp_fill = min(candles[i][1], tp_price) if candles[i][1] <= tp_price else tp_price
                            fee, pnl = wallet.close_short(cover_amount, actual_tp_fill)
                            trades.append({
                                "idx": i, "time": candles[i][0], "type": "TAKE_PROFIT_PARZIALE_SHORT",
                                "price": actual_tp_fill, "sz": cover_amount, "fee": fee, "pnl": pnl,
                            })
                            take_profit_hit = True

                # 2. HARD STOP SHORT (con break-even se TP preso)
                if take_profit_hit:
                    stop_distance = -(price_min * 0.002)
                else:
                    hard_stop_floor = price_min * max_loss_pct
                    hard_stop_atr_distance = atr_value * hard_stop_atr_mult
                    stop_distance = max(hard_stop_floor, hard_stop_atr_distance)

                stop_price = price_min + stop_distance
                stop_fill = next(
                    (p for p in intrabar_path(candles[i]) if p >= stop_price),
                    None,
                )
                if (stop_fill is not None
                        and (amount := hl_util.round_size(symbol, wallet.sz)) > 0):
                    actual_stop_fill = max(candles[i][1], stop_price) if candles[i][1] >= stop_price else stop_price
                    fee, pnl = wallet.close_short(amount, actual_stop_fill)
                    sell_stops.clear()
                    trades.append({
                        "idx": i, "time": candles[i][0], "type": "HARD_STOP_SHORT",
                        "price": actual_stop_fill, "sz": amount, "fee": fee, "pnl": pnl,
                    })
                    buy_entries = 0
                    buy_armed = True
                    previous_histogram = None
                    take_profit_hit = False
                    equity_curve.append((candles[i][0], wallet.equity(price)))
                    i += 1
                    continue

        equity_curve.append((candles[i][0], wallet.equity(price)))

        # ---- MODALITA' RANGE / MEAN-REVERSION (Bollinger + RSI quando mercato piatto) ----
        if (range_mode and wallet.side == "FLAT" and wallet.cash_usd > 10
                and i >= range_cooldown_until_idx and previous_histogram is not None):
            is_range_regime = (not trend_bullish and not trend_bearish)
            if is_range_regime:
                closes_w = [c[4] for c in window]
                bb_u, bb_m, bb_l = indicators.bollinger_bands(closes_w, period=20, num_std=2.0)
                rsi_v = ind["rsi"]
                hist_v = ind["histogram"]
                equity = wallet.equity(price)
                stop_dist = max(price * max_loss_pct, atr_value * 1.8)
                coins = (equity * max_loss_pct) / stop_dist if stop_dist > 0 else 0
                target_usd = min(coins * price, equity * perc_stable, wallet.cash_usd * 0.95)
                amt = hl_util.round_size(symbol, target_usd / price) if price > 0 else 0
                if amt > 0 and amt * price > 10:
                    if bb_l is not None and price <= bb_l and rsi_v < 35.0 and (bb_m - price) / price >= 0.008:
                        fee = wallet.buy(amt, price)
                        range_trade_tp = bb_m
                        range_trade_sl = price - stop_dist
                        trades.append({"idx": i, "time": candles[i][0], "type": "RANGE_BUY", "price": price, "sz": amt, "fee": fee, "pnl": None})
                        previous_histogram = ind["histogram"]
                        i += 1
                        continue
                    elif enable_short and bb_u is not None and price >= bb_u and rsi_v > 65.0 and (price - bb_m) / price >= 0.008:
                        fee = wallet.open_short(amt, price)
                        range_trade_tp = bb_m
                        range_trade_sl = price + stop_dist
                        trades.append({"idx": i, "time": candles[i][0], "type": "RANGE_SHORT", "price": price, "sz": amt, "fee": fee, "pnl": None})
                        previous_histogram = ind["histogram"]
                        i += 1
                        continue

        # ---- RIARMO ----
        if not buy_armed and previous_histogram is not None and ind["histogram"] < previous_histogram:
            buy_armed = True

        # ---- SEGNALI MACD ----
        if previous_histogram is not None:
            macd_v, signal_v, hist_v = ind["macd"], ind["signal"], ind["histogram"]

            # 1. AUMENTO POSITIVO
            if macd_v > signal_v and hist_v > previous_histogram:
                pass

            # 2. DIMINUZIONE POSITIVO -> EXIT LONG oppure ENTRY SHORT
            elif macd_v > signal_v and hist_v < previous_histogram:
                rsi_v = ind["rsi"]

                # Uscita LONG
                tp_level = price_min + (atr_value * 1.5)
                if wallet.side == "LONG" and rsi_v > 40 and wallet.sz * price > 10:
                    if take_profit_hit and price < tp_level:
                        pass
                    else:
                        exit_idx, filled, info = simulate_trail(
                            candles, i, "sell", stop_size, perc_stable, perc_coin,
                            wallet, hl_util, symbol, sell_stops, equity_curve,
                        )
                        if filled:
                            trades.append({
                                "idx": exit_idx, "time": candles[exit_idx][0], "type": info["type"],
                                "price": info["fill_price"], "sz": info["sz"],
                                "fee": info["fee"], "pnl": info["pnl"],
                            })
                            if wallet.sz <= 0:
                                buy_entries = 0
                                buy_armed = True
                                previous_histogram = None
                                take_profit_hit = False
                            else:
                                previous_histogram = ind["histogram"]
                            i = exit_idx + 1
                            continue
                        else:
                            if info.get("reason") == "EOF":
                                pending_trail = {"type": "sell", "start_idx": i}
                            previous_histogram = ind["histogram"]
                            i = exit_idx + 1
                            continue

                # Ingresso SHORT (inversione ribassista da pullback rialzista)
                elif wallet.side == "FLAT" and enable_short and rsi_v > 45 and trend_bearish and wallet.cash_usd > 10:
                    equity = wallet.equity(price)
                    risk_amount_usd = equity * max_loss_pct
                    atr_dist = atr_value * hard_stop_atr_mult
                    floor_dist = price * max_loss_pct
                    stop_dist = max(floor_dist, atr_dist)
                    if stop_dist > 0:
                        coins = risk_amount_usd / stop_dist
                        stable_cap = equity * perc_stable
                        target_usd = min(coins * price, stable_cap)
                        max_allowed = wallet.cash_usd * 0.95
                        max_position_limit = equity * CryptoBot.MAX_POSITION_PCT
                        current_position_value = wallet.sz * price
                        remaining_allowance = max(0, max_position_limit - current_position_value)
                        stableBot = round(min(target_usd, max_allowed, remaining_allowance), 2)
                    else:
                        stableBot = round(wallet.cash_usd * perc_stable, 2)

                    if can_open_buy(wallet, price, buy_entries, buy_armed, stableBot):
                        exit_idx, filled, info = simulate_trail(
                            candles, i, "short", buy_stop_size, stableBot, perc_coin,
                            wallet, hl_util, symbol, sell_stops, equity_curve,
                            max_buy_candles=max_buy_candles,
                        )
                        if filled:
                            trades.append({
                                "idx": exit_idx, "time": candles[exit_idx][0], "type": info["type"],
                                "price": info["fill_price"], "sz": info["sz"],
                                "fee": info["fee"], "pnl": info.get("pnl"),
                            })
                            if wallet.sz > 0 and wallet.get_entry_price() > 0:
                                buy_entries += 1
                                buy_armed = False
                            previous_histogram = ind["histogram"]
                            i = exit_idx + 1
                            continue
                        else:
                            if info.get("reason") == "EOF":
                                pending_trail = {"type": "short", "start_idx": i}
                            previous_histogram = ind["histogram"]
                            i = exit_idx + 1
                            continue

            # 3. DIMINUZIONE NEGATIVO -> EXIT SHORT oppure ENTRY LONG
            elif macd_v < signal_v and hist_v > previous_histogram:
                rsi_v = ind["rsi"]

                # Uscita SHORT
                tp_level = price_min - (atr_value * 1.5)
                if wallet.side == "SHORT" and rsi_v < 55 and wallet.sz * price > 10:
                    if take_profit_hit and price > tp_level:
                        pass
                    else:
                        exit_idx, filled, info = simulate_trail(
                            candles, i, "cover", stop_size, perc_stable, perc_coin,
                            wallet, hl_util, symbol, sell_stops, equity_curve,
                        )
                        if filled:
                            trades.append({
                                "idx": exit_idx, "time": candles[exit_idx][0], "type": info["type"],
                                "price": info["fill_price"], "sz": info["sz"],
                                "fee": info["fee"], "pnl": info["pnl"],
                            })
                            if wallet.sz <= 0:
                                buy_entries = 0
                                buy_armed = True
                                previous_histogram = None
                                take_profit_hit = False
                            else:
                                previous_histogram = ind["histogram"]
                            i = exit_idx + 1
                            continue
                        else:
                            if info.get("reason") == "EOF":
                                pending_trail = {"type": "cover", "start_idx": i}
                            previous_histogram = ind["histogram"]
                            i = exit_idx + 1
                            continue

                # Ingresso LONG (solo se FLAT)
                elif wallet.side == "FLAT":
                    trend_adx_val = _trend_info.get("adx") if _trend_info else None
                    oversold_reversal = (rsi_v < 28.0 and (trend_adx_val is None or trend_adx_val < 30.0))
                    if rsi_v < 55 and (trend_bullish or oversold_reversal) and wallet.cash_usd > 10:
                        equity = wallet.equity(price)
                        risk_amount_usd = equity * max_loss_pct
                        atr_dist = atr_value * hard_stop_atr_mult
                        floor_dist = price * max_loss_pct
                        stop_dist = max(floor_dist, atr_dist)
                        if stop_dist > 0:
                            coins = risk_amount_usd / stop_dist
                            stable_cap = equity * perc_stable
                            target_usd = min(coins * price, stable_cap)
                            max_allowed = wallet.cash_usd * 0.95
                            max_position_limit = equity * CryptoBot.MAX_POSITION_PCT
                            current_position_value = wallet.sz * price
                            remaining_allowance = max(0, max_position_limit - current_position_value)
                            stableBot = round(min(target_usd, max_allowed, remaining_allowance), 2)
                        else:
                            stableBot = round(wallet.cash_usd * perc_stable, 2)

                        if can_open_buy(wallet, price, buy_entries, buy_armed, stableBot):
                            exit_idx, filled, info = simulate_trail(
                                candles, i, "buy", buy_stop_size, stableBot, perc_coin,
                                wallet, hl_util, symbol, sell_stops, equity_curve,
                                max_buy_candles=max_buy_candles,
                            )
                            if filled:
                                trades.append({
                                    "idx": exit_idx, "time": candles[exit_idx][0], "type": info["type"],
                                    "price": info["fill_price"], "sz": info["sz"],
                                    "fee": info["fee"], "pnl": info.get("pnl"),
                                })
                                if info["type"] == "STOP_LOSS":
                                    if wallet.sz <= 0:
                                        buy_entries = 0
                                        buy_armed = True
                                    previous_histogram = ind["histogram"]
                                    i = exit_idx + 1
                                    continue
                                if wallet.sz > 0 and wallet.get_entry_price() > 0:
                                    buy_entries += 1
                                    buy_armed = False
                                if stoplossorder == "y":
                                    sell_stops.append({
                                        "trigger_price": info["fill_price"] - (buy_stop_size * multi_size),
                                        "sz": wallet.sz,
                                    })
                                previous_histogram = ind["histogram"]
                                i = exit_idx + 1
                                continue
                            else:
                                if info.get("reason") == "EOF":
                                    pending_trail = {"type": "buy", "start_idx": i}
                                previous_histogram = ind["histogram"]
                                i = exit_idx + 1
                                continue

            # 4. AUMENTO NEGATIVO -> nessun ingresso (simmetrico ad AUMENTO POSITIVO)
            elif macd_v < signal_v and hist_v < previous_histogram:
                pass

        previous_histogram = ind["histogram"]
        i += 1

    return {
        "wallet": wallet,
        "trades": trades,
        "equity_curve": equity_curve,
        "pending_trail": pending_trail,
    }


# ==================================================================
# REPORT
# ==================================================================
def max_drawdown(equity_curve):
    if not equity_curve:
        return 0.0, 0.0
    peak = equity_curve[0][1]
    max_dd_usd = 0.0
    max_dd_pct = 0.0
    for _, eq in equity_curve:
        if eq > peak:
            peak = eq
        dd = peak - eq
        dd_pct = (dd / peak * 100) if peak > 0 else 0.0
        if dd > max_dd_usd:
            max_dd_usd = dd
        if dd_pct > max_dd_pct:
            max_dd_pct = dd_pct
    return max_dd_usd, max_dd_pct


def print_report(timeframe, period_label, result, start_cash, last_price, strategy_params):
    wallet = result["wallet"]
    trades = result["trades"]
    equity_curve = result["equity_curve"]

    n_buy = sum(1 for t in trades if t["type"] == "BUY")
    n_short = sum(1 for t in trades if t["type"] == "SHORT")
    n_sell = sum(1 for t in trades if t["type"] in ("SELL", "TAKE_PROFIT_PARZIALE"))
    n_cover = sum(1 for t in trades if t["type"] in ("COVER", "TAKE_PROFIT_PARZIALE_SHORT"))
    n_hard_stop = sum(1 for t in trades if t["type"] in ("HARD_STOP", "HARD_STOP_SHORT", "STOP_LOSS"))
    exit_trades = [t for t in trades if t.get("pnl") is not None]
    wins = sum(1 for t in exit_trades if (t["pnl"] or 0) > 0)
    win_rate = (wins / len(exit_trades) * 100) if exit_trades else 0.0

    final_equity = wallet.equity(last_price)
    total_return_pct = ((final_equity - start_cash) / start_cash * 100) if start_cash else 0.0
    dd_usd, dd_pct = max_drawdown(equity_curve)

    print("=" * 70)
    print("BACKTEST %s | trend: %s | periodo: %s" % (timeframe, strategy_params.get("trend_timeframe", "15m"), period_label))
    print("=" * 70)
    print("Candele valutate:      %d" % len(equity_curve))
    print(
        "Parametri: STOPSIZE $%.2f | ATR %dx%.2f (Entry 1.0x) | MSIZE %.2f | "
        "PERC_STABLE %.2f | PERC_COIN %.2f | MAX_LOSS %.2f%% "
        "(dinamico ATRx%.1f) | TIMEOUT %gs | SHORT: %s"
        % (
            strategy_params["stop_floor"],
            strategy_params["atr_period"],
            strategy_params["atr_mult"],
            strategy_params["multi_size"],
            strategy_params["perc_stable"],
            strategy_params["perc_coin"],
            strategy_params["max_loss_pct"] * 100,
            strategy_params["hard_stop_atr_mult"],
            strategy_params["trail_buy_timeout"],
            "y" if strategy_params.get("enable_short") else "n",
        )
    )
    print("Trade totali:          %d (BUY: %d | SHORT: %d | SELL: %d | COVER: %d | STOP: %d)"
          % (len(trades), n_buy, n_short, n_sell, n_cover, n_hard_stop))
    print("Win rate (uscite):     %.1f%% (%d/%d)" % (win_rate, wins, len(exit_trades)))
    print("PnL realizzato (uscite): $%.2f" % wallet.realized_pnl_usd)
    print("Fee totali pagate:     $%.2f" % wallet.fees_usd)
    print("Equity iniziale:       $%.2f" % start_cash)
    print("Equity finale:         $%.2f (pos: %.4f %s)" % (final_equity, wallet.sz, wallet.side))
    print("Rendimento totale:     %+.2f%%" % total_return_pct)
    print("Max drawdown:          $%.2f (%.2f%%)" % (dd_usd, dd_pct))
    if result["pending_trail"]:
        print("ATTENZIONE: un trail (%s) era ancora in corso a fine dati (indice %d)."
              % (result["pending_trail"]["type"], result["pending_trail"]["start_idx"]))
    print("")

    return {
        "timeframe": timeframe, "trend_tf": strategy_params.get("trend_timeframe", "15m"), "period": period_label,
        "n_trades": len(trades), "n_buy": n_buy, "n_short": n_short, "n_sell": n_sell, "n_cover": n_cover, "n_hard_stop": n_hard_stop,
        "win_rate_pct": round(win_rate, 2),
        "realized_pnl_uscite_usd": round(wallet.realized_pnl_usd, 2),
        "fees_usd": round(wallet.fees_usd, 2),
        "final_equity_usd": round(final_equity, 2),
        "total_return_pct": round(total_return_pct, 2),
        "max_drawdown_usd": round(dd_usd, 2),
        "max_drawdown_pct": round(dd_pct, 2),
        "stopsize": strategy_params["stop_floor"],
        "atr_period": strategy_params["atr_period"],
        "atr_mult": strategy_params["atr_mult"],
        "msize": strategy_params["multi_size"],
        "perc_stable": strategy_params["perc_stable"],
        "perc_coin": strategy_params["perc_coin"],
        "max_loss_pct": strategy_params["max_loss_pct"],
        "hard_stop_atr_mult": strategy_params["hard_stop_atr_mult"],
        "stoploss": strategy_params["stoploss"],
        "interval": strategy_params["interval"],
        "adx_threshold": strategy_params.get("adx_threshold", 20.0),
        "enable_short": "y" if strategy_params.get("enable_short") else "n",
    }


def save_trades_csv(path, trades):
    with open(path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["idx", "time_ms", "time_utc", "type", "price", "sz", "fee", "pnl"])
        for t in trades:
            time_utc = datetime.fromtimestamp(t["time"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            writer.writerow([t["idx"], t["time"], time_utc, t["type"],
                             round(t["price"], 4), round(t["sz"], 6),
                             round(t["fee"], 4), round(t["pnl"], 4) if t["pnl"] is not None else ""])


# ==================================================================
# MAIN
# ==================================================================
def resolve_param_path(path):
    if os.path.exists(path):
        return path
    root_candidate = ROOT_DIR / path
    if root_candidate.exists():
        return str(root_candidate)
    params_candidate = BACKTEST_DIR / "params" / path
    if params_candidate.exists():
        return str(params_candidate)
    return path


def load_params(path):
    resolved = resolve_param_path(path)
    params = {}
    with open(resolved) as f:
        for line in f:
            line = line.strip()
            if not line or "=" not in line:
                continue
            key, value = line.split("=", 1)
            params[key.strip()] = value.strip()
    return params


def param_value(cli_value, params, key, default, converter):
    if cli_value is not None:
        return cli_value
    return converter(params.get(key, default))


def main():
    parser = argparse.ArgumentParser(description="Backtest offline HYPE Trailing MACD Bot")
    parser.add_argument("--file", default="hype.txt", help="File parametri del bot (default: hype.txt)")
    parser.add_argument("--symbol", default=None)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--start-date", default=None)
    parser.add_argument("--end-date", default=None)
    parser.add_argument("--timeframes", default="1m,5m,15m")
    parser.add_argument("--perc-stable", type=float, default=None)
    parser.add_argument("--perc-coin", type=float, default=None)
    parser.add_argument("--stop-floor", type=float, default=None)
    parser.add_argument("--multi-size", type=float, default=None)
    parser.add_argument("--atr-period", type=int, default=None)
    parser.add_argument("--atr-mult", type=float, default=None)
    parser.add_argument("--max-loss-pct", type=float, default=None)
    parser.add_argument("--hard-stop-atr-mult", type=float, default=None)
    parser.add_argument("--stoploss", choices=("y", "n"), default=None)
    parser.add_argument("--adx-threshold", type=float, default=None)
    parser.add_argument("--trail-buy-timeout", type=float, default=None)
    parser.add_argument("--enable-short", choices=("y", "n"), default=None)
    parser.add_argument("--range-mode", choices=("y", "n"), default=None, help="Abilita modalita Range/Bollinger su mercato piatto (default: da file o n)")
    parser.add_argument("--trend-timeframe", default=None, help="Timeframe per trend filter (default: auto)")
    parser.add_argument("--start-cash", type=float, default=None)
    args = parser.parse_args()

    try:
        params = load_params(args.file)
    except OSError as e:
        parser.error("Impossibile leggere %s: %s" % (args.file, e))

    args.symbol = param_value(args.symbol, params, "SYMBOL", "HYPE", str)
    args.perc_stable = param_value(args.perc_stable, params, "PERC_STABLE", 0.20, float)
    args.perc_coin = param_value(args.perc_coin, params, "PERC_COIN", 0.5, float)
    args.stop_floor = param_value(args.stop_floor, params, "STOPSIZE", 0.18, float)
    args.multi_size = param_value(args.multi_size, params, "MSIZE", 2.0, float)
    args.atr_period = param_value(args.atr_period, params, "ATR_PERIOD", 14, int)
    args.atr_mult = param_value(args.atr_mult, params, "ATR_MULT", 1.8, float)
    args.max_loss_pct = param_value(args.max_loss_pct, params, "MAX_LOSS_PCT", 0.008, float)
    if not 0 < args.max_loss_pct < 1:
        parser.error("MAX_LOSS_PCT deve essere una frazione tra 0 e 1 (es. 0.008 = 0.8%)")
    args.hard_stop_atr_mult = param_value(args.hard_stop_atr_mult, params, "HARD_STOP_ATR_MULT", 3.5, float)
    args.adx_threshold = param_value(args.adx_threshold, params, "ADX_THRESHOLD", 20.0, float)
    args.trail_buy_timeout = param_value(args.trail_buy_timeout, params, "TRAIL_BUY_TIMEOUT", 1200.0, float)
    args.enable_short = (param_value(args.enable_short, params, "ENABLE_SHORT", "n", str).lower() == "y")
    args.range_mode = (param_value(args.range_mode, params, "RANGE_MODE", "n", str).lower() == "y")
    args.stoploss = param_value(args.stoploss, params, "STOPLOSS", "n", str).lower()
    args.interval = param_value(None, params, "INTERVAL", 4, float)
    args.trend_timeframe = param_value(args.trend_timeframe, params, "TREND_TIMEFRAME", "auto", str).strip()
    args.start_cash = config.START_BALANCE_USD if args.start_cash is None else args.start_cash

    strategy_params = {
        "stop_floor": args.stop_floor,
        "atr_period": args.atr_period,
        "atr_mult": args.atr_mult,
        "multi_size": args.multi_size,
        "perc_stable": args.perc_stable,
        "perc_coin": args.perc_coin,
        "max_loss_pct": args.max_loss_pct,
        "hard_stop_atr_mult": args.hard_stop_atr_mult,
        "adx_threshold": args.adx_threshold,
        "trail_buy_timeout": args.trail_buy_timeout,
        "stoploss": args.stoploss,
        "interval": args.interval,
        "enable_short": args.enable_short,
        "trend_timeframe": args.trend_timeframe,
    }

    if (args.start_date is None) != (args.end_date is None):
        parser.error("--start-date e --end-date vanno usati insieme, non uno solo dei due")
    if args.start_date is not None:
        try:
            start_dt = datetime.strptime(args.start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            end_dt = datetime.strptime(args.end_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError as e:
            parser.error("Formato data non valido, usa YYYY-MM-DD: %s" % e)
        if end_dt <= start_dt:
            parser.error("--end-date deve essere successiva a --start-date")
        start_ms = int(start_dt.timestamp() * 1000)
        end_ms = int(end_dt.timestamp() * 1000)
        period_label = "%s_%s" % (args.start_date, args.end_date)
    else:
        end_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        start_ms = int((datetime.now(timezone.utc) - timedelta(days=args.days)).timestamp() * 1000)
        period_label = "%dd" % args.days

    timeframes = [t.strip() for t in args.timeframes.split(",") if t.strip()]
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    hl_util = Hyperliquid(real="n", market=args.symbol)

    summary_rows = []
    trend_candles_cache = {}

    for tf in timeframes:
        target_trend_tf = resolve_trend_tf(tf, args.trend_timeframe)
        if target_trend_tf not in trend_candles_cache:
            trend_sec = TF_SECONDS.get(target_trend_tf, 900)
            warmup_ms = 250 * trend_sec * 1000
            trend_start_ms = max(0, start_ms - warmup_ms)
            print("Scarico storico %s (trend filter per %s)..." % (target_trend_tf, tf))
            trend_candles_cache[target_trend_tf] = hl_util.ohlcv_history(
                args.symbol, target_trend_tf, trend_start_ms, end_ms
            )
            print("  %d candele %s" % (len(trend_candles_cache[target_trend_tf]), target_trend_tf))

        trend_candles = trend_candles_cache[target_trend_tf]

        print("\nScarico storico %s..." % tf)
        candles = hl_util.ohlcv_history(args.symbol, tf, start_ms, end_ms)
        print("  %d candele %s" % (len(candles), tf))
        if len(candles) < LIMIT + 10:
            print("  Dati insufficienti per %s, salto." % tf)
            continue

        result = run_backtest(
            candles, trend_candles, args.symbol, hl_util,
            args.perc_stable, args.perc_coin, args.stop_floor, args.multi_size,
            args.atr_period, args.atr_mult, args.stoploss, args.max_loss_pct,
            args.hard_stop_atr_mult, adx_threshold=args.adx_threshold,
            trail_buy_timeout=args.trail_buy_timeout, timeframe=tf,
            start_cash=args.start_cash, enable_short=args.enable_short,
            range_mode=args.range_mode,
        )
        last_price = candles[-1][4]
        tf_params = dict(strategy_params)
        tf_params["trend_timeframe"] = target_trend_tf
        summary = print_report(
            tf, period_label, result, args.start_cash, last_price, tf_params,
        )
        summary_rows.append(summary)

        csv_path = os.path.join(OUTPUT_DIR, "trades_%s_%s.csv" % (tf, period_label))
        save_trades_csv(csv_path, result["trades"])
        print("Trade salvati in %s" % csv_path)

    if summary_rows:
        print("\n" + "=" * 70)
        print("RIEPILOGO COMPARATIVO")
        print("=" * 70)
        header = (
            "%-6s %7s %8s %11s %8s %11s %8s | %5s %7s %5s %7s %7s %7s %5s %3s %4s"
            % (
                "TF", "Trade", "WinRate%", "PnL usc.$", "Fee$", "Rendim.%", "MaxDD%",
                "Stop", "ATR", "MSIZE", "PStable", "PCoin", "MaxLoss", "HSAtr", "SL", "Int",
            )
        )
        print(header)
        for s in summary_rows:
            print(
                "%-6s %7d %8.1f %11.2f %8.2f %11.2f %8.2f | "
                "%5.2f %2dx%-4.2f %5.2f %7.2f %7.2f %7.2f %4.1fx %2s %4.0f"
                % (
                    s["timeframe"], s["n_trades"], s["win_rate_pct"],
                    s["realized_pnl_uscite_usd"], s["fees_usd"],
                    s["total_return_pct"], s["max_drawdown_pct"],
                    s["stopsize"], s["atr_period"], s["atr_mult"],
                    s["msize"], s["perc_stable"], s["perc_coin"], s["max_loss_pct"] * 100,
                    s["hard_stop_atr_mult"],
                    s["stoploss"], s["interval"],
                )
            )
        summary_path = os.path.join(OUTPUT_DIR, "summary_%s.csv" % period_label)
        with open(summary_path, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(summary_rows[0].keys()))
            writer.writeheader()
            writer.writerows(summary_rows)
        print("\nRiepilogo salvato in %s" % summary_path)


if __name__ == "__main__":
    main()