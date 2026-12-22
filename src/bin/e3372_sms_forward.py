#!/usr/local/bin/python3
import argparse
import csv
import json
import os
import re
import select
import sys
import syslog
import termios
import time
import unicodedata
from datetime import date, datetime

CONFIG_PATH = "/usr/local/etc/e3372_sms.json"
STATE_PATH = "/var/db/e3372_sms_fwd_state.json"
NOISE_PREFIXES = ("^RSSI:", "^HCSQ:", "^MODE:", "^DSFLOWRPT:", "^NDISSTAT:", "^BOOT:", "+CMTI:")
END_MARKERS = ("OK", "ERROR")
GSM_EXT_TRANS = str.maketrans("^{}\\[]~|", "()()/()-")
GSM_EXT_CHARS = set("^{}\\[]~|€")
TRAILING_URC_RE = re.compile(
    r"(?:\r?\n)+(?:(?:\^RSSI:|\^HCSQ:|\^MODE:|\^DSFLOWRPT:|\^NDISSTAT:|\^BOOT:|\+CMTI:)[^\r\n]*)\r?\n?$"
)
CMGR_HDR_RE = re.compile(r"^\+CMGR:[^\r\n]*\r?\n", flags=re.MULTILINE)


def open_modem(port):
    fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0
    attrs[1] = 0
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0
    attrs[4] = termios.B115200
    attrs[5] = termios.B115200
    attrs[6][termios.VMIN] = 0
    attrs[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    termios.tcflush(fd, termios.TCIOFLUSH)
    time.sleep(0.25)
    return fd


def is_final_line(line):
    return (
        line in END_MARKERS
        or line.startswith("+CMS ERROR:")
        or line.startswith("+CME ERROR:")
    )


def strip_trailing_urc(text):
    while True:
        new_text = TRAILING_URC_RE.sub("\r\n", text)
        if new_text == text:
            return text
        text = new_text


def at_cmd(fd, cmd, timeout=5.0):
    termios.tcflush(fd, termios.TCIFLUSH)
    os.write(fd, (cmd + "\r").encode("ascii"))
    deadline = time.monotonic() + timeout
    buf = b""
    non_noise = []
    while time.monotonic() < deadline:
        rem = max(0.05, deadline - time.monotonic())
        rlist, _, _ = select.select([fd], [], [], rem)
        if not rlist:
            continue
        chunk = os.read(fd, 4096)
        if not chunk:
            continue
        buf += chunk
        if not buf.endswith((b"\r\n", b"\n")):
            continue
        lines = [ln.strip() for ln in buf.decode("latin-1", errors="replace").splitlines()]
        non_noise = [ln for ln in lines if ln and not ln.startswith(NOISE_PREFIXES)]
        if non_noise and is_final_line(non_noise[-1]):
            break
    else:
        raise TimeoutError(f"Timeout waiting for response to {cmd}")

    if non_noise[-1] != "OK":
        raise RuntimeError(f"Modem error for {cmd}: {non_noise}")
    return [ln for ln in non_noise[:-1] if ln != cmd]


def normalize_phone(num):
    digits = re.sub(r"\D+", "", num or "")
    return digits[-9:] if len(digits) >= 9 else digits


def sanitize_gsm_text(text, max_len=155):
    s = (text or "").replace("€", " EUR ")
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
    s = s.translate(GSM_EXT_TRANS)
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", s)
    s = " ".join(s.split())
    if not s:
        s = "(empty message)"
    if len(s) > max_len:
        if max_len > 3:
            s = s[: max_len - 3].rstrip() + "..."
        else:
            s = s[:max_len]
    return s


def compose_sms_text(sender, body, max_len=160):
    prefix = f"From {sanitize_gsm_text(sender, 24)}: "
    avail = max(1, max_len - len(prefix))
    return prefix + sanitize_gsm_text(body, avail)


def send_sms(fd, recipient, text, timeout=25.0):
    recipient = recipient.strip()
    if not re.fullmatch(r"\+?[0-9]{3,20}", recipient):
        raise ValueError(f"Invalid recipient number: {recipient}")

    termios.tcflush(fd, termios.TCIFLUSH)
    os.write(fd, f'AT+CMGS="{recipient}"\r'.encode("ascii"))

    prompt_deadline = time.monotonic() + 8.0
    buf = b""
    while time.monotonic() < prompt_deadline:
        rem = max(0.05, prompt_deadline - time.monotonic())
        rlist, _, _ = select.select([fd], [], [], rem)
        if not rlist:
            continue
        chunk = os.read(fd, 1024)
        if not chunk:
            continue
        buf += chunk
        if b">" in buf:
            break
        if not buf.endswith((b"\r\n", b"\n")):
            continue
        lines = [ln.strip() for ln in buf.decode("latin-1", errors="replace").splitlines()]
        non_noise = [ln for ln in lines if ln and not ln.startswith(NOISE_PREFIXES)]
        if non_noise and is_final_line(non_noise[-1]):
            raise RuntimeError(f"Modem rejected AT+CMGS: {non_noise}")
    else:
        os.write(fd, b"\x1b")
        raise TimeoutError("Timeout waiting for '>' prompt on AT+CMGS")

    os.write(fd, text.encode("ascii") + b"\x1a")
    send_deadline = time.monotonic() + timeout
    resp = b""
    non_noise = []
    while time.monotonic() < send_deadline:
        rem = max(0.05, send_deadline - time.monotonic())
        rlist, _, _ = select.select([fd], [], [], rem)
        if not rlist:
            continue
        chunk = os.read(fd, 2048)
        if not chunk:
            continue
        resp += chunk
        if not resp.endswith((b"\r\n", b"\n")):
            continue
        lines = [ln.strip() for ln in resp.decode("latin-1", errors="replace").splitlines()]
        non_noise = [ln for ln in lines if ln and not ln.startswith(NOISE_PREFIXES)]
        if non_noise and is_final_line(non_noise[-1]):
            break
    else:
        raise TimeoutError("Timeout sending SMS (AT+CMGS)")

    if non_noise[-1] != "OK" or not any(ln.startswith("+CMGS:") for ln in non_noise):
        raise RuntimeError(f"Failed to send SMS: {non_noise}")


def list_incoming_indexes(fd, timeout=8.0, settle=0.35):
    termios.tcflush(fd, termios.TCIFLUSH)
    os.write(fd, b'AT+CMGL="ALL"\r')
    deadline = time.monotonic() + timeout
    last_rx = None
    buf = b""
    while time.monotonic() < deadline:
        wait = settle if last_rx is not None else 0.25
        wait = max(0.02, min(wait, deadline - time.monotonic()))
        rlist, _, _ = select.select([fd], [], [], wait)
        if rlist:
            chunk = os.read(fd, 4096)
            if chunk:
                buf += chunk
                last_rx = time.monotonic()
            continue
        if last_rx is None:
            continue
        text = strip_trailing_urc(buf.decode("latin-1", errors="replace"))
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if lines and is_final_line(lines[-1]):
            if lines[-1] != "OK":
                raise RuntimeError(f"Modem error for AT+CMGL: {lines[-1]}")
            indexes = []
            seen = set()
            for ln in lines:
                m = re.match(r"^\+CMGL:\s*(\d+),", ln)
                if not m:
                    continue
                rest = ln.split(":", 1)[1].strip()
                try:
                    cols = next(csv.reader([rest]))
                except Exception:
                    continue
                if len(cols) >= 2 and cols[1].strip() in ("REC UNREAD", "REC READ"):
                    idx = int(m.group(1))
                    if idx not in seen:
                        seen.add(idx)
                        indexes.append(idx)
            return indexes
    raise TimeoutError('Timeout waiting for AT+CMGL="ALL" response')


def split_cmgr_body(clean_after):
    m = re.match(r"^(.*)\r?\n\r?\nOK(?:\r?\n)*$", clean_after, flags=re.DOTALL)
    if m:
        return m.group(1)
    if re.match(r"^\r?\nOK(?:\r?\n)*$", clean_after):
        return ""
    m = re.match(r"^(.*)\r?\nOK(?:\r?\n)*$", clean_after, flags=re.DOTALL)
    if m:
        return m.group(1)
    return None


def body_length_matches(body, dcs, expected_len):
    if expected_len is None:
        return True
    if (dcs & 0x0C) == 0x08:
        hex_body = re.sub(r"\s+", "", body)
        return len(hex_body) >= expected_len * 2
    norm = body.replace("\r\n", "\n")
    ext_count = sum(1 for c in norm if c in GSM_EXT_CHARS)
    return (len(norm) + ext_count) >= expected_len


def decode_sms_body(body, dcs):
    if (dcs & 0x0C) == 0x08:
        hex_body = re.sub(r"\s+", "", body)
        try:
            return bytes.fromhex(hex_body).decode("utf-16-be", errors="replace").rstrip("\r\n")
        except ValueError:
            return body.replace("\r\n", "\n").rstrip("\r\n")
    return body.replace("\r\n", "\n").rstrip("\r\n")


def read_sms(fd, idx, timeout=6.0, settle=0.35, fallback_settle=1.5):
    termios.tcflush(fd, termios.TCIFLUSH)
    os.write(fd, f"AT+CMGR={idx}\r".encode("ascii"))
    deadline = time.monotonic() + timeout
    last_rx = None
    buf = b""
    while time.monotonic() < deadline:
        wait = 0.25 if last_rx is None else 0.15
        wait = max(0.02, min(wait, deadline - time.monotonic()))
        rlist, _, _ = select.select([fd], [], [], wait)
        if rlist:
            chunk = os.read(fd, 4096)
            if chunk:
                buf += chunk
                last_rx = time.monotonic()
            continue
        if last_rx is None:
            continue

        quiet = time.monotonic() - last_rx
        text = strip_trailing_urc(buf.decode("latin-1", errors="replace"))
        hdr_match = CMGR_HDR_RE.search(text)
        if not hdr_match:
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            non_noise = [ln for ln in lines if not ln.startswith(NOISE_PREFIXES)]
            if non_noise and is_final_line(non_noise[-1]) and quiet >= 0.2:
                if non_noise[-1] != "OK":
                    raise RuntimeError(f"Modem error for AT+CMGR={idx}: {non_noise}")
                return None
            continue

        hdr_line = hdr_match.group(0).strip()
        rest = hdr_line.split(":", 1)[1].strip()
        cols = next(csv.reader([rest]))
        sender = cols[1].strip() if len(cols) > 1 else "unknown"
        timestamp = cols[3].strip() if len(cols) > 3 else ""
        dcs = int(cols[7].strip()) if len(cols) >= 11 and cols[7].strip().isdigit() else 0
        expected_len = int(cols[10].strip()) if len(cols) >= 11 and cols[10].strip().isdigit() else None

        after_hdr = text[hdr_match.end() :]
        raw_body = split_cmgr_body(after_hdr)
        if raw_body is None:
            continue

        if (body_length_matches(raw_body, dcs, expected_len) and quiet >= settle) or quiet >= fallback_settle:
            return {
                "index": idx,
                "sender": sender,
                "timestamp": timestamp,
                "body": decode_sms_body(raw_body, dcs),
            }

    raise TimeoutError(f"Timeout reading SMS #{idx}")


def append_local_sms(path, sms):
    entry = {
        "received_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "storage": sms["storage"],
        "index": sms["index"],
        "sender": sms["sender"],
        "sms_time": sms["timestamp"],
        "body": sms["body"],
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def load_daily_state():
    today = date.today().isoformat()
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            state = json.load(f)
        if state.get("date") == today and isinstance(state.get("count"), int):
            return state
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return {"date": today, "count": 0}


def save_daily_state(state):
    tmp_path = f"{STATE_PATH}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, STATE_PATH)


def main():
    parser = argparse.ArgumentParser(
        description="Forward incoming SMS via Huawei E3372"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print incoming SMS without forwarding or deleting",
    )
    args = parser.parse_args()

    syslog.openlog("e3372-sms")
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    target = cfg["forward_to"]
    target_norm = normalize_phone(target)
    local_log_path = cfg.get("local_log_path", "/var/db/e3372_local_sms.jsonl")
    max_chars = int(cfg.get("max_chars", 160))
    max_per_day = int(cfg.get("max_per_day", 20))
    delete_after = bool(cfg.get("delete_after_forward", True))
    delete_skipped = bool(cfg.get("delete_skipped", True))

    state = load_daily_state()
    fd = open_modem(cfg["port"])
    try:
        for attempt in range(3):
            try:
                termios.tcflush(fd, termios.TCIOFLUSH)
                at_cmd(fd, "ATE0", timeout=2.5)
                break
            except TimeoutError:
                if attempt == 2:
                    raise
                time.sleep(0.5)
        for init_cmd in ("AT^CURC=0", "AT+CMGF=1", 'AT+CSCS="IRA"', "AT+CSDH=1"):
            at_cmd(fd, init_cmd)

        for store in ("SM", "ME"):
            at_cmd(fd, f'AT+CPMS="{store}","{store}","ME"')
            for idx in list_incoming_indexes(fd):
                sms = read_sms(fd, idx)
                if not sms:
                    continue
                sms["storage"] = store
                sender_norm = normalize_phone(sms["sender"])
                if sender_norm and sender_norm == target_norm:
                    if args.dry_run:
                        print(f"[DRY-RUN -> LOCAL LOG {local_log_path}] {store}#{idx} from {sms['sender']}: {sms['body']!r}")
                    else:
                        try:
                            append_local_sms(local_log_path, sms)
                            syslog.syslog(
                                syslog.LOG_NOTICE,
                                f"Archived SMS {store}#{idx} from {sms['sender']} to {local_log_path}",
                            )
                            if delete_skipped:
                                at_cmd(fd, f"AT+CMGD={idx}")
                        except Exception as exc:
                            syslog.syslog(syslog.LOG_ERR, f"Failed to archive SMS {store}#{idx}: {exc}")
                    continue

                out_text = compose_sms_text(sms["sender"], sms["body"], max_chars)
                if args.dry_run:
                    print(f"[DRY-RUN -> {target}] ({len(out_text)} chars) {store}#{idx}: {out_text}")
                    continue

                if state["count"] >= max_per_day:
                    syslog.syslog(syslog.LOG_WARNING, f"Daily limit of {max_per_day} forwarded SMS reached; {store}#{idx} deferred")
                    continue

                try:
                    send_sms(fd, target, out_text)
                    state["count"] += 1
                    save_daily_state(state)
                    syslog.syslog(syslog.LOG_NOTICE, f"Forwarded SMS {store}#{idx} from {sms['sender']} to {target}")
                    if delete_after:
                        at_cmd(fd, f"AT+CMGD={idx}")
                except Exception as exc:
                    syslog.syslog(syslog.LOG_ERR, f"Failed to forward SMS {store}#{idx}: {exc}")
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        syslog.syslog(syslog.LOG_ERR, f"Script error: {exc}")
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
