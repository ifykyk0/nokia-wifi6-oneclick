# Wi-Fi 6 One-Click (Nokia AAP321NK)

A separate, self-contained app that enables **802.11ax (Wi-Fi 6)** on a
Nokia `AAP321NK` mesh node with one button. It automates the manual
TR-069 procedure: build the `CFG` delta, serve it, send the Connection
Request, watch the result, and clean up.

<img src="docs/images/oneclick-gui.png" alt="One-click app" width="820">

> Use only on devices you own or are authorized to manage. This changes
> radio configuration. Keep the Rollback button handy.

Manual, step-by-step version of the same procedure (the long guide):
[ifykyk0/nokia-wifi6-guide](https://github.com/ifykyk0/nokia-wifi6-guide).

---

## What it does

```text
Build CFG tar -> start embedded ACS -> (optional) SSH reverse tunnel
      -> send Connection Request -> wait for TransferComplete
      -> report FaultCode -> stop ACS / tunnel / firewall rule
```

- **Enable Wi-Fi 6** — 2.4 GHz `b,g,n,ax`, 5 GHz `a,n,ac,ax`
- **Rollback** — 2.4 GHz `b,g,n`, 5 GHz `a,n,ac`
- Live activity log and clear success/failure dialogs
- Results and full CWMP logs saved under
  `%LOCALAPPDATA%\wifi6-oneclick\runs\`
- No cloud service, no telemetry, no stored password

---

## Result

Two mesh nodes before and after the same CFG-delta procedure this app
automates, checked from an iPhone. Both went from **Wi-Fi 5
(802.11ac)** to **Wi-Fi 6 (802.11ax)**. SSIDs, IP addresses and router
addresses are redacted.

| Node | Before — Wi-Fi 5 | After — Wi-Fi 6 |
|---|---|---|
| Node A | <img src="docs/images/iphone-wifi5-node-a.png" alt="Node A before: Wi-Fi 5 (802.11ac)" width="220"> | <img src="docs/images/iphone-wifi6-node-a.png" alt="Node A after: Wi-Fi 6 (802.11ax)" width="220"> |
| Node B | <img src="docs/images/iphone-wifi5-node-b.png" alt="Node B before: Wi-Fi 5 (802.11ac)" width="220"> | <img src="docs/images/iphone-wifi6-node-b.png" alt="Node B after: Wi-Fi 6 (802.11ax)" width="220"> |

The neighboring AP view after the change shows `ax` on every row. SSIDs
and MAC addresses are redacted; the `WiFi mode` column is the point:

<img src="docs/images/wifi-statistics-after.png" alt="Wi-Fi statistics after the fix: all rows show ax" width="900">

---

## Requirements

- Windows 10/11 (the prebuilt exe), or Python 3.8+ to run from source
- The node's TR-069 **Connection Request** endpoint reachable
  (normally `http://NODE_IP:7547`) and its CR username/password
- The node must be able to reach the URL it uses as its ACS:
  - **Direct mode** (default): the node can reach this PC, e.g.
    `http://192.168.1.50:7754/`
  - **Tunnel mode**: the node's ACS URL points at the gateway, e.g.
    `http://192.168.1.1:7755/`, and this app opens a temporary SSH
    reverse tunnel from the gateway to the PC

If the node still points at a provider ACS, change its ACS URL first
(the manual guide's CFG delta can do that), or use tunnel mode with the
gateway address it already uses.

---

## Quick start (direct mode)

1. Put the node and the PC on the same LAN (or route the PC IP to the node).
2. Run `wifi6-oneclick.exe`.
3. Fill in:
   - **Node IP** — e.g. `192.168.1.3`
   - **CR user / CR password** — the node's Connection Request credentials
   - **Serial (optional)** — only serve the package to this serial
   - **PC IP** — auto-detected; the IP the node must be able to reach
   - **ACS port** — `7754`
4. Click **Enable Wi-Fi 6**.
5. Wait for *“Success — FaultCode 0”*. The node may reboot and come back
   in about a minute.

Verify afterwards by rescanning the node's beacons for
`HE capabilities` (the manual guide has a `verify_wifi6.sh` helper), or
check the Wi-Fi details on a Wi-Fi 6 client.

---

## Tunnel mode (gateway SSH)

Use this when the node's ACS URL already points at the gateway.

1. Select **Via gateway SSH reverse tunnel**.
2. Fill in:
   - **Gateway** — e.g. `192.168.1.1`
   - **Remote port** — the port in the node's ACS URL (e.g. `7755`)
   - **SSH user** — e.g. `root`
   - **SSH key** — optional; blank uses your default `~/.ssh` key
   - **Open remote port…** — lets the app add and remove a temporary
     `iptables` ACCEPT rule on the gateway (recommended on OpenWrt-like
     firmware; turn it off if the port is already open)
3. Click **Enable Wi-Fi 6**.

The app removes the tunnel and the firewall rule when the run ends,
including on failure. Gateway SSH must be key-based (BatchMode); it will
not prompt for a password.

---

## CLI

The same flow without the window:

```bat
python wifi6_oneclick.py auto --node 192.168.1.3 ^
  --cr-user acsuser --cr-pass acspass ^
  --local-ip 192.168.1.50 --port 7754

python wifi6_oneclick.py auto --node 192.168.1.3 ^
  --cr-user acsuser --cr-pass acspass ^
  --mode tunnel --gateway 192.168.1.1 --remote-port 7755
```

Useful flags: `--serial`, `--rollback`, `--timeout 180`, `--no-wait`,
`--no-firewall`, `--cr-port`.

---

## Build from source

```powershell
pip install pyinstaller
powershell -ExecutionPolicy Bypass -File build.ps1
```

Output:

- `release\wifi6-oneclick.exe`
- `release\wifi6-oneclick-src.zip`

The exe is unsigned, so Windows SmartScreen may show a warning:
*More info → Run anyway*.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Connection Request returned 401` | Wrong CR username/password. Read or set them on the node (root `cfgcli`). |
| `No Inform arrived at the ACS` | The node's ACS URL is not this app. Use tunnel mode or point the node at the PC. |
| Package not reachable | PC firewall is blocking the ACS port, or the node is on another subnet. |
| `FaultCode 9018` | Should not happen with the built-in package; report it with the log. |
| `FaultCode 9003/9004` | The node could not download the file; check the URL, port, tunnel and firewall. |
| SSH tunnel could not start | Gateway SSH is down or not key-based. Test `ssh root@GATEWAY` first. |
| Node did not come back in 3 minutes | Wait longer, then check power/LEDs; the package may already be applied. |

Logs (full SOAP bodies included) are in
`%LOCALAPPDATA%\wifi6-oneclick\runs\<timestamp>\acs_log.txt`.
They can contain serial numbers and MAC addresses; do not post them
publicly without redaction.

---

## Security notes

- The embedded ACS is **unauthenticated** and binds `0.0.0.0`. Keep it
  on a lab LAN and close the app when done.
- Tunnel mode temporarily opens one TCP port on the gateway and removes
  the rule afterwards. Prefer key-only SSH; do not enable password root
  logins for this tool.
- The app never stores the CR password.

---

## License

MIT. See [LICENSE](LICENSE). Not affiliated with Nokia.
