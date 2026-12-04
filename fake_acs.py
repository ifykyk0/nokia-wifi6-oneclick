#!/usr/bin/env python3
"""Minimal fake TR-069 ACS for lab use.

This tool impersonates an ACS so a CPE will connect and receive a
Download RPC. It was written for the Nokia Wi-Fi 6 enable guide, but the
SOAP flow is generic.

Supported flow:
  Inform                -> InformResponse
  empty POST            -> Download / Upload / GetParameterNames /
                           GetParameterValues / SetParameterValues / 204
  *Response POST        -> next step or 204

Examples
--------
Serve a vendor config file to one specific serial number:

  python fake_acs.py --plain --port 7754 --serial ANKAPBA000000001 \
      --download http://192.168.1.50:7754/ax_delta.tar \
      --download-type "3 Vendor Configuration File" --serve-dir .

Walk the data model:

  python fake_acs.py --plain --walk

Set parameters (if the CPE allows it):

  python fake_acs.py --plain --set \
      InternetGatewayDevice.DeviceInfo.ProvisioningCode TEST xsd:string

The CPE must already point its ACS URL at this host and expose its
Connection Request endpoint (normally TCP 7547).
"""

import collections
import os
import re
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.getcwd()
LOG = os.path.join(BASE, "acs_log.txt")

SET_PARAMS = []       # list of (name, value, type)
GPN_PATH = None
GPN_LEVEL = 1
GPV_NAMES = []
PHASE = "idle"
LOCK = threading.Lock()
SERIAL_FILTER = None
UPLOAD_URL = None
UPLOAD_TYPE = "1 Vendor Configuration File"
UPLOAD_PATH = os.path.join(BASE, "uploaded_cfg.bin")
SKIP_DEVICE = False
DOWNLOAD_URL = None
DOWNLOAD_TYPE = "3 Vendor Configuration File"
SERVE_DIR = BASE
WALK = False
WALK_QUEUE = collections.deque()
WALK_SEEN = set()
WALK_DONE = False
WALK_ALL = []         # (name, writable)
WALK_MAX = 4000
LOG_PATH = LOG

# Embedded mode (used by the one-click GUI): the server object and a
# callback so the app can show live progress without tailing a log file.
_HTTPD = None
LOG_CALLBACK = None

ENV = ('<soap-env:Envelope xmlns:soap-env="http://schemas.xmlsoap.org/soap/envelope/" '
       'xmlns:soap-enc="http://schemas.xmlsoap.org/soap/encoding/" '
       'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
       'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
       'xmlns:cwmp="urn:dslforum-org:cwmp-1-0">')


def envelope(body, rid=1):
    return (ENV + '<soap-env:Header><cwmp:ID soap-env:mustUnderstand="1">%d</cwmp:ID>'
            '</soap-env:Header><soap-env:Body>%s</soap-env:Body></soap-env:Envelope>'
            % (rid, body))


INFORM_RESP = envelope(
    '<cwmp:InformResponse><cwmp:MaxEnvelopes>1</cwmp:MaxEnvelopes></cwmp:InformResponse>')


def gpn_xml(path, level=1):
    return envelope(
        '<cwmp:GetParameterNames><ParameterPath>%s</ParameterPath>'
        '<NextLevel>%d</NextLevel></cwmp:GetParameterNames>' % (path, level))


def gpv_xml(names):
    items = "".join("<string>%s</string>" % n for n in names)
    return envelope(
        '<cwmp:GetParameterValues><ParameterNames soap-enc:arrayType="xsd:string[%d]">'
        '%s</ParameterNames></cwmp:GetParameterValues>' % (len(names), items))


def spv_xml(params):
    items = "".join(
        '<ParameterValueStruct><Name>%s</Name><Value xsi:type="%s">%s</Value>'
        '</ParameterValueStruct>' % (n, t, v)
        for (n, v, t) in params)
    return envelope(
        '<cwmp:SetParameterValues><ParameterList '
        'soap-enc:arrayType="cwmp:ParameterValueStruct[%d]">%s</ParameterList>'
        '<ParameterKey></ParameterKey></cwmp:SetParameterValues>'
        % (len(params), items), rid=2)


def upload_xml(url, ftype):
    return envelope(
        '<cwmp:Upload><CommandKey>cfg</CommandKey><FileType>%s</FileType>'
        '<URL>%s</URL><Username></Username><Password></Password>'
        '<FileSize>0</FileSize><TargetFileName></TargetFileName>'
        '<DelaySeconds>0</DelaySeconds><SuccessURL></SuccessURL>'
        '<FailureURL></FailureURL></cwmp:Upload>' % (ftype, url), rid=2)


def download_xml(url, ftype):
    return envelope(
        '<cwmp:Download><CommandKey>dcfg</CommandKey><FileType>%s</FileType>'
        '<URL>%s</URL><Username></Username><Password></Password>'
        '<FileSize>0</FileSize><TargetFileName></TargetFileName>'
        '<DelaySeconds>0</DelaySeconds><SuccessURL></SuccessURL>'
        '<FailureURL></FailureURL></cwmp:Download>' % (ftype, url), rid=2)


def serial_of(txt):
    a = txt.find("<SerialNumber>")
    if a < 0:
        return None
    a += len("<SerialNumber>")
    b = txt.find("</SerialNumber>", a)
    return txt[a:b] if b >= 0 else None


def gpn_children(txt):
    """Parse (name, writable) pairs out of a GetParameterNamesResponse."""
    out = []
    for m in re.finditer(
            r'<Name>(.*?)</Name>\s*<Writable>\s*(\d+)\s*</Writable>', txt, re.S):
        out.append((m.group(1).strip(), m.group(2).strip()))
    return out


def log(msg):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    cb = LOG_CALLBACK
    if cb is not None:
        try:
            cb(line)
        except Exception:
            pass
    else:
        print(line, flush=True)
    with LOCK:
        try:
            with open(LOG_PATH, "a", encoding="utf-8", errors="replace") as f:
                f.write(line + "\n")
        except OSError:
            pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _read(self):
        if (self.headers.get('Transfer-Encoding') or '').lower() == 'chunked':
            data = b""
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                try:
                    n = int(line.split(b";")[0], 16)
                except ValueError:
                    break
                if n == 0:
                    self.rfile.readline()
                    break
                data += self.rfile.read(n)
                self.rfile.read(2)
            return data
        n = int(self.headers.get('Content-Length') or 0)
        return self.rfile.read(n) if n else b""

    def _reply(self, code, body=b"", ctype="text/xml; charset=utf-8"):
        self.send_response(code)
        if body:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        log("GET %s from %s hdrs=%s" % (self.path, self.client_address,
                                        dict(self.headers)))
        name = self.path.split("?")[0].lstrip("/")
        fp = os.path.join(SERVE_DIR, name) if name else ""
        if name and os.path.isfile(fp):
            with open(fp, "rb") as f:
                data = f.read()
            log("  serving file %s (%d bytes)" % (fp, len(data)))
            self._reply(200, data, "application/octet-stream")
            return
        self._reply(200, b"ok", "text/plain")

    def do_PUT(self):
        global SKIP_DEVICE
        body = self._read()
        log("PUT %s from %s len=%d" % (self.path, self.client_address, len(body)))
        try:
            with open(UPLOAD_PATH, "wb") as f:
                f.write(body)
            log("  saved upload -> %s (%d bytes)" % (UPLOAD_PATH, len(body)))
        except OSError as exc:
            log("  upload save failed: %r" % (exc,))
        self._reply(200, b"ok", "text/plain")

    def do_POST(self):
        global PHASE, SKIP_DEVICE
        body = self._read()
        txt = body.decode("utf-8", "replace")
        log("POST %s from %s len=%d" % (self.path, self.client_address, len(body)))
        log("  BODY: " + txt[:60000])

        if self.path.startswith("/upload") and "<soap" not in txt:
            try:
                with open(UPLOAD_PATH, "wb") as f:
                    f.write(body)
                log("  saved POST upload -> %s (%d bytes)" % (UPLOAD_PATH, len(body)))
            except OSError as exc:
                log("  upload save failed: %r" % (exc,))
            self._reply(200, b"ok", "text/plain")
            return

        if "Inform" in txt:
            sn = serial_of(txt)
            SKIP_DEVICE = bool(SERIAL_FILTER and sn and sn != SERIAL_FILTER)
            log("  serial=%r %s" % (sn, "(skip)" if SKIP_DEVICE else ""))
            log("  -> InformResponse")
            self._reply(200, INFORM_RESP.encode())
            PHASE = "inform"

        elif "TransferComplete" in txt:
            m = re.search(r"<FaultCode>\s*(-?\d+)\s*</FaultCode>", txt)
            fault = int(m.group(1)) if m else 0
            desc = ""
            md = re.search(r"<FaultString>(.*?)</FaultString>", txt, re.S)
            if md:
                desc = " (%s)" % md.group(1).strip()
            log("TRANSFER_COMPLETE fault=%d%s" % (fault, desc))
            log("  -> 204 after TransferComplete")
            self._reply(204)

        elif "GetParameterNamesResponse" in txt:
            if WALK:
                pairs = gpn_children(txt)
                for name, writable in pairs:
                    WALK_ALL.append((name, writable))
                    log("  WALK %s writable=%s" % (name, writable))
                for name, _ in pairs:
                    if (name.endswith(".") and name not in WALK_SEEN
                            and len(WALK_SEEN) < WALK_MAX):
                        WALK_SEEN.add(name)
                        WALK_QUEUE.append(name)
                if WALK_QUEUE:
                    nxt = WALK_QUEUE.popleft()
                    log("  -> GPN %s (walk, %d queued)" % (nxt, len(WALK_QUEUE)))
                    self._reply(200, gpn_xml(nxt, 1).encode())
                    PHASE = "gpn"
                else:
                    log("  -> WALK COMPLETE, %d nodes" % len(WALK_ALL))
                    with open(os.path.join(BASE, "walk.txt"), "w",
                              encoding="utf-8") as f:
                        for name, writable in WALK_ALL:
                            f.write("%s\t%s\n" % (writable, name))
                    self._reply(204)
                    PHASE = "done"
            elif SET_PARAMS:
                log("  -> SetParameterValues %r" % (SET_PARAMS,))
                self._reply(200, spv_xml(SET_PARAMS).encode())
                PHASE = "spv"
            else:
                log("  -> 204 (after get)")
                self._reply(204)
                PHASE = "done"

        elif "GetParameterValuesResponse" in txt:
            if SET_PARAMS:
                log("  -> SetParameterValues %r" % (SET_PARAMS,))
                self._reply(200, spv_xml(SET_PARAMS).encode())
                PHASE = "spv"
            else:
                log("  -> 204 (after get)")
                self._reply(204)
                PHASE = "done"

        elif "SetParameterValuesResponse" in txt:
            log("  -> 204 after SPV response")
            self._reply(204)
            PHASE = "done"

        elif "UploadResponse" in txt:
            log("  -> 204 after UploadResponse")
            self._reply(204)
            PHASE = "uploading"

        elif "DownloadResponse" in txt:
            log("  -> 204 after DownloadResponse")
            self._reply(204)
            PHASE = "downloading"

        elif txt.strip() == "" or "<soap" not in txt:
            if SKIP_DEVICE:
                log("  -> 204 (skip filtered device)")
                self._reply(204)
                PHASE = "done"
            elif PHASE == "inform":
                if DOWNLOAD_URL:
                    log("  -> Download %s (%s)" % (DOWNLOAD_URL, DOWNLOAD_TYPE))
                    self._reply(200, download_xml(DOWNLOAD_URL, DOWNLOAD_TYPE).encode())
                    PHASE = "download"
                elif UPLOAD_URL:
                    log("  -> Upload %s (%s)" % (UPLOAD_URL, UPLOAD_TYPE))
                    self._reply(200, upload_xml(UPLOAD_URL, UPLOAD_TYPE).encode())
                    PHASE = "upload"
                elif GPN_PATH:
                    log("  -> GetParameterNames %s (nextlevel=%d)"
                        % (GPN_PATH, GPN_LEVEL))
                    self._reply(200, gpn_xml(GPN_PATH, GPN_LEVEL).encode())
                    PHASE = "gpn"
                elif GPV_NAMES:
                    log("  -> GetParameterValues %r" % (GPV_NAMES,))
                    self._reply(200, gpv_xml(GPV_NAMES).encode())
                    PHASE = "gpv"
                elif SET_PARAMS:
                    log("  -> SetParameterValues %r" % (SET_PARAMS,))
                    self._reply(200, spv_xml(SET_PARAMS).encode())
                    PHASE = "spv"
                else:
                    log("  -> 204 end session")
                    self._reply(204)
                    PHASE = "done"
            else:
                log("  -> 204 end")
                self._reply(204)
                PHASE = "done"
        else:
            log("  -> 204 (default)")
            self._reply(204)


class Srv(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def get_request(self):
        try:
            return super().get_request()
        except Exception as exc:  # keep the server alive on TLS hiccups
            log("TLS/accept error: %r" % (exc,))
            raise


def arg(argv, name, default=None):
    return argv[argv.index(name) + 1] if name in argv else default


def reset_state():
    """Clear all per-session state so the server can be restarted in-process."""
    global PHASE, SKIP_DEVICE, WALK, WALK_DONE
    global GPN_PATH, GPN_LEVEL, GPV_NAMES, SERIAL_FILTER
    global UPLOAD_URL, UPLOAD_TYPE, UPLOAD_PATH
    global DOWNLOAD_URL, DOWNLOAD_TYPE, SERVE_DIR, LOG_PATH
    global WALK_QUEUE, WALK_SEEN, WALK_ALL, SET_PARAMS

    PHASE = "idle"
    SKIP_DEVICE = False
    WALK = False
    WALK_DONE = False
    GPN_PATH = None
    GPN_LEVEL = 1
    GPV_NAMES = []
    SERIAL_FILTER = None
    UPLOAD_URL = None
    UPLOAD_TYPE = "1 Vendor Configuration File"
    UPLOAD_PATH = os.path.join(BASE, "uploaded_cfg.bin")
    DOWNLOAD_URL = None
    DOWNLOAD_TYPE = "3 Vendor Configuration File"
    SERVE_DIR = BASE
    LOG_PATH = LOG
    WALK_QUEUE = collections.deque()
    WALK_SEEN = set()
    WALK_ALL = []
    SET_PARAMS = []


def serve(argv=None, ready_event=None):
    """Run the ACS. Blocks until stop() is called from another thread."""
    global _HTTPD, GPN_PATH, GPN_LEVEL, GPV_NAMES, SERIAL_FILTER
    global UPLOAD_URL, UPLOAD_TYPE, UPLOAD_PATH
    global DOWNLOAD_URL, DOWNLOAD_TYPE, SERVE_DIR, WALK, LOG_PATH

    argv = list(sys.argv[1:] if argv is None else argv)
    reset_state()

    port = int(arg(argv, "--port", "7754"))
    cert = arg(argv, "--cert", os.path.join(BASE, "cert.pem"))
    key = arg(argv, "--key")
    plain = "--plain" in argv
    WALK = "--walk" in argv
    GPN_PATH = arg(argv, "--gpn")
    GPN_LEVEL = int(arg(argv, "--nextlevel", "1"))
    SERIAL_FILTER = arg(argv, "--serial")
    UPLOAD_URL = arg(argv, "--upload")
    UPLOAD_TYPE = arg(argv, "--upload-type", UPLOAD_TYPE)
    UPLOAD_PATH = arg(argv, "--upload-path", UPLOAD_PATH)
    DOWNLOAD_URL = arg(argv, "--download")
    DOWNLOAD_TYPE = arg(argv, "--download-type", DOWNLOAD_TYPE)
    SERVE_DIR = arg(argv, "--serve-dir", SERVE_DIR)
    LOG_PATH = arg(argv, "--log", LOG_PATH)

    gpv = arg(argv, "--gpv")
    if gpv:
        GPV_NAMES = [x for x in gpv.split(",") if x]

    if "--set" in argv:
        rest = argv[argv.index("--set") + 1:]
        for i in range(0, len(rest), 3):
            SET_PARAMS.append((rest[i], rest[i + 1],
                               rest[i + 2] if i + 2 < len(rest) else "xsd:string"))

    httpd = Srv(("0.0.0.0", port), Handler)
    if not plain:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        if key:
            ctx.load_cert_chain(cert, key)
        else:
            ctx.load_cert_chain(cert)
        ctx.verify_mode = ssl.CERT_NONE
        try:
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        except Exception:
            pass
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)

    _HTTPD = httpd
    log("FAKE ACS listening on 0.0.0.0:%d plain=%s gpn=%r gpv=%r set=%r"
        % (port, plain, GPN_PATH, GPV_NAMES, SET_PARAMS))
    if ready_event is not None:
        ready_event.set()
    try:
        httpd.serve_forever(poll_interval=0.2)
    finally:
        try:
            httpd.server_close()
        except Exception:
            pass
        if _HTTPD is httpd:
            _HTTPD = None


def stop():
    """Stop a server started with serve(); safe to call from any thread."""
    httpd = _HTTPD
    if httpd is None:
        return
    try:
        httpd.shutdown()
    except Exception:
        pass
    try:
        httpd.server_close()
    except Exception:
        pass
    log("FAKE ACS stopped")


def main(argv=None):
    serve(argv)


if __name__ == "__main__":
    main()
