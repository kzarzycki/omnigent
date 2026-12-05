# Admin session access

By default a server admin passes every session permission check as the session's owner, so
they can read, post in, attach to the terminals of, and run commands through any session
whose id they know. `admins.session_access` changes that.

| Setting | Admin on a session they don't own |
| --- | --- |
| `owner` (default) | Full owner access, as before. |
| `grant` | An ordinary user: only the owner's share or a public link gives access, at exactly the shared level. |

Set it with either:

- the environment variable `OMNIGENT_ADMIN_SESSION_ACCESS` (wins when non-empty), or
- the server config:

  ```yaml
  admins:
    session_access: grant
  ```

Values are `owner` or `grant` (case and surrounding whitespace ignored). Absent (key missing, or
the variable unset or empty) means `owner`. Any other value, including a non-string config value,
stops the server at startup with an error naming the setting, so a typo never leaves admins with
full access. Restart the server after changing it.

Under `grant` this covers everything below a session: items, stream, files, comments,
terminals, the filesystem and shell routes, permissions, fork and delete. Admin powers outside
sessions (members, server settings, agents) are unchanged, and the Admin view preference
(`omnigent_admin_view` cookie) is ignored, so it can't take them away. The web UI hides the Admin view
switch, because it would do nothing (`admin_view` is `false` in `GET /v1/info`).
