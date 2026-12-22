#!/usr/local/bin/python3
import argparse
import fcntl
import ipaddress
import json
import os
import re
import subprocess
import sys
import syslog
import time
from datetime import date, datetime

CONFIG_PATH = "/usr/local/etc/e3372_sms.json"
STATE_PATH = "/var/db/e3372_gw_notify_state.json"
LOCK_PATH = "/var/run/e3372_gw_notify.lock"
SMS_SEND_BIN = "/usr/local/bin/sms-send"
CONFIGCTL_BIN = "/usr/local/sbin/configctl"
PFCTL_BIN = "/sbin/pfctl"


def get_gateways_status():
    res = subprocess.run(
        [CONFIGCTL_BIN, "interface", "gateways", "status"],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    return json.loads(res.stdout)


def classify_gw_state(gw_entry):
    if not isinstance(gw_entry, dict):
        return "unknown"
    status = str(gw_entry.get("status", "")).lower()
    translated = str(gw_entry.get("status_translated", "")).lower()
    if "down" in status or translated == "offline":
        return "down"
    return "up"


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return None


def save_state(state):
    tmp_path = f"{STATE_PATH}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, STATE_PATH)


def format_duration(seconds):
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}s"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m {rem}s" if rem else f"{mins}m"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h {mins}m"


def valid_ip(addr):
    if not addr:
        return ""
    try:
        return str(ipaddress.ip_address(str(addr).strip()))
    except ValueError:
        return ""


def find_failover_rule_labels(backup_if):
    if not backup_if:
        return []
    res = subprocess.run(
        [PFCTL_BIN, "-sr"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if res.returncode != 0:
        return []
    pat = re.compile(
        r'^pass\s+in\b.*\broute-to\s+\(\s*'
        + re.escape(backup_if)
        + r'\b.*\blabel\s+"([^"]+)"'
    )
    labels = []
    for line in res.stdout.splitlines():
        m = pat.search(line.strip())
        if m and m.group(1) not in labels:
            labels.append(m.group(1))
    return labels


def kill_gateway_states(gw_addr, labels=None):
    ip = valid_ip(gw_addr)
    if ip:
        res = subprocess.run(
            [PFCTL_BIN, "-k", "gateway", "-k", ip],
            capture_output=True,
            text=True,
            timeout=10,
        )
        info = (res.stderr or res.stdout or "").strip().replace("\n", "; ")
        if res.returncode == 0:
            syslog.syslog(syslog.LOG_NOTICE, f"Cleared stale pf states for gateway {ip}: {info or 'ok'}")
        else:
            syslog.syslog(syslog.LOG_WARNING, f"Failed to clear pf states for gateway {ip}: {info}")

    for label in labels or []:
        res = subprocess.run(
            [PFCTL_BIN, "-k", "label", "-k", label],
            capture_output=True,
            text=True,
            timeout=10,
        )
        info = (res.stderr or res.stdout or "").strip().replace("\n", "; ")
        if res.returncode == 0:
            syslog.syslog(syslog.LOG_NOTICE, f"Cleared stale pf states for rule label {label}: {info or 'ok'}")
        else:
            syslog.syslog(syslog.LOG_WARNING, f"Failed to clear pf states for rule label {label}: {info}")


def send_alert(recipient, message, dry_run=False):
    cmd = [SMS_SEND_BIN]
    if dry_run:
        cmd.append("--dry-run")
    cmd.extend(["--", recipient, message])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        raise RuntimeError(
            f"sms-send failed (rc={res.returncode}): {(res.stderr or res.stdout).strip()}"
        )
    return res.stdout.strip()


def main():
    syslog.openlog("e3372-gw")
    parser = argparse.ArgumentParser(
        description="Send SMS notifications on OPNsense primary gateway outage and recovery"
    )
    parser.add_argument("--primary-gw", default="WAN_GW", help="Primary gateway name (default: WAN_GW)")
    parser.add_argument("--backup-gw", default="LTE_DHCP", help="Backup gateway name (default: LTE_DHCP)")
    parser.add_argument("--backup-if", default="ue0", help="Backup OS interface name for pf route-to check (default: ue0)")
    parser.add_argument("--confirm-sec", type=float, default=8.0, help="Confirmation delay in seconds before sending SMS (default: 8.0)")
    parser.add_argument("--route-wait-sec", type=float, default=25.0, help="Max seconds to wait for pf route-to switch to backup-if before clearing states (default: 25.0)")
    parser.add_argument("--max-per-day", type=int, default=10, help="Maximum alert SMS per day (default: 10)")
    parser.add_argument("--init", action="store_true", help="Initialize state file without sending SMS")
    parser.add_argument("--dry-run", action="store_true", help="Print alert SMS without sending or saving state")
    args = parser.parse_args()

    lock_fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        recipient = cfg["forward_to"]

        gws = get_gateways_status()
        if args.primary_gw not in gws:
            syslog.syslog(syslog.LOG_WARNING, f"Gateway {args.primary_gw} not found in gateways status")
            return

        cur_state = classify_gw_state(gws[args.primary_gw])
        cur_gw_addr = valid_ip(gws[args.primary_gw].get("address"))
        now_ts = time.time()
        today = date.today().isoformat()
        state = load_state()

        if state is None or args.init:
            new_state = {
                "gw": args.primary_gw,
                "state": cur_state,
                "gw_addr": cur_gw_addr,
                "changed_at": now_ts,
                "sms_date": today,
                "sms_count": 0,
            }
            if not args.dry_run:
                save_state(new_state)
            syslog.syslog(
                syslog.LOG_NOTICE,
                f"Initialized {args.primary_gw} state: {cur_state} ({cur_gw_addr or '-'})",
            )
            if args.init or args.dry_run:
                print(f"INIT: {args.primary_gw}={cur_state} ({cur_gw_addr or '-'})")
            return

        prev_state = state.get("state", "up")
        known_gw_addr = cur_gw_addr or valid_ip(state.get("gw_addr"))
        if cur_state == prev_state:
            if cur_gw_addr and cur_gw_addr != state.get("gw_addr") and not args.dry_run:
                state["gw_addr"] = cur_gw_addr
                save_state(state)
            if args.dry_run:
                print(f"NO_CHANGE: {args.primary_gw}={cur_state} ({known_gw_addr or '-'})")
            return

        # On up -> down, wait until pf rules actually switch route-to to backup_if
        # before clearing stale states (prevents race where states re-bind to dead/0.0.0.0 primary).
        confirm_deadline = time.monotonic() + max(0.0, args.confirm_sec)
        if cur_state == "down" and not args.dry_run:
            route_deadline = time.monotonic() + max(2.0, args.route_wait_sec)
            matched_labels = []
            while True:
                matched_labels = find_failover_rule_labels(args.backup_if)
                if matched_labels:
                    break
                if time.monotonic() >= route_deadline:
                    break
                time.sleep(1.0)
                gws_check = get_gateways_status()
                if args.primary_gw in gws_check and classify_gw_state(gws_check[args.primary_gw]) != "down":
                    syslog.syslog(
                        syslog.LOG_NOTICE,
                        f"Ignored brief flap on {args.primary_gw} before pf failover completed",
                    )
                    return

            gws_check = get_gateways_status()
            if args.primary_gw in gws_check and classify_gw_state(gws_check[args.primary_gw]) == "down":
                if matched_labels:
                    kill_gateway_states(known_gw_addr, matched_labels)
                else:
                    syslog.syslog(
                        syslog.LOG_WARNING,
                        f"pf route-to ({args.backup_if}) not active after {args.route_wait_sec:.0f}s; skipping state clear",
                    )

        # Wait remaining confirmation window to filter out transient monitor flaps
        remaining_confirm = confirm_deadline - time.monotonic()
        if remaining_confirm > 0 and not args.dry_run:
            time.sleep(remaining_confirm)
        if not args.dry_run:
            gws = get_gateways_status()
            if args.primary_gw not in gws:
                return
            confirmed_state = classify_gw_state(gws[args.primary_gw])
            if confirmed_state != cur_state:
                syslog.syslog(
                    syslog.LOG_NOTICE,
                    f"Ignored brief flap on {args.primary_gw} ({prev_state} -> {cur_state} -> {confirmed_state})",
                )
                return
            cur_state = confirmed_state
            cur_gw_addr = valid_ip(gws[args.primary_gw].get("address")) or known_gw_addr
            now_ts = time.time()

        sms_count = state.get("sms_count", 0) if state.get("sms_date") == today else 0
        now_str = datetime.now().astimezone().strftime("%H:%M")

        if cur_state == "down":
            backup_entry = gws.get(args.backup_gw)
            backup_txt = backup_entry.get("status_translated", "?") if isinstance(backup_entry, dict) else "unknown"
            msg = f"OPNsense: {args.primary_gw} DOWN at {now_str}. Backup {args.backup_gw}: {backup_txt}."
        else:
            prev_changed = float(state.get("changed_at", now_ts))
            dur = format_duration(now_ts - prev_changed)
            msg = f"OPNsense: {args.primary_gw} UP at {now_str} (outage {dur})."

        if sms_count >= args.max_per_day:
            syslog.syslog(
                syslog.LOG_WARNING,
                f"Daily alert limit ({args.max_per_day}) reached, skipping: {msg}",
            )
        else:
            out = send_alert(recipient, msg, dry_run=args.dry_run)
            if args.dry_run:
                print(out)
                return
            sms_count += 1
            syslog.syslog(syslog.LOG_NOTICE, f"Sent gateway alert: {msg}")

        if not args.dry_run:
            save_state(
                {
                    "gw": args.primary_gw,
                    "state": cur_state,
                    "gw_addr": cur_gw_addr or known_gw_addr,
                    "changed_at": now_ts,
                    "sms_date": today,
                    "sms_count": sms_count,
                }
            )
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        syslog.syslog(syslog.LOG_ERR, f"Gateway notify error: {exc}")
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
