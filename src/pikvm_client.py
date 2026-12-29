"""
Shared core client for PiKVM Pico W displays (MicroPython >= 1.25).

Provides:
- WiFi connection with automatic reconnect
- NTP clock synchronization (required for TLS certificate validity checks)
- Verified HTTPS client (ssl.SSLContext + DER CA bundle, zero socket leaks)
- PiKVM /api/switch polling and port/LED control (auto-detects port count)
- Optional remote config JSON pull with local flash cache
- Optional SHA-256 verified pull-based OTA with atomic staging and rollback
- Optional Uptime Kuma (or generic HTTPS) push heartbeat
"""

import errno
import gc
import hashlib
import json
import machine
import network
import ntptime
import os
import select
import socket
import ssl
import time
import ubinascii

PENDING_FILE = ".ota_pending"
TARGET_FILE = ".ota_target"
FAILED_FILE = ".ota_failed"
REMOTE_CONFIG_CACHE = "remote_config.json"
OTA_ALLOWED_FILES = ("main.py", "pikvm_client.py", "boot.py")
DEFAULT_NTP_SERVERS = ("time.cloudflare.com", "time.google.com", "pool.ntp.org")
NTP_INTERVAL_MS = 43200000
NTP_RETRY_MS = 600000
CONNECT_TIMEOUT_MS = 5000
RESPONSE_TIMEOUT_MS = 8000
MAX_HEADER_BYTES = 8192
WIFI_BACKOFF_MIN_MS = 2000
WIFI_BACKOFF_MAX_MS = 30000
WIFI_RECONNECT_AFTER_FAILURES = 10
WIFI_FORCE_RECONNECT_MIN_MS = 30000
WIFI_FORCE_RECONNECT_MAX_MS = 300000
OTA_MAX_ATTEMPTS = 3


def _exists(path):
    try:
        os.stat(path)
        return True
    except OSError:
        return False


def _write(path, text):
    with open(path, "w") as f:
        f.write(text)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _feed(wdt_cb):
    if wdt_cb is not None:
        wdt_cb()


def _wait(sock, event):
    poller = select.poll()
    poller.register(sock, event)
    return poller.poll(250)


def _parse_url(url):
    """Parse http(s)://host[:port]/path into (scheme, host, port, path)."""
    if url.startswith("https://"):
        scheme = "https"
        rest = url[8:]
        default_port = 443
    elif url.startswith("http://"):
        scheme = "http"
        rest = url[7:]
        default_port = 80
    else:
        raise ValueError("Unsupported URL scheme: " + url)

    slash = rest.find("/")
    if slash == -1:
        hostport = rest
        path = "/"
    else:
        hostport = rest[:slash]
        path = rest[slash:]

    colon = hostport.find(":")
    if colon != -1:
        host = hostport[:colon]
        port = int(hostport[colon + 1:])
    else:
        host = hostport
        port = default_port

    return scheme, host, port, path


def _url_encode_value(value):
    """Minimal percent-encoder for query parameter values."""
    safe = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~"
    out = []
    for ch in str(value):
        if ch in safe:
            out.append(ch)
        else:
            for b in ch.encode("utf-8"):
                out.append("%%%02X" % b)
    return "".join(out)


def _load_ssl_context(verify, ca_file):
    """Build an SSLContext. Fail closed if verify=True and CA file is missing."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if verify:
        if not ca_file or not _exists(ca_file):
            raise OSError("TLS verification enabled but CA file missing: " + str(ca_file))
        with open(ca_file, "rb") as f:
            ca_der = f.read()
        if not ca_der:
            raise OSError("TLS verification enabled but CA file is empty: " + str(ca_file))
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cadata=ca_der)
    else:
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _status_code(header_block):
    line_end = header_block.find(b"\r\n")
    line = header_block if line_end < 0 else header_block[:line_end]
    parts = line.decode("utf-8", "ignore").split(" ")
    if len(parts) < 2:
        return 0
    return int(parts[1])


def _content_length(header_block):
    """Return Content-Length as a non-negative int, or None if absent."""
    found = None
    for raw_line in header_block.split(b"\r\n")[1:]:
        colon = raw_line.find(b":")
        if colon == -1:
            continue
        if raw_line[:colon].strip().lower() != b"content-length":
            continue
        raw_val = raw_line[colon + 1:].strip()
        if not raw_val:
            raise ValueError("Invalid Content-Length")
        for b in raw_val:
            if b < 48 or b > 57:
                raise ValueError("Invalid Content-Length")
        value = int(raw_val)
        if found is not None and found != value:
            raise ValueError("Conflicting Content-Length")
        found = value
    return found


class PiKVMClient:
    """Manages WiFi, NTP, verified TLS, PiKVM API, remote config, OTA, and heartbeats."""

    def __init__(self, config, version, wdt_cb=None):
        self.config = config
        self.version = version
        self.wdt_cb = wdt_cb
        try:
            self.wlan = network.WLAN(network.STA_IF)
        except OSError as e:
            print("[WIFI] Init error:", e)
            self.wlan = None
        self.next_ntp_ms = None
        self._wifi_retry_at_ms = None
        self._wifi_backoff_ms = 0
        self._poll_failures = 0
        self._force_reconnect_at_ms = None
        self._force_reconnect_backoff_ms = 0
        self.total_ports = getattr(config, "TOTAL_PORTS", 8)
        self.server_ips = self._normalize_server_ips(getattr(config, "SERVER_IPS", {}))
        self.poll_interval_ms = getattr(config, "POLL_INTERVAL_MS", 2000)
        self._load_cached_remote_config()

    @staticmethod
    def _normalize_server_ips(raw):
        out = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                try:
                    out[int(k)] = str(v)
                except (ValueError, TypeError):
                    pass
        return out

    def _load_cached_remote_config(self):
        if not getattr(self.config, "REMOTE_CONFIG_URL", None) or not _exists(REMOTE_CONFIG_CACHE):
            return
        try:
            with open(REMOTE_CONFIG_CACHE, "r") as f:
                data = json.load(f)
            self._apply_remote_config(data)
            print("[CFG] Loaded cached remote config")
        except Exception as e:
            print("[CFG] Cache load error:", e)

    def _apply_remote_config(self, data):
        if not isinstance(data, dict):
            return
        if "server_ips" in data and isinstance(data["server_ips"], dict):
            self.server_ips = self._normalize_server_ips(data["server_ips"])
        if "poll_interval_ms" in data:
            try:
                val = int(data["poll_interval_ms"])
                if 500 <= val <= 60000:
                    self.poll_interval_ms = val
            except (ValueError, TypeError):
                pass

    # --- WiFi & NTP ---

    def wifi_connected(self):
        """Return True if WiFi is associated, catching transient radio OSError."""
        if self.wlan is None:
            return False
        try:
            return bool(self.wlan.isconnected())
        except OSError as e:
            print("[WIFI] Status error:", e)
            return False

    def _schedule_wifi_backoff(self):
        if self._wifi_backoff_ms <= 0:
            self._wifi_backoff_ms = WIFI_BACKOFF_MIN_MS
        else:
            self._wifi_backoff_ms = min(self._wifi_backoff_ms * 2, WIFI_BACKOFF_MAX_MS)
        self._wifi_retry_at_ms = time.ticks_add(time.ticks_ms(), self._wifi_backoff_ms)

    def ensure_wifi(self, max_attempts=20, force=False, reconnect=False):
        """Ensure WiFi is connected, reconnecting with bounded backoff if dropped."""
        if not reconnect and self.wifi_connected():
            self._wifi_retry_at_ms = None
            self._wifi_backoff_ms = 0
            return True

        if not force and self._wifi_retry_at_ms is not None:
            if time.ticks_diff(self._wifi_retry_at_ms, time.ticks_ms()) > 0:
                return False

        try:
            if self.wlan is None:
                self.wlan = network.WLAN(network.STA_IF)

            hostname = getattr(self.config, "HOSTNAME", None)
            if hostname:
                try:
                    network.hostname(hostname)
                except (ValueError, OSError):
                    pass

            self.wlan.active(True)
            try:
                self.wlan.disconnect()
            except Exception:
                pass
            static_ip = getattr(self.config, "STATIC_IP", None)
            gateway = getattr(self.config, "GATEWAY", None)
            dns = getattr(self.config, "DNS", gateway)
            if static_ip and gateway and dns:
                # Set before connecting: isconnected() stays False until the board has an address.
                self.wlan.ifconfig((static_ip, getattr(self.config, "SUBNET", "255.255.255.0"), gateway, dns))
            self.wlan.connect(self.config.WIFI_SSID, self.config.WIFI_PASSWORD)

            for _ in range(max_attempts):
                _feed(self.wdt_cb)
                if self.wlan.isconnected():
                    self._wifi_retry_at_ms = None
                    self._wifi_backoff_ms = 0
                    print("[WIFI] Connected:", self.wlan.ifconfig())
                    return True
                time.sleep_ms(500)
        except OSError as e:
            print("[WIFI] Error:", e)
            self._schedule_wifi_backoff()
            return False

        print("[WIFI] Connection failed")
        self._schedule_wifi_backoff()
        return False

    def sync_ntp(self, force=False):
        """Sync RTC via NTP so TLS certificate validity dates verify accurately."""
        now = time.ticks_ms()
        if not force and self.next_ntp_ms is not None and time.ticks_diff(self.next_ntp_ms, now) > 0:
            return time.gmtime()[0] >= 2025

        servers = getattr(self.config, "NTP_SERVERS", DEFAULT_NTP_SERVERS)
        for host in servers:
            _feed(self.wdt_cb)
            try:
                ntptime.host = host
                ntptime.timeout = 4
                ntptime.settime()
                if time.gmtime()[0] >= 2025:
                    self.next_ntp_ms = time.ticks_add(time.ticks_ms(), NTP_INTERVAL_MS)
                    print("[NTP] Synced via", host, time.gmtime()[:6])
                    return True
            except Exception as e:
                print("[NTP] Failed", host, ":", e)
        self.next_ntp_ms = time.ticks_add(time.ticks_ms(), NTP_RETRY_MS)
        return time.gmtime()[0] >= 2025

    # --- Low-level HTTPS ---

    def _connect(self, sock, addr):
        """Connect within CONNECT_TIMEOUT_MS. A blocking connect to a silent host outlasts the watchdog."""
        sock.setblocking(False)
        try:
            sock.connect(addr)
        except OSError as e:
            if e.errno != errno.EINPROGRESS:
                raise
            start = time.ticks_ms()
            events = None
            while not events:
                if time.ticks_diff(time.ticks_ms(), start) >= CONNECT_TIMEOUT_MS:
                    raise OSError(errno.ETIMEDOUT)
                _feed(self.wdt_cb)
                events = _wait(sock, select.POLLOUT)
            if events[0][1] != select.POLLOUT:
                raise OSError(errno.ECONNREFUSED)

    def _send(self, sock, data):
        """Write all data. On a TLS socket the first write does the handshake."""
        start = time.ticks_ms()
        while data:
            _feed(self.wdt_cb)
            sent = sock.write(data)
            if sent:
                data = data[sent:]
            elif time.ticks_diff(time.ticks_ms(), start) >= RESPONSE_TIMEOUT_MS:
                raise OSError(errno.ETIMEDOUT)
            else:
                _wait(sock, select.POLLOUT)

    def _open_socket(self, scheme, host, port, verify, ca_file, request):
        """Connect and send the request. The socket never blocks, so a silent server cannot outlast the watchdog."""
        gc.collect()
        _feed(self.wdt_cb)
        addr = socket.getaddrinfo(host, port)[0][-1]
        sock = raw_sock = socket.socket()
        try:
            self._connect(raw_sock, addr)
            _feed(self.wdt_cb)
            if scheme == "https":
                ctx = _load_ssl_context(verify, ca_file)
                sock = ctx.wrap_socket(raw_sock, server_hostname=host, do_handshake_on_connect=False)
            self._send(sock, request)
            return sock
        except Exception:
            # After a failed handshake the TLS socket no longer closes the one below it.
            for opened in (sock, raw_sock):
                try:
                    opened.close()
                except Exception:
                    pass
            gc.collect()
            raise

    def _read(self, sock, size):
        """Read size bytes, fewer only at the end. A blocking read of a silent server outlasts the watchdog."""
        data = b""
        start = time.ticks_ms()
        while len(data) < size:
            _feed(self.wdt_cb)
            chunk = sock.read(size - len(data))
            if chunk:
                data += chunk
            elif chunk is not None:
                break
            elif time.ticks_diff(time.ticks_ms(), start) >= RESPONSE_TIMEOUT_MS:
                raise OSError(errno.ETIMEDOUT)
            else:
                _wait(sock, select.POLLIN)
        return data

    def _read_headers(self, sock):
        """Read HTTP headers until CRLFCRLF within RESPONSE_TIMEOUT_MS."""
        buf = b""
        start = time.ticks_ms()
        while True:
            sep = buf.find(b"\r\n\r\n")
            if sep != -1:
                if sep > MAX_HEADER_BYTES:
                    return None, None
                return buf[:sep], buf[sep + 4:]
            if len(buf) > MAX_HEADER_BYTES:
                return None, None
            _feed(self.wdt_cb)
            chunk = sock.read(512)
            if chunk:
                buf += chunk
            elif chunk is not None:
                return None, None
            elif time.ticks_diff(time.ticks_ms(), start) >= RESPONSE_TIMEOUT_MS:
                raise OSError(errno.ETIMEDOUT)
            else:
                _wait(sock, select.POLLIN)

    def _read_body(self, sock, body_start, content_length, on_chunk):
        """Stream HTTP body into on_chunk, bounded to Content-Length when declared."""
        if content_length is not None:
            if len(body_start) > content_length:
                body_start = body_start[:content_length]
            if body_start:
                on_chunk(body_start)
            remaining = content_length - len(body_start)
            while remaining > 0:
                to_read = 1024 if remaining > 1024 else remaining
                chunk = self._read(sock, to_read)
                if len(chunk) < to_read:
                    raise OSError("Truncated response")
                on_chunk(chunk)
                remaining -= len(chunk)
            return

        if body_start:
            on_chunk(body_start)
        while True:
            chunk = self._read(sock, 1024)
            if not chunk:
                break
            on_chunk(chunk)

    def http_request(self, method, url, headers=None, verify=True, ca_file=None):
        """Perform an HTTP/1.0 request. Returns (status_code, body_bytes) or (None, None)."""
        scheme, host, port, path = _parse_url(url)
        if scheme == "https" and verify and time.gmtime()[0] < 2025:
            if not self.sync_ntp(force=True):
                print("[TLS] Refusing verified request without valid clock")
                return None, None

        sock = None
        try:
            req = [
                "%s %s HTTP/1.0" % (method, path),
                "Host: %s" % host,
                "User-Agent: pikvm-pico/%s" % self.version,
                "Connection: close",
            ]
            if headers:
                for k, v in headers.items():
                    req.append("%s: %s" % (k, v))
            request = ("\r\n".join(req) + "\r\n\r\n").encode("utf-8")
            sock = self._open_socket(scheme, host, port, verify, ca_file, request)

            header_block, body_start = self._read_headers(sock)
            if header_block is None:
                return None, None
            status = _status_code(header_block)
            content_length = _content_length(header_block)
            if method == "HEAD" or status in (204, 304):
                return status, b""

            chunks = []
            self._read_body(sock, body_start, content_length, chunks.append)
            return status, b"".join(chunks)
        except Exception as e:
            print("[HTTP]", method, host, path, "error:", e)
            return None, None
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            gc.collect()

    def _download_verified_file(self, url, dest_path, expected_sha256, verify, ca_file):
        """Stream an HTTPS file directly to flash while computing SHA-256."""
        scheme, host, port, path = _parse_url(url)
        if scheme == "https" and verify and time.gmtime()[0] < 2025:
            if not self.sync_ntp(force=True):
                return False

        sock = None
        try:
            req = (
                "GET %s HTTP/1.0\r\n"
                "Host: %s\r\n"
                "User-Agent: pikvm-pico/%s\r\n"
                "Connection: close\r\n\r\n"
            ) % (path, host, self.version)
            sock = self._open_socket(scheme, host, port, verify, ca_file, req.encode("utf-8"))

            header_block, body_start = self._read_headers(sock)
            if header_block is None:
                return False
            status = _status_code(header_block)
            if status != 200:
                print("[OTA] HTTP", status, "for", url)
                return False
            content_length = _content_length(header_block)

            h = hashlib.sha256()
            with open(dest_path, "wb") as f:
                def write_chunk(chunk):
                    f.write(chunk)
                    h.update(chunk)

                self._read_body(sock, body_start, content_length, write_chunk)

            digest = ubinascii.hexlify(h.digest()).decode("utf-8")
            if digest != expected_sha256.lower():
                print("[OTA] SHA256 mismatch for", dest_path, "got", digest)
                try:
                    os.remove(dest_path)
                except OSError:
                    pass
                return False
            return True
        except Exception as e:
            print("[OTA] Download error:", e)
            try:
                os.remove(dest_path)
            except OSError:
                pass
            return False
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            gc.collect()

    # --- PiKVM API ---

    def _pikvm_auth_headers(self):
        auth_str = self.config.PIKVM_USER + ":" + self.config.PIKVM_PASS
        creds = ubinascii.b2a_base64(auth_str.encode("utf-8")).decode("utf-8").strip()
        return {"Authorization": "Basic " + creds}

    def _pikvm_tls_opts(self):
        verify = getattr(self.config, "PIKVM_TLS_VERIFY", True)
        if verify is None:
            verify = True
        ca_file = getattr(self.config, "PIKVM_CA_FILE", "ca_pikvm.der")
        return bool(verify), ca_file

    def _record_poll_failure(self):
        self._poll_failures += 1
        if self._poll_failures < WIFI_RECONNECT_AFTER_FAILURES:
            return
        if not (hasattr(self.config, "WIFI_SSID") and hasattr(self.config, "WIFI_PASSWORD")):
            return
        now = time.ticks_ms()
        if self._force_reconnect_at_ms is not None and time.ticks_diff(self._force_reconnect_at_ms, now) > 0:
            return
        self._poll_failures = 0
        if self._force_reconnect_backoff_ms <= 0:
            self._force_reconnect_backoff_ms = WIFI_FORCE_RECONNECT_MIN_MS
        else:
            self._force_reconnect_backoff_ms = min(self._force_reconnect_backoff_ms * 2, WIFI_FORCE_RECONNECT_MAX_MS)
        self._force_reconnect_at_ms = time.ticks_add(now, self._force_reconnect_backoff_ms)
        print("[WIFI] Persistent poll failures; reconnecting WiFi")
        self.ensure_wifi(reconnect=True)

    def poll_pikvm(self):
        """Poll PiKVM /api/switch. Returns (port, name, total_ports, ping_ms) or (None, None, total_ports, None)."""
        if not self.ensure_wifi():
            return None, None, self.total_ports, None

        t0 = time.ticks_ms()
        verify, ca_file = self._pikvm_tls_opts()
        url = "https://%s/api/switch" % self.config.PIKVM_HOST
        status, body = self.http_request("GET", url, self._pikvm_auth_headers(), verify=verify, ca_file=ca_file)
        ping_ms = time.ticks_diff(time.ticks_ms(), t0)

        if status != 200 or not body:
            if status is None:
                self._record_poll_failure()
            else:
                self._poll_failures = 0
                self._force_reconnect_backoff_ms = 0
                self._force_reconnect_at_ms = None
            return None, None, self.total_ports, None

        self._poll_failures = 0
        self._force_reconnect_backoff_ms = 0
        self._force_reconnect_at_ms = None

        try:
            data = json.loads(body.decode("utf-8"))
        except Exception as e:
            print("[PIKVM] JSON error:", e)
            return None, None, self.total_ports, None

        if not data or not data.get("ok"):
            return None, None, self.total_ports, None

        result = data.get("result", {})
        summary = result.get("summary", {})
        port = summary.get("active_port")
        active_id = summary.get("active_id")
        ports = result.get("model", {}).get("ports", [])
        if ports:
            self.total_ports = len(ports)

        if port is None:
            return None, None, self.total_ports, None

        name = None
        if active_id:
            for p in ports:
                if p.get("id") == active_id:
                    name = p.get("name") or None
                    break

        return port, name, self.total_ports, ping_ms

    def set_port(self, port):
        if not self.ensure_wifi():
            return False
        verify, ca_file = self._pikvm_tls_opts()
        url = "https://%s/api/switch/set_active?port=%d" % (self.config.PIKVM_HOST, port)
        status, _ = self.http_request("POST", url, self._pikvm_auth_headers(), verify=verify, ca_file=ca_file)
        return status == 200

    def set_port_led(self, port, state):
        if not self.ensure_wifi():
            return False
        verify, ca_file = self._pikvm_tls_opts()
        state_str = "1" if state else "0"
        url = "https://%s/api/switch/set_beacon?port=%d&state=%s" % (self.config.PIKVM_HOST, port, state_str)
        status, _ = self.http_request("POST", url, self._pikvm_auth_headers(), verify=verify, ca_file=ca_file)
        return status == 200

    # --- Remote Config, OTA, Heartbeat ---

    def fetch_remote_config(self):
        """Fetch optional remote config JSON and cache it to flash."""
        url = getattr(self.config, "REMOTE_CONFIG_URL", None)
        if not url or not self.ensure_wifi():
            return False

        verify = getattr(self.config, "PUBLIC_TLS_VERIFY", True)
        ca_file = getattr(self.config, "REMOTE_CONFIG_CA_FILE", getattr(self.config, "PUBLIC_CA_FILE", "ca_public.der"))
        status, body = self.http_request("GET", url, verify=verify, ca_file=ca_file)
        if status != 200 or not body:
            return False

        try:
            data = json.loads(body.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            self._apply_remote_config(data)
            with open(REMOTE_CONFIG_CACHE, "w") as f:
                json.dump(data, f)
            print("[CFG] Remote config updated")
            return True
        except Exception as e:
            print("[CFG] Remote config parse error:", e)
            return False

    @staticmethod
    def _count_failure(version):
        try:
            with open(FAILED_FILE, "a") as f:
                f.write(version + "\n")
        except OSError:
            pass

    @staticmethod
    def _failed_starts(version):
        try:
            with open(FAILED_FILE, "r") as f:
                return f.read().split("\n").count(version)
        except OSError:
            return 0

    @staticmethod
    def _unconfirmed_release():
        """The release that was installed and has not been healthy yet, or None."""
        if not _exists(PENDING_FILE):
            return None
        try:
            with open(TARGET_FILE, "r") as f:
                return f.read().strip()
        except OSError:
            return ""

    def _back_up(self, names):
        """Copy the running files to .bak. A copy leaves the original in place if the power fails."""
        for name in OTA_ALLOWED_FILES:
            _remove(name + ".bak")
        for name in names:
            if not _exists(name):
                continue
            with open(name, "rb") as source, open(name + ".bak", "wb") as copy:
                while True:
                    _feed(self.wdt_cb)
                    chunk = source.read(1024)
                    if not chunk:
                        break
                    copy.write(chunk)

    def check_ota(self, status_cb=None, retry_failed=False):
        """Check OTA manifest; if a newer version is available, verify SHA-256, stage, and reboot."""
        url = getattr(self.config, "OTA_MANIFEST_URL", None)
        if not url or not self.ensure_wifi():
            return False

        verify = getattr(self.config, "PUBLIC_TLS_VERIFY", True)
        ca_file = getattr(self.config, "OTA_CA_FILE", getattr(self.config, "PUBLIC_CA_FILE", "ca_public.der"))
        status, body = self.http_request("GET", url, verify=verify, ca_file=ca_file)
        if status != 200 or not body:
            return False

        try:
            manifest = json.loads(body.decode("utf-8"))
        except Exception as e:
            print("[OTA] Manifest JSON error:", e)
            return False

        target_ver = str(manifest.get("version", "")).strip()
        files = manifest.get("files", {})
        if not target_ver or target_ver == self.version or not isinstance(files, dict) or not files:
            return False

        unconfirmed = self._unconfirmed_release()
        if unconfirmed == target_ver:
            print("[OTA]", target_ver, "is installed and waits for a healthy poll")
            return False

        if not retry_failed and self._failed_starts(target_ver) >= OTA_MAX_ATTEMPTS:
            print("[OTA] Skipping", target_ver, "because it did not become healthy")
            return False

        print("[OTA] Update available:", self.version, "->", target_ver)
        if status_cb:
            status_cb("OTA " + target_ver)

        staged = []
        for name, meta in files.items():
            if name not in OTA_ALLOWED_FILES:
                print("[OTA] Skipping disallowed file:", name)
                continue
            file_url = meta.get("url")
            sha256 = meta.get("sha256")
            if not file_url or not sha256:
                self._cleanup_staged(staged)
                return False
            tmp = name + ".new"
            if not self._download_verified_file(file_url, tmp, sha256, verify=verify, ca_file=ca_file):
                self._cleanup_staged(staged)
                return False
            staged.append((name, tmp))

        if not staged:
            return False

        if unconfirmed is not None:
            # The .bak files are the last good release. Restart so boot.py restores it. It then installs this one.
            print("[OTA]", unconfirmed, "never got healthy, rolling back before", target_ver)
            self._cleanup_staged(staged)
            time.sleep_ms(300)
            machine.reset()
            return True

        try:
            self._back_up([name for name, _ in staged])
        except OSError as e:
            print("[OTA] Backup error:", e)
            self._cleanup_staged(staged)
            return False

        _write(TARGET_FILE, target_ver)
        _write(PENDING_FILE, "applying")
        try:
            for name, tmp in staged:
                os.rename(tmp, name)
            _write(PENDING_FILE, "new")
            print("[OTA] Applied", target_ver, "- rebooting")
        except Exception as e:
            # Restart so boot.py restores the old files. A healthy poll would confirm the mix.
            print("[OTA] Install error, rolling back:", e)
            self._count_failure(target_ver)
        time.sleep_ms(300)
        machine.reset()
        return True

    @staticmethod
    def _cleanup_staged(staged):
        for _, tmp in staged:
            _remove(tmp)

    @staticmethod
    def mark_healthy():
        """Confirm the running release. The marker goes first: while it exists, boot.py restores every .bak it finds."""
        if _exists(PENDING_FILE):
            _remove(PENDING_FILE)
            _remove(FAILED_FILE)
            print("[OTA] Boot confirmed healthy")
        for name in OTA_ALLOWED_FILES:
            _remove(name + ".bak")

    def send_heartbeat(self, port, ping_ms=None):
        """Send an optional Uptime Kuma push heartbeat over verified HTTPS."""
        base_url = getattr(self.config, "HEARTBEAT_URL", None)
        if not base_url or not self.ensure_wifi():
            return False

        sep = "&" if "?" in base_url else "?"
        msg = _url_encode_value("v%s port=%s" % (self.version, port + 1 if port is not None and port >= 0 else "none"))
        url = "%s%sstatus=up&msg=%s" % (base_url, sep, msg)
        if ping_ms is not None:
            url += "&ping=%d" % max(0, int(ping_ms))

        verify = getattr(self.config, "PUBLIC_TLS_VERIFY", True)
        ca_file = getattr(self.config, "HEARTBEAT_CA_FILE", getattr(self.config, "PUBLIC_CA_FILE", "ca_public.der"))
        status, _ = self.http_request("GET", url, verify=verify, ca_file=ca_file)
        return status == 200
