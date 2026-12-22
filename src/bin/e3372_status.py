#!/usr/local/bin/python3
import argparse
import csv
import ipaddress
import json
import os
import re
import select
import sys
import termios
import time

sys.path.insert(0, "/usr/local/bin")
import e3372_sms_forward as fwd

NOISE_IGNORE = ("^RSSI:", "^MODE:", "^DSFLOWRPT:", "^NDISSTAT:", "^BOOT:", "+CMTI:")
END_MARKERS = ("OK", "ERROR")

REG_MAP = {
    "0": "Neregistrovaný (nehľadá)",
    "1": "Domáca sieť",
    "2": "Hľadá sieť",
    "3": "Registrácia odmietnutá",
    "4": "Neznámy stav",
    "5": "Roaming",
}

ACT_MAP = {
    "0": "GSM (2G)",
    "1": "GSM Compact (2G)",
    "2": "UMTS (3G)",
    "3": "EDGE (2G)",
    "4": "HSDPA (3G)",
    "5": "HSUPA (3G)",
    "6": "HSPA (3G)",
    "7": "LTE (4G)",
}

RATING_LABELS = {
    1: "veľmi slabé",
    2: "slabé",
    3: "stredné",
    4: "dobré",
    5: "excelentné",
}


def is_final_line(line):
    return (
        line in END_MARKERS
        or line.startswith("+CMS ERROR:")
        or line.startswith("+CME ERROR:")
    )


def at_query(fd, cmd, timeout=5.0):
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
        non_noise = [ln for ln in lines if ln and not ln.startswith(NOISE_IGNORE)]
        if non_noise and is_final_line(non_noise[-1]):
            break
    else:
        raise TimeoutError(f"Timeout pre {cmd}")

    if non_noise[-1] != "OK":
        raise RuntimeError(f"Chyba pre {cmd}: {non_noise}")
    return [ln for ln in non_noise[:-1] if ln != cmd]


def safe_query(fd, cmd, timeout=5.0):
    try:
        return at_query(fd, cmd, timeout=timeout)
    except Exception:
        return None


def parse_cpin(lines):
    for ln in lines or []:
        if ln.startswith("+CPIN:"):
            return ln.split(":", 1)[1].strip()
    return "neznámy"


def parse_creg(lines):
    for ln in lines or []:
        if ln.startswith("+CREG:"):
            parts = [p.strip() for p in ln.split(":", 1)[1].split(",")]
            if len(parts) >= 2:
                stat = parts[1]
                return REG_MAP.get(stat, f"Neznámy ({stat})")
    return "neznámy"


def parse_cops(lines):
    for ln in lines or []:
        if ln.startswith("+COPS:"):
            rest = ln.split(":", 1)[1].strip()
            try:
                cols = [c.strip() for c in next(csv.reader([rest]))]
            except Exception:
                continue
            oper = cols[2] if len(cols) >= 3 and cols[2] else "neznámy"
            act = ACT_MAP.get(cols[3], f"AcT {cols[3]}") if len(cols) >= 4 else "neznámy"
            return oper, act
    return "neznámy", "neznámy"


def parse_hcsq(lines):
    for ln in lines or []:
        if ln.startswith("^HCSQ:"):
            rest = ln.split(":", 1)[1].strip()
            try:
                cols = [c.strip() for c in next(csv.reader([rest]))]
            except Exception:
                continue
            if not cols:
                continue
            mode = cols[0].upper()
            vals = []
            for c in cols[1:]:
                try:
                    vals.append(int(c))
                except ValueError:
                    vals.append(None)
            return mode, vals
    return None, []


def parse_csq(lines):
    for ln in lines or []:
        if ln.startswith("+CSQ:"):
            parts = ln.split(":", 1)[1].strip().split(",")
            if parts and parts[0].strip().isdigit():
                v = int(parts[0].strip())
                return None if v == 99 else v
    return None


def parse_ndisstat(lines):
    connected = []
    for ln in lines or []:
        if ln.startswith("^NDISSTATQRY:"):
            rest = ln.split(":", 1)[1].strip()
            try:
                cols = [c.strip() for c in next(csv.reader([rest]))]
            except Exception:
                continue
            for i in range(0, len(cols), 4):
                stat = cols[i] if i < len(cols) else "0"
                pdp = cols[i + 3] if i + 3 < len(cols) else ""
                if stat == "1":
                    connected.append(pdp or "IP")
    return connected


def decode_le_hex_ip(hex_str):
    h = (hex_str or "").strip()
    if not re.fullmatch(r"[0-9A-Fa-f]{1,8}", h):
        return None
    raw = bytes.fromhex(h.zfill(8))
    if raw == b"\x00\x00\x00\x00":
        return None
    return str(ipaddress.IPv4Address(raw[::-1]))


def parse_dhcp(lines):
    for ln in lines or []:
        if ln.startswith("^DHCP:"):
            parts = [p.strip() for p in ln.split(":", 1)[1].split(",")]
            if len(parts) < 6:
                continue
            ip = decode_le_hex_ip(parts[0])
            mask = decode_le_hex_ip(parts[1])
            gw = decode_le_hex_ip(parts[2])
            dns1 = decode_le_hex_ip(parts[4])
            dns2 = decode_le_hex_ip(parts[5])
            prefix = None
            if mask:
                try:
                    prefix = ipaddress.IPv4Network(f"0.0.0.0/{mask}").prefixlen
                except ValueError:
                    prefix = None
            return {
                "ip": ip,
                "mask": mask,
                "prefix": prefix,
                "gw": gw,
                "dns": [d for d in (dns1, dns2) if d],
            }
    return None


def parse_cpms_used_total(lines):
    for ln in lines or []:
        if ln.startswith("+CPMS:"):
            nums = re.findall(r"\d+", ln.split(":", 1)[1])
            if len(nums) >= 2:
                return f"{nums[0]}/{nums[1]}"
    return "?"


def conv_dbm_121(raw):
    if raw is None or raw == 255:
        return None, ""
    if raw == 0:
        return -121, "< "
    if raw >= 96:
        return -25, ">= "
    return raw - 121, ""


def conv_rsrp(raw):
    if raw is None or raw == 255:
        return None, ""
    if raw == 0:
        return -141, "< "
    if raw >= 97:
        return -44, ">= "
    return raw - 141, ""


def conv_sinr(raw):
    if raw is None or raw == 255:
        return None, ""
    if raw == 0:
        return -20.0, "< "
    if raw >= 251:
        return 30.0, ">= "
    v = round(raw * 0.2 - 20.2, 1)
    return (0.0 if v == 0 else v), ""


def conv_rsrq(raw):
    if raw is None or raw == 255:
        return None, ""
    if raw == 0:
        return -19.5, "< "
    if raw >= 34:
        return -3.0, ">= "
    v = round(raw * 0.5 - 20.0, 1)
    return (0.0 if v == 0 else v), ""


def conv_ecio(raw):
    if raw is None or raw == 255:
        return None, ""
    if raw == 0:
        return -32.0, "< "
    if raw >= 65:
        return 0.0, ">= "
    v = round(raw * 0.5 - 32.5, 1)
    return (0.0 if v == 0 else v), ""


def conv_csq(raw):
    if raw is None or raw < 0 or raw > 31:
        return None, ""
    return raw * 2 - 113, ""


def score_desc(val, thresholds):
    t5, t4, t3, t2 = thresholds
    if val >= t5:
        return 5
    if val >= t4:
        return 4
    if val >= t3:
        return 3
    if val >= t2:
        return 2
    return 1


def format_metric(label, raws, converter, unit, thresholds, fmt):
    valid = []
    for r in raws:
        val, bound = converter(r)
        if val is not None:
            valid.append((r, val, bound))
    if not valid:
        print(f"{label:<10} neznáme")
        return

    r_vals = [x[0] for x in valid]
    c_vals = [x[1] for x in valid]
    r_lo, r_hi = min(r_vals), max(r_vals)
    c_lo, c_hi = min(c_vals), max(c_vals)
    avg = sum(c_vals) / len(c_vals)

    raw_str = f"{r_lo}" if r_lo == r_hi else f"{r_lo}-{r_hi}"
    if c_lo == c_hi:
        bound = valid[0][2] if len({x[2] for x in valid}) == 1 else ""
        conv_str = f"{bound}{fmt(c_lo)} {unit}"
    else:
        conv_str = f"{fmt(c_lo)} .. {fmt(c_hi)} {unit}"

    score = score_desc(avg, thresholds)
    stars = "*" * score + " " * (5 - score)
    print(f"{label:<10} {raw_str} / {conv_str} / {stars} ({RATING_LABELS[score]})")


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Diagnostika signálu a stavu Huawei E3372")
    parser.add_argument("-n", "--samples", type=int, default=3, help="Počet meraní signálu (1-10, predvolené 3)")
    parser.add_argument("-i", "--interval", type=float, default=1.0, help="Pauza medzi meraniami v s (predvolené 1.0)")
    args = parser.parse_args()

    samples = max(1, min(10, args.samples))
    interval = max(0.2, min(5.0, args.interval))

    with open(fwd.CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    fd = fwd.open_modem(cfg["port"])
    try:
        for attempt in range(3):
            try:
                termios.tcflush(fd, termios.TCIOFLUSH)
                at_query(fd, "ATE0", timeout=2.5)
                break
            except TimeoutError:
                if attempt == 2:
                    raise
                time.sleep(0.5)
        at_query(fd, "AT^CURC=0")

        cpin = parse_cpin(safe_query(fd, "AT+CPIN?"))
        creg = parse_creg(safe_query(fd, "AT+CREG?"))
        oper, act = parse_cops(safe_query(fd, "AT+COPS?"))
        ndis = parse_ndisstat(safe_query(fd, "AT^NDISSTATQRY?"))
        dhcp = parse_dhcp(safe_query(fd, "AT^DHCP?")) if ndis else None

        sm_stat = parse_cpms_used_total(safe_query(fd, 'AT+CPMS="SM","SM","ME"'))
        me_stat = parse_cpms_used_total(safe_query(fd, 'AT+CPMS="ME","ME","ME"'))

        hcsq_mode = None
        hcsq_samples = []
        csq_samples = []
        for idx in range(samples):
            mode, vals = parse_hcsq(safe_query(fd, "AT^HCSQ?"))
            if mode:
                hcsq_mode = mode
                hcsq_samples.append(vals)
            csq_samples.append(parse_csq(safe_query(fd, "AT+CSQ")))
            if idx + 1 < samples:
                time.sleep(interval)
    finally:
        os.close(fd)

    net_type = hcsq_mode if hcsq_mode else act
    if hcsq_mode == "LTE":
        net_type = "LTE (4G)"
    elif hcsq_mode == "NOSERVICE":
        net_type = "Bez služby"

    print(f"{'Operátor:':<12} {oper}")
    print(f"{'Typ siete:':<12} {net_type}")
    print(f"{'SIM stav:':<12} {cpin}")
    print(f"{'Registr.:':<12} {creg}")
    if ndis:
        print(f"{'Dáta:':<12} Pripojené ({', '.join(ndis)})")
        if dhcp and dhcp["ip"]:
            mask_part = f" / {dhcp['mask']} (/{dhcp['prefix']})" if dhcp["mask"] and dhcp["prefix"] is not None else ""
            print(f"{'IP / Maska:':<12} {dhcp['ip']}{mask_part}")
            if dhcp["gw"]:
                print(f"{'Brána:':<12} {dhcp['gw']}")
            if dhcp["dns"]:
                print(f"{'DNS:':<12} {', '.join(dhcp['dns'])}")
    else:
        print(f"{'Dáta:':<12} Odpojené")
    print(f"{'SMS pamäť:':<12} SM {sm_stat}, ME {me_stat}")

    plural = "meranie" if samples == 1 else ("merania" if samples in (2, 3, 4) else "meraní")
    print(f"\nKvalita signálu ({samples} {plural}):")

    fmt_int = lambda v: f"{int(round(v))}"
    fmt_dec = lambda v: f"{v:.1f}"
    fmt_sinr = lambda v: f"{v:+.1f}"

    def col(pos):
        return [s[pos] for s in hcsq_samples if len(s) > pos]

    if hcsq_mode == "LTE":
        format_metric("RSSI:", col(0), conv_dbm_121, "dBm", (-65, -75, -85, -95), fmt_int)
        format_metric("RSRP:", col(1), conv_rsrp, "dBm", (-80, -90, -100, -110), fmt_int)
        format_metric("RSRQ:", col(3), conv_rsrq, "dB", (-7.0, -10.0, -15.0, -19.0), fmt_dec)
        format_metric("SINR:", col(2), conv_sinr, "dB", (20.0, 13.0, 5.0, 0.0), fmt_sinr)
    elif hcsq_mode == "WCDMA":
        format_metric("RSSI:", col(0), conv_dbm_121, "dBm", (-65, -75, -85, -95), fmt_int)
        format_metric("RSCP:", col(1), conv_dbm_121, "dBm", (-75, -85, -95, -105), fmt_int)
        format_metric("Ec/Io:", col(2), conv_ecio, "dB", (-6.0, -9.0, -12.0, -15.0), fmt_dec)
    elif hcsq_mode == "GSM":
        format_metric("RSSI:", col(0), conv_dbm_121, "dBm", (-65, -75, -85, -95), fmt_int)
    elif hcsq_mode == "NOSERVICE":
        print("Žiadny signál (NOSERVICE).")

    format_metric("CSQ:", csq_samples, conv_csq, "dBm", (-73, -83, -93, -101), fmt_int)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
