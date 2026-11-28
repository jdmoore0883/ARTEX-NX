# systemd units

ARTEX-NX runs as two services. **You normally don't touch these files** — the
installers generate working units for you and enable them on boot:

- `install.sh --all` → creates **both** `artexnx-agent` and `artexnx-web`
- `install.sh --agent` → creates `artexnx-agent` (split deployment, tools host)
- `install.sh --web` → creates `artexnx-web` (harness + WebUI, remote agent)

Both run `systemctl enable --now`, so the services start immediately and on every
boot.

```bash
systemctl status artexnx-agent artexnx-web
journalctl -u artexnx-web -f          # follow WebUI/engine logs
journalctl -u artexnx-agent -f        # follow tool-execution logs
sudo systemctl restart artexnx-web
```

## The templates here

The two `.service` files in this directory are **reference templates** with
`@PLACEHOLDER@` tokens, for a manual install or if you want to see/customize the
exact units the installers produce. To use them by hand:

```bash
sudo cp systemd/artexnx-agent.service /etc/systemd/system/
sudo cp systemd/artexnx-web.service   /etc/systemd/system/
# fill in the placeholders:
sudo sed -i 's#@PREFIX@#/opt/artexnx#g; s#@RUN_USER@#youruser#g' \
     /etc/systemd/system/artexnx-*.service
sudo sed -i 's#@WEB_PASSWORD@#your-strong-pass#' \
     /etc/systemd/system/artexnx-web.service
sudo chmod 600 /etc/systemd/system/artexnx-web.service   # holds the password
sudo systemctl daemon-reload
sudo systemctl enable --now artexnx-agent artexnx-web
```

Placeholders:

| Token | Meaning |
|-------|---------|
| `@PREFIX@` | install root (the all-in-one installer uses `/opt/artexnx`) |
| `@RUN_USER@` | OS user the service runs as — for `artexnx-web`, must be the user who ran `claude` login |
| `@WEB_PASSWORD@` | HTTP Basic Auth password for the WebUI (leave empty only if binding to loopback) |

Edit a live unit later with `sudo systemctl edit --full artexnx-web`, then
`sudo systemctl restart artexnx-web`.
