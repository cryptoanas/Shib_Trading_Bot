# 🤖 SHIB Short Trading Bot

A manual Telegram-controlled trading bot for 1000SHIB/USDT 
futures on Binance. You decide when to trade — the bot 
executes instantly and manages your position.

---

## ⚡ Features

- Manual control via Telegram commands
- 5x leverage, 10% capital per trade
- Automatic Take Profit monitoring
- Multi-timeframe analysis (1H + 15m + 5m)

## 📊 Indicators

- SMA 50 / EMA 50 / EMA 200
- RSI 14 (Wilder smoothing)
- VWAP + Standard Deviation Bands
- Pivot High Detection (Swing + Cluster + Strength scoring)
- Bitcoin 1D High/Low context

## 📱 Telegram Commands

| Command | Description |
|---------|-------------|
| `/short` | Open SHORT at market price |
| `/tp 0.0065` | Set Take Profit |
| `/close` | Emergency close |
| `/mtf` | Multi-timeframe analysis |
| `/ma` | All indicators combined |
| `/rsi` | RSI 14 detailed |
| `/vwap` | VWAP + bands |
| `/pivot` | Swing high clusters |
| `/btc` | Bitcoin 1D candle |
| `/pnl` | Current profit |
| `/calc 0.0064 0.0065` | Simulate exit prices |
| `/status` | Position info |
| `/balance` | Wallet balance |

## ⚙️ Setup

1. Clone the repository
2. Install dependencies:
   pip install python-binance requests
3. Fill in your API keys in the config section
4. Run the bot:
   python3 shib_manual_bot.py

## 🔑 Required API Keys

- Binance API Key + Secret (Futures enabled)
- Telegram Bot Token (from @BotFather)
- Telegram Chat ID (from @userinfobot)

## ⚠️ Disclaimer

This bot is for personal use only. 
Crypto trading involves significant risk. 
Never trade more than you can afford to lose.
