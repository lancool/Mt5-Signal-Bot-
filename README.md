# Mt5-Signal-Bot-

Provides live trading chart signals for MT5 and related platforms.

## Run locally

1. Install Python 3.12 and the dependencies:

   ```sh
   python -m pip install -r requirements.txt
   ```

2. Copy `.env.example` to `.env`, then add your Telegram bot token and Twelve Data API key:

   ```sh
   cp .env.example .env
   ```

   Keep `.env` private; it is excluded from Git.
   The bot reads these credentials only from the `.env` file next to `bot.py`;
   process or hosting-platform environment variables are ignored.

3. Start the bot. This installs packages from `requirements.txt` before launching:

   ```sh
   python bot.py
   ```

At startup, the bot checks the Telegram token with Telegram and the Twelve Data key
with a minimal EUR/USD price request. It starts polling only when both checks pass.
Use `python bot.py` as the host's startup command so dependencies are installed
automatically. If Telegram returns `401 Unauthorized`, replace the token in `.env`
with the current token from `@BotFather` (regenerate it there if revoked); the
application cannot make an invalid or revoked token valid.
