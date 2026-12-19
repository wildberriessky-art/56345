# Trading Bot v3.0 — Paper Tournament

Three independent paper-trading agents for BTC/USDT:
- SMC + FVG (mechanical approximation)
- Trend Following
- Breakout

Each starts with a separate $100 virtual balance. The bot uses public Bybit market data only. It does not need Bybit API keys and contains no exchange order-placement calls. Virtual positions are stored in `tournament.sqlite3` and survive restarts.

## Install on Windows
1. Extract this folder separately; do not overwrite v1/v2.
2. In this folder, create `.env` by copying `.env.example`.
3. Fill in only your Telegram bot token and your Telegram numeric user ID. No Bybit keys are needed.
4. Open CMD in this folder and run:
   `python -m pip install -r requirements.txt`
   `python -m py_compile bot.py`
   `python bot.py`
5. In Telegram send `/start` to your bot.

## Telegram
- `/start` or `/menu` — agent menu
- `/status` — overall tournament status
- Open an agent to view balance, open virtual position, recent closed trades, win rate, and pause/resume controls.
- Leaderboard and all-trades view are available from the menu.

## Important methodology notes
- All six timeframes (1m, 5m, 15m, 1h, 4h, 1d) are downloaded; 4h/1d are context filters and shorter frames are entry triggers.
- Signals use completed candles only. Polling is every 60 seconds by default.
- Each agent can hold at most one long BTC spot paper position at a time.
- Simulated stop is 1% below entry; target is 2R above entry. Position risk is 1% of available cash, capped by cash. Estimated taker fee is applied on entry and exit.
- If a candle touches both stop and target, stop is conservatively assumed first.
- Paper execution is simplified: no order-book depth, funding, latency or realistic slippage model. Candle-based fills are approximate.
- SMC/FVG is a transparent rule-based approximation, not a full discretionary SMC implementation. The three strategies are hypotheses, not proven profitable systems.
- A $100 balance per agent is virtual. No live or Bybit Demo orders are placed by this version.

## Reset the tournament
Stop the bot, then back up and delete `tournament.sqlite3`. On next launch the three $100 accounts are initialized again. Do not delete it if you want to keep history.
