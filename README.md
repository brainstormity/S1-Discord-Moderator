# S1 Discord Moderator

*Formerly Jev-Moderation-Bot.*

A Discord moderation bot built on fast "System 1" decision models. It uses Google's [Gemini Decision 2](https://ai.google.dev/gemini-api/docs/decisions-api) by default and is designed to fit in its free tier. It removes spam and scams, times out members who flood or who keep sending and deleting messages, and lets moderators profile members.

## What it does

- **Spam and scam detection**: Messages are classified by AI and removed if flagged. Links and mass pings are checked immediately; other messages wait briefly so many can share one request. Edited messages are checked again.
- **Hidden scam links**: The address of every link is judged separately from the message, so "is `<scam link>` a scam?" can't be used to sneak a live link past the bot. The member gets the normal warning steps and a note on how to ask safely. Staff can still quote such links.
- **Link guard**: Members can link to well-known sites and any site an administrator allows (`/allow-site` shows the list). Other links and self-promotion are removed with a friendly note in the channel and a copy in the mod log, but no offense or timeout. After 3 reminders in a day, further links count as offenses. Scam links always count.
- **Send-and-delete guard**: Members who repeatedly post messages and quickly delete them get a warning DM and a 5-minute timeout. After that, timeouts last 24 hours, then 7 days, then 28 days. Moderators see what was deleted.
- **Flood guard**: Posting 6 messages in 8 seconds, or the same message 4 times in a minute, causes a timeout and removes the messages. This uses no AI quota.
- **Progressive discipline** (AI detections):
  - 1st offense: Warning DM
  - 2nd offense: Final warning DM
  - 3rd offense: 10-minute timeout (customizable)
  - 4th+ offenses: 1-hour timeout (customizable)
- **User profiling (`/profile`)**: Analyzes a user's recent messages (10 to 100) and scores them across several metrics: scam risk, spamminess, noobness, toxicity, and helpfulness. Assigns a persona (e.g. beginner, regular, spammer, troll) and suggests next steps.
- **Rolling message cache & channel fallback**:
  - Passively logs incoming chat messages into a local SQLite database with timestamps.
  - If a member is new or has no cached history, moderators can pick a channel from a dropdown to fetch recent messages on the fly. All scanned messages are cached so subsequent lookups are instant.
- **Mod log channel**: Every removal, warning, timeout, pardon and service notice is posted to the `#mod-log` channel an administrator picks with `/set-mod-log`, with a button for administrators to pardon false positives after a private confirmation.
- **Dynamic false-flag learning**: When an admin pardons a message the AI flagged as spam or a scam, that message is saved as a safe precedent and included in future AI checks for that server, preventing repeated false alarms.

## Commands

| Command | Arguments | Permission | Description |
| :--- | :--- | :--- | :--- |
| `/profile` | `user`, `[message_count]`, `[channel]` | Moderate Members | Builds an AI profile for a member scoring scam risk, spam, noobness, and toxicity. |
| `/user-offenses` | `user` | Moderate Members | Lists a member's past moderation infractions and resolution status. |
| `/set-mod-log` | `channel` | Administrator | Sets the channel where moderation alerts and action buttons are posted. |
| `/unset-mod-log` | None | Administrator | Unsets the alert channel (actions still write to the Discord audit log). |
| `/set-timeouts` | `first_offense_mins`, `subsequent_offense_mins` | Administrator | Configures timeout durations for the 3rd and 4th+ offenses. |
| `/set-thresholds` | `tier1`, `tier2` | Administrator | Configures AI confidence sensitivity thresholds. |
| `/set-flood-guard` | `messages`, `[seconds]` | Administrator | Sets the flood limit. 0 messages turns it off. |
| `/set-delete-guard` | `deletes`, `[window_minutes]`, `[timeout_hours]` | Administrator | Sets the send-and-delete limit and the timeout that follows the warning. 0 deletes turns it off. |
| `/set-link-guard` | `enabled` | Administrator | On (default): only allowed sites. Off: any link that isn't a scam or spam. |
| `/allow-site` | `domain`, `[remove]` | Administrator | Allows links to a site, or removes it from the list. |
| `/quota` | None | Moderate Members | Shows today's AI quota usage. |
| `/pardon` | `user` | Administrator | Manually lifts a timeout, and pardons the latest offense. AI spam and scam flags are also saved as safe memory. |
| `/export-feedback`| `file_format` (json/csv) | Administrator | Exports flagged messages and pardon history for offline review. |
| `/mod-config` | None | Administrator | Shows current server settings and active false-flag precedent count. |
| `/help` | None | Moderate Members | Displays an ephemeral reference guide of all available commands. |

You can also right-click any user in Discord -> **Apps** -> **Generate AI Profile** to profile them directly.

## Setup

### 1. Requirements
- Python 3.10 or newer
- Discord bot token ([Discord Developer Portal](https://discord.com/developers/applications))
- Gemini API key ([Google AI Studio](https://aistudio.google.com/api-keys))

### 2. Install dependencies
```bash
git clone https://github.com/brainstormity/Jev-Moderation-Bot.git S1-Discord-Moderator
cd S1-Discord-Moderator

python3 -m venv venv
source venv/bin/activate

pip install -r requirements.txt
```

### 3. Environment variables
Copy `.env.example` to `.env`:
```bash
cp .env.example .env
```

Set your tokens in `.env`:
```env
DISCORD_TOKEN=your_discord_bot_token
GEMINI_API_KEY=your_gemini_api_key
DATABASE_PATH=bot_data.db
COMMAND_PREFIX=!
```

**Upgrading from Jev-Moderation-Bot?** Your database is upgraded automatically. If `.env` only has `TYPESAFE_API_KEY`, the bot keeps using Jev; add `GEMINI_API_KEY` to switch. Grant the new **View Audit Log** permission, then run `!sync` once to register the new commands. The link guard is on by default; use `/set-link-guard` to turn it off. The bot no longer bans anyone, so you can remove its Ban Members permission. Batching, `/quota` and hidden scam link detection need Gemini.

### 4. Discord Bot Permissions
In the Discord Developer Portal, enable these **Privileged Gateway Intents** under the **Bot** tab:
- **Message Content Intent**
- **Server Members Intent**

When inviting the bot, grant:
- Manage Messages
- Moderate Members (Timeout)
- View Channels
- Send Messages
- Embed Links
- Read Message History
- View Audit Log (needed by the send-and-delete guard)

### 5. Start the bot
```bash
python3 main.py
```

The bot will automatically initialize SQLite database tables on startup.

### 6. Syncing Commands (Owner Only)
To avoid hitting Discord rate limits on every bot restart, application commands are **not** synced automatically on startup. Whenever you first set up the bot, add new commands, or update existing ones, you must manually sync the application command tree.

You can run the owner prefix command either by **DMing the bot directly** or running it in a server channel:

```text
!sync
```

#### Sync Options
- `!sync` — Syncs all slash commands globally (recommended for production deployment).
- `!sync *` — Copies all commands to the current server and syncs. Best for testing in one server.
- `!sync ~` — Re-syncs only commands already registered to the current server. It does not add the bot's commands to a new server; use `!sync *` for that.
- `!sync ^` — Clears all commands from the current server.
- `!sync <guild_id_1> <guild_id_2>` — Syncs specific server IDs (e.g. `!sync 1234567890 9876543210`).

## Free tier capacity

Google's published free limits for `gemini-decision-2`, per Google project, are 200 requests/minute, 50,000 input tokens/minute and 10,000 requests/day (reset at midnight Pacific). Estimates for 60-character messages:

| Messages per request | Peak messages/minute | Messages/day |
| ---: | ---: | ---: |
| 1 (no batching) | 200 | 10,000 |
| 5 | 413 | 50,000 |
| 10 | 475 | 100,000 |
| 25 (bot maximum) | 518 | 250,000 |

Messages with links use about 70 more tokens each. The bot keeps 10% per-minute headroom, so expect slightly less at peak. Run `python scripts/capacity.py 60` to recalculate for your message length or limits.

How the bot stays within the limits:
- Batches only grow when chat is busy. In a quiet server each message is sent within about 1.5 seconds.
- If usage gets ahead of schedule, routine checks slow to roughly one request every 9 seconds so the quota lasts all day.
- The last 5% of the day is reserved for messages with links or mass pings.
- Short chatter ("lol", emoji, GIFs), repeated messages and floods don't use quota.
- Anything flagged inside a batch is checked again on its own before anyone is punished.

If you have a paid tier, raise `GEMINI_RPM`, `GEMINI_TPM` and `GEMINI_RPD` in `.env`.

### Privacy on the free tier

On Google's free tier, submitted content is [used to improve Google's products and may be read by human reviewers](https://ai.google.dev/gemini-api/terms). Paid usage is not used that way and costs $0.10 per million tokens. Check these before running on a public server:
- Discord's [Developer Policy](https://support-dev.discord.com/hc/en-us/articles/8563934450327-Discord-Developer-Policy) forbids using message content to train AI models without its permission.
- Google requires a paid tier if you offer the bot to users in the EEA, Switzerland or the UK.

The bot sends message text, but not usernames or user IDs, for classification. Profiles also include role names, account dates and past offenses. Messages are stored in your local SQLite database and are not pruned.

## How the send-and-delete guard works

1. A deletion counts if the member removed their own message within 5 minutes of posting it.
2. Five of those within 10 minutes triggers a timeout. So does 20 in 24 hours, if that is at least half of what the member posted.
3. Discord doesn't say who deleted a message, so the bot checks the audit log and discounts messages removed by moderators or other bots. Without **View Audit Log** it takes no action and warns the mod log instead.
4. The first time, the member gets a 5-minute timeout and a DM warning that they will be banned if they do it again. The bot never bans automatically: repeats get the longer timeouts, and banning is left to administrators.
5. Staff are exempt, unless you set `MODERATE_STAFF=true` in `.env` for testing. Discord still won't let bots time out administrators or the owner. Pardoning from the mod log lifts the timeout.

## How User Profiling Works

When you run `/profile @member`:
1. The bot checks SQLite for that user's recent messages (captured automatically by `on_message`).
2. If the user hasn't talked since the bot was added or has no cached history, you'll see a channel selector dropdown. Pick a channel where they were active.
3. The bot reads recent history in that channel until it reaches your requested message count (stopping early to avoid unnecessary API calls). All messages scanned during that pass are cached for future lookups.
4. It sends the message sample and prior infraction history to the AI to compute scores:
   - **Scam / Threat**: Phishing, malicious links, wallet/crypto solicitations.
   - **Spam / Promo**: Repetitive links, unsolicited ads, copy-paste flooding.
   - **Noobness**: Basic questions, confusion about server rules or Discord basics.
   - **Toxicity**: Hostility, insults, argumentative behavior.
   - **Helpfulness**: Constructive answers, community guidance.
5. The response includes an archetype summary and action buttons to view the exact messages sampled or scan another channel.

## How False-Flag Memory Works

When an admin clicks **Pardon (False Flag)** in the `#mod-log` channel:
1. The user's timeout is lifted and the offense is marked as pardoned in SQLite.
2. The message text is stored in `moderation_feedback`.
3. On future message evaluations in that server, recent pardoned messages are fed directly into the model's prompt as verified legitimate examples.
4. The bot immediately learns server-specific slang, links, and jokes without retraining.

Only AI spam and scam flags are remembered this way. Pardoning a flood, a send-and-delete, repeated links or a hidden scam link clears the offense but doesn't teach the AI that the message is safe.

## Fail-Open Architecture & Outage Monitoring

To protect communities from accidental mass deletions or bot crashes during upstream API outages, the moderation engine **fails open**:
- If an AI evaluation encounters a connection error, invalid API key, or unexpected exception, the message is allowed through without an AI check rather than deleted. The flood, send-and-delete and link guards don't need AI and keep working.
- **Outage Warning**: If evaluations fail for 3 consecutive messages in a server, the bot dispatches a one-time warning alert to the configured `#mod-log` channel, notifying administrators that automated moderation is temporarily offline.
- **Quota used up**: The bot posts one notice per day. The guards that don't need AI keep working.
- **Blocked by Google**: If Google's safety filter refuses a message, the bot asks moderators to review it.
- **Deduplication**: Additional message failures while in the outage state log warnings internally but do not spam `#mod-log`.
- **Recovery Notification**: Once a message evaluation succeeds after an outage, the bot resets the failure counter and posts an operational recovery notification to `#mod-log` confirming that automated moderation has resumed.

## Running Tests

Run the test suite with pytest:
```bash
python3 -m pytest -v
```

Tests cover SQLite migrations, message caching, channel scraping logic, escalation ladders, admin view permissions, slash commands, quota limits, batching, and the flood, link and send-and-delete guards. They run offline and need no API keys.

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.
