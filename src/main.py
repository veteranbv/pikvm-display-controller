#!/usr/bin/env python3
"""
PiKVM Display Controller
Raspberry Pi Pico W + Pimoroni GFX Pack

A unified status display and physical controller for PiKVM V4 Plus KVM switch.
Combines both input and output functionality in a single compact device.

Hardware:
- Raspberry Pi Pico W (RP2040 + WiFi)
- Pimoroni Pico GFX Pack (128x64 monochrome LCD + 5 buttons + RGBW backlight)

Features:
- Real-time display of active server name, port, and IP
- 5-button control: Previous/Home/Next port switching + LED ON/OFF
- Visual feedback via RGBW backlight (green=success, red=error)
- Proper button edge detection with 10ms polling for responsive feel
- Works even when PiKVM is offline (graceful degradation)

Button Functions:
- Button A: Previous port (wraps 0 → 7)
- Button B: Home (jump to port 0)
- Button C: Next port (wraps 7 → 0)
- Button D: Turn ON LED for current port
- Button E: Turn OFF LED for current port

MicroPython: Requires Pimoroni MicroPython v1.25.0 or later
License: MIT
Repository: https://github.com/VeteranBV/pikvm-display-controller
"""

import time
import network
import ssl
import socket
import json
from gfx_pack import GfxPack, SWITCH_A, SWITCH_B, SWITCH_C, SWITCH_D, SWITCH_E

# Import user config
try:
    import config
except ImportError:
    print("ERROR: config.py not found. Copy config.example.py to src/config.py")
    raise

# GFX Pack setup (128x64 monochrome LCD)
gp = GfxPack()
display = gp.display
WIDTH, HEIGHT = display.get_bounds()

# Display pens (monochrome - use indices for 1-bit display)
BLACK = 0
WHITE = 15

# Global state
last_port = None
last_name = None

# Button state tracking for edge detection
button_states = {
    SWITCH_A: False,
    SWITCH_B: False,
    SWITCH_C: False,
    SWITCH_D: False,
    SWITCH_E: False,
}


#
# Display Functions
#

def clear():
    """Clear display to black."""
    display.set_pen(BLACK)
    display.clear()


def center_text(text, y, scale=1):
    """Draw centered text at Y position."""
    display.set_pen(WHITE)
    text_width = display.measure_text(text, scale)
    x = (WIDTH - text_width) // 2
    display.text(text, x, y, scale=scale)


def render(port, name, ip=None):
    """Render the main display."""
    clear()
    display.set_font("bitmap8")

    # Compact layout for 128x64 screen
    # Line 1: Port number (large)
    port_text = f"{port + 1}/{config.TOTAL_PORTS}"
    center_text(port_text, 2, scale=2)

    # Line 2: Server name (if available)
    if name:
        # Truncate if too long for display
        name_display = name.upper()
        if len(name_display) > 16:
            name_display = name_display[:13] + "..."
        center_text(name_display, 22, scale=1)
    else:
        center_text(f"PORT {port + 1}", 22, scale=1)

    # Line 3: Server IP (if available)
    if ip:
        center_text(ip, 34, scale=1)

    # Button legend (split into two lines)
    display.set_pen(WHITE)
    display.text("<  H  >", 32, 54, scale=1)  # A B C
    display.text("ON OFF", 75, 54, scale=1)   # D E

    display.update()


def render_connecting():
    """Show connecting screen."""
    clear()
    display.set_font("bitmap8")
    center_text("CONNECTING", 20, scale=2)
    center_text("WiFi...", 40, scale=1)
    display.update()


def render_error(message):
    """Show error screen."""
    clear()
    display.set_font("bitmap8")
    center_text("ERROR", 20, scale=2)
    center_text(message, 40, scale=1)
    display.update()


def flash_feedback(success=True):
    """Visual feedback with backlight flash."""
    if success:
        gp.set_backlight(0, 255, 0, 100)  # Green
    else:
        gp.set_backlight(255, 0, 0, 100)  # Red
    time.sleep_ms(150)
    gp.set_backlight(255, 255, 255, 50)  # Back to dim white


#
# Network Functions
#

def connect_wifi():
    """Connect to WiFi. Returns True on success."""
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)

    # Set hostname if configured
    if hasattr(config, 'HOSTNAME') and config.HOSTNAME:
        try:
            network.hostname(config.HOSTNAME)
        except ValueError:
            pass

    # Check if already connected
    if wlan.isconnected():
        print(f"Already connected: {wlan.ifconfig()[0]}")
        return True

    # Connect to WiFi
    wlan.connect(config.WIFI_SSID, config.WIFI_PASSWORD)

    # Wait for connection
    max_attempts = 20
    for _ in range(max_attempts):
        if wlan.isconnected():
            # Configure static IP if specified
            if hasattr(config, 'STATIC_IP') and config.STATIC_IP:
                wlan.ifconfig((
                    config.STATIC_IP,
                    getattr(config, 'SUBNET', '255.255.255.0'),
                    getattr(config, 'GATEWAY', '10.222.222.1'),
                    getattr(config, 'DNS', '10.222.222.1')
                ))

            print(f"Connected: {wlan.ifconfig()[0]}")
            return True
        time.sleep(0.5)

    print("WiFi connection failed")
    return False


def http_get(host, path, user, password):
    """
    Make HTTPS GET request with basic auth.
    Returns parsed JSON or None on error.
    """
    import ubinascii

    # Basic auth header
    auth_str = user + ":" + password
    credentials = ubinascii.b2a_base64(auth_str.encode()).decode().strip()

    try:
        # Resolve and connect
        addr = socket.getaddrinfo(host, 443)[0][-1]
        sock = socket.socket()
        sock.setblocking(True)
        sock.connect(addr)

        # Wrap with SSL (MicroPython style - no cert verification)
        sock = ssl.wrap_socket(sock, server_hostname=host)
        sock.setblocking(True)

        # Send request
        request = "GET " + path + " HTTP/1.0\r\n"
        request += "Host: " + host + "\r\n"
        request += "Authorization: Basic " + credentials + "\r\n"
        request += "Connection: close\r\n\r\n"
        sock.write(request.encode())

        # Read response
        response = b""
        while True:
            chunk = sock.read(1024)
            if not chunk:
                break
            response += chunk

        sock.close()

        # Parse response - find JSON body after headers
        response = response.decode()
        body_start = response.find("\r\n\r\n")
        if body_start == -1:
            return None

        body = response[body_start + 4:]
        return json.loads(body)

    except Exception as e:
        print(f"HTTP error: {e}")
        return None


def http_post(host, path, user, password):
    """
    Make HTTPS POST request with basic auth.
    Returns True on success (200 response).
    """
    import ubinascii

    # Basic auth header
    auth_str = user + ":" + password
    credentials = ubinascii.b2a_base64(auth_str.encode()).decode().strip()

    try:
        # Resolve and connect
        addr = socket.getaddrinfo(host, 443)[0][-1]
        sock = socket.socket()
        sock.setblocking(True)
        sock.connect(addr)

        # Wrap with SSL (MicroPython style - no cert verification)
        sock = ssl.wrap_socket(sock, server_hostname=host)
        sock.setblocking(True)

        # Send request
        request = "POST " + path + " HTTP/1.0\r\n"
        request += "Host: " + host + "\r\n"
        request += "Authorization: Basic " + credentials + "\r\n"
        request += "Connection: close\r\n\r\n"
        sock.write(request.encode())

        # Read response
        response = b""
        while True:
            chunk = sock.read(1024)
            if not chunk:
                break
            response += chunk

        sock.close()

        # Check for 200 OK
        return b"200 OK" in response

    except Exception as e:
        print(f"HTTP POST error: {e}")
        return False


#
# PiKVM API Functions
#

def poll_pikvm():
    """
    Poll PiKVM switch state.
    Returns (port, name) tuple or (None, None) on error.
    """
    data = http_get(
        config.PIKVM_HOST,
        "/api/switch",
        config.PIKVM_USER,
        config.PIKVM_PASS
    )

    if not data or not data.get("ok"):
        return None, None

    result = data.get("result", {})
    summary = result.get("summary", {})
    port = summary.get("active_port")
    active_id = summary.get("active_id")

    if port is None:
        return None, None

    # Get port name from model
    name = None
    if active_id:
        ports = result.get("model", {}).get("ports", [])
        for p in ports:
            if p.get("id") == active_id:
                name = p.get("name") or None
                break

    return port, name


def set_port(port):
    """Set active port on PiKVM switch."""
    path = f"/api/switch/set_active?port={port}"
    return http_post(
        config.PIKVM_HOST,
        path,
        config.PIKVM_USER,
        config.PIKVM_PASS
    )


def set_port_led(port, state):
    """Set LED state for a specific port (True=on, False=off)."""
    state_str = "1" if state else "0"
    path = f"/api/switch/set_port_params?port={port}&led={state_str}"
    return http_post(
        config.PIKVM_HOST,
        path,
        config.PIKVM_USER,
        config.PIKVM_PASS
    )


#
# Button Handlers
#

def handle_buttons(current_port):
    """
    Check for button presses using edge detection.
    Only triggers on button press (False -> True transition).
    Returns new port if changed, or None if no port change.
    """
    global button_states

    # Read all button states
    current_a = gp.switch_pressed(SWITCH_A)
    current_b = gp.switch_pressed(SWITCH_B)
    current_c = gp.switch_pressed(SWITCH_C)
    current_d = gp.switch_pressed(SWITCH_D)
    current_e = gp.switch_pressed(SWITCH_E)

    # Reset button states on release (falling edge)
    if not current_a:
        button_states[SWITCH_A] = False
    if not current_b:
        button_states[SWITCH_B] = False
    if not current_c:
        button_states[SWITCH_C] = False
    if not current_d:
        button_states[SWITCH_D] = False
    if not current_e:
        button_states[SWITCH_E] = False

    # Button A: Previous port (rising edge detection)
    if current_a and not button_states[SWITCH_A]:
        button_states[SWITCH_A] = True
        new_port = (current_port - 1) % config.TOTAL_PORTS
        print(f"[BTN] A pressed: {current_port} -> {new_port}")
        if set_port(new_port):
            flash_feedback(success=True)
            print(f"[BTN] A success")
            return new_port
        else:
            flash_feedback(success=False)
            print(f"[BTN] A failed")
        return None

    # Button B: Home (rising edge detection)
    if current_b and not button_states[SWITCH_B]:
        button_states[SWITCH_B] = True
        print(f"[BTN] B pressed: Home -> 0")
        if set_port(0):
            flash_feedback(success=True)
            print(f"[BTN] B success")
            return 0
        else:
            flash_feedback(success=False)
            print(f"[BTN] B failed")
        return None

    # Button C: Next port (rising edge detection)
    if current_c and not button_states[SWITCH_C]:
        button_states[SWITCH_C] = True
        new_port = (current_port + 1) % config.TOTAL_PORTS
        print(f"[BTN] C pressed: {current_port} -> {new_port}")
        if set_port(new_port):
            flash_feedback(success=True)
            print(f"[BTN] C success")
            return new_port
        else:
            flash_feedback(success=False)
            print(f"[BTN] C failed")
        return None

    # Button D: LED ON (rising edge detection)
    if current_d and not button_states[SWITCH_D]:
        button_states[SWITCH_D] = True
        print(f"[BTN] D pressed: LED ON port {current_port}")
        if set_port_led(current_port, True):
            flash_feedback(success=True)
            print(f"[BTN] D success")
        else:
            flash_feedback(success=False)
            print(f"[BTN] D failed")
        return None

    # Button E: LED OFF (rising edge detection)
    if current_e and not button_states[SWITCH_E]:
        button_states[SWITCH_E] = True
        print(f"[BTN] E pressed: LED OFF port {current_port}")
        if set_port_led(current_port, False):
            flash_feedback(success=True)
            print(f"[BTN] E success")
        else:
            flash_feedback(success=False)
            print(f"[BTN] E failed")
        return None

    return None


#
# Main Loop
#

def main():
    """Main entry point."""
    global last_port, last_name

    # Initialize backlight (dim white)
    gp.set_backlight(255, 255, 255, 50)

    # Initial display
    render_connecting()

    # WiFi connection phase
    if not connect_wifi():
        render_error("NO WIFI")
        time.sleep(5)
        # Retry forever
        while not connect_wifi():
            render_error("NO WIFI")
            time.sleep(5)

    # Main loop with separate timing for buttons and polling
    last_poll_time = 0
    current_port = None

    while True:
        try:
            # Poll PiKVM periodically
            now = time.ticks_ms()
            if time.ticks_diff(now, last_poll_time) >= config.POLL_INTERVAL_MS:
                last_poll_time = now

                port, name = poll_pikvm()

                if port is None:
                    render_error("OFFLINE")
                    current_port = None
                else:
                    current_port = port
                    # Update display if port changed
                    if port != last_port or name != last_name:
                        last_port = port
                        last_name = name

                        # Get server IP from config
                        ip = None
                        if hasattr(config, 'SERVER_IPS'):
                            ip = config.SERVER_IPS.get(port)

                        render(port, name, ip)

            # Check buttons frequently (every loop)
            # Use port 0 as default if we don't know current port yet
            check_port = current_port if current_port is not None else 0
            new_port = handle_buttons(check_port)
            if new_port is not None and current_port is not None:
                current_port = new_port
                last_port = new_port
                # Render immediately with new port (keep existing name until poll)
                ip = None
                if hasattr(config, 'SERVER_IPS'):
                    ip = config.SERVER_IPS.get(new_port)
                render(new_port, last_name, ip)
                # Force re-poll on next cycle to get updated name
                last_poll_time = time.ticks_ms() - config.POLL_INTERVAL_MS

        except Exception as e:
            print(f"Error: {e}")
            render_error("ERROR")

        # Small delay for button responsiveness (10ms = recommended by Pimoroni)
        time.sleep_ms(10)


if __name__ == "__main__":
    main()
