#!/usr/bin/env python3
"""
PiKVM Display Controller (v2.0.0)
Raspberry Pi Pico W + Pimoroni GFX Pack (128x64 monochrome LCD + 5 buttons)

Features:
- Verified TLS (SSLContext + DER CA) with NTP clock sync
- WiFi auto-reconnect and RP2040 hardware watchdog
- Auto-detected PiKVM switch port count
- 5-button edge-detected control (Prev / Home / Next / LED ON / LED OFF)
- Hold B + D to trigger on-demand remote config and OTA check
- Optional remote config JSON pull, SHA-256 verified OTA with boot rollback,
  and Uptime Kuma push heartbeats

Requires Pimoroni MicroPython >= v1.25.0.
Repository: https://github.com/veteranbv/pikvm-display-controller
"""

import machine
import time
from gfx_pack import GfxPack, SWITCH_A, SWITCH_B, SWITCH_C, SWITCH_D, SWITCH_E
from pikvm_client import PiKVMClient

try:
    import config
except ImportError:
    print("ERROR: config.py not found. Copy config.example.py to src/config.py")
    raise

VERSION = "2.0.2"

# GFX Pack setup (128x64 monochrome LCD)
gp = GfxPack()
display = gp.display
WIDTH, HEIGHT = display.get_bounds()
BLACK = 0
WHITE = 15

COMBO = "combo"

# False = up, True = down, COMBO = down and already used for B + D
button_states = {
    SWITCH_A: False,
    SWITCH_B: False,
    SWITCH_C: False,
    SWITCH_D: False,
    SWITCH_E: False,
}


def clear():
    display.set_pen(BLACK)
    display.clear()


def center_text(text, y, scale=1):
    display.set_pen(WHITE)
    text_width = display.measure_text(text, scale)
    x = max(0, (WIDTH - text_width) // 2)
    display.text(text, x, y, scale=scale)


def render(port, total_ports, name, ip=None):
    clear()
    display.set_font("bitmap8")

    # PiKVM reports port -1 while no port is active.
    port_text = "%s/%d" % (port + 1 if port >= 0 else "-", total_ports)
    center_text(port_text, 2, scale=2)

    if name:
        name_display = name.upper()
        if len(name_display) > 16:
            name_display = name_display[:13] + "..."
        center_text(name_display, 22, scale=1)
    else:
        center_text("PORT %d" % (port + 1) if port >= 0 else "NO ACTIVE PORT", 22, scale=1)

    if ip:
        center_text(ip, 34, scale=1)

    display.set_pen(WHITE)
    display.text("<  H  >", 32, 54, scale=1)
    display.text("ON OFF", 75, 54, scale=1)
    display.update()


def render_status(title, subtitle=""):
    clear()
    display.set_font("bitmap8")
    center_text(title, 18, scale=2 if len(title) <= 10 else 1)
    if subtitle:
        center_text(subtitle, 40, scale=1)
    display.update()


def flash_feedback(success=True):
    if success:
        gp.set_backlight(0, 255, 0, 100)
    else:
        gp.set_backlight(255, 0, 0, 100)
    time.sleep_ms(150)
    gp.set_backlight(255, 255, 255, 50)


def finish_press(name, ok):
    print("[BTN]", name, "success" if ok else "failed")
    flash_feedback(ok)
    return ok


def handle_buttons(client, current_port):
    """Handle the buttons once. Returns (new_port, trigger_sync).

    A, C and E act when pressed. B and D act when released, because holding
    both means "check for updates" and must not switch the port or the LED.
    """
    down = {switch: gp.switch_pressed(switch) for switch in button_states}

    if down[SWITCH_B] and down[SWITCH_D]:
        first = button_states[SWITCH_B] != COMBO or button_states[SWITCH_D] != COMBO
        button_states[SWITCH_B] = button_states[SWITCH_D] = COMBO
        return None, first

    fired = None
    for switch, is_down in down.items():
        before = button_states[switch]
        if not is_down:
            button_states[switch] = False
        elif not before:
            button_states[switch] = True
        if switch in (SWITCH_B, SWITCH_D):
            acts = before is True and not is_down
        else:
            acts = is_down and not before
        if acts and fired is None:
            fired = switch

    if fired is None:
        return None, False

    if fired == SWITCH_B:
        return (0 if finish_press("home", client.set_port(0)) else None), False

    if current_port is None:
        # The last poll failed. Ask again instead of counting from a wrong port.
        current_port = client.poll_pikvm()[0]
        if current_port is None:
            finish_press("port unknown", False)
            return None, False

    if fired in (SWITCH_D, SWITCH_E):
        on = fired == SWITCH_D
        ok = current_port >= 0 and client.set_port_led(current_port, on)
        finish_press("LED %s port %d" % ("on" if on else "off", current_port + 1), ok)
        return None, False

    total = max(1, client.total_ports)
    if fired == SWITCH_C:
        new_port = (current_port + 1) % total
    else:
        new_port = (current_port - 1) % total if current_port >= 0 else total - 1
    ok = finish_press("port %d -> %d" % (current_port + 1, new_port + 1), client.set_port(new_port))
    return (new_port if ok else None), False


def _wifi_connected(client):
    wlan = getattr(client, "wlan", None)
    if wlan is None:
        return False
    try:
        return bool(wlan.isconnected())
    except OSError:
        return False


def _sleep_with_watchdog(sleep, feed_wdt, seconds):
    """Sleep for seconds while feeding the watchdog every second."""
    remaining = seconds
    while remaining > 0:
        feed_wdt()
        step = 1 if remaining >= 1 else remaining
        sleep(step)
        remaining -= step


def startup(wdt_factory, client_factory, sleep):
    gp.set_backlight(255, 255, 255, 50)
    render_status("CONNECTING", "v" + VERSION)
    wdt = wdt_factory(timeout=8000) if getattr(config, "ENABLE_WATCHDOG", True) else None

    def feed_wdt():
        if wdt is not None:
            wdt.feed()

    client = client_factory(config, VERSION, feed_wdt)
    retry_s = 2
    while True:
        feed_wdt()
        if isinstance(client, PiKVMClient):
            client._wifi_retry_at_ms = None
        try:
            if client.ensure_wifi():
                break
        except OSError as e:
            print("[MAIN] WiFi init error:", e)
        render_status("NO WIFI", "Retrying...")
        _sleep_with_watchdog(sleep, feed_wdt, retry_s)
        retry_s = min(retry_s * 2, 30)

    render_status("SYNC TIME", "NTP...")
    client.sync_ntp(force=True)
    try:
        client.fetch_remote_config()
        client.check_ota(status_cb=lambda msg: render_status("UPDATING", msg))
    except Exception as e:
        print("[MAIN] Startup check failed:", e)
    return client, feed_wdt


def main():
    client, feed_wdt = startup(machine.WDT, PiKVMClient, time.sleep)

    remote_cfg_interval = getattr(config, "REMOTE_CONFIG_INTERVAL_MS", 300000)
    ota_interval = getattr(config, "OTA_CHECK_INTERVAL_MS", 21600000)
    hb_interval = getattr(config, "HEARTBEAT_INTERVAL_MS", 60000)

    now = time.ticks_ms()
    last_poll = time.ticks_add(now, -client.poll_interval_ms)
    last_cfg = now
    last_ota = now
    last_hb = time.ticks_add(now, -hb_interval)

    current_port = None
    last_state = None
    last_ping = None
    healthy_confirmed = False

    while True:
        feed_wdt()
        try:
            now = time.ticks_ms()

            if time.ticks_diff(now, last_poll) >= client.poll_interval_ms:
                last_poll = now
                client.sync_ntp(force=False)
                port, name, total_ports, ping_ms = client.poll_pikvm()

                if port is None:
                    current_port = None
                    state = ("OFFLINE", "PiKVM") if _wifi_connected(client) else ("NO WIFI", "Retrying...")
                    if state != last_state:
                        render_status(*state)
                        last_state = state
                else:
                    current_port = port
                    last_ping = ping_ms
                    if not healthy_confirmed:
                        client.mark_healthy()
                        healthy_confirmed = True
                    ip = client.server_ips.get(port)
                    state = (port, total_ports, name, ip)
                    if state != last_state:
                        render(port, total_ports, name, ip)
                        last_state = state

            if current_port is not None and time.ticks_diff(now, last_hb) >= hb_interval:
                last_hb = now
                client.send_heartbeat(current_port, last_ping)

            if time.ticks_diff(now, last_cfg) >= remote_cfg_interval:
                last_cfg = now
                if client.fetch_remote_config() and current_port is not None:
                    last_state = None

            if time.ticks_diff(now, last_ota) >= ota_interval:
                last_ota = now
                client.check_ota(status_cb=lambda msg: render_status("UPDATING", msg))
                last_state = None  # An update that failed leaves its message on the screen.

            new_port, trigger_sync = handle_buttons(client, current_port)
            if trigger_sync:
                render_status("SYNCING", "Config/OTA")
                client.fetch_remote_config()
                client.check_ota(status_cb=lambda msg: render_status("UPDATING", msg), retry_failed=True)
                last_state = None
                last_poll = time.ticks_add(time.ticks_ms(), -client.poll_interval_ms)
            elif new_port is not None:
                current_port = new_port
                ip = client.server_ips.get(new_port)
                render(new_port, client.total_ports, None, ip)
                last_state = None
                last_poll = time.ticks_add(time.ticks_ms(), -client.poll_interval_ms)

        except Exception as e:
            print("[MAIN] Error:", e)
            render_status("ERROR", str(e)[:16])
            last_state = ("ERROR",)

        time.sleep_ms(10)


if __name__ == "__main__":
    main()
