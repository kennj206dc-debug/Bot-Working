# Workspace

## Overview

pnpm workspace monorepo using TypeScript. Each package manages its own dependencies.
Also contains a Discord bot written in Python.

## Stack

- **Monorepo tool**: pnpm workspaces
- **Node.js version**: 24
- **Package manager**: pnpm
- **TypeScript version**: 5.9
- **API framework**: Express 5
- **Database**: PostgreSQL + Drizzle ORM
- **Validation**: Zod (`zod/v4`), `drizzle-zod`
- **API codegen**: Orval (from OpenAPI spec)
- **Build**: esbuild (CJS bundle)
- **Python version**: 3.11
- **Discord bot**: discord.py + aiohttp + httpx + python-dotenv

## Discord Bot

- **Location**: `bot/bot.py`
- **Workflow**: `Discord Bot` (runs via `python bot/bot.py`)
- **Features**: Reputation system, XP/leveling, role management, sticky messages, invite tracker, mute monitor
- **Database**: SQLite at `reputation.db`
- **Secrets required**: `DISCORD_BOT_TOKEN`, `GUILD_ID`

## Key Commands

- `pnpm run typecheck` — full typecheck across all packages
- `pnpm run build` — typecheck + build all packages
- `pnpm --filter @workspace/api-spec run codegen` — regenerate API hooks and Zod schemas from OpenAPI spec
- `pnpm --filter @workspace/db run push` — push DB schema changes (dev only)
- `pnpm --filter @workspace/api-server run dev` — run API server locally

See the `pnpm-workspace` skill for workspace structure, TypeScript setup, and package details.
