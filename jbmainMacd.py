from botMacd import CryptoBot
from pathlib import Path
import argparse

def main(options):
    # Tutte le stringhe chiave/valore nel file di testo non devono avere spazi: REAL=n
    myObject = {}
    with open(options.file) as f:  # param.txt
        for line in f.readlines():
            line = line.rstrip("\n")
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            myObject[key.strip()] = value.strip()
    symbol = str(myObject['SYMBOL'])  # SOL/USDT (usato solo per estrarre la coin)
    stopSize = float(myObject['STOPSIZE'])  # 10
    interval = float(myObject['INTERVAL'])  # 4
    timeframe = str(myObject['TIMEFRAME'])  # 1m - 1h
    multiSize = float(myObject['MSIZE'])  # 3 - moltiplicatore stopSize per pbuy - pExit
    percStable = float(myObject['PERC_STABLE'])  # 0.1 - PERCENTUALE DI INVESTIMENTO DELLA STABLE COIN
    percCoin = float(myObject['PERC_COIN'])  # 1 - PERCENTUALE DI INVESTIMENTO DELLA CRYPTO COIN
    real = str(myObject['REAL'])  # y/n - bot di test oppure reale
    stoplossorder = str(myObject.get('STOPLOSS', 'n'))  # y/n - stoploss per evitare perdite (opzionale)

    # STOPSIZE adattivo via ATR: opzionali, se assenti da hype.txt usano
    # i default (14 periodi, moltiplicatore 1.5x). STOPSIZE resta letto
    # come prima e diventa il "pavimento" minimo dello stop dinamico.
    atr_period = int(float(myObject.get('ATR_PERIOD', 14)))
    atr_mult = float(myObject.get('ATR_MULT', 1.5))
    max_loss_pct = float(myObject.get('MAX_LOSS_PCT', 0.01))
    if not 0 < max_loss_pct < 1:
        raise ValueError('MAX_LOSS_PCT deve essere una frazione tra 0 e 1 (es. 0.01 = 1%)')

    # Hard stop dinamico via ATR: distanza = max(priceMin*max_loss_pct, ATR*hard_stop_atr_mult).
    # max_loss_pct diventa quindi un PAVIMENTO percentuale, non più il valore
    # diretto - stessa logica già usata per STOPSIZE/atr_mult sul trailing.
    hard_stop_atr_mult = float(myObject.get('HARD_STOP_ATR_MULT', 2.0))

    # Soglia minima ADX per il trend bullish su timeframe superiore (default: 14.0)
    adx_threshold = float(myObject.get('ADX_THRESHOLD', 14.0))

    # Timeout di invalidazione del trailing BUY in secondi (default: 1200s = 20m)
    trail_buy_timeout = float(myObject.get('TRAIL_BUY_TIMEOUT', 1200.0))

    # Timeout opzionale per trailing SELL e COVER (default: 0 = infinito con heartbeat orario)
    trail_exit_timeout = float(myObject.get('TRAIL_EXIT_TIMEOUT', 0.0))

    # Chiusura forzata se trend 15m gira bearish (default: n)
    trend_flip_exit = str(myObject.get('TREND_FLIP_EXIT', 'n')).strip().lower()

    # Timeout uscita tecnica su stallo/inversione (default: 60 minuti)
    time_stop_minutes = float(myObject.get('TIME_STOP_MINUTES', 60.0))

    # Timeframe per il trend filter superiore (default: 'auto' basato su TIMEFRAME)
    trend_timeframe = str(myObject.get('TREND_TIMEFRAME', 'auto')).strip()

    # Abilitazione modulo SHORT per mercati in trend ribassista (default: n)
    enable_short = str(myObject.get('ENABLE_SHORT', 'n')).strip().lower()

    # Abilitazione modalità Range / Mean-Reversion su mercato piatto (default: n)
    range_mode = str(myObject.get('RANGE_MODE', 'n')).strip().lower()

    bot = CryptoBot(symbol, stopSize, interval, timeframe, multiSize, percStable, percCoin, real, stoplossorder,
                     atr_period=atr_period, atr_mult=atr_mult, max_loss_pct=max_loss_pct,
                     hard_stop_atr_mult=hard_stop_atr_mult, adx_threshold=adx_threshold,
                     trail_buy_timeout=trail_buy_timeout, trend_flip_exit=trend_flip_exit,
                     time_stop_minutes=time_stop_minutes, enable_short=enable_short,
                     trend_timeframe=trend_timeframe, trail_exit_timeout=trail_exit_timeout,
                     range_mode=range_mode)
    bot.run()

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument('--file', type=Path, help='File dei parametri (SOL o CAKE)', required=True)
    options = parser.parse_args()
    main(options)

# python jbmainMacd.py --file solM.txt
