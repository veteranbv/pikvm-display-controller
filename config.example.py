# PiKVM Display Controller Configuration
# Copy to src/config.py and fill in your values

# WiFi Configuration
WIFI_SSID = "your-network-name"
WIFI_PASSWORD = "your-wifi-password"

# PiKVM API Configuration
PIKVM_HOST = "192.168.1.100"     # Your PiKVM IP address (no https://)
PIKVM_USER = "admin"             # API username
PIKVM_PASS = "your-password"     # API password
TOTAL_PORTS = 8                  # Number of switch ports

# Polling interval in milliseconds
POLL_INTERVAL_MS = 2000          # Query interval (2 seconds)

# Optional: Device hostname (max 32 chars, alphanumeric and hyphens only)
HOSTNAME = "pikvm-display"

# Optional: Static IP configuration (set to None for DHCP)
STATIC_IP = None                 # e.g., "192.168.1.50"
SUBNET = "255.255.255.0"
GATEWAY = "192.168.1.1"
DNS = "192.168.1.1"

# Optional: Server IP Mapping
# Maps port number to IP address for display
# Uncomment and fill in to show server IPs
# SERVER_IPS = {
#     0: "192.168.1.10",
#     1: "192.168.1.11",
#     2: "192.168.1.12",
#     3: "192.168.1.13",
#     4: "192.168.1.14",
#     5: "192.168.1.15",
#     6: "192.168.1.16",
#     7: "192.168.1.17",
# }
