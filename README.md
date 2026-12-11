# yt-summary-bot

A Telegram bot that summarizes YouTube videos. Send a link, pay a small Telegram Stars
fee, get a summary: TL;DR, key points and clickable timestamps to the main moments.

- **Bring your own key.** Each user pastes their own API key for Anthropic (Claude), Google
  Gemini, OpenRouter or OpenAI, so the AI costs go to their own account. The bot recognises the
  provider from the key, checks it, stores it encrypted (Fernet, `KEY_ENCRYPTION_SECRET`)
  and deletes the message that contained it. `/model` picks the model, `/forgetkey` deletes
  the key.
- The transcript comes from the video's captions (human-made where available, otherwise
  YouTube's auto-captions), fetched with yt-dlp. Videos without captions are rejected
  **before** the user pays.
- The fee is a Stars invoice (`XTR`) per summary. If anything fails after payment (bad key,
  no credit at the provider, YouTube error), the stars are refunded automatically with
  `refundStarPayment`.
- **Audio summaries.** Each summary is also read aloud as a short spoken version the model
  writes alongside the text, sent to the chat as an audio file and added to the user's
  private podcast feed (`/feed`). Users with an OpenAI or Gemini key get it read with their
  own key at no extra fee; everyone else gets a local [Piper](https://github.com/OHF-Voice/piper1-gpl)
  voice on the server for +1 ⭐ (`AUDIO_STARS`). `/audio off` skips it.
- Summaries are cached per video, language and model, so a repeat request is instant and
  doesn't use the user's key.

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
   No payment provider setup is needed for Stars.
2. `cp .env.example .env`, fill in the token, a generated `KEY_ENCRYPTION_SECRET` (command
   in the file) and your Telegram user id in `ADMIN_USER_IDS`.
3. `docker compose up -d --build`

The bot long-polls Telegram. The only port is the podcast feed server on
`127.0.0.1:8096`; put Caddy in front and set `BASE_URL`:

```
ssmmrrzz.giant.ninja {
    reverse_proxy 127.0.0.1:8096
}
```

Feed URLs contain a random per-user secret (`/feed new` replaces it). Piper voices are
downloaded to `data/piper/` on first use (60–120 MB each), audio files go to `data/audio/`. Keep
`KEY_ENCRYPTION_SECRET` safe and unchanged: without it the stored keys can't be decrypted
and users have to paste them again.

## Commands

- send a YouTube link: check it, send the invoice, summarize after payment
- `/start`, `/help`: how it works and prices
- paste an API key: check it, store it encrypted, delete the message
- `/key`: show which key is set; `/forgetkey`: delete it
- `/model <name>`: choose the model (checked against the provider's model list)
- `/lang <language>`: summary language (`/lang auto` follows Telegram)
- `/audio on|off`: audio versions
- `/feed`: the private podcast feed URL; `/feed new` replaces it
- `/paysupport`, `/terms`: required by Telegram for bots that take payments
- admins only: `/stats` (users, stars, recent payments), `/refund <job id>`

## Pricing

Default: 5 ⭐ per summary, first one free per user, 4 hour max. Set
`PRICE_STARS_PER_EXTRA_HOUR` to charge more for long videos. Admins pay no fee.

Default models when a key is added: `claude-opus-5-5` (Anthropic), `gemini-flash-latest`
(Gemini, falling back to the newest Flash model the key can use) and
`anthropic/claude-opus-5.5` (OpenRouter) and `gpt-6.2-sol` (OpenAI, falling back to the
newest Sol model the key can use). A 1-hour video is roughly 15k input tokens.

A Claude or ChatGPT subscription doesn't include API access: the APIs are separate
pay-as-you-go accounts (console.anthropic.com, platform.openai.com). Gemini's free tier is
the no-cost option.

Stars collect in the bot's balance. Telegram lets you withdraw them through Fragment after
a holding period and above a minimum balance, or spend them on Telegram ads.

## Data

`data/bot.db` (SQLite) holds users (with encrypted API keys), jobs (with Telegram charge
ids for refunds) and the summary cache.
