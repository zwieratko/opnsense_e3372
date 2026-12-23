# opnsense_e3372

LTE WAN failover and SMS gateway scripts for Huawei E3372h-153 (stick firmware, NCM mode) on OPNsense.

## Key Features

- Starts the LTE data session automatically at early boot before OPNsense runs `dhclient`.
- Monitors the LTE data session with a Cron watchdog that uses zero mobile data when connected.
- Forwards incoming SMS messages from `SM` and `ME` storage to a target phone number without internet access.
- Archives messages from the target phone number locally to prevent forwarding loops.
- Sends SMS alerts asynchronously when the primary gateway goes down or recovers.
- Clears stale `pf` states after failover so active LAN connections switch to LTE.
- Uses only Python standard library modules and FreeBSD base utilities.

## Tested Environment

| Component | Value |
| --- | --- |
| Router | ZimaBoard 1 (Intel Celeron N3450, 8 GB RAM) |
| OS | OPNsense 26.7 (FreeBSD 15.1-RELEASE) |
| Python | `/usr/local/bin/python3` (Python 3.13, standard library only) |
| Modem | Huawei E3372h-153 (stick firmware `21.315.x`, NCM mode) |
| Modem interfaces | Serial port `/dev/cuaU0.0`, Ethernet interface `ue0` |

## Architecture

```mermaid
flowchart LR
    M["Huawei E3372h-153"]
    M -- "NCM data (ue0)" --> OPN["OPNsense DHCP + WAN_FAILOVER"]
    M -- "AT serial (/dev/cuaU0.0)" --> LOCK["lockf (/var/run/e3372_at.lock)"]
    LOCK --> BOOT["early hook: 50-e3372-lte"]
    LOCK --> WD["Cron watchdog: e3372lte ensure"]
    LOCK --> SMS["Cron SMS forwarder: e3372sms forward"]
    LOCK --> CLI["CLI: sms-send, modem-status, modem-lte-up"]
    MON["monitor hook: 90-e3372-notify"] -- "daemon + pfctl -k" --> CLI
```

### Locking Rule

Every process that opens `/dev/cuaU0.0` acquires `/var/run/e3372_at.lock` through `/usr/bin/lockf`. Never run direct AT scripts without `lockf` while Cron jobs are active.

### Repository Layout

- `deploy.sh`: Safe workstation deployment script with `--diff` (default) and `--apply` modes.
- `files.txt`: Deployment manifest defining mode, owner, source path, and target path on the router.
- `examples/e3372_sms.example.json`: Sanitized template for `/usr/local/etc/e3372_sms.json`.
- `src/bin/`: Python scripts and `lockf` shell wrappers installed to `/usr/local/bin/`.
- `src/etc/rc.syshook.d/`: OPNsense `early` and `monitor` hooks.
- `src/opnsense/service/conf/actions.d/`: OPNsense `configd` actions for Cron.

---

## 1. Hardware Setup and Initial Modem Check

Complete these checks before you deploy scripts or assign `ue0` in OPNsense.

### 1.1 Prepare the SIM Card and Modem

1. Insert the SIM card into a phone or tablet and disable the SIM PIN.
2. Confirm that the SIM card registers on the carrier network and can send and receive SMS.
3. Disconnect the modem from the router.
4. Insert the SIM card into the modem.
5. Plug the modem into a USB port on the router.

### 1.2 Verify FreeBSD Device Detection

Connect to the router over SSH as root (or use `sudo sh`) and run:

```sh
usbconfig
ls -la /dev/cuaU*
ifconfig ue0
```

Expected result:
- `usbconfig` lists a Huawei `Modem/Networkcard` device.
- `/dev/cuaU0.0` exists.
- `ifconfig ue0` shows an Ethernet interface with `media: Ethernet autoselect`.

### 1.3 Test AT Commands and Data Session

Open the serial port with `cu`:

```sh
cu -l /dev/cuaU0.0 -s 115200
```

Run these AT commands one by one:

```text
ATE0
AT^CURC=0
AT+CPIN?
AT+CREG?
AT+CEREG?
AT+COPS?
AT^HCSQ?
AT^NDISDUP=1,1,"internet"
AT^NDISSTATQRY?
AT^DHCP?
```

Replace `"internet"` with your carrier APN if your carrier uses a different APN.

Expected responses:
- `AT+CPIN?` returns `+CPIN: READY`.
- `AT+CREG?` or `AT+CEREG?` returns status `1` (home network) or `5` (roaming).
- `AT+COPS?` returns your carrier name and access technology (`7` = LTE).
- `AT^NDISSTATQRY?` returns `^NDISSTATQRY: 1,,,"IPV4"`.
- `AT^DHCP?` returns little-endian hexadecimal IPv4 parameters (IP, mask, gateway, DNS).

Exit `cu` by typing `Enter`, then `~.` (tilde followed by a dot).

Do not run stock `/sbin/dhclient ue0` manually during testing, because stock `dhclient-script` overwrites the default route and `/etc/resolv.conf`.

---

## 2. Configuration and Deployment

### 2.1 Create the Configuration File on the Router

Create `/usr/local/etc/e3372_sms.json` on the router using `examples/e3372_sms.example.json` as a template:

```sh
install -o root -g wheel -m 0600 /dev/null /usr/local/etc/e3372_sms.json
```

Edit `/usr/local/etc/e3372_sms.json` and set your target phone number (`forward_to`) and optional `apn` (defaults to `"internet"` if omitted):

```json
{
  "port": "/dev/cuaU0.0",
  "apn": "internet",
  "forward_to": "+421900123456",
  "local_log_path": "/var/db/e3372_local_sms.jsonl",
  "max_chars": 160,
  "max_per_day": 20,
  "delete_after_forward": true,
  "delete_skipped": true
}
```

### 2.2 Deploy Scripts from the Workstation

Optional: create an ignored `.deploy.env` file in the repository root so you do not pass the host on every run:

```sh
echo 'OPNSENSE_HOST=user@192.168.1.1' > .deploy.env
```

Preview changes in read-only mode first:

```sh
./deploy.sh --diff
```

Apply the deployment:

```sh
./deploy.sh --apply
```

What `deploy.sh --apply` does:
1. Validates `files.txt` and refuses destinations outside `/usr/local/` or protected runtime files.
2. Compiles all Python scripts locally and on the router with `/usr/local/bin/python3` before replacing live files.
3. Saves timestamped backups of modified files to `/var/backups/e3372/<YYYYMMDD-HHMMSS>/`.
4. Installs files atomically with `install` + `mv` and verifies SHA-256 checksums and permissions.
5. Restarts `configd` automatically when any `actions.d` file changes.

### 2.3 Run Initial Script Verification

Run these commands from the workstation (replace `user@192.168.1.1` with your router SSH target):

```sh
ssh -t user@192.168.1.1 "sudo /usr/local/bin/modem-status"
ssh -t user@192.168.1.1 "sudo /usr/local/bin/modem-lte-up"
ssh -t user@192.168.1.1 "sudo /usr/local/bin/sms-send --dry-run -- +421900123456 'test'"
ssh -t user@192.168.1.1 "sudo /usr/local/sbin/configctl e3372sms forward"
```

Confirm that `modem-status` shows `SIM status: READY`, `Data: Connected (IPV4)`, and a valid IP and gateway.

---

## 3. OPNsense Configuration

Back up your router configuration (`System -> Configuration -> Backups`) before you change interfaces or gateways.

Follow this exact order so the primary WAN never loses default-gateway priority.

### 3.1 General Networking Settings

Open **System -> Settings -> General**:
- Uncheck **Allow DNS server list to be overridden by DHCP/PPP on WAN**.
- Check **Allow default gateway switching**.
- Confirm that your configured system DNS servers do not match your `dpinger` monitor IPs.
- Click **Save**.

### 3.2 Primary Gateway Priority

Open **System -> Gateways -> Configuration** and edit your primary IPv4 gateway (for example `WAN_GW`):
- **Priority**: `100` (lower value = higher priority).
- **Upstream Gateway**: checked.
- **Failover States**: checked.
- **Monitor IP**: external IP dedicated to primary WAN monitoring (for example `1.1.1.1`).
- Click **Save** and **Apply**.

*(IPv6 gateways use a separate routing table. Do not modify IPv6 gateway priorities.)*

### 3.3 Assign and Enable `ue0` as `LTE`

1. Open **Interfaces -> Assignments**.
2. Assign `ue0` with description `LTE` (OPNsense creates an identifier such as `opt2`).
3. Click **Save**.
4. Open **Interfaces -> [LTE]** and set:
   - **Enable Interface**: checked.
   - **Block private networks**: **unchecked** (OPNsense private networks include carrier CGNAT `100.64.0.0/10`).
   - **Block bogon networks**: **unchecked**.
   - **IPv4 Configuration Type**: `DHCP`.
   - **IPv6 Configuration Type**: `None`.
5. Click **Save** and **Apply changes**.

If your `LTE` interface identifier is not `opt2`, update `--reconfigure-if opt2` in `src/opnsense/service/conf/actions.d/actions_e3372lte.conf` and re-run `./deploy.sh --apply`.

### 3.4 Configure the `LTE_DHCP` Gateway

Open **System -> Gateways -> Configuration** and edit `LTE_DHCP`:
- **Priority**: `200` (higher number than primary `100`).
- **Upstream Gateway**: checked.
- **Disable Gateway Monitoring**: unchecked.
- **Failover States**: checked.
- **Failback States**: checked (clears LTE states automatically when primary WAN recovers).
- **Monitor IP**: external IP separate from the primary WAN monitor IP and system DNS (for example `8.8.4.4`).
  - Do **not** use the modem gateway IP (`100.x.y.z`); Huawei NCM virtual gateways drop ICMP echo requests.
- Enable **advanced mode** and set economical `dpinger` values (~45 MB/month):
  - **Latency Low Threshold**: `300`
  - **Latency High Threshold**: `700`
  - **Probe Interval**: `10`
  - **Time Period**: `120`
  - **Loss Interval**: `4`
  - **Data Length**: `1`
- Click **Save** and **Apply**.

Verify that `WAN_GW` remains `(active)` and `LTE_DHCP` reports `Online` with `0.0 %` loss.

### 3.5 Create the Failover Gateway Group

Open **System -> Gateways -> Group** and add a group:
- **Name**: `WAN_FAILOVER`
- **Tier 1**: `WAN_GW`
- **Tier 2**: `LTE_DHCP`
- **Trigger Level**: `Member Down` (prevents brief latency spikes from using mobile data).
- Click **Save** and **Apply**.

### 3.6 Configure LAN Firewall Rules and NAT

Open **Firewall -> Rules** (filter `LAN`) and place two IPv4 rules in this order:

1. **Allow LAN to Firewall (local DNS/GUI/SSH)**
   - **Action**: `Pass`, **Direction**: `In`, **Quick**: checked, **Version**: `IPv4`, **Protocol**: `any`
   - **Source**: `LAN network`, **Destination**: `This Firewall`
   - **Gateway**: `None` (default routing table)
2. **Allow LAN IPv4 via WAN_FAILOVER**
   - **Action**: `Pass`, **Direction**: `In`, **Quick**: checked, **Version**: `IPv4`, **Protocol**: `any`
   - **Source**: `LAN network`, **Destination**: `any`
   - **Gateway**: `WAN_FAILOVER`

Click **Apply**.

Verify **Firewall -> NAT -> Source NAT** is in automatic mode (or manually add Source NAT for `LTE`). Confirm active NAT rules with:

```sh
pfctl -sn | grep ue0
```

### 3.7 Initialize the Gateway Monitor State File

Initialize `/var/db/e3372_gw_notify_state.json` on the router without sending an SMS:

```sh
ssh -t user@192.168.1.1 "sudo /usr/local/bin/e3372_gw_notify.py --init"
```

Expected output: `INIT: WAN_GW=up (<primary_gateway_ip>)`.

If your gateway names or backup interface differ from `WAN_GW`, `LTE_DHCP`, and `ue0`, pass `--primary-gw`, `--backup-gw`, and `--backup-if` in `src/etc/rc.syshook.d/monitor/90-e3372-notify`.

---

## 4. Cron Jobs

Open **System -> Settings -> Cron** and add two jobs:

| Enabled | Minutes | Hours / Day / Month / Weekday | Command | Purpose |
| --- | --- | --- | --- | --- |
| Yes | `*/5` | `*` `*` `*` `*` | `Check and forward incoming SMS (E3372)` | Polls `SM` and `ME` storage and forwards new SMS |
| Yes | `3,13,23,33,43,53` | `*` `*` `*` `*` | `Ensure LTE data session (E3372)` | Re-dials `AT^NDISDUP` and reconfigures `opt2` if LTE drops |

Staggered minutes avoid lock contention between the two Cron jobs. Click **Apply**.

---

## 5. Script Reference

| Installed Path | Mode | Purpose |
| --- | --- | --- |
| `/usr/local/bin/e3372_sms_forward.py` | `0700` | Reads `SM` and `ME` SMS, forwards unknown senders, archives `forward_to` messages, enforces daily limit |
| `/usr/local/bin/e3372_sms_send.py` | `0700` | Sanitizes GSM-7 text and sends one SMS; supports `--dry-run` |
| `/usr/local/bin/e3372_status.py` | `0700` | Prints operator, SIM/registration state, `AT^DHCP?` lease, SMS slots, and signal ratings (`-n`, `-i`) |
| `/usr/local/bin/e3372_lte_up.py` | `0700` | Verifies `AT^NDISSTATQRY?`/`AT^DHCP?`, dials `AT^NDISDUP` when disconnected, optionally runs `configctl interface reconfigure` |
| `/usr/local/bin/e3372_gw_notify.py` | `0700` | Tracks `WAN_GW` state, clears stale `pf` states after failover, sends outage/recovery SMS with flap protection |
| `/usr/local/bin/sms-send` | `0700` | `lockf -t 30` wrapper for `e3372_sms_send.py` |
| `/usr/local/bin/modem-status` | `0700` | `lockf -t 30` wrapper for `e3372_status.py` |
| `/usr/local/bin/modem-lte-up` | `0700` | `lockf -t 30` wrapper for `e3372_lte_up.py` |
| `/usr/local/etc/rc.syshook.d/early/50-e3372-lte` | `0755` | Early boot hook (`--wait-device 25 --wait-reg 25 --soft-missing`); never blocks boot if modem is missing |
| `/usr/local/etc/rc.syshook.d/monitor/90-e3372-notify` | `0755` | OPNsense monitor hook; runs `e3372_gw_notify.py` detached via `daemon -f` so failover is never delayed |
| `/usr/local/opnsense/service/conf/actions.d/actions_e3372sms.conf` | `0644` | `configctl e3372sms forward` (`lockf -t 15`) |
| `/usr/local/opnsense/service/conf/actions.d/actions_e3372lte.conf` | `0644` | `configctl e3372lte ensure` |

### Runtime Files on the Router (Not Tracked in Git)

| Path | Mode | Purpose |
| --- | --- | --- |
| `/usr/local/etc/e3372_sms.json` | `0600` | Modem port, APN, `forward_to`, limits, and deletion options |
| `/var/db/e3372_local_sms.jsonl` | `0600` | Local JSONL archive of incoming SMS from `forward_to` |
| `/var/db/e3372_sms_fwd_state.json` | `0644` | Daily forwarded SMS counter |
| `/var/db/e3372_gw_notify_state.json` | `0600` | Last primary gateway state, gateway IP, and daily alert counter |
| `/var/run/e3372_at.lock` | runtime | Shared `lockf` lock for `/dev/cuaU0.0` |

### Syslog Tags

All scripts log to `/var/log/system/latest.log`:
- `e3372-sms`: SMS sending, forwarding, archiving, and daily limits.
- `e3372-lte`: Boot initialization and LTE watchdog reconnects.
- `e3372-gw`: Gateway transitions, `pf` state clears, and alert dispatch.

---

## 6. Verification and Failover Test

1. Start a continuous ping on a workstation (for example `ping -i 1 9.9.9.9`). Choose an external IP that `dpinger` does not monitor.
2. Watch router logs in a second terminal:
   ```sh
   ssh -t user@192.168.1.1 "sudo tail -f /var/log/gateways/latest.log /var/log/system/latest.log"
   ```
3. Disconnect the primary WAN cable.
4. Confirm within 15–25 seconds:
   - `WAN_GW` changes to `Offline` and `LTE_DHCP` becomes `(active)`.
   - `e3372-gw` logs `Cleared stale pf states ...`.
   - The running `ping` switches automatically to the mobile carrier path.
   - `curl -4 -s https://ifconfig.co/json` shows your mobile carrier IP.
   - You receive `OPNsense: WAN_GW DOWN at HH:MM. Backup LTE_DHCP: Online.` via SMS.
5. Reconnect the primary WAN cable.
6. Confirm within 10–25 seconds:
   - `WAN_GW` becomes `(active)` and the running `ping` returns to primary WAN latency.
   - `sudo pfctl -ss -i ue0` shows no lingering LAN TCP/UDP states on LTE.
   - You receive `OPNsense: WAN_GW UP at HH:MM (outage ...).` via SMS.
7. Reboot the router once during a maintenance window and confirm `ue0` acquires an IP automatically through `50-e3372-lte`.

---

## 7. Operational Notes and Limitations

- **CGNAT**: Carrier CGNAT prevents direct inbound connections on `ue0`.
- **Modem removal**: Disable or unassign the `LTE` interface in OPNsense before you permanently unplug the modem.
- **Monitor IP vs. DNS**: Do not use the same IP for a `dpinger` monitor and a DNS forwarder. `dpinger` pins a static host route for its monitor IP.
- **Mobile data usage**: With `Probe Interval = 10` and `Data Length = 1`, `dpinger` consumes roughly 45 MB/month. The LTE watchdog (`AT^NDISSTATQRY?`) uses 0 bytes of mobile data.
- **Secrets hygiene**: Never commit `e3372_sms.json`, `.deploy.env`, `/var/db/*`, `config.xml`, IMEI values, or real phone numbers.

## License

MIT — see [LICENSE](LICENSE).
