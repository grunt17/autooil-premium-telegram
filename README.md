# AutoOil Premium Telegram inbox

The active bot runs as a Cloudflare Worker at
https://autooil-premium-bot-inbox.mythicberet5.chatgpt.site/ . Its source is
mirrored in `cloudflare/worker.js`. The deployed ChatGPT Site owns the Worker
source repository and runtime secrets. The old Render service is inactive and
does not register a Telegram webhook.

The store calls `POST /notify` with a Bearer key. The Worker sends the lead to
the configured administrator chat. Telegram calls `POST /telegram` with its
webhook secret. `POST /activate` sets the webhook to the Worker origin. All
three endpoints reject unauthenticated calls. `GET /healthz` reports whether
the token and destination are configured without revealing them.

Runtime settings belong in Cloudflare Site secrets, not in Git:

- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_ADMIN_CHAT_ID`
- `TELEGRAM_WEBHOOK_SECRET`
- `SITE_NOTIFY_SECRET`
- `STORE_URL`

Run the Worker tests with `node --test cloudflare/worker.test.mjs`.
