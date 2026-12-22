#!/usr/local/bin/python3
import argparse
import fcntl
import ipaddress
import json
import os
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


def kill_gateway_states(gw_addr):
    ip = valid_ip(gw_addr)
    if not ip:
        return
    res = subprocess.run(
        [PFCTL_BIN, "-k", "gateway", "-k", ip],
        capture_output=True,
        text=True,
        timeout=10,
    )
    info = (res.stderr or res.stdout or "").strip().replace("\n", "; ")
    if res.returncode == 0:
        syslog.syslog(syslog.LOG_NOTICE, f"Vycistene stare pf stavy pre branu {ip}: {info or 'ok'}")
    else:
        syslog.syslog(syslog.LOG_WARNING, f"Zlyhalo cistenie pf stavov pre branu {ip}: {info}")


def send_alert(recipient, message, dry_run=False):
    cmd = [SMS_SEND_BIN]
    if dry_run:
        cmd.append("--dry-run")
    cmd.extend(["--", recipient, message])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        raise RuntimeError(
            f"sms-send zlyhal (rc={res.returncode}): {(res.stderr or res.stdout).strip()}"
        )
    return res.stdout.strip()


def main():
    syslog.openlog("e3372-gw")
    parser = argparse.ArgumentParser(
        description="SMS notifikacie pri vypadku a obnove hlavnej brany OPNsense"
    )
    parser.add_argument("--primary-gw", default="WAN_GW", help="Nazov hlavnej brany (predvolene WAN_GW)")
    parser.add_argument("--backup-gw", default="LTE_DHCP", help="Nazov zaloznej brany (predvolene LTE_DHCP)")
    parser.add_argument("--confirm-sec", type=float, default=8.0, help="Pauza na potvrdenie zmeny stavu v s")
    parser.add_argument("--max-per-day", type=int, default=10, help="Maximalny pocet SMS notifikacii za den")
    parser.add_argument("--init", action="store_true", help="Len inicializovat stavovy subor bez odoslania SMS")
    parser.add_argument("--dry-run", action="store_true", help="Vypisat SMS, ale neposielat a neukladat stav")
    args = parser.parse_args()

    lock_fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        recipient = cfg["forward_to"]

        gws = get_gateways_status()
        if args.primary_gw not in gws:
            syslog.syslog(syslog.LOG_WARNING, f"Brana {args.primary_gw} nie je v gateways status")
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
                f"Inicializovany stav {args.primary_gw}: {cur_state} ({cur_gw_addr or '-'})",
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

        # On up -> down, wait briefly for pf reload then clear stale route-to states
        # pointing at the dead gateway (handles DHCP interfaces that drop their IP on link-down).
        remaining_confirm = args.confirm_sec
        if cur_state == "down" and not args.dry_run:
            pre_wait = min(2.0, max(0.0, remaining_confirm))
            if pre_wait > 0:
                time.sleep(pre_wait)
                remaining_confirm -= pre_wait
            gws_check = get_gateways_status()
            if args.primary_gw in gws_check and classify_gw_state(gws_check[args.primary_gw]) == "down":
                kill_gateway_states(known_gw_addr)

        # Wait remaining confirmation window to filter out transient monitor flaps
        if remaining_confirm > 0 and not args.dry_run:
            time.sleep(remaining_confirm)
            gws = get_gateways_status()
            if args.primary_gw not in gws:
                return
            confirmed_state = classify_gw_state(gws[args.primary_gw])
            if confirmed_state != cur_state:
                syslog.syslog(
                    syslog.LOG_NOTICE,
                    f"Ignorovany kratky vykyv {args.primary_gw} ({prev_state} -> {cur_state} -> {confirmed_state})",
                )
                return
            cur_state = confirmed_state
            cur_gw_addr = valid_ip(gws[args.primary_gw].get("address")) or known_gw_addr
            now_ts = time.time()

        sms_count = state.get("sms_count", 0) if state.get("sms_date") == today else 0
        now_str = datetime.now().astimezone().strftime("%H:%M")

        if cur_state == "down":
            backup_entry = gws.get(args.backup_gw)
            backup_txt = backup_entry.get("status_translated", "?") if isinstance(backup_entry, dict) else "nezname"
            msg = f"OPNsense: VYPADOK {args.primary_gw} (Antik) o {now_str}. Zaloha {args.backup_gw}: {backup_txt}."
        else:
            prev_changed = float(state.get("changed_at", now_ts))
            dur = format_duration(now_ts - prev_changed)
            msg = f"OPNsense: OBNOVA {args.primary_gw} (Antik) o {now_str} (vypadok {dur})."

        if sms_count >= args.max_per_day:
            syslog.syslog(
                syslog.LOG_WARNING,
                f"Dosiahnuty denny limit {args.max_per_day} GW alertov, neodosielam: {msg}",
            )
        else:
            out = send_alert(recipient, msg, dry_run=args.dry_run)
            if args.dry_run:
                print(out)
                return
            sms_count += 1
            syslog.syslog(syslog.LOG_NOTICE, f"Odoslana GW notifikacia: {msg}")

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
        syslog.syslog(syslog.LOG_ERR, f"Chyba GW notifikacie: {exc}")
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
