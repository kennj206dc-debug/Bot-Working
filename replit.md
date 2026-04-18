# Workspace

## Overview

pnpm workspace monorepo using TypeScript, plus a Discord bot written in Python.
The Discord bot is the primary active service — it handles reputation, XP/leveling, moderation, trading, giveaways, tickets, and more for the Discord server.

---

## Tech Stack

| Layer | Technology |
|---|---|
| Monorepo tool | pnpm workspaces |
| Node.js | 24 |
| Package manager | pnpm |
| TypeScript | 5.9 |
| API framework | Express 5 |
| Database (TS) | PostgreSQL + Drizzle ORM |
| Validation | Zod (`zod/v4`), `drizzle-zod` |
| API codegen | Orval (from OpenAPI spec) |
| Build | esbuild (CJS bundle) |
| Python | 3.11 |
| Discord bot | discord.py + aiohttp + httpx + python-dotenv |

---

## Discord Bot

### Location & Runtime
- **File**: `bot/bot.py`
- **Workflow**: `Discord Bot` — runs via `python bot/bot.py`
- **Database**: SQLite at `reputation.db` (auto-created on first run)

### Required Secrets
| Secret | Purpose |
|---|---|
| `DISCORD_BOT_TOKEN` | Bot login token from Discord Developer Portal |
| `GUILD_ID` | Numeric ID of the Discord server |

### Optional Env Var
| Variable | Default | Purpose |
|---|---|---|
| `DB_PATH` | `reputation.db` | Path to the SQLite database file |

---

## Bot Configuration

### Reputation Settings
| Setting | Value |
|---|---|
| Max reps to same person per 24h | 1 |
| Max total reps given per 24h | 8 |
| Cooldown | 86400s (24 hours) |

### XP Settings
| Setting | Value |
|---|---|
| XP per message | 1 |
| XP per reaction | 10 |
| Anti-spam cooldown | 3 seconds between XP-earning messages |

### Rep Tier System
| Tier | Min Rep | Color | Emoji |
|---|---|---|---|
| S | 50 | Purple `#A855F7` | Crown |
| A | 30 | Gold `#FFD700` | Gold medal |
| B | 15 | Silver `#C0C0C0` | Silver medal |
| C | 5 | Bronze `#CD7F32` | Bronze medal |
| D | 0 | Grey `#808080` | Stone |

---

## Channel IDs

### XP-Earning Channels
Members earn XP by chatting in these channels:
- `1484439054425788596`
- `1481311198606659604`
- `1484592204076027904`
- `1485161856451477707`
- `1485160862623862916`
- `1485126318466011286`
- `1485185818774601728`
- `1476769779397165060`
- `1476769778948509861`
- `1484355099101761687`
- `1484383904201965588`
- `1484385788417540298`
- `1484386432582946826`
- `1483225011002277991`
- `1476769779871252591`
- `1486299435955654687`

### Special Channels
| Purpose | Channel ID |
|---|---|
| Level-up announcements | `1484441205986299934` |
| Mod log | `1486450093107183656` |
| Mute log | `1482568024337809589` |
| Mute monitor (watched) | `1484776974865010869`, `1484437510456344770` |

---

## Role IDs

### Moderator / Admin Roles (bypass permission checks)
- `1481174048770756692`
- `1486393866872426596`

### Rep Threshold Roles
| Min Rep | Role ID |
|---|---|
| 35 | `1486233933694763008` |
| 30 | `1486233930561486950` |
| 25 | `1486233926812045523` |
| 20 | `1486233812353552455` |
| 15 | `1486233487118700544` |
| 10 | `1486233403136409671` |
| 5 | `1486233092791205898` |
| 4 | `1486233630274617384` |
| 3 | `1486233550238908498` |
| 2 | `1486233637539020870` |
| 1 | `1486233558975647834` |

---

## Slash Commands

### Reputation
| Command | Description | Who |
|---|---|---|
| `/posrep` | Give a positive rep point to a member | Anyone |
| `/negrep` | Remove a rep point from a member | Anyone |
| `/checkrep` | Check a member's reputation | Anyone |
| `/rephistory` | View all reps received by a member with reviews | Anyone |
| `/leaderboard` | Show the top 10 most repped members | Anyone |
| `/acctrnf` | Transfer rep from an old account to a new one | Admin |
| `/setrep` | Set a member's rep to a specific value | Admin |
| `/exportrep` | Export all rep data to a JSON file | Admin |
| `/resetreps` | Reset everyone's daily rep usage | Admin |
| `/syncroles` | Sync rep roles for every member | Admin |

### XP / Leveling
| Command | Description | Who |
|---|---|---|
| `/rank` | Check your or another member's XP level and rank | Anyone |
| `/showxp` | Show a member's current XP and level | Anyone |
| `/xpleaderboard` | Show the top 10 members by XP | Anyone |
| `/setxp` | Set a member's XP to a specific value | Admin |

### Invites
| Command | Description | Who |
|---|---|---|
| `/invites` | Check how many invites a member has | Anyone |
| `/addinvites` | Manually add invites to a member | Admin |

### Moderation
| Command | Description | Who |
|---|---|---|
| `/purge` | Delete messages in a channel | Admin |
| `/ban` | Ban a member | Admin |
| `/unban` | Unban a user by their ID | Admin |
| `/timeout` | Timeout a member for a set duration | Admin |
| `/addrole` | Add a role to a member | Admin |
| `/removerole` | Remove a role from a member | Admin |
| `/setafk` | Set yourself as AFK | Mod/Manager |
| `/removeafk` | Manually remove someone's AFK status | Admin |

### Giveaways
| Command | Description | Who |
|---|---|---|
| `/gcreate` | Create a giveaway | Mod/Manager/Admin |
| `/showgwwin` | Show the winner(s) of a giveaway | Anyone |
| `/greroll` | Reroll a giveaway to pick new winner(s) | Mod/Manager/Admin |

### Trading / Marketplace
| Command | Description | Who |
|---|---|---|
| `/sell` | Post a trade listing in the trades channel | Anyone |
| `/sellitem` | Post a fixed-price item listing | Anyone |
| `/sendproof` | Submit proof with a member tag, picture, and review | Anyone |
| `/createdod` | Post a Deal of the Day (expires in 4 hours) | Admin |

### Live / Streaming
| Command | Description | Who |
|---|---|---|
| `/stream` | Post your stream link to the streams channel | Anyone |
| `/golive` | Manually announce that you're live (TikTok/Twitch/Kick) | Anyone |
| `/tiktoktest` | Force-send latest TikTok video notification | Admin |
| `/testlivenotif` | Send a test @everyone live notification | Admin |

### Tickets / Support
| Command | Description | Who |
|---|---|---|
| `/setuptickets` | Post the ticket panel in the support channel | Admin |
| `/close` | Close the current ticket channel | Anyone |
| `/addmember` | Add a member to a ticket channel | Anyone |

### Payment Links
| Command | Description |
|---|---|
| `/liampp` | Liam's PayPal link |
| `/liambank` | Liam's bank details |
| `/logiepp` | Logie's PayPal link |
| `/alabamapp` | Alabama's PayPal link |
| `/elitepp` | Elite's PayPal link |
| `/kaypp` | Kay's PayPal link |
| `/kayrev` | Kay's Revolut link |

### Setup / Info
| Command | Description | Who |
|---|---|---|
| `/setuprules` | Post the server rules embed to the rules channel | Admin |
| `/faq` | Browse the full list of bot features and commands | Anyone |
| `/testmodlog` | Send a test entry to the mod log | Admin |

---

## Event Listeners

| Event | What it does |
|---|---|
| `on_ready` | Syncs slash commands, loads sticky messages, caches invites |
| `on_message` | Awards XP, handles AFK detection, resticks sticky messages |
| `on_raw_reaction_add` | Awards XP for reactions |
| `on_invite_create/delete` | Tracks invite cache |
| `on_member_join` | Welcome message, logs inviter |
| `on_member_remove` | Logs who left and via which invite |
| `on_message_delete` | Logs deleted messages to mod log |
| `on_message_edit` | Logs edited messages to mod log |
| `on_member_ban/unban` | Logs to mod log |
| `on_member_update` | Detects mutes/timeouts via permission changes |
| `on_guild_channel_update` | Watches for per-member channel permission overwrites (mute monitor) |

---

## Database Tables (SQLite)

| Table | Purpose |
|---|---|
| `reputation` | Stores each member's total rep points |
| `rep_log` | Logs every rep given (giver, receiver, timestamp, review, type) |
| `xp` | Stores each member's XP, level, and last XP timestamp |
| `sticky_messages` | Stores sticky message content and message ID per channel |

---

## Key TypeScript Commands (monorepo)

- `pnpm run typecheck` — full typecheck across all packages
- `pnpm run build` — typecheck + build all packages
- `pnpm --filter @workspace/api-spec run codegen` — regenerate API hooks/Zod schemas
- `pnpm --filter @workspace/db run push` — push DB schema changes (dev only)
- `pnpm --filter @workspace/api-server run dev` — run API server locally
