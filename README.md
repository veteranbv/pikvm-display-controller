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
curl -k -X POST "https://localhost/api/switch/set_port_params?port=0" \
  -H "X-KVMD-User: admin" \
  -H "X-KVMD-Passwd: your-password" \
  -d "name=proxmox-01"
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

# Deploy to Pico using mpremote
mpremote cp src/boot.py :boot.py
mpremote cp src/pikvm_client.py :pikvm_client.py
mpremote cp src/main.py :main.py
mpremote cp src/config.py :config.py

# Disconnect and reconnect USB to auto-start
```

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
PIKVM_HOST = "192.168.1.100"    # IP only, no https://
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

The GFX Pack's `switch_pressed()` function is **level-triggered** (returns current button state), not edge-triggered. This implementation uses proper rising/falling edge detection to ensure single-press reliability:

```python
# 1. Read current button states
current_a = gp.switch_pressed(SWITCH_A)

# 2. Reset states on RELEASE (falling edge) - do this FIRST
if not current_a:
    button_states[SWITCH_A] = False

# 3. Detect PRESS (rising edge) and take action
if current_a and not button_states[SWITCH_A]:
    button_states[SWITCH_A] = True  # Mark as handled
    # Perform action
    # State stays True while button held, preventing re-triggers
    # Only falling edge resets for next press
```

**Key Features:**

- Proper edge detection prevents double-presses
- Buttons work even when offline (graceful degradation)
- 10ms polling rate (Pimoroni's recommended rate) for responsive feel
- Debug logging with `[BTN]` prefix for troubleshooting
- Visual feedback via RGBW backlight (green=success, red=error)

### Network Layer

Verified HTTPS is `_load_ssl_context` in `src/pikvm_client.py`. It builds an `ssl.SSLContext`, sets `ssl.CERT_REQUIRED`, and loads the DER CA named by `PIKVM_CA_FILE` or `PUBLIC_CA_FILE`. If verification is on and that file is missing, the function raises `OSError`.

`_open_socket` keeps the socket blocking. It calls `setblocking(True)` on the raw socket and again after the TLS wrap. Do not call `settimeout()` on these sockets. On the Pico W that call has exhausted memory during SSL.

## Debugging

### View Serial Output

```bash
# Run interactively to see all output
mpremote exec "import main; main.main()"

# Or use REPL for live monitoring
mpremote repl
```

### Button Press Logging

When buttons are pressed, you'll see debug output like:

```log
[BTN] A pressed: 3 -> 2
[BTN] A success
[BTN] C pressed: 2 -> 3
[BTN] C success
[BTN] D pressed: LED ON port 3
[BTN] D success
```

This helps diagnose button responsiveness issues or API communication problems.

## Troubleshooting

### Display shows "NO WIFI"

- Verify `WIFI_SSID` and `WIFI_PASSWORD` in config
- Check that WiFi network is 2.4GHz (Pico W doesn't support 5GHz)
- Confirm WiFi signal strength at installation location

### Display shows "OFFLINE" or "ERROR OFFLINE"

- Verify PiKVM is reachable at configured IP
- Check `PIKVM_USER` and `PIKVM_PASS` credentials
- Ensure firewall allows HTTPS (port 443) from Pico to PiKVM
- Test manually: `curl -k -u admin:password https://pikvm-ip/api/switch`
- Check serial output for SSL/network errors

### Buttons not responding

The implementation uses proper edge detection with 10ms polling. If buttons don't work:

- Monitor serial output for `[BTN]` messages: `mpremote repl`
- If you see no `[BTN]` messages when pressing buttons, hardware issue likely
- If you see `[BTN] X pressed` but `[BTN] X failed`, check API credentials/network
- Verify API credentials are correct
- Ensure buttons aren't physically damaged (test with continuity meter if needed)

### Display shows "PORT N" instead of server name

- Port names must be configured in PiKVM (see step 2)
- Verify names are set: `curl -k -u admin:password https://pikvm-ip/api/switch`
- Check that `active_id` in response matches a port with a name

### LED control not working

- Requires PiKVM API access to `/api/switch/set_port_params`
- Check PiKVM firmware version (may need update)
- Verify user has permissions for port configuration

### Memory Errors (ENOMEM)

If you see out-of-memory errors:

- Ensure you're using the blocking socket pattern (see Network Layer section)
- Don't use `sock.settimeout()` - it causes memory issues with SSL
- Verify you're running Pimoroni MicroPython (has optimized libraries)

## API Reference

The controller uses these PiKVM API endpoints:

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/api/switch` | GET | Get current state and port names |
| `/api/switch/set_active?port=N` | POST | Switch to specific port (0-7) |
| `/api/switch/set_port_params?port=N&led=1` | POST | Turn ON LED for port N |
| `/api/switch/set_port_params?port=N&led=0` | POST | Turn OFF LED for port N |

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

- `src/boot.py` - OTA rollback supervisor (automatically restores `.bak` files if a new release crashes before completing a healthy PiKVM poll).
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
mpremote cp src/boot.py :boot.py
mpremote cp src/pikvm_client.py :pikvm_client.py
mpremote cp src/main.py :main.py
mpremote cp src/config.py :config.py
mpremote reset
```

### Remote Config & Pull-Based OTA

- **Remote Config (`REMOTE_CONFIG_URL`):** Polls a JSON file (`{"server_ips": {"0": "192.168.1.10"}, "poll_interval_ms": 2000}`) at boot and every 5 minutes, caching to `:remote_config.json`.
- **Pull OTA (`OTA_MANIFEST_URL`):** Checks `ota/manifest.json` at boot, every 6 hours, or on demand (hold **B + D** on GFX Pack). Downloads only allowlisted Python files, verifies SHA-256 before swapping, preserves `config.py` and `*.der`, and rolls back automatically on crash.
- **Heartbeat (`HEARTBEAT_URL`):** Optional Uptime Kuma push monitor URL called every 60 seconds with firmware version, active port, and poll latency.
