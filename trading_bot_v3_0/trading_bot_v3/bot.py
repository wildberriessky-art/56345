import os, sqlite3, logging, asyncio, time
from datetime import datetime, timezone
from pathlib import Path

import ccxt
import pandas as pd
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

load_dotenv()
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("TELEGRAM_OWNER_ID", "0"))
SYMBOL = os.getenv("SYMBOL", "BTC/USDT").strip()
POLL_SECONDS = max(30, int(os.getenv("POLL_INTERVAL_SECONDS", "60")))
START_CAPITAL = float(os.getenv("VIRTUAL_START_USDT", "100"))
FEE_RATE = float(os.getenv("PAPER_FEE_RATE", "0.001"))
RISK_PCT = float(os.getenv("PAPER_RISK_PCT", "0.01"))
RR = float(os.getenv("PAPER_REWARD_RISK", "2.0"))
DB = Path("tournament.sqlite3")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("paper-tournament")

AGENTS = {
 "smc": ("SMC + FVG", "SMC/FVG: sweep или BOS + FVG + подтверждение направления"),
 "trend": ("Trend Following", "Тренд: EMA20/50/200 + импульс RSI/MACD"),
 "breakout": ("Breakout", "Пробой: закрытие выше диапазона 20 свечей + объём"),
}
TFS = ["1m", "5m", "15m", "1h", "4h", "1d"]
TIMEFRAME_SECONDS = {"1m":60,"5m":300,"15m":900,"1h":3600,"4h":14400,"1d":86400}
exchange = ccxt.bybit({"enableRateLimit": True, "options":{"defaultType":"spot"}})
last_scan = {}

def db():
    con=sqlite3.connect(DB)
    con.row_factory=sqlite3.Row
    return con

def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS agents(
          id TEXT PRIMARY KEY, name TEXT, initial REAL, cash REAL, enabled INTEGER DEFAULT 1)""")
        c.execute("""CREATE TABLE IF NOT EXISTS trades(
          id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, side TEXT, status TEXT,
          opened TEXT, closed TEXT, entry REAL, exit REAL, qty REAL, stop REAL, target REAL,
          pnl REAL DEFAULT 0, fees REAL DEFAULT 0, reason TEXT, entry_tf TEXT)""")
        for aid,(name,_) in AGENTS.items():
            c.execute("INSERT OR IGNORE INTO agents(id,name,initial,cash,enabled) VALUES(?,?,?,?,1)",
                      (aid,name,START_CAPITAL,START_CAPITAL))
        c.commit()

def indicators(d):
    d=d.copy()
    for n in (20,50,200): d[f"ema{n}"]=d.close.ewm(span=n,adjust=False).mean()
    delta=d.close.diff()
    gain=delta.clip(lower=0).ewm(alpha=1/14,adjust=False).mean()
    loss=(-delta.clip(upper=0)).ewm(alpha=1/14,adjust=False).mean()
    rs=gain/loss.replace(0,float("nan"))
    d["rsi"]=100-100/(1+rs)
    e12=d.close.ewm(span=12,adjust=False).mean()
    e26=d.close.ewm(span=26,adjust=False).mean()
    d["macd"]=(e12-e26)-(e12-e26).ewm(span=9,adjust=False).mean()
    d["volavg"]=d.volume.rolling(20).mean()
    return d

def candles(tf, limit=260):
    raw=exchange.fetch_ohlcv(SYMBOL,timeframe=tf,limit=limit)
    if len(raw)<205: raise RuntimeError(f"Мало свечей {tf}: {len(raw)}")
    d=pd.DataFrame(raw,columns=["ts","open","high","low","close","volume"])
    return indicators(d).iloc[:-1].reset_index(drop=True) # only closed candles

def build_snapshot():
    return {tf:candles(tf) for tf in TFS}

def analyze(agent, ds):
    # Higher timeframes are direction filters; lower timeframes trigger entries.
    d1,d5,d15,h1,h4,day=[ds[x] for x in TFS]
    trend_up = h4.iloc[-1].ema50 > h4.iloc[-1].ema200 and day.iloc[-1].close > day.iloc[-1].ema50
    trend_down = h4.iloc[-1].ema50 < h4.iloc[-1].ema200 and day.iloc[-1].close < day.iloc[-1].ema50
    # Use 15m structure for context, 1m/5m for trigger.
    t=d5 if agent=="smc" else d15 if agent=="trend" else d5
    x=t.iloc[-1]; prev=t.iloc[-2]; prior=t.iloc[-22:-2]
    trigger_tf="5m" if agent in ("smc","breakout") else "15m"
    if agent=="smc":
        recent_low=float(prior.low.tail(10).min())
        sweep=float(x.low)<recent_low and float(x.close)>recent_low
        bos=float(x.close)>float(prior.high.max())
        fvg=float(x.low)>float(t.iloc[-3].high)
        fvg_pct=(float(x.low)-float(t.iloc[-3].high))/float(x.close)*100 if fvg else 0
        # Avoid claiming full SMC; mechanical three-candle proxy.
        buy=trend_up and (sweep or bos) and fvg and fvg_pct>=0.02 and x.close>x.open
        reason=f"HTF trend={'up' if trend_up else 'not-up'}; sweep={sweep}; BOS={bos}; FVG={fvg} ({fvg_pct:.3f}%)"
    elif agent=="trend":
        buy=(trend_up and x.ema20>x.ema50>x.ema200 and x.rsi>=52 and x.macd>prev.macd
             and x.close>x.ema20 and d15.iloc[-1].close>d15.iloc[-1].ema50)
        reason=f"HTF trend={'up' if trend_up else 'not-up'}; EMA20/50/200; RSI={x.rsi:.1f}; MACD rising"
    else:
        ceiling=float(prior.high.max())
        volume_ok=pd.notna(x.volavg) and x.volume>=x.volavg*1.2
        buy=trend_up and x.close>ceiling and volume_ok
        reason=f"HTF trend={'up' if trend_up else 'not-up'}; close vs 20-bar high; volume-confirmed={volume_ok}"
    return bool(buy),float(x.close),int(x.ts),trigger_tf,reason

def mark_to_market(price):
    with db() as c:
        agents=c.execute("SELECT * FROM agents").fetchall()
        result=[]
        for a in agents:
            rows=c.execute("SELECT * FROM trades WHERE agent=? AND status='OPEN'",(a["id"],)).fetchall()
            unreal=sum((price-r["entry"])*r["qty"] - (price*r["qty"]*FEE_RATE) for r in rows)
            equity=a["cash"]+sum(r["entry"]*r["qty"] for r in rows)+unreal
            result.append((a["id"],a["name"],a["cash"],equity,unreal))
        return result

def open_paper_trade(agent, price, tf, reason):
    with db() as c:
        a=c.execute("SELECT * FROM agents WHERE id=?",(agent,)).fetchone()
        if not a or not a["enabled"]: return False
        if c.execute("SELECT 1 FROM trades WHERE agent=? AND status='OPEN'",(agent,)).fetchone(): return False
        risk=max(0.01,a["cash"]*RISK_PCT)
        stop=price*0.99
        target=price+(price-stop)*RR
        qty=min(risk/(price-stop), a["cash"]/(price*(1+FEE_RATE)))
        if qty<=0: return False
        fees=qty*price*FEE_RATE
        c.execute("UPDATE agents SET cash=cash-? WHERE id=?",(qty*price+fees,agent))
        c.execute("""INSERT INTO trades(agent,side,status,opened,entry,qty,stop,target,fees,reason,entry_tf)
                     VALUES(?,'BUY','OPEN',?,?,?,?,?,?,?,?)""",
                  (agent,datetime.now(timezone.utc).isoformat(),price,qty,stop,target,fees,reason,tf))
        c.commit()
        return True

def close_open_trades(price, candle_low=None, candle_high=None):
    with db() as c:
        rows=c.execute("SELECT * FROM trades WHERE status='OPEN'").fetchall()
        for r in rows:
            exit_price=None; why=""
            lo=candle_low if candle_low is not None else price
            hi=candle_high if candle_high is not None else price
            if lo<=r["stop"]: exit_price=r["stop"]; why="виртуальный стоп"
            elif hi>=r["target"]: exit_price=r["target"]; why="виртуальный тейк"
            if exit_price is None: continue
            fee=exit_price*r["qty"]*FEE_RATE
            proceeds=exit_price*r["qty"]-fee
            pnl=proceeds-r["entry"]*r["qty"]-r["fees"]
            c.execute("UPDATE agents SET cash=cash+? WHERE id=?",(proceeds,r["agent"]))
            c.execute("UPDATE trades SET status='CLOSED',closed=?,exit=?,pnl=?,fees=fees+?,reason=reason||? WHERE id=?",
                      (datetime.now(timezone.utc).isoformat(),exit_price,pnl,fee," | "+why,r["id"]))
        c.commit()

def agent_stats(aid):
    with db() as c:
        a=c.execute("SELECT * FROM agents WHERE id=?",(aid,)).fetchone()
        closed=c.execute("SELECT * FROM trades WHERE agent=? AND status='CLOSED' ORDER BY id DESC",(aid,)).fetchall()
        opened=c.execute("SELECT * FROM trades WHERE agent=? AND status='OPEN'",(aid,)).fetchall()
        wins=sum(1 for r in closed if r["pnl"]>0)
        pnl=sum(r["pnl"] for r in closed)
        return a,closed,opened,wins,pnl

def fmt(v): return f"{v:,.2f}"

def menu():
    return InlineKeyboardMarkup([
      [InlineKeyboardButton("🤖 Агент 1 — SMC + FVG",callback_data="agent:smc")],
      [InlineKeyboardButton("📈 Агент 2 — Trend Following",callback_data="agent:trend")],
      [InlineKeyboardButton("⚡ Агент 3 — Breakout",callback_data="agent:breakout")],
      [InlineKeyboardButton("🏆 Общий рейтинг",callback_data="leaderboard"),
       InlineKeyboardButton("📜 Все сделки",callback_data="alltrades")],
      [InlineKeyboardButton("⏸ Пауза/▶ Возобновить",callback_data="togglemenu")]
    ])

async def owner(update):
    u=update.effective_user
    if not u or u.id!=OWNER_ID:
        if update.effective_message: await update.effective_message.reply_text("Доступ запрещён.")
        return False
    return True

async def start(update:Update,ctx:ContextTypes.DEFAULT_TYPE):
    if not await owner(update): return
    await update.message.reply_text("🏆 Турнир виртуальных стратегий v3.0\n"
       "Три независимых счёта по $100. Только виртуальные сделки, реальные ордера отключены.\n"
       "BTC/USDT · 1m, 5m, 15m, 1h, 4h, 1D\n\nВыбери агента:",reply_markup=menu())

async def dashboard(update,ctx):
    if not await owner(update): return
    price=(await asyncio.to_thread(exchange.fetch_ticker,SYMBOL))["last"]
    rows=mark_to_market(float(price))
    text="🏆 ТУРНИР СТРАТЕГИЙ\n"
    for aid,name,cash,equity,unreal in rows:
        text+=f"\n{name}\nБаланс: ${equity:.2f} | P/L открытых: ${unreal:+.2f}"
    await update.effective_message.reply_text(text,reply_markup=menu())

async def show_agent(q, aid):
    a,closed,opened,wins,pnl=agent_stats(aid)
    try: price=float((await asyncio.to_thread(exchange.fetch_ticker,SYMBOL))["last"])
    except: price=0
    open_txt="Нет открытых позиций."
    if opened:
        r=opened[0]; up=(price-r["entry"])*r["qty"]-price*r["qty"]*FEE_RATE
        open_txt=(f"BUY {r['qty']:.6f} BTC\nВход: ${r['entry']:.2f}\nСейчас: ${price:.2f}\n"
                  f"Стоп: ${r['stop']:.2f} · Тейк: ${r['target']:.2f}\nПлавающий P/L: ${up:+.2f}\n"
                  f"ТФ входа: {r['entry_tf']}")
    equity=a["cash"]+sum(r["entry"]*r["qty"] for r in opened)
    equity += sum((price-r["entry"])*r["qty"]-price*r["qty"]*FEE_RATE for r in opened) if price else 0
    winrate=(wins/len(closed)*100) if closed else 0
    text=(f"🤖 {a['name']}\nСтатус: {'работает' if a['enabled'] else 'пауза'}\n"
          f"Старт: ${a['initial']:.2f}\nДенежный остаток: ${a['cash']:.2f}\n"
          f"Текущий капитал: ${equity:.2f}\nРезультат закрытых: ${pnl:+.2f}\n"
          f"Закрытых сделок: {len(closed)} · прибыльных: {wins} ({winrate:.1f}%)\n\n"
          f"📍 Открытая позиция:\n{open_txt}\n\nПоследние сделки:")
    for r in closed[:5]:
        text+=f"\n#{r['id']} {r['side']} {r['entry']:.2f} → {r['exit']:.2f} | P/L ${r['pnl']:+.2f}"
    if not closed: text+="\nПока нет закрытых сделок."
    kb=InlineKeyboardMarkup([[InlineKeyboardButton("⏸ Пауза" if a["enabled"] else "▶ Возобновить",callback_data=f"toggle:{aid}")],
       [InlineKeyboardButton("🔄 Обновить",callback_data=f"agent:{aid}"),InlineKeyboardButton("⬅️ Меню",callback_data="home")]])
    await q.edit_message_text(text,reply_markup=kb)

async def callback(update:Update,ctx:ContextTypes.DEFAULT_TYPE):
    q=update.callback_query
    if q.from_user.id!=OWNER_ID: await q.answer("Доступ запрещён",show_alert=True); return
    await q.answer()
    data=q.data
    if data=="home":
        await q.edit_message_text("🏆 Турнир виртуальных стратегий v3.0",reply_markup=menu())
    elif data.startswith("agent:"):
        await show_agent(q,data.split(":")[1])
    elif data.startswith("toggle:"):
        aid=data.split(":")[1]
        with db() as c:
            c.execute("UPDATE agents SET enabled=1-enabled WHERE id=?",(aid,)); c.commit()
        await show_agent(q,aid)
    elif data=="togglemenu":
        await q.edit_message_text("Для паузы или запуска открой карточку нужного агента.",reply_markup=menu())
    elif data=="leaderboard":
        price=float((await asyncio.to_thread(exchange.fetch_ticker,SYMBOL))["last"])
        rows=mark_to_market(price)
        rows.sort(key=lambda x:x[3],reverse=True)
        txt="🏆 РЕЙТИНГ (по текущему капиталу)\n"
        for i,(aid,name,cash,equity,unreal) in enumerate(rows,1):
            txt+=f"\n{i}. {name}: ${equity:.2f} ({(equity/START_CAPITAL-1)*100:+.2f}%)"
        await q.edit_message_text(txt,reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Меню",callback_data="home")]]))
    elif data=="alltrades":
        with db() as c: rows=c.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 15").fetchall()
        txt="📜 ПОСЛЕДНИЕ СДЕЛКИ\n"
        for r in rows:
            txt+=f"\n#{r['id']} {AGENTS[r['agent']][0]} · {r['status']} · {r['entry']:.2f}"
            if r["exit"]: txt+=f" → {r['exit']:.2f} · ${r['pnl']:+.2f}"
        if not rows: txt+="\nСделок пока нет."
        await q.edit_message_text(txt,reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Меню",callback_data="home")]]))

async def scan_loop(ctx):
    try:
        ds=await asyncio.to_thread(build_snapshot)
        # use 1m candle for mark-to-market and virtual SL/TP checks
        m=ds["1m"].iloc[-1]
        await asyncio.to_thread(close_open_trades,float(m.close),float(m.low),float(m.high))
        for aid in AGENTS:
            a,_,_,_,_=agent_stats(aid)
            if not a["enabled"]: continue
            buy,price,ts,tf,reason=await asyncio.to_thread(analyze,aid,ds)
            key=(aid,ts)
            if buy and not last_scan.get(aid)==ts:
                opened=await asyncio.to_thread(open_paper_trade,aid,price,tf,reason)
                last_scan[aid]=ts
                if opened:
                    await ctx.bot.send_message(OWNER_ID,
                       f"🟢 ВИРТУАЛЬНАЯ СДЕЛКА · {AGENTS[aid][0]}\nBTC/USDT BUY ${price:.2f}\n"
                       f"ТФ сигнала: {tf}; контекст: 1h/4h/1D\n{reason}\n"
                       f"Виртуальные стоп −1%, тейк +{RR:.1f}R. Реальный ордер не отправлялся.")
    except Exception:
        log.exception("scan loop failed")

async def post_init(app):
    init_db()
    await asyncio.to_thread(exchange.load_markets)
    app.job_queue.run_repeating(scan_loop,interval=POLL_SECONDS,first=5,name="paper-scan")
    log.info("Paper tournament ready; no exchange keys or order methods are used.")

def main():
    if not TOKEN or OWNER_ID<=0: raise RuntimeError("Заполни TELEGRAM_BOT_TOKEN и TELEGRAM_OWNER_ID в .env")
    if START_CAPITAL<=0 or not 0<RISK_PCT<=0.05: raise RuntimeError("Проверь виртуальный капитал и риск.")
    app=Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start",start))
    app.add_handler(CommandHandler("menu",start))
    app.add_handler(CommandHandler("status",dashboard))
    app.add_handler(CallbackQueryHandler(callback))
    app.run_polling()

if __name__=="__main__": main()
