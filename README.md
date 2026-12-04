# Realt listing monitor

Every 20 minutes, GitHub Actions checks the five newest pages of Realt apartment listings in Grodno. New listings are sent to every Telegram user subscribed to the bot, and so are price changes of listings seen before. Seen listing IDs, prices, and subscribers are saved in `seen_ids.db` and committed to this repository.

## Setup

1. Create a Telegram bot with [@BotFather](https://t.me/BotFather).
2. Push this repository to GitHub. In **Settings → Secrets and variables → Actions**, add a repository secret named `TELEGRAM_BOT_TOKEN`.
3. In **Settings → Actions → General**, allow workflows to have read and write permissions for the repository. The workflow needs this to commit `seen_ids.db`.
4. In **Actions**, run **Monitor Realt listings** once with **Run workflow**. The first run records the current listings without sending old listings. New listings and price changes will be sent on later runs.
5. To receive notifications, open the bot and send it `/start`. The next scheduled run registers you as a subscriber and the bot replies with a confirmation; anyone else can subscribe the same way. To unsubscribe, send `/stop`.

If the repository previously used a single `TELEGRAM_CHAT_ID` secret, the first run after upgrading copies that chat ID into the `users` table automatically. Once you see it there (in the committed `seen_ids.db`), the `TELEGRAM_CHAT_ID` secret and its line in the workflow can be removed.

Keep the repository public to use GitHub-hosted Actions without a monthly minutes quota. In a private repository, the free plan has a limited number of Actions minutes; a run every 20 minutes is about 2,160 runs per 30 days, and short jobs may still be billed as one minute each. Check the current limits for your GitHub plan before relying on a private repository.

The bot token is stored as a GitHub secret and must not be added to this repository.# flatbot
