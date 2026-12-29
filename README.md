# PiKVM Display Controller

A unified status display and physical controller for PiKVM V4 Plus & PiKVM Switch, combining both input and output functionality in a single device.

## Why I Built This

I have a PiKVM V4 Plus with daisy-chained Switch units controlling 8 servers in my homelab rack. After building separate projects for control ([Keybow Mini with 3 buttons](https://github.com/veteranbv/pikvm-keybow-controller)) and status display ([Enviro+ with 240x240 LCD](https://github.com/veteranbv/pikvm-enviro-display)), I wanted to see if I could combine both functions into a single compact device.

The Pimoroni GFX Pack delivers exactly that: a 128x64 monochrome LCD for status display plus 5 tactile buttons for control, all on a single board that mounts directly to a Pico W. It's smaller than either of the other two projects, uses less power, and costs less—while still providing the core functionality I actually use day-to-day.

The display shows which server is active, the port number, and the server's IP address. The five buttons handle port switching (Previous/Home/Next) plus LED control for physically identifying servers in the rack. The RGBW backlight provides instant visual feedback for successful operations.

It's not as feature-rich as having dedicated devices, but for quick server switching at the rack, it covers 90% of what I need in a package small enough to velcro to the side of the monitor.

## Features

**Display:**

- Real-time active server name and IP (from PiKVM Switch)
- Current port indicator (e.g., "3/8")
- Visual status feedback with RGBW backlight

**Controls:**

- **Button A**: Previous port (wraps from 0 to 7)
- **Button B**: Home (jump to port 0)
- **Button C**: Next port (wraps from 7 to 0)
- **Button D**: Turn ON LED for current port
- **Button E**: Turn OFF LED for current port

## Hardware

- **Raspberry Pi Pico W** (RP2040 with WiFi)
- **Pimoroni Pico GFX Pack** (128x64 monochrome LCD + 5 buttons + RGBW backlight)
- Micro USB cable for power

## Display Layout

```text
┌──────────────────────────┐
│        3/8               │  ← Port indicator
│                          │
│     my-server-name       │  ← Server name
│     192.168.1.12         │  ← Server IP
│                          │
│                          │
│ A:< B:H C:> D:ON E:OFF   │  ← Button legend
└──────────────────────────┘
```

## Installation

### 1. Flash Pimoroni MicroPython

1. Download the latest Pico W `.uf2` firmware from [Pimoroni releases](https://github.com/pimoroni/pimoroni-pico/releases)
2. Hold the BOOTSEL button on the Pico while connecting USB
3. Drag the `.uf2` file to the RPI-RP2 drive
4. Pico will automatically reboot with MicroPython installed

### 2. Configure PiKVM Port Names (Optional)

For server names to appear on the display, configure port names in PiKVM:

```bash
# SSH into PiKVM
ssh root@your-pikvm-ip

# Set port names (repeat for each port)
curl -k -X POST "https://localhost/api/switch/set_port_params?port=0&name=proxmox-01" \
  -H "X-KVMD-User: admin" \
  -H "X-KVMD-Passwd: your-password"
```

### 3. Configure and Deploy

```bash
# Clone or copy this project
cd pikvm-display-controller

# Create config from template
cp config.example.py src/config.py

# Edit src/config.py with your settings:
# - WiFi credentials
# - PiKVM IP address and credentials
# - Optional: static IP, server IP mapping

# Deploy to Pico using mpremote and start it
mpremote cp src/boot.py src/pikvm_client.py src/main.py src/config.py : + reset
```

`mpremote` stops the program first. On a board that already runs v2.0 the watchdog cannot be stopped and restarts the board after 8 seconds. If that cuts the copy short, run the command again.

### 4. Verify Deployment

```bash
# Check Python version
mpremote exec "import sys; print(sys.implementation)"

# Check WiFi connection
mpremote exec "import network; w = network.WLAN(network.STA_IF); print(w.ifconfig())"

# Monitor serial output
mpremote repl
```

## Configuration

Edit `src/config.py` with your settings:

```python
# WiFi
WIFI_SSID = "your-network"
WIFI_PASSWORD = "your-password"

# PiKVM
PIKVM_HOST = "pikvm.example.local"  # Name on the PiKVM certificate, no https://
PIKVM_USER = "admin"
PIKVM_PASS = "your-password"
TOTAL_PORTS = 8

# Polling interval
POLL_INTERVAL_MS = 2000          # 2 seconds

# Optional: Static IP
STATIC_IP = "192.168.1.50"
SUBNET = "255.255.255.0"
GATEWAY = "192.168.1.1"
DNS = "192.168.1.1"

# Optional: Server IP mapping for display
SERVER_IPS = {
    0: "192.168.1.10",
    1: "192.168.1.11",
    # ... etc
}
```

## Usage

### Switching Ports

- **Button A (Left)**: Go to previous port, wraps from 0 → 7
- **Button B (Center-Left)**: Jump to port 0 (home)
- **Button C (Center-Right)**: Go to next port, wraps from 7 → 0

### LED Control

Useful for physically identifying which server is currently selected:

- **Button D**: Turn ON the LED for the currently active port
- **Button E**: Turn OFF the LED for the currently active port

### Visual Feedback

- **Green backlight flash**: Action succeeded
- **Red backlight flash**: Action failed (network error, etc.)
- **Status line**: Shows button functions at bottom of display

## Technical Implementation

### Button Edge Detection

The GFX Pack's `switch_pressed()` returns the current level, not an edge. `handle_buttons` in `src/main.py` compares it with the last state, so holding a button acts once.

- A, C and E act when pressed.
- B and D act when released. Holding both checks for updates, and that must not switch the port or the LED.
- If the last poll failed, the controller asks PiKVM for the active port before it acts. If that fails too, the backlight flashes red.
- The buttons are read every 10 ms, but not while a request is running. Hold a button until it responds.

### Network Layer

Verified HTTPS is `_load_ssl_context` in `src/pikvm_client.py`. It builds an `ssl.SSLContext`, sets `ssl.CERT_REQUIRED`, and loads the DER CA named by `PIKVM_CA_FILE` or `PUBLIC_CA_FILE`. If verification is on and that file is missing, the function raises `OSError`.

`_connect` gives up after 5 seconds, so a host that does not answer shows `OFFLINE` instead of tripping the 8 second watchdog. `_send`, `_read_headers`, and `_read` do the same for a server that accepts the connection and then goes silent. The TLS handshake and the request together have 8 seconds, response headers have 8 seconds, and so has each 1 kB of the answer. When a response declares `Content-Length`, the client stops reading as soon as that exact body arrives instead of waiting for EOF, and rejects truncated or conflicting lengths. WiFi initialization and reconnect `OSError` failures retry with bounded exponential backoff while feeding the watchdog. The sockets never block, so `wrap_socket` needs `do_handshake_on_connect=False`. Without it the call waits for the handshake and nothing feeds the watchdog. Do not call `settimeout()` on these sockets. On the Pico W that call has exhausted memory during SSL.

## Debugging

### View Serial Output

```bash
# Run interactively to see all output
mpremote exec "import main; main.main()"

# Or use REPL for live monitoring
mpremote repl
```

### Button Press Logging

Each button action prints one line, with ports counted from 1 as on the display:

```log
[BTN] port 4 -> 3 success
[BTN] home success
[BTN] LED on port 1 success
[BTN] port unknown failed
```

This helps diagnose button responsiveness issues or API communication problems.

## Troubleshooting

### Display shows "NO WIFI"

- Verify `WIFI_SSID` and `WIFI_PASSWORD` in config
- Check that WiFi network is 2.4GHz (Pico W doesn't support 5GHz)
- Confirm WiFi signal strength at installation location

### Display shows "OFFLINE"

WiFi is up, but the PiKVM does not answer or refuses the request.

- Verify PiKVM is reachable at configured IP
- Check `PIKVM_USER` and `PIKVM_PASS` credentials
- Ensure firewall allows HTTPS (port 443) from Pico to PiKVM
- Test manually: `curl -k -u admin:password https://pikvm-ip/api/switch`
- Check serial output for SSL/network errors

### Buttons not responding

The implementation uses proper edge detection with 10ms polling. If buttons don't work:

- Monitor serial output for `[BTN]` messages: `mpremote repl`
- If you see no `[BTN]` messages when pressing buttons, hardware issue likely
- If you see `failed`, check API credentials/network
- Verify API credentials are correct
- Ensure buttons aren't physically damaged (test with continuity meter if needed)

### Display shows "PORT N" instead of server name

- Port names must be configured in PiKVM (see step 2)
- Verify names are set: `curl -k -u admin:password https://pikvm-ip/api/switch`
- Check that `active_id` in response matches a port with a name

### LED control not working

- Requires PiKVM API access to `/api/switch/set_beacon`
- Check PiKVM firmware version (may need update)
- Verify user has permissions for port configuration

### Memory Errors (ENOMEM)

If you see out-of-memory errors:

- Ensure you're using the socket pattern from the Network Layer section
- Don't use `sock.settimeout()` - it causes memory issues with SSL
- Verify you're running Pimoroni MicroPython (has optimized libraries)

## API Reference

The controller uses these PiKVM API endpoints:

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/api/switch` | GET | Get current state and port names |
| `/api/switch/set_active?port=N` | POST | Switch to specific port (0-7) |
| `/api/switch/set_beacon?port=N&state=1` | POST | Turn ON LED for port N |
| `/api/switch/set_beacon?port=N&state=0` | POST | Turn OFF LED for port N |

## Related Projects

This is part of a three-project suite for PiKVM control and monitoring:

- **[PiKVM Keybow Controller](https://github.com/veteranbv/pikvm-keybow-controller)** - Physical 3-button controller (Pi Zero W + Keybow Mini)
- **[PiKVM Enviro Display](https://github.com/veteranbv/pikvm-enviro-display)** - Status display with environmental sensors (Pico W + Enviro+ Pack)
- **[PiKVM Display Controller](https://github.com/veteranbv/pikvm-display-controller)** - Unified 5-button controller with display (Pico W + GFX Pack) - *This project*

Each project addresses different aspects of physical interaction with PiKVM:

- **Keybow**: Best for simple port switching with tactile mechanical keys
- **Enviro Display**: Best for status monitoring with large color display and sensors
- **Display Controller**: Best for compact all-in-one control and status in a single device

## License

MIT

## Resources

- [Raspberry Pi Pico W](https://www.raspberrypi.com/products/raspberry-pi-pico/)
- [Pimoroni Pico GFX Pack](https://shop.pimoroni.com/products/pico-gfx-pack)
- [Pimoroni MicroPython](https://github.com/pimoroni/pimoroni-pico)
- [Pimoroni GFX Pack Documentation](https://github.com/pimoroni/pimoroni-pico/blob/main/micropython/modules_py/gfx_pack.md)
- [PiKVM V4 Plus](https://pikvm.org/)
- [PiKVM API Documentation](https://docs.pikvm.org/api/)

---

## v2.0 Features (Verified TLS, Remote Config, Pull OTA & Heartbeats)

v2.0 requires **Pimoroni MicroPython v1.25.0 or later** and splits the firmware into:

- `src/boot.py` - OTA rollback supervisor (restores the `.bak` files if a new release restarts before it completes a healthy PiKVM poll).
- `src/pikvm_client.py` - Shared WiFi auto-reconnect, NTP sync, verified TLS (`ssl.SSLContext` + DER CA), PiKVM API, remote config pull, SHA-256 OTA, and heartbeat client.
- `src/main.py` - Display and button UI loop with RP2040 hardware watchdog (`machine.WDT`).
- `ota/manifest.json` - SHA-256 manifest for pull-based OTA updates.

### Verified TLS Setup

1. Convert your PiKVM root CA certificate to DER and copy it to the Pico as `:ca_pikvm.der`:
   ```bash
   openssl x509 -in root-ca.pem -outform DER -out ca_pikvm.der
   mpremote cp ca_pikvm.der :ca_pikvm.der
   ```
2. For HTTPS OTA / Remote Config / Uptime Kuma push (e.g., Let's Encrypt / GitHub), copy `ISRG Root X1` DER as `:ca_public.der`.
3. Set `PIKVM_HOST` in `src/config.py` to the DNS hostname on your PiKVM certificate, with `PIKVM_TLS_VERIFY = True`.

### Deploying v2.0 via `mpremote`

```bash
mpremote cp src/boot.py src/pikvm_client.py src/main.py src/config.py : + reset
```

### Remote Config & Pull-Based OTA

- **Remote Config (`REMOTE_CONFIG_URL`):** Polls a JSON file (`{"server_ips": {"0": "192.168.1.10"}, "poll_interval_ms": 2000}`) at boot and every 5 minutes, caching to `:remote_config.json`. Without `REMOTE_CONFIG_URL` the values in `config.py` apply.
- **Pull OTA (`OTA_MANIFEST_URL`):** Checks `ota/manifest.json` at boot, every 6 hours, or on demand (hold **B + D** on GFX Pack). Downloads only allowlisted Python files, verifies SHA-256 before swapping and preserves `config.py` and `*.der`. If a new release does not reach a healthy PiKVM poll, the next start restores the old version. A newer release that arrives before that poll does not replace the backup: the board restores the old version first and then installs the newer one. After three failed starts that release is skipped. **B + D** tries it again. With `ENABLE_WATCHDOG = False` a release that hangs or fails while loading needs a power cycle before the rollback.
- **Releasing:** Displays install what `ota/manifest.json` names, so a change on `main` alone does not reach them.
  1. Raise `VERSION` in `src/main.py` and merge it.
  2. Start that version on a Pico W over USB, before anything goes out over the air. The Pico compiles these files in its own memory. `pikvm_client.py` has grown from 20,107 to 24,673 bytes since 2.0.2, and that has not been tried on a real board. Set `OTA_MANIFEST_URL = None` in its `config.py` for this test. Otherwise the board goes back to the published version at its first check.
  3. Tag the merge commit (`git tag v2.0.3 <commit>`) and push the tag.
  4. Run `python3 tools/release_manifest.py v2.0.3` and merge the new manifest. Displays install it at their next check.
- **Heartbeat (`HEARTBEAT_URL`):** Optional Uptime Kuma push monitor URL called every 60 seconds with firmware version, active port, and poll latency.
