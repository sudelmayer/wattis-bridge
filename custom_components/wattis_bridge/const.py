"""Constants for the WattIs Bridge integration."""

DOMAIN = "wattis_bridge"

CONF_SITE_ID = "site_id"
CONF_PREFIX = "prefix"
CONF_SENSORS = "sensors"
CONF_CONTROLS = "controls"
CONF_TTL = "ttl"
CONF_MIN_INTERVAL = "min_interval"
CONF_CLIMATE_MIN = "climate_min"
CONF_CLIMATE_MAX = "climate_max"
CONF_INTERVALS = "intervals"
CONF_CONNECTION = "connection"
CONF_HOST = "host"
CONF_PORT = "port"
CONF_TLS = "tls"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_PROTOCOL = "protocol"
CONF_WS_PATH = "ws_path"
CONF_CF_ID = "cf_client_id"
CONF_CF_SECRET = "cf_client_secret"

PROTOCOL_TCP = "tcp"
PROTOCOL_WS = "websockets"
DEFAULT_WS_PATH = "/"

CONNECTION_LOCAL = "local"
CONNECTION_REMOTE = "remote"

DEFAULT_PREFIX = "standort"
DEFAULT_TTL = 60
DEFAULT_MIN_INTERVAL = 10
DEFAULT_CLIMATE_MIN = 15.0
DEFAULT_CLIMATE_MAX = 24.0
DEFAULT_PORT = 1883
DEFAULT_TLS_PORT = 8883

SENSOR_DOMAINS = ["sensor", "binary_sensor"]
CONTROL_DOMAINS = ["light", "switch", "climate"]
