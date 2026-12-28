"""Konstanten der ABUS-Secvest-Integration."""

DOMAIN = "abus_secvest"

CONF_FINGERPRINT = "fingerprint"
CONF_CODE_ARM_REQUIRED = "code_arm_required"

DEFAULT_PORT = 4433
DEFAULT_SCAN_INTERVAL = 30
# Der Zustand der Teilbereiche ist eine einzige kleine Anfrage. Alle 10 s bleibt
# die Verbindung offen, sodass kein neuer TLS-Handshake nötig ist.
CONF_STATUS_INTERVAL = "status_interval"
DEFAULT_STATUS_INTERVAL = 10
MIN_STATUS_INTERVAL = 5
MAX_STATUS_INTERVAL = 300
# Bremst die Abfrage, wenn die Anlage nicht antwortet.
MAX_BACKOFF = 120
# Die ABUS-App fragt etwa alle 24 s ab. Schneller wollen wir die Anlage nicht belasten.
MIN_SCAN_INTERVAL = 24
MAX_SCAN_INTERVAL = 3600
