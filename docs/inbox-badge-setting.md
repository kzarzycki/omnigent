# Inbox badge setting

The number on the sidebar's Inbox row can count two things:

| Setting | Counts |
| --- | --- |
| `all` (default) | Pending session questions and approval cards, plus unread comments, automation runs, Omni Advisor suggestions and unread sessions. This is upstream's behavior. |
| `approvals_only` | Pending session questions and approval cards only (`pendingApprovalCount`). No unread sessions and no "+" marker. |

Only the badge changes: the Inbox page and its lists always show everything.

## Setup default

Set the default for people who have not chosen, with either:

- the environment variable `OMNIGENT_INBOX_BADGE` (wins when non-empty), or
- the `inbox_badge` key in the server config.

Values are `all` or `approvals_only` (case and surrounding whitespace ignored). Unset, empty
or unknown (an unknown value logs a warning) is `all`. Restart the server after changing it.
The web app reads the default from `inbox_badge_default` in `GET /v1/info`.

## Per-user choice

Settings → General → Inbox → "Inbox badge counts" lets each user pick *Questions & approvals*
or *All unread*. The choice is stored on the server in the existing `preferences` table
(`GET`/`PUT /v1/settings/inbox-badge`; `PUT {"mode": null}` clears it), so it follows the user
across devices. With no stored choice the setup default applies, including after the operator
changes it. Another device sees a change on its next refetch (window focus or the sidebar's
regular refresh).

## Keeping the `approvals_only` count honest

The count is one function, `inboxBadgeCount` in `web/src/lib/inbox.ts`, with a focused test in
`web/src/hooks/useSidebarData.inboxBadge.test.tsx` that fails if comments, automations,
suggestions or unread sessions leak into it.
