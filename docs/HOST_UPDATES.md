# Host updates

When the server is deployed with `OMNIGENT_DEPLOY_COMMIT`, a host on another build is outdated: its chats
show a banner with the update. A host can also run the update itself.

## Update now

Set `OMNIGENT_HOST_UPDATER` in the environment of `omnigent host` (`omnigent host enable` keeps it) to a
program that updates this machine. The banner then has an **Update now** button. The server sends only the
target build; the host passes it to the program as its last argument and in `OMNIGENT_UPDATE_TARGET`.

## Automatic updates

Automatic updates are off by default. To turn them on, the machine's owner adds this to its
`~/.omnigent/config.yaml`:

```yaml
host:
  auto_update: true
```

The host reads the setting at every check, once a minute, so a change needs no restart. When the host is
outdated and none of its sessions is busy, it runs the same updater and the banner shows the progress, as
after a click. It needs `OMNIGENT_HOST_UPDATER` too.

The host waits while any of its sessions is mid-turn, has background work, a queued message or a pending
permission prompt, or has its terminal open for typing. It also waits for a runner that doesn't answer.

An update that ends without reaching the target is tried again after an hour, or at once when the target
changes. **Try again** in the banner doesn't wait.
