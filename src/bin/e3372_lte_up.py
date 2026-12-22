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
        return "bez IP"
    prefix = f"/{dhcp['prefix']}" if dhcp.get("prefix") is not None else ""
    gw = f", brana {dhcp['gw']}" if dhcp.get("gw") else ""
    return f"{dhcp['ip']}{prefix}{gw}"


def main():
    syslog.openlog("e3372-lte")
    parser = argparse.ArgumentParser(
        description="Inicializacia a kontrola LTE datovej relacie Huawei E3372"
    )
    parser.add_argument("--apn", help="APN operatora (predvolene z configu alebo 'internet')")
    parser.add_argument(
        "--wait-device",
        type=float,
        default=0.0,
        help="Cakat na /dev/cuaU0.0 (a --wait-if) max N sekund (predvolene 0)",
    )
    parser.add_argument(
        "--wait-if",
        default="ue0",
        help="Nazov sietoveho rozhrania modemu pri cakani (predvolene ue0, prazdne=nekontrolovat)",
    )
    parser.add_argument(
        "--wait-reg",
        type=float,
        default=10.0,
        help="Cakat na registraciu v sieti max N sekund (predvolene 10)",
    )
    parser.add_argument(
        "--dial-timeout",
        type=float,
        default=15.0,
        help="Cakat na nadviazanie datovej relacie max N sekund (predvolene 15)",
    )
    parser.add_argument(
        "--reconfigure-if",
        default="",
        help="Volitelny OPNsense identifikator rozhrania (napr. opt2) pre configctl interface reconfigure po novom pripojeni",
    )
    parser.add_argument(
        "--soft-missing",
        action="store_true",
        help="Ak modem nie je pripojeny, zalogovat varovanie a skoncit s kodom 0 (vhodne pre early boot)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Len overit stav, nevytacat")
    parser.add_argument("--quiet", action="store_true", help="Nevypisovat stav ak je relacia uz pripojena")
    args = parser.parse_args()

    with open(fwd.CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    port = cfg["port"]
    apn = (args.apn or cfg.get("apn") or "internet").strip()
    if not apn or any(c in apn for c in ('"', "\r", "\n")):
        raise ValueError(f"Neplatne APN: {apn!r}")

    if not wait_for_device(port, args.wait_if, args.wait_device):
        msg = f"Modem nie je dostupny ({port} / {args.wait_if or '-'})"
        if args.soft_missing:
            syslog.syslog(syslog.LOG_WARNING, f"{msg}, preskakujem LTE inicializaciu")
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
                    print(f"OK: LTE uz pripojene ({format_dhcp_info(dhcp)})")
                return

        if args.dry_run:
            print("DRY-RUN: LTE relacia nie je pripojena, spustilo by sa AT^NDISDUP")
            return

        if not wait_for_registration(fd, args.wait_reg):
            raise RuntimeError("Modem nie je zaregistrovany v sieti (CPIN/CREG/CEREG)")

        syslog.syslog(syslog.LOG_NOTICE, f"Spustam LTE datovu relaciu (APN={apn})")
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
            raise TimeoutError("Timeout pri cakani na aktivaciu LTE relacie (AT^NDISSTATQRY/AT^DHCP)")
    finally:
        os.close(fd)

    info = format_dhcp_info(dhcp)
    syslog.syslog(syslog.LOG_NOTICE, f"LTE datova relacia aktivna: {info}")
    print(f"OK: LTE pripojene ({info})")

    if reconnected and args.reconfigure_if:
        syslog.syslog(
            syslog.LOG_NOTICE,
            f"Obnovujem OPNsense rozhranie {args.reconfigure_if} po novom LTE pripojeni",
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
        syslog.syslog(syslog.LOG_ERR, f"Chyba LTE inicializacie: {exc}")
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
