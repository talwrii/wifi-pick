#!/usr/bin/env python3
"""
wifi-pick — pick a Wi-Fi network and connect, via nmcli + fzf.

AI-generated. You probably don't want to use it. And yet it exists.

Usage:
    wifi-pick                  scan, pick from fzf, connect
    wifi-pick list             list networks (no picker)
    wifi-pick status           show current connection
    wifi-pick connect SSID     connect directly
    wifi-pick forget SSID      delete a saved profile

Flags:
    --debug                    print nmcli commands, parse results, and selection
    --no-rescan                skip wifi rescan, use cached scan results

Runtime deps: nmcli (NetworkManager), fzf.
"""

import argparse
import getpass
import shutil
import subprocess
import sys


DEBUG = False


def die(msg, code=1):
    print(f"wifi-pick: {msg}", file=sys.stderr)
    sys.exit(code)


def info(msg):
    print(f"[wifi-pick] {msg}", file=sys.stderr, flush=True)


def dbg(msg):
    if DEBUG:
        print(f"[wifi-pick:debug] {msg}", file=sys.stderr, flush=True)


def need(*tools):
    for t in tools:
        if not shutil.which(t):
            die(f"missing dependency: {t} (install via apt)")


# ---------- nmcli helpers ----------

def run_nmcli(cmd):
    """Run an nmcli command, return CompletedProcess. Logs the call in --debug."""
    dbg(f"running: {' '.join(cmd)}")
    res = subprocess.run(cmd, capture_output=True, text=True)
    dbg(f"  exit={res.returncode}, "
        f"stdout={len(res.stdout)} bytes, stderr={len(res.stderr)} bytes")
    if res.stderr.strip():
        dbg(f"  stderr: {res.stderr.strip()}")
    return res


def parse_terse(line):
    """Parse one line of `nmcli --terse` output. Fields are colon-separated;
    literal colons inside fields are backslash-escaped."""
    fields, cur, i = [], "", 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur += line[i + 1]
            i += 2
        elif c == ":":
            fields.append(cur)
            cur = ""
            i += 1
        else:
            cur += c
            i += 1
    fields.append(cur)
    return fields


def list_networks(rescan=True):
    """Return [{in_use, ssid, signal, security}, ...] sorted by signal desc."""
    import time

    def scan_once(rescan_arg):
        """Perform a single scan and return parsed networks."""
        cmd = ["nmcli", "--terse",
               "--fields", "IN-USE,SSID,SIGNAL,SECURITY",
               "device", "wifi", "list"]
        if rescan_arg:
            cmd += ["--rescan", rescan_arg]
        res = run_nmcli(cmd)
        if res.returncode != 0:
            die(f"nmcli failed: {res.stderr.strip()}")

        nets = []
        skipped_hidden = 0
        skipped_malformed = 0
        for line in res.stdout.splitlines():
            if not line:
                continue
            f = parse_terse(line)
            if len(f) < 4:
                skipped_malformed += 1
                dbg(f"  skipping malformed line: {line!r}")
                continue
            in_use, ssid, signal, security = f[:4]
            if not ssid:
                skipped_hidden += 1
                continue
            try:
                sig = int(signal)
            except ValueError:
                sig = 0
            nets.append({
                "in_use":   in_use == "*",
                "ssid":     ssid,
                "signal":   sig,
                "security": security or "open",
            })
        return nets, skipped_hidden, skipped_malformed

    if rescan:
        # Get cached results first
        dbg("Getting cached scan results...")
        cached_nets, _, _ = scan_once("no")
        dbg(f"Found {len(cached_nets)} networks in cache")

        # Trigger fresh scan
        dbg("Triggering fresh scan...")
        fresh_nets, skipped_hidden, skipped_malformed = scan_once("yes")
        dbg(f"Found {len(fresh_nets)} networks in fresh scan")

        # Wait a bit for scan to stabilize
        dbg("Waiting for scan to complete...")
        time.sleep(2)

        # Get one more scan to catch any stragglers
        dbg("Getting final scan results...")
        final_nets, _, _ = scan_once("no")
        dbg(f"Found {len(final_nets)} networks in final scan")

        # Merge all three scans, keeping best signal for each SSID
        all_nets = {}
        for net in cached_nets + fresh_nets + final_nets:
            key = net["ssid"]
            if key not in all_nets or net["signal"] > all_nets[key]["signal"]:
                all_nets[key] = net

        nets = list(all_nets.values())
    else:
        nets, skipped_hidden, skipped_malformed = scan_once("no")

    nets.sort(key=lambda n: (-n["signal"], n["ssid"].lower()))
    dbg(f"parsed {len(nets)} networks total "
        f"(skipped {skipped_hidden} hidden, {skipped_malformed} malformed)")
    if DEBUG:
        for n in nets:
            dbg(f"  {format_row(n)}")
    return nets


def format_row(n):
    """One fixed-width row for fzf display."""
    marker = "*" if n["in_use"] else " "
    return f"{marker} {n['signal']:3d}  {n['security']:14.14s}  {n['ssid']}"


# ---------- fzf picker ----------

def fzf_pick(networks):
    """Show fzf, return the selected network dict, or None on cancel."""
    lines = [format_row(n) for n in networks]
    header = "    sig  security        ssid"
    dbg(f"launching fzf with {len(lines)} entries")
    res = subprocess.run(
        ["fzf", "--reverse", "--header", header,
         "--prompt", "wifi> ",
         "--height", "60%",
         "--no-mouse"],
        input="\n".join(lines) + "\n",
        stdout=subprocess.PIPE,    # capture only stdout (the selection)
        text=True,
        # stdin is set automatically by input=
        # stderr is inherited — fzf needs it for the TUI
    )
    if res.returncode != 0 or not res.stdout.strip():
        dbg(f"fzf cancelled (exit={res.returncode})")
        return None
    selected = res.stdout.rstrip("\n")
    dbg(f"fzf returned: {selected!r}")
    for n, formatted in zip(networks, lines):
        if formatted == selected:
            dbg(f"matched to ssid={n['ssid']!r}")
            return n
    dbg("warning: no match found in network list")
    return None


# ---------- actions ----------

def do_connect(ssid):
    """Try connecting; if a password is needed, prompt and retry explicitly.

    nmcli's --ask mode is unreliable on WPA2/WPA3 transitional networks and
    when stale profiles exist, so we skip it and prompt via getpass instead.
    """
    info(f"connecting to {ssid}")

    # First try without explicit password — handles open networks and SSIDs
    # with a saved correct password.
    cmd = ["nmcli", "device", "wifi", "connect", ssid]
    dbg(f"running: {' '.join(cmd)}")
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode == 0:
        sys.stdout.write(res.stdout)
        sys.exit(0)

    err = (res.stderr or "") + (res.stdout or "")
    dbg(f"  exit={res.returncode}, stderr={err.strip()!r}")
    needs_pw = ("secrets were required" in err.lower()
                or "no secrets" in err.lower())
    if not needs_pw:
        sys.stderr.write(err)
        sys.exit(res.returncode)

    # Prompt and retry with explicit password
    info("password required")
    try:
        pw = getpass.getpass(f"Password for {ssid}: ")
    except (KeyboardInterrupt, EOFError):
        print(file=sys.stderr)
        sys.exit(1)
    if not pw:
        die("empty password")

    cmd = ["nmcli", "device", "wifi", "connect", ssid, "password", pw]
    dbg(f"running with password: nmcli device wifi connect {ssid!r} password ***")
    res = subprocess.run(cmd, capture_output=True, text=True)
    sys.stdout.write(res.stdout)
    sys.stderr.write(res.stderr)
    if res.returncode != 0:
        info(f"if the password is correct but it still fails, "
             f"try: wifi-pick forget {ssid!r}")
    sys.exit(res.returncode)


def do_forget(ssid):
    res = run_nmcli(["nmcli", "connection", "delete", ssid])
    sys.stdout.write(res.stdout)
    sys.stderr.write(res.stderr)
    sys.exit(res.returncode)


def do_status():
    res = run_nmcli(["nmcli", "--terse",
                     "--fields", "TYPE,STATE,CONNECTION,DEVICE",
                     "device", "status"])
    if res.returncode != 0:
        die(f"nmcli failed: {res.stderr.strip()}")
    found_wifi = False
    for line in res.stdout.splitlines():
        f = parse_terse(line)
        if len(f) < 4:
            continue
        typ, state, conn, dev = f[:4]
        if typ != "wifi":
            continue
        found_wifi = True
        if state == "connected":
            print(f"connected to {conn!r} on {dev}")
        else:
            print(f"wifi {state} on {dev}")
    if not found_wifi:
        print("no wifi device found")


# ---------- subcommands ----------

def cmd_pick(args):
    need("nmcli", "fzf")
    if not args.no_rescan:
        info("scanning…")
    nets = list_networks(rescan=not args.no_rescan)
    if not nets:
        die("no networks found")
    chosen = fzf_pick(nets)
    if chosen is None:
        sys.exit(1)
    do_connect(chosen["ssid"])


def cmd_list(args):
    need("nmcli")
    if not args.no_rescan:
        info("scanning…")
    for n in list_networks(rescan=not args.no_rescan):
        print(format_row(n))


def cmd_status(args):
    need("nmcli")
    do_status()


def cmd_connect(args):
    need("nmcli")
    do_connect(args.ssid)


def cmd_forget(args):
    need("nmcli")
    do_forget(args.ssid)


# ---------- argparse ----------

def build_parser():
    p = argparse.ArgumentParser(
        prog="wifi-pick",
        description="Pick a Wi-Fi network from an fzf picker and connect via nmcli.",
    )
    p.add_argument("--debug", action="store_true",
                   help="Print nmcli commands, parse counts, and selections to stderr")
    p.add_argument("--no-rescan", action="store_true",
                   help="Don't trigger a fresh wifi rescan; show cached results")
    sub = p.add_subparsers(dest="cmd")

    pl = sub.add_parser("list", help="List visible networks")
    pl.add_argument("--no-rescan", action="store_true",
                    help="Don't trigger a fresh wifi rescan")
    pl.add_argument("--debug", action="store_true",
                    help="Print nmcli commands and parse counts to stderr")

    ps = sub.add_parser("status", help="Show current wifi connection")
    ps.add_argument("--debug", action="store_true",
                    help="Print nmcli commands to stderr")

    pc = sub.add_parser("connect", help="Connect to a specific SSID")
    pc.add_argument("ssid")
    pc.add_argument("--debug", action="store_true",
                    help="Print nmcli commands to stderr")

    pf = sub.add_parser("forget", help="Delete a saved connection profile by name")
    pf.add_argument("ssid")
    pf.add_argument("--debug", action="store_true",
                    help="Print nmcli commands to stderr")

    return p


CMDS = {
    "list":    cmd_list,
    "status":  cmd_status,
    "connect": cmd_connect,
    "forget":  cmd_forget,
}


def main():
    global DEBUG
    parser = build_parser()
    args = parser.parse_args()
    DEBUG = getattr(args, "debug", False)
    if DEBUG:
        dbg(f"args: {vars(args)}")

    if args.cmd is None:
        if not hasattr(args, "no_rescan"):
            args.no_rescan = False
        cmd_pick(args)
    else:
        if not hasattr(args, "no_rescan"):
            args.no_rescan = False
        CMDS[args.cmd](args)


if __name__ == "__main__":
    main()