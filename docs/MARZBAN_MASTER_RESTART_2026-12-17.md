# Marzban master restart

Only active superadmins in their own private chat can confirm a restart from Infrastructure → Marzban and network tools. The Xray installer remains unchanged (default 26.6.1). The retail help button is renamed without changing its callback.

## One-time operational setup (not performed by deploying code)

- On the **current master**, provision a dedicated SSH account named `nvl-restart` with no password login, no Docker group membership and a single dedicated authorized key. Restrict its authorized key with `restrict,command="/usr/bin/sudo -n /usr/bin/docker restart marzban-marzban-1"` (verify the docker executable and container name locally). Keep the authorized key and sudo policy under root control. The account must not accept any other credentials or privileged commands.
- Use a validated sudoers drop-in (visudo) granting only `nvl-restart ALL=(root) NOPASSWD: /usr/bin/docker restart marzban-marzban-1`. No unrestricted Docker or shell access.
- On the NVL bot host, install the dedicated private key readable only by the bot service account, and a known_hosts file with the master's host key independently verified against its console. Do not trust an unverified ssh-keyscan.
- Configure these four variables in the bot service environment and reload the bot using the existing controlled deployment procedure:
  - `NVL_MARZBAN_RESTART_HOST`: direct IPv4 of the master, not the CDN.
  - `NVL_MARZBAN_RESTART_PANEL_URL`: exact current Marzban URL in bot settings.
  - `NVL_MARZBAN_RESTART_KEY`: absolute private key path.
  - `NVL_MARZBAN_RESTART_KNOWN_HOSTS`: absolute pinned known_hosts path.
- SSH port 22 is assumed. The control is fail-closed without all settings. On master migration, revoke the old key and update host and pinned host key before re-enabling. Do not test by restarting a live master outside an approved maintenance window.

No automatic restart, no installer changes, no runtime credentials in Git. The command can cause a service interruption; after a successful SSH exit the bot verifies API and all previously enabled nodes. An unconfirmed result must not be blindly retried.
