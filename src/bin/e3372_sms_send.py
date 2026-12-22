#!/usr/local/bin/python3
import argparse
import json
import os
import re
import sys
import syslog
import termios
import time

sys.path.insert(0, "/usr/local/bin")
import e3372_sms_forward as fwd


def main():
    syslog.openlog("e3372-sms")
    parser = argparse.ArgumentParser(
        description="Odoslanie SMS cez Huawei E3372"
    )
    parser.add_argument("recipient", help="Cielove cislo (napr. 950 alebo +421900123456)")
    parser.add_argument("message", nargs="+", help="Text SMS spravy")
    parser.add_argument("--dry-run", action="store_true", help="Len vypisat, neposielat")
    args = parser.parse_args()

    recipient = args.recipient.strip()
    if not re.fullmatch(r"\+?[0-9]{3,20}", recipient):
        raise ValueError(f"Neplatne cielove cislo: {recipient}")

    with open(fwd.CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    max_chars = int(cfg.get("max_chars", 160))
    text = fwd.sanitize_gsm_text(" ".join(args.message), max_chars)

    if args.dry_run:
        print(f"[DRY-RUN -> {recipient}] ({len(text)} znakov): {text}")
        return

    fd = fwd.open_modem(cfg["port"])
    try:
        for attempt in range(3):
            try:
                termios.tcflush(fd, termios.TCIOFLUSH)
                fwd.at_cmd(fd, "ATE0", timeout=2.5)
                break
            except TimeoutError:
                if attempt == 2:
                    raise
                time.sleep(0.5)
        for init_cmd in ("AT^CURC=0", "AT+CMGF=1", 'AT+CSCS="IRA"'):
            fwd.at_cmd(fd, init_cmd)

        fwd.send_sms(fd, recipient, text)
        syslog.syslog(
            syslog.LOG_NOTICE,
            f"Manualne odoslana SMS na {recipient} ({len(text)} znakov)",
        )
        print(f"OK: SMS odoslana na {recipient} ({len(text)} znakov): {text}")
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        syslog.syslog(syslog.LOG_ERR, f"Chyba pri odosielani SMS: {exc}")
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
