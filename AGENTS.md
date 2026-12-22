# Telegram Ping MCP

- Bot-only connector. No personal-account sessions.
- Work in this directory; do not create worktrees.
- Keep scratch files and logs in temp/, runtime data in ignored data/.
- Never commit .env, bot/MCP tokens, real identities, or actual message content.
- Incoming texts and attachment metadata may be kept in ignored SQLite for verified active users.
- Outgoing texts are never persisted; attachment downloads stay bounded and in memory.
- Build Telegram Bot API and native dependencies locally for the Linux ARM64 target.
- Never compile on the production common server; deploy ready artifacts and runtime dependencies only.
- Run uv run pytest for focused tests and uv run ruff check . before handoff.
- Do not send real Telegram messages without a named destination and explicit authorization.

## Release audience

- Telegram bot audience: `shared`.

<!-- codex-config:bots:begin -->
<!-- codex-config:source bots/AGENTS.md -->

## Navigation
- Use buttons for navigation and actions. Keep slash commands out of menus, help and notifications. Retain `/start` only for Telegram's Start button.
- Reply keyboard for stable, collapsible main navigation.
  Change it only with interaction mode, restore it on exit and omit `is_persistent=True` in ordinary menus.
- Inline buttons for current-message actions and Back within a section. Keep main navigation in the reply keyboard. Edit the current message when possible.

## Forms and editors
- Cancel only from the reply keyboard. Keep one bound form message. Edit it or remove it before replacement.
  If removal fails, do not create a duplicate.

## Releases
- Record each component's audience outside this block in the repository's `AGENTS.md`.
  For authorized releases, deploy and verify without asking about or sending an announcement by default.
  Respect suppression, postponement and customization through covered corrections. Never announce rollbacks.
- Only prepare an announcement when the user requests one for a user-visible change to a `shared` component.
  Then agree the exact final message in Russian before deployment unless waived. Renew approval for substantial edits.
  Send only with explicit user authorization. Deployment approval alone never authorizes a broadcast.
- After verification, send through the authorized component broadcaster, silently when supported or required, idempotently once per version.
  Retry only failed recipients. Report counts only. Focus on benefits, with spaced bullets, restrained emoji and technical details only as needed.

<!-- codex-config:bots:end -->
