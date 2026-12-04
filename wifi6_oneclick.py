#!/usr/bin/env python3
"""One-click Wi-Fi 6 enabler for Nokia AAP321NK mesh nodes.

Everything the manual guide does in several terminals is automated here:

  1. build the CFG delta tar,
  2. serve it with the embedded fake ACS,
  3. optionally open a temporary SSH reverse tunnel on the gateway,
  4. send the TR-069 Connection Request (HTTP Digest) to the node,
  5. watch the CWMP session and report the TransferComplete fault code,
  6. clean up the tunnel / firewall rule / ACS.

Two front ends:

  * GUI  - double-click ``wifi6-oneclick.exe`` (or run this file)
  * CLI  - ``python wifi6_oneclick.py auto --node ... --cr-user ... --cr-pass ...``

The node must be able to reach the ACS URL it is configured with. In
``direct`` mode that URL is ``http://PC_IP:PORT/``; in ``tunnel`` mode it
is ``http://GATEWAY:REMOTE_PORT/`` and this tool opens the reverse tunnel
for the duration of the run.
"""

import argparse
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import build_cfg_tar  # noqa: E402
import fake_acs  # noqa: E402

APP_NAME = "wifi6-oneclick"
DOWNLOAD_TYPE = "3 Vendor Configuration File"
ENABLE_2G = "b,g,n,ax"
ENABLE_5G = "a,n,ac,ax"
ROLLBACK_2G = "b,g,n"
ROLLBACK_5G = "a,n,ac"

FAULT_TEXT = {
    0: "success",
    9001: "unsupported file type",
    9002: "internal error",
    9003: "invalid URL / node could not download the file",
    9004: "download failed (auth or network)",
    9005: "invalid parameter (this is the SPV block the CFG path avoids)",
    9018: "wrong package format (member must be CFG, USTAR tar)",
}


class OneClickError(Exception):
    pass


@dataclass
class Config:
    node_ip: str
    cr_user: str
    cr_pass: str
    serial: str = ""
    mode: str = "direct"          # direct | tunnel
    local_ip: str = ""
    acs_port: int = 7754
    cr_port: int = 7547
    gateway: str = ""
    ssh_user: str = "root"
    ssh_key: str = ""
    remote_port: int = 7755
    open_firewall: bool = True
    rollback: bool = False
    wait_reboot: bool = True
    ack_timeout: int = 120
    two_g: int = 4
    five_g: int = 6


def detect_local_ip():
    """Best-effort LAN IP of this machine."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))  # TEST-NET, no packets sent
        return s.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"
    finally:
        s.close()


def _no_window():
    if os.name == "nt":
        return subprocess.CREATE_NO_WINDOW
    return 0


def _run_dir():
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_STATE_HOME")
    if not base:
        base = os.path.join(os.path.expanduser("~"), ".local", "state")
    path = os.path.join(base, APP_NAME, "runs",
                       time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(path, exist_ok=True)
    return path


class Tunnel:
    """Temporary SSH reverse tunnel plus optional firewall opening."""

    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self.proc = None
        self.firewall_added = False
        self.firewall_rule = None

    def _ssh_base(self):
        args = ["ssh", "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=accept-new",
                "-o", "ConnectTimeout=10"]
        if self.cfg.ssh_key:
            args += ["-i", os.path.expanduser(self.cfg.ssh_key),
                     "-o", "IdentitiesOnly=yes"]
        return args

    def _ssh_run(self, command, timeout=15):
        args = self._ssh_base() + [
            "%s@%s" % (self.cfg.ssh_user, self.cfg.gateway), command]
        p = subprocess.run(args, capture_output=True, text=True,
                           timeout=timeout, creationflags=_no_window())
        return p.returncode, p.stdout.strip(), p.stderr.strip()

    def open_firewall(self):
        if not self.cfg.open_firewall:
            return
        port = self.cfg.remote_port
        # Prefer the LAN bridge so the port is never opened on the WAN.
        for iface in ("br-lan", "br0", "lan"):
            scope = "-i %s" % iface
            check = ("iptables -C INPUT %s -p tcp --dport %d -j ACCEPT"
                     % (scope, port))
            rc, _, _ = self._ssh_run(check)
            if rc == 0:
                self.log("Remote port %d already allowed on %s" % (port, iface))
                return
            add = ("iptables -I INPUT %s -p tcp --dport %d -j ACCEPT"
                   % (scope, port))
            rc, _, _ = self._ssh_run(add)
            if rc == 0:
                self.firewall_added = True
                self.firewall_rule = scope
                self.log("Opened gateway port %d temporarily on %s"
                         % (port, iface))
                return

        # Fallback for non-OpenWrt gateways: any interface. Warn loudly.
        check = "iptables -C INPUT -p tcp --dport %d -j ACCEPT" % port
        rc, _, _ = self._ssh_run(check)
        if rc == 0:
            self.log("Remote port %d already allowed by the gateway firewall"
                     % port)
            return
        add = "iptables -I INPUT -p tcp --dport %d -j ACCEPT" % port
        rc, _, err = self._ssh_run(add)
        if rc == 0:
            self.firewall_added = True
            self.firewall_rule = ""
            self.log("WARNING: opened port %d on all gateway interfaces "
                     "(no LAN bridge detected)" % port)
        else:
            self.log("Could not open gateway port %d: %s"
                     % (port, err or "ssh failed"))

    def start(self):
        self.open_firewall()
        self.log("Starting reverse tunnel %s:%d -> 127.0.0.1:%d"
                 % (self.cfg.gateway, self.cfg.remote_port, self.cfg.acs_port))
        args = self._ssh_base() + [
            "-N",
            "-R", "0.0.0.0:%d:127.0.0.1:%d" % (self.cfg.remote_port,
                                                self.cfg.acs_port),
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "%s@%s" % (self.cfg.ssh_user, self.cfg.gateway),
        ]
        self.proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, creationflags=_no_window())
        time.sleep(1.5)
        if self.proc.poll() is not None:
            err = ""
            try:
                err = (self.proc.stderr.read() or "").strip()
            except Exception:
                pass
            raise OneClickError(
                "SSH tunnel could not start. Check gateway SSH access/key.%s"
                % ((" Details: " + err.splitlines()[-1]) if err else ""))

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.log("Tunnel closed")
        self.proc = None
        if self.firewall_added:
            port = self.cfg.remote_port
            del_rule = ("iptables -D INPUT %s -p tcp --dport %d -j ACCEPT"
                        % ((self.firewall_rule + " ") if self.firewall_rule else "",
                           port))
            rc, _, _ = self._ssh_run(del_rule)
            if rc == 0:
                self.log("Removed temporary gateway firewall rule")
            else:
                self.log("Warning: could not remove gateway firewall rule "
                         "for port %d" % port)
            self.firewall_added = False
            self.firewall_rule = None


class Reporter:
    """Collects ACS events and forwards short lines to the UI/CLI."""

    def __init__(self, log=None, status=None):
        self._log = log or (lambda m: print(m, flush=True))
        self._status = status or (lambda m: None)
        self.lock = threading.Lock()
        self.transfer = threading.Event()
        self.fault = None
        self.fault_desc = ""
        self.serials = []
        self.inform_seen = False
        self.download_seen = False

    def log(self, message):
        self._log(message)

    def status(self, message):
        self._status(message)

    def on_acs_log(self, line):
        if "BODY:" in line:
            return  # full SOAP bodies are written to the log file only
        m = re.search(r"TRANSFER_COMPLETE fault=(-?\d+)(.*)", line)
        if m:
            with self.lock:
                self.fault = int(m.group(1))
                self.fault_desc = m.group(2).strip(" ()")
            self.log("Node reported FaultCode %s (%s)"
                     % (m.group(1), FAULT_TEXT.get(int(m.group(1)), "unknown")))
            self.transfer.set()
            return
        m = re.search(r"\bserial='([^']*)'", line)
        if m and m.group(1) not in self.serials:
            self.serials.append(m.group(1))
            self.inform_seen = True
        if "-> Download " in line:
            self.download_seen = True
        self.log(line)


def _trigger_cr(cfg, timeout=20):
    url = "http://%s:%d/" % (cfg.node_ip, cfg.cr_port)
    manager = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    manager.add_password(None, url, cfg.cr_user, cfg.cr_pass)
    handlers = [
        urllib.request.ProxyHandler({}),  # never route LAN through a proxy
        urllib.request.HTTPDigestAuthHandler(manager),
        urllib.request.HTTPBasicAuthHandler(manager),
    ]
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise OneClickError(
                "Connection Request returned 401: wrong CR username/password "
                "for %s." % cfg.node_ip)
        raise OneClickError("Connection Request failed: HTTP %d" % exc.code)
    except urllib.error.URLError as exc:
        raise OneClickError(
            "Cannot reach the Connection Request endpoint %s: %s"
            % (url, exc.reason))


def _tcp_open(host, port, timeout=2):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_reachable(host, port, timeout, cancel):
    deadline = time.time() + timeout
    while time.time() < deadline and not cancel.is_set():
        if _tcp_open(host, port):
            return True
        time.sleep(2)
    return False


def run_oneclick(cfg, log=None, status=None, cancel=None):
    """Run the whole flow synchronously and return a result dict."""
    log = log or (lambda m: print(m, flush=True))
    status = status or (lambda m: None)
    cancel = cancel or threading.Event()
    reporter = Reporter(log=log, status=status)

    started = time.time()
    workdir = _run_dir()
    tar_name = "rollback.tar" if cfg.rollback else "ax_delta.tar"
    tar_path = os.path.join(workdir, tar_name)
    log_path = os.path.join(workdir, "acs_log.txt")

    two_g_std = ROLLBACK_2G if cfg.rollback else ENABLE_2G
    five_g_std = ROLLBACK_5G if cfg.rollback else ENABLE_5G

    tunnel = None
    try:
        status("Building CFG package...")
        build_cfg_tar.build(tar_path, cfg.two_g, cfg.five_g,
                            two_g_std, five_g_std, verbose=False)
        log("Built %s (%d bytes, %s / %s)"
            % (tar_name, os.path.getsize(tar_path), two_g_std, five_g_std))

        if not cfg.rollback and cfg.two_g + cfg.five_g == 0:
            raise OneClickError("No WLAN instances selected")

        if cfg.mode == "tunnel":
            if not cfg.gateway:
                raise OneClickError("Gateway host is required for tunnel mode")
            tunnel = Tunnel(cfg, log)
            tunnel.start()
            download_host = cfg.gateway
            download_port = cfg.remote_port
        else:
            download_host = cfg.local_ip or detect_local_ip()
            download_port = cfg.acs_port

        download_url = "http://%s:%d/%s" % (download_host, download_port,
                                            tar_name)

        ready = threading.Event()
        acs_args = [
            "--plain",
            "--port", str(cfg.acs_port),
            "--download", download_url,
            "--download-type", DOWNLOAD_TYPE,
            "--serve-dir", workdir,
            "--log", log_path,
        ]
        if cfg.serial.strip():
            acs_args += ["--serial", cfg.serial.strip()]

        fake_acs.LOG_CALLBACK = reporter.on_acs_log
        acs_thread = threading.Thread(
            target=fake_acs.serve, args=(acs_args, ready), daemon=True)
        acs_thread.start()
        if not ready.wait(10):
            raise OneClickError(
                "Could not start the local ACS on port %d (already in use?)"
                % cfg.acs_port)
        log("ACS listening, serving %s" % download_url)

        status("Checking that the package is reachable...")
        try:
            with urllib.request.urlopen(download_url, timeout=10) as resp:
                size = len(resp.read())
            log("Package reachable (%d bytes)" % size)
        except Exception as exc:
            raise OneClickError(
                "The node must be able to download %s, but it is not "
                "reachable from this PC (%s)." % (download_url, exc))

        if cancel.is_set():
            raise OneClickError("Cancelled")

        status("Sending Connection Request...")
        code = _trigger_cr(cfg)
        log("Connection Request accepted (HTTP %d). Waiting for the node..."
            % code)

        deadline = time.time() + max(10, cfg.ack_timeout)
        while time.time() < deadline and not cancel.is_set():
            if reporter.transfer.wait(0.5):
                break
        if cancel.is_set():
            raise OneClickError("Cancelled")
        if not reporter.transfer.is_set():
            if reporter.inform_seen:
                raise OneClickError(
                    "The node connected but did not finish the download. "
                    "Check the log for a timeout or a rejected URL.")
            raise OneClickError(
                "No Inform arrived at the ACS. The node is configured with a "
                "different ACS URL. Point it at %s (or use tunnel mode), then "
                "try again." % download_url)

        fault = reporter.fault if reporter.fault is not None else 0
        if fault != 0:
            raise OneClickError(
                "The node rejected the package: FaultCode %d (%s)."
                % (fault, FAULT_TEXT.get(fault, "unknown")))

        status("Update accepted. Waiting for the node...")
        if cfg.wait_reboot and not cancel.is_set():
            back = _wait_reachable(cfg.node_ip, cfg.cr_port, 180, cancel)
            if back:
                log("Node is reachable again at %s" % cfg.node_ip)
            else:
                log("Node did not answer on port %d within 3 minutes; "
                    "check it manually." % cfg.cr_port)

        elapsed = time.time() - started
        status("Done in %.0f s" % elapsed)
        return {
            "fault": fault,
            "download_url": download_url,
            "log": log_path,
            "workdir": workdir,
            "serial": ", ".join(reporter.serials) or cfg.serial,
            "seconds": round(elapsed, 1),
        }
    finally:
        fake_acs.stop()
        fake_acs.LOG_CALLBACK = None
        if tunnel is not None:
            tunnel.stop()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cli_auto(argv):
    p = argparse.ArgumentParser(
        prog="wifi6_oneclick auto",
        description="One-click: build, serve, trigger and verify")
    p.add_argument("--node", required=True, help="target node IP")
    p.add_argument("--cr-user", required=True, help="Connection Request user")
    p.add_argument("--cr-pass", required=True, help="Connection Request password")
    p.add_argument("--serial", default="", help="only serve this serial number")
    p.add_argument("--mode", choices=("direct", "tunnel"), default="direct")
    p.add_argument("--local-ip", default="", help="PC IP advertised to the node")
    p.add_argument("--port", type=int, default=7754, help="local ACS port")
    p.add_argument("--cr-port", type=int, default=7547)
    p.add_argument("--gateway", default="", help="gateway host for tunnel mode")
    p.add_argument("--ssh-user", default="root")
    p.add_argument("--ssh-key", default="")
    p.add_argument("--remote-port", type=int, default=7755)
    p.add_argument("--no-firewall", action="store_true",
                   help="do not touch gateway iptables")
    p.add_argument("--rollback", action="store_true")
    p.add_argument("--no-wait", action="store_true",
                   help="do not wait for the node to come back")
    p.add_argument("--timeout", type=int, default=120,
                   help="seconds to wait for TransferComplete")
    p.add_argument("--two-g", type=int, default=4)
    p.add_argument("--five-g", type=int, default=6)
    args = p.parse_args(argv)

    cfg = Config(
        node_ip=args.node, cr_user=args.cr_user, cr_pass=args.cr_pass,
        serial=args.serial, mode=args.mode, local_ip=args.local_ip,
        acs_port=args.port, cr_port=args.cr_port, gateway=args.gateway,
        ssh_user=args.ssh_user, ssh_key=args.ssh_key,
        remote_port=args.remote_port, open_firewall=not args.no_firewall,
        rollback=args.rollback, wait_reboot=not args.no_wait,
        ack_timeout=args.timeout, two_g=args.two_g, five_g=args.five_g)

    def log(msg):
        print(msg, flush=True)

    try:
        result = run_oneclick(
            cfg, log=log,
            status=lambda m: print(">> " + m, flush=True))
    except OneClickError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Cancelled", file=sys.stderr)
        return 130
    print("\nSUCCESS: FaultCode 0")
    print("Verification log: %s" % result["log"])
    print("Rescan the node's beacons to confirm HE capabilities.")
    return 0


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

def gui_main(argv=None):
    import tkinter as tk
    from tkinter import messagebox, ttk

    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    root = tk.Tk()
    root.title("Nokia Wi-Fi 6 One-Click — AAP321NK")
    root.minsize(790, 650)

    style = ttk.Style(root)
    try:
        style.theme_use("vista")
    except tk.TclError:
        pass
    style.configure("Go.TButton", font=("Segoe UI", 11, "bold"), padding=8)

    outer = ttk.Frame(root, padding=12)
    outer.pack(fill="both", expand=True)

    # --- node -----------------------------------------------------------
    node = ttk.LabelFrame(outer, text=" Target node ", padding=10)
    node.pack(fill="x")

    node_ip = tk.StringVar(value="192.168.1.3")
    cr_user = tk.StringVar(value="acsuser")
    cr_pass = tk.StringVar()
    serial = tk.StringVar()

    ttk.Label(node, text="Node IP").grid(row=0, column=0, sticky="w", pady=3)
    ttk.Entry(node, textvariable=node_ip, width=18).grid(
        row=0, column=1, sticky="w", padx=(6, 16))
    ttk.Label(node, text="CR user").grid(row=0, column=2, sticky="w")
    ttk.Entry(node, textvariable=cr_user, width=16).grid(
        row=0, column=3, sticky="w", padx=(6, 0))

    ttk.Label(node, text="CR password").grid(row=1, column=0, sticky="w", pady=3)
    ttk.Entry(node, textvariable=cr_pass, width=18, show="*").grid(
        row=1, column=1, sticky="w", padx=(6, 16))
    ttk.Label(node, text="Serial (optional)").grid(row=1, column=2, sticky="w")
    ttk.Entry(node, textvariable=serial, width=16).grid(
        row=1, column=3, sticky="w", padx=(6, 0))

    # --- network --------------------------------------------------------
    net = ttk.LabelFrame(outer, text=" How the node reaches this PC ",
                         padding=10)
    net.pack(fill="x", pady=(10, 0))

    mode = tk.StringVar(value="direct")
    local_ip = tk.StringVar(
        value=os.environ.get("WIFI6_LOCAL_IP") or detect_local_ip())
    acs_port = tk.StringVar(value="7754")
    gateway = tk.StringVar(value="192.168.1.1")
    ssh_user = tk.StringVar(value="root")
    ssh_key = tk.StringVar()
    remote_port = tk.StringVar(value="7755")
    open_fw = tk.BooleanVar(value=True)

    ttk.Radiobutton(net, text="Direct (PC reachable by the node)",
                    variable=mode, value="direct").grid(
        row=0, column=0, columnspan=4, sticky="w")
    ttk.Label(net, text="PC IP").grid(row=1, column=0, sticky="w", pady=3)
    ttk.Entry(net, textvariable=local_ip, width=18).grid(
        row=1, column=1, sticky="w", padx=(6, 16))
    ttk.Label(net, text="ACS port").grid(row=1, column=2, sticky="w")
    ttk.Entry(net, textvariable=acs_port, width=8).grid(
        row=1, column=3, sticky="w", padx=(6, 0))

    ttk.Radiobutton(net, text="Via gateway SSH reverse tunnel",
                    variable=mode, value="tunnel").grid(
        row=2, column=0, columnspan=4, sticky="w", pady=(8, 0))
    ttk.Label(net, text="Gateway").grid(row=3, column=0, sticky="w", pady=3)
    ttk.Entry(net, textvariable=gateway, width=18).grid(
        row=3, column=1, sticky="w", padx=(6, 16))
    ttk.Label(net, text="Remote port").grid(row=3, column=2, sticky="w")
    ttk.Entry(net, textvariable=remote_port, width=8).grid(
        row=3, column=3, sticky="w", padx=(6, 0))

    ttk.Label(net, text="SSH user").grid(row=4, column=0, sticky="w", pady=3)
    ttk.Entry(net, textvariable=ssh_user, width=18).grid(
        row=4, column=1, sticky="w", padx=(6, 16))
    ttk.Label(net, text="SSH key (optional)").grid(
        row=4, column=2, sticky="w")
    ttk.Entry(net, textvariable=ssh_key, width=24).grid(
        row=4, column=3, sticky="w", padx=(6, 0))

    ttk.Checkbutton(net, text="Open remote port on the gateway temporarily "
                              "(iptables)", variable=open_fw).grid(
        row=5, column=0, columnspan=4, sticky="w", pady=(4, 0))

    def sync_mode(*_):
        tunnel = mode.get() == "tunnel"
        state = "normal" if tunnel else "disabled"
        gateway_entry = net.grid_slaves(row=3, column=1)[0]
        remote_entry = net.grid_slaves(row=3, column=3)[0]
        ssh_user_entry = net.grid_slaves(row=4, column=1)[0]
        ssh_key_entry = net.grid_slaves(row=4, column=3)[0]
        fw_check = net.grid_slaves(row=5, column=0)[0]
        for w in (gateway_entry, remote_entry, ssh_user_entry,
                  ssh_key_entry, fw_check):
            w.configure(state=state)
        direct_state = "disabled" if tunnel else "normal"
        net.grid_slaves(row=1, column=1)[0].configure(state=direct_state)
        net.grid_slaves(row=1, column=3)[0].configure(state=direct_state)

    mode.trace_add("write", sync_mode)

    # --- options + buttons ---------------------------------------------
    opts = ttk.Frame(outer)
    opts.pack(fill="x", pady=(10, 0))
    wait_reboot = tk.BooleanVar(value=True)
    ttk.Checkbutton(opts, text="Wait for the node to come back",
                    variable=wait_reboot).pack(side="left")

    actions = ttk.Frame(outer)
    actions.pack(fill="x", pady=(10, 0))

    go_btn = ttk.Button(actions, text="Enable Wi-Fi 6", style="Go.TButton")
    go_btn.pack(side="left")
    rb_btn = ttk.Button(actions, text="Rollback")
    rb_btn.pack(side="left", padx=(8, 0))
    stop_btn = ttk.Button(actions, text="Stop", state="disabled")
    stop_btn.pack(side="left", padx=(8, 0))

    busy = {"value": False}
    cancel = threading.Event()

    status_var = tk.StringVar(value="Ready")
    ttk.Label(actions, textvariable=status_var).pack(side="left", padx=(16, 0))
    progress = ttk.Progressbar(actions, mode="indeterminate", length=150)
    progress.pack(side="right")

    # --- log ------------------------------------------------------------
    logframe = ttk.LabelFrame(outer, text=" Activity log ", padding=6)
    logframe.pack(fill="both", expand=True, pady=(10, 0))
    log_text = tk.Text(logframe, height=16, wrap="none",
                       font=("Consolas", 9))
    ys = ttk.Scrollbar(logframe, orient="vertical", command=log_text.yview)
    xs = ttk.Scrollbar(logframe, orient="horizontal", command=log_text.xview)
    log_text.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
    log_text.grid(row=0, column=0, sticky="nsew")
    ys.grid(row=0, column=1, sticky="ns")
    xs.grid(row=1, column=0, sticky="ew")
    logframe.rowconfigure(0, weight=1)
    logframe.columnconfigure(0, weight=1)

    ttk.Label(
        outer,
        text="The node must already use this tool's URL as its ACS "
             "(or use tunnel mode). Logs are kept under "
             "%LOCALAPPDATA%\\wifi6-oneclick\\runs.",
        foreground="#555").pack(fill="x", pady=(6, 0))

    ui_queue = queue.Queue()

    def ui_log(message):
        ui_queue.put(("log", message))

    def ui_status(message):
        ui_queue.put(("status", message))

    def poll_queue():
        try:
            while True:
                kind, value = ui_queue.get_nowait()
                if kind == "log":
                    log_text.insert("end", value + "\n")
                    log_text.see("end")
                elif kind == "status":
                    status_var.set(value)
                elif kind == "done":
                    finish(True, value)
                elif kind == "error":
                    finish(False, value)
        except queue.Empty:
            pass
        root.after(120, poll_queue)

    def set_busy(value):
        busy["value"] = value
        state = "disabled" if value else "normal"
        go_btn.configure(state=state)
        rb_btn.configure(state=state)
        stop_btn.configure(state="normal" if value else "disabled")
        if value:
            progress.start(12)
        else:
            progress.stop()

    def finish(ok, result):
        set_busy(False)
        if ok:
            status_var.set("Success — FaultCode 0")
            messagebox.showinfo(
                "Wi-Fi 6 enabled",
                "The node accepted the package (FaultCode 0).\n\n"
                "Log: %s\n\n"
                "Rescan its beacons for HE capabilities to confirm."
                % result.get("log", ""))
        else:
            status_var.set("Failed")
            messagebox.showerror("One-click failed", str(result))

    def start(rollback_run):
        if busy["value"]:
            return
        try:
            port = int(acs_port.get())
            remote = int(remote_port.get() or 7755)
        except ValueError:
            messagebox.showerror("Invalid port", "Ports must be numbers")
            return
        if not node_ip.get().strip():
            messagebox.showerror("Missing value", "Node IP is required")
            return
        if not cr_user.get().strip():
            messagebox.showerror("Missing value", "CR user is required")
            return
        if not cr_pass.get():
            messagebox.showerror("Missing value", "CR password is required")
            return
        if mode.get() == "tunnel" and not gateway.get().strip():
            messagebox.showerror("Missing value", "Gateway host is required")
            return

        cfg = Config(
            node_ip=node_ip.get().strip(),
            cr_user=cr_user.get().strip(),
            cr_pass=cr_pass.get(),
            serial=serial.get().strip(),
            mode=mode.get(),
            local_ip=local_ip.get().strip(),
            acs_port=port,
            gateway=gateway.get().strip(),
            ssh_user=ssh_user.get().strip() or "root",
            ssh_key=ssh_key.get().strip(),
            remote_port=remote,
            open_firewall=bool(open_fw.get()),
            rollback=rollback_run,
            wait_reboot=bool(wait_reboot.get()),
        )

        log_text.delete("1.0", "end")
        cancel.clear()
        set_busy(True)
        status_var.set("Starting...")

        def worker():
            try:
                result = run_oneclick(cfg, log=ui_log, status=ui_status,
                                      cancel=cancel)
                ui_queue.put(("done", result))
            except OneClickError as exc:
                ui_queue.put(("error", str(exc)))
            except Exception as exc:  # keep the UI alive
                ui_queue.put(("error", "%s: %s" % (type(exc).__name__, exc)))

        threading.Thread(target=worker, daemon=True).start()

    def stop_run():
        cancel.set()
        fake_acs.stop()
        status_var.set("Stopping...")

    go_btn.configure(command=lambda: start(False))
    rb_btn.configure(command=lambda: start(True))
    stop_btn.configure(command=stop_run)

    def on_close():
        if busy["value"]:
            if not messagebox.askyesno(
                    "Run in progress", "Stop the current run and quit?"):
                return
            cancel.set()
            fake_acs.stop()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)

    if argv and "--self-test" in argv:
        root.update_idletasks()
        root.update()
        root.after(300, root.destroy)
        root.mainloop()
        return 0

    sync_mode()
    poll_queue()
    root.mainloop()
    return 0


def main(argv=None):
    # PyInstaller --windowed builds have no stdout/stderr; keep print() safe.
    class _Null:
        def write(self, *args):
            pass

        def flush(self):
            pass

    if sys.stdout is None:
        sys.stdout = _Null()
    if sys.stderr is None:
        sys.stderr = _Null()

    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "auto":
        return cli_auto(argv[1:])
    if argv and argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    return gui_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
