# yt-summary-bot

A Telegram bot that summarizes YouTube videos. Send a link, pay with Telegram Stars, get a
summary: TL;DR, key points and clickable timestamps to the main moments.

- The transcript comes from the video's captions (human-made where available, otherwise
  YouTube's auto-captions), fetched with yt-dlp. Videos without captions are rejected
  **before** the user pays.
- The summary is written by Claude (`claude-opus-5-5` by default) in the user's Telegram
  language, or the one they pick with `/lang`.
- Payment is a Stars invoice (`XTR`) per summary, priced by length. If anything fails after
  payment, the stars are refunded automatically with `refundStarPayment`.
- Summaries are cached per video and language, so a repeat request is instant and costs
  nothing in API fees.

## Setup

1. Create a new bot with [@BotFather](https://t.me/BotFather) and copy the token.
   No payment provider setup is needed for Stars.
2. Get an API key at https://console.anthropic.com.
3. `cp .env.example .env`, fill in both, and your Telegram user id in `ADMIN_USER_IDS`.
4. `docker compose up -d --build`

The bot long-polls Telegram, so no ports, domain or reverse proxy are needed.

## Commands

- send a YouTube link: check it, send the invoice, summarize after payment
- `/start`, `/help`: how it works and prices
- `/lang <language>`: summary language (`/lang auto` follows Telegram)
- `/paysupport`, `/terms`: required by Telegram for bots that take payments
- admins only: `/stats` (users, stars, token use, recent payments), `/refund <job id>`

## Pricing and costs

Defaults: 20 ⭐ up to 1 hour, +10 ⭐ for each further hour, 4 hour max, first summary free.
A 1-hour video is roughly 15k input tokens, about $0.10–0.15 per summary with Opus 5.5;
20 ⭐ is worth roughly $0.25 when withdrawn (check Telegram's current rate). Change the prices in `.env`. `CLAUDE_MODEL=claude-sonnet-5-5`
roughly halves API cost.

Stars collect in the bot's balance. Telegram lets you withdraw them through Fragment after
a holding period and above a minimum balance, or spend them on Telegram ads.

## Data

`data/bot.db` (SQLite) holds users, jobs (with Telegram charge ids for refunds) and the
summary cache.
