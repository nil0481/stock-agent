# Pre-Results Radar (NSE F&O)

Local dashboard on **http://localhost:8379**. Static page; it only changes when you press **Refresh** (sends Telegram)
or at the daily **08:30 IST** run, which also sends the Telegram message.

On Windows, start the server in the background from PowerShell:

    powershell -ExecutionPolicy Bypass -File .\run.ps1

The launcher checks startup and reports the URL only after the server responds. Startup errors are in `data/server.error.log`.

On Linux:

    ./run.sh                          # start the server (background)
    python3 radar/job.py              # build once from the terminal
    python3 radar/job.py --telegram   # build once and send Telegram

Put keys in `.env` (copy of `.env.example`): `FREEMODEL_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
Optionally add `OPENAI_API_KEY` for fallback: Freemodel is always tried first; successful responses skip OpenAI.
Request errors, empty or incomplete responses, and unusable output trigger OpenAI when its key is configured.
Without a Freemodel key, OpenAI can also run on its own. If both fail, the dashboard uses its existing basic summaries.
Cached summaries are reused without calling either provider.
The fallback model defaults to [gpt-5.4-mini](https://developers.openai.com/api/docs/models/gpt-5.4-mini); set `OPENAI_MODEL` to override it.
Restart the server after editing `.env` (on Linux: `pkill -f radar/server.py; ./run.sh`).

Data sources (all NSE public data): F&O lot list, board-meeting intimations + event calendar, integrated XBRL
results filings, corporate announcements (attached PDFs are read), daily price history. Sector names from niftyindices.com.
The first build takes ~15 minutes (downloads ~200 stocks' filings); later builds use the cache in `data/cache`.
