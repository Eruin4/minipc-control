# miniserver control page

Tailnet-only web page: **https://miniserver.your-tailnet.ts.net/**

- Tuya power: `monitor-plug`, `bedroom-light`, and the ceiling light `ceiling-upper` (switch 1), `ceiling-lower` (switch 2), and `ceiling-all`.
  `ceiling-all` turns both switches on and off **at the same time**. A single `ceiling-all` query fills all three ceiling-light rows (they are the same physical device, so parallel queries return 409).
- Phone exit node mode (when miniserver is selected):
  - **VPN on = `vpn`**: goes through Proton. Blocked if the tunnel drops (fail-closed).
  - **VPN off = `direct`**: exits through the home (Korean) line like a normal exit node. For when you need the Korean network while abroad.
  - The mode is stored in `/var/lib/eruin-phone-vpn/mode` and the guard reads it at boot (missing or invalid means `vpn`). It persists across reboots.
  - Phone IPv6 internet is blocked in both modes (the home line has no IPv6). The Proton tunnel stays up in both modes.
  - The web page only starts `eruin-phone-mode@vpn|direct.service`. It **does not touch** the tunnel or the **guard** — `tailscaled` is tied to the guard with `Requires=`, so stopping the guard takes Tailscale down with it.

- Status summary: room temperature and humidity, load/temperature of the main PC, eruinserver and miniserver (the server condenses hub `/status.json`, excluding GPU UUIDs and history).
- Services panel: every item the hub monitors (problem items first, with detailed reasons). Includes the `phone-vpn` monitor.
- Public site panel: last 24 hours of traffic for `eruin.mooo.com` (access log: humans/search bots/AI bots/scanners/other, outcomes, top paths and IPs), overall nginx counters (`127.0.0.1:8089/nginx_status`), and DERP stats (`127.0.0.1:3340/debug/varz`). The server caches `/api/site` for 60 seconds (a log scan takes ~0.8 s).
- Cumulative counters: every 60 seconds a background thread reads only the newly appended lines of the access log and adds them to `/var/lib/minipc-control/site-totals.json` (the `StateDirectory` of the unit drop-in `70-state.conf`). On first start it also read the rotated `.gz` files to fill in the starting values (from 2026-11-08). If copytruncate shrinks the file, it rereads from 0, and the miniPC's own checks (192.168.0.5) are not counted. To reset, delete this file and restart.

## Layout

| Item | Location (.5) |
| --- | --- |
| App | `~/project/minipc-control/control.py`, `index.html` (stdlib only) |
| Unit | `/etc/systemd/system/minipc-control.service` — `127.0.0.1:8095`, User=eruin |
| Exposure | `tailscale serve --bg --https=443 http://127.0.0.1:8095` (tailnet only, not funnel) |
| Mode unit | `/etc/systemd/system/eruin-phone-mode@.service` → `eruin-phone-vpn.py set-mode %i` |
| Permissions | `/etc/polkit-1/rules.d/50-minipc-control.rules` — eruin may only start `eruin-phone-mode@vpn`/`@direct` |
| Status read | `/etc/systemd/system/eruin-phone-vpn.service.d/60-status-readable.conf` — `RuntimeDirectoryMode=0755` |

This is separate from the public 80/443 (nginx, `192.168.0.5`). serve only accepts connections on the Tailscale IP.

## Security

- Every request must carry a `Tailscale-User-Login` (added by serve) that matches `CONTROL_ALLOWED_LOGINS`. Tagged devices (muse, etc.) have no such header and get 403.
- Change requests require POST + `Content-Type: application/json` + `X-Control: 1` (cross-origin requests are stopped at preflight), and if `Sec-Fetch-Site` is present, same-origin only.
- The Tuya token is read only on the server and passed to the IoT API at `127.0.0.1:8091`; it is never included in responses.
- Because it binds to loopback, local processes on the miniPC can forge the header (eruin is the only local user).

## Operations

```bash
sudo systemctl status minipc-control --no-pager
journalctl -u minipc-control -n 30 --no-pager      # 누가 무엇을 켰는지 기록
python3 -B -m unittest -v test_control
tailscale serve status
sudo tailscale serve --https=443 off               # 공개 중단
```

Deployment: edit and test in `~/project/minipc/minipc-control/` on `.3` → copy to `~/project/minipc-control/` on `.5` →
install the `deploy/` files with `install -m 644` (permissions are explicit because of umask 077). If only the app changed, `sudo systemctl restart minipc-control`.
