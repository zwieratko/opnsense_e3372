#!/usr/local/bin/python3
import argparse
import json
import os
import subprocess
import sys
import syslog
import termios
import time

sys.path.insert(0, "/usr/local/bin")
import e3372_sms_forward as fwd
import e3372_status as st


def iface_exists(ifname):
    if not ifname:
        return True
    res = subprocess.run(
        ["/sbin/ifconfig", ifname],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return res.returncode == 0


def wait_for_device(port, ifname, timeout):
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if os.path.exists(port) and iface_exists(ifname):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(1.0)


def parse_reg_stat(lines, prefix):
    for ln in lines or []:
        if ln.startswith(prefix):
            parts = [p.strip() for p in ln.split(":", 1)[1].split(",")]
            if len(parts) >= 2:
                return parts[1]
    return None


def is_registered(fd):
    creg = parse_reg_stat(st.safe_query(fd, "AT+CREG?"), "+CREG:")
    if creg in ("1", "5"):
        return True
    cereg = parse_reg_stat(st.safe_query(fd, "AT+CEREG?"), "+CEREG:")
    if cereg in ("1", "5"):
        return True
    return False


def wait_for_registration(fd, timeout):
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        cpin = st.parse_cpin(st.safe_query(fd, "AT+CPIN?"))
        if cpin == "READY" and is_registered(fd):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(1.0)


def format_dhcp_info(dhcp):
    if not dhcp or not dhcp.get("ip"):
        return "no IP"
    prefix = f"/{dhcp['prefix']}" if dhcp.get("prefix") is not None else ""
    gw = f", gw {dhcp['gw']}" if dhcp.get("gw") else ""
    return f"{dhcp['ip']}{prefix}{gw}"


def main():
    syslog.openlog("e3372-lte")
    parser = argparse.ArgumentParser(
        description="Initialize and ensure Huawei E3372 LTE NCM data session"
    )
    parser.add_argument("--apn", help="Carrier APN (default: config 'apn' or 'internet')")
    parser.add_argument(
        "--wait-device",
        type=float,
        default=0.0,
        help="Wait up to N seconds for modem device and --wait-if (default: 0)",
    )
    parser.add_argument(
        "--wait-if",
        default="ue0",
        help="Network interface to wait for (default: ue0, empty to skip)",
    )
    parser.add_argument(
        "--wait-reg",
        type=float,
        default=10.0,
        help="Wait up to N seconds for network registration (default: 10)",
    )
    parser.add_argument(
        "--dial-timeout",
        type=float,
        default=15.0,
        help="Wait up to N seconds for LTE data session activation (default: 15)",
    )
    parser.add_argument(
        "--reconfigure-if",
        default="",
        help="Optional OPNsense interface ID (e.g. opt2) to reconfigure after reconnecting",
    )
    parser.add_argument(
        "--soft-missing",
        action="store_true",
        help="Log a warning and exit 0 if modem is not present (for early boot)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Check session status without dialing")
    parser.add_argument("--quiet", action="store_true", help="Suppress stdout output when session is already active")
    args = parser.parse_args()

    with open(fwd.CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    port = cfg["port"]
    apn = (args.apn or cfg.get("apn") or "internet").strip()
    if not apn or any(c in apn for c in ('"', "\r", "\n")):
        raise ValueError(f"Invalid APN: {apn!r}")

    if not wait_for_device(port, args.wait_if, args.wait_device):
        msg = f"Modem device not available ({port} / {args.wait_if or '-'})"
        if args.soft_missing:
            syslog.syslog(syslog.LOG_WARNING, f"{msg}, skipping LTE initialization")
            if not args.quiet:
                print(f"WARN: {msg}")
            return
        raise FileNotFoundError(msg)

    reconnected = False
    dhcp = None
    fd = fwd.open_modem(port)
    try:
        for attempt in range(3):
            try:
                termios.tcflush(fd, termios.TCIOFLUSH)
                st.at_query(fd, "ATE0", timeout=2.5)
                break
            except TimeoutError:
                if attempt == 2:
                    raise
                time.sleep(0.5)
        st.at_query(fd, "AT^CURC=0")

        ndis = st.parse_ndisstat(st.safe_query(fd, "AT^NDISSTATQRY?"))
        if ndis:
            dhcp = st.parse_dhcp(st.safe_query(fd, "AT^DHCP?"))
            if dhcp and dhcp.get("ip"):
                if not args.quiet:
                    print(f"OK: LTE already connected ({format_dhcp_info(dhcp)})")
                return

        if args.dry_run:
            print("DRY-RUN: LTE session is disconnected, would run AT^NDISDUP")
            return

        if not wait_for_registration(fd, args.wait_reg):
            raise RuntimeError("Modem is not registered on network (CPIN/CREG/CEREG)")

        syslog.syslog(syslog.LOG_NOTICE, f"Starting LTE data session (APN={apn})")
        st.at_query(fd, f'AT^NDISDUP=1,1,"{apn}"', timeout=10.0)

        dial_deadline = time.monotonic() + max(1.0, args.dial_timeout)
        while time.monotonic() < dial_deadline:
            ndis = st.parse_ndisstat(st.safe_query(fd, "AT^NDISSTATQRY?"))
            if ndis:
                dhcp = st.parse_dhcp(st.safe_query(fd, "AT^DHCP?"))
                if dhcp and dhcp.get("ip"):
                    reconnected = True
                    break
            time.sleep(1.0)
        else:
            raise TimeoutError("Timeout waiting for LTE session activation (AT^NDISSTATQRY/AT^DHCP)")
    finally:
        os.close(fd)

    info = format_dhcp_info(dhcp)
    syslog.syslog(syslog.LOG_NOTICE, f"LTE data session active: {info}")
    print(f"OK: LTE connected ({info})")

    if reconnected and args.reconfigure_if:
        syslog.syslog(
            syslog.LOG_NOTICE,
            f"Reconfiguring OPNsense interface {args.reconfigure_if} after LTE reconnect",
        )
        subprocess.run(
            ["/usr/local/sbin/configctl", "interface", "reconfigure", args.reconfigure_if],
            check=False,
            timeout=25,
        )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        syslog.syslog(syslog.LOG_ERR, f"LTE initialization error: {exc}")
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
