# Schedule stale-slot pruning

`agent-ram-gate prune` removes expired reservations and abandoned waiters.
It does not stop workers. Run it as the same user and against the same state
directory as the gate; do not install these examples as root.

Before enabling either scheduler, find the installed executable with
`command -v agent-ram-gate`. Replace the example path starting with
`/example/` below with that absolute path. If your gate uses a custom
`AGENT_RAM_GATE_DIR`, set the same absolute directory explicitly as described
below: neither scheduler sources your shell profile.

### Dry run first

Run these commands as the gate user with the same environment you will give
the job. Use the absolute path you found in place of the example:

```sh
"/example/bin/agent-ram-gate" status --json
"/example/bin/agent-ram-gate" prune --dry-run
```

The first command confirms the executable can read its configuration and
state. The second prints `Would prune without starting any workers` without
writing state. It does not list or count candidates for removal.

### Linux: systemd user timer

Save this as `~/.config/systemd/user/agent-ram-gate-prune.service`:

```ini
[Unit]
Description=Prune stale agent-ram-gate records

[Service]
Type=oneshot
ExecStart=/example/bin/agent-ram-gate prune
# Uncomment and edit only if your gate uses a custom state directory.
# Environment="AGENT_RAM_GATE_DIR=/example/state"
```

If the executable path contains spaces, double-quote that path in
`ExecStart=`, leaving `prune` outside the quotes.

Save this as `~/.config/systemd/user/agent-ram-gate-prune.timer`:

```ini
[Unit]
Description=Schedule agent-ram-gate pruning

[Timer]
OnStartupSec=5min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
```

After the dry run, load and enable the timer, not the service:

```sh
systemctl --user daemon-reload
systemctl --user enable --now agent-ram-gate-prune.timer
systemctl --user list-timers agent-ram-gate-prune.timer
journalctl --user -u agent-ram-gate-prune.service -n 20
```

The timer runs only while your user service manager is running. To turn it
off, run `systemctl --user disable --now agent-ram-gate-prune.timer`.

### macOS: launchd user agent

Save this as `~/Library/LaunchAgents/io.github.kamer96.agent-ram-gate-prune.plist`.
If you use a custom state directory, uncomment the entire
`EnvironmentVariables` block and replace the example path.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>io.github.kamer96.agent-ram-gate-prune</string>
  <key>ProgramArguments</key>
  <array>
    <string>/example/bin/agent-ram-gate</string>
    <string>prune</string>
  </array>
  <key>StartInterval</key>
  <integer>300</integer>
  <!--
  <key>EnvironmentVariables</key>
  <dict>
    <key>AGENT_RAM_GATE_DIR</key>
    <string>/example/state</string>
  </dict>
  -->
</dict>
</plist>
```

In a logged-in desktop session, check the syntax, then load the job into
your GUI domain. The first interval can take several minutes.

```sh
plist="$HOME/Library/LaunchAgents/io.github.kamer96.agent-ram-gate-prune.plist"
plutil -lint "$plist"
launchctl bootstrap "gui/$(id -u)" "$plist"
launchctl print "gui/$(id -u)/io.github.kamer96.agent-ram-gate-prune"
```

To unload it, run `launchctl bootout "gui/$(id -u)" "$plist"`. Remove the
plist if you also want to prevent it loading again at the next login.
