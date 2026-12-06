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

VERSION = "2.0.1"

# GFX Pack setup (128x64 monochrome LCD)
gp = GfxPack()
display = gp.display
WIDTH, HEIGHT = display.get_bounds()
BLACK = 0
WHITE = 15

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

    port_text = "%d/%d" % (port + 1, total_ports)
    center_text(port_text, 2, scale=2)

    if name:
        name_display = name.upper()
        if len(name_display) > 16:
            name_display = name_display[:13] + "..."
        center_text(name_display, 22, scale=1)
    else:
        center_text("PORT %d" % (port + 1), 22, scale=1)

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


def handle_buttons(client, current_port):
    """Edge-detected button handling. Returns (new_port, trigger_sync)."""
    current_a = gp.switch_pressed(SWITCH_A)
    current_b = gp.switch_pressed(SWITCH_B)
    current_c = gp.switch_pressed(SWITCH_C)
    current_d = gp.switch_pressed(SWITCH_D)
    current_e = gp.switch_pressed(SWITCH_E)

    # Combo: B + D triggers immediate remote config + OTA check
    if current_b and current_d:
        if not (button_states[SWITCH_B] and button_states[SWITCH_D]):
            button_states[SWITCH_B] = True
            button_states[SWITCH_D] = True
            return None, True
        return None, False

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

    total = max(1, client.total_ports)

    if current_a and not button_states[SWITCH_A]:
        button_states[SWITCH_A] = True
        new_port = (current_port - 1) % total
        ok = client.set_port(new_port)
        flash_feedback(ok)
        return (new_port if ok else None), False

    if current_b and not button_states[SWITCH_B]:
        button_states[SWITCH_B] = True
        ok = client.set_port(0)
        flash_feedback(ok)
        return (0 if ok else None), False

    if current_c and not button_states[SWITCH_C]:
        button_states[SWITCH_C] = True
        new_port = (current_port + 1) % total
        ok = client.set_port(new_port)
        flash_feedback(ok)
        return (new_port if ok else None), False

    if current_d and not button_states[SWITCH_D]:
        button_states[SWITCH_D] = True
        flash_feedback(client.set_port_led(current_port, True))
        return None, False

    if current_e and not button_states[SWITCH_E]:
        button_states[SWITCH_E] = True
        flash_feedback(client.set_port_led(current_port, False))
        return None, False

    return None, False


def main():
    gp.set_backlight(255, 255, 255, 50)
    render_status("CONNECTING", "v" + VERSION)

    wdt = None

    def feed_wdt():
        if wdt is not None:
            wdt.feed()

    client = PiKVMClient(config, VERSION, wdt_cb=feed_wdt)

    while not client.ensure_wifi():
        render_status("NO WIFI", "Retrying...")
        time.sleep(5)

    render_status("SYNC TIME", "NTP...")
    client.sync_ntp(force=True)
    client.fetch_remote_config()
    client.check_ota(status_cb=lambda msg: render_status("UPDATING", msg))

    if getattr(config, "ENABLE_WATCHDOG", True):
        wdt = machine.WDT(timeout=8000)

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
                    if last_state != ("OFFLINE",):
                        render_status("OFFLINE", "PiKVM")
                        last_state = ("OFFLINE",)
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

            check_port = current_port if current_port is not None else 0
            new_port, trigger_sync = handle_buttons(client, check_port)
            if trigger_sync:
                render_status("SYNCING", "Config/OTA")
                client.fetch_remote_config()
                client.check_ota(status_cb=lambda msg: render_status("UPDATING", msg))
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
