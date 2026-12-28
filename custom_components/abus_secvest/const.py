"""Konstanten der ABUS-Secvest-Integration."""

DOMAIN = "abus_secvest"

CONF_FINGERPRINT = "fingerprint"
CONF_CODE_ARM_REQUIRED = "code_arm_required"

DEFAULT_PORT = 4433
DEFAULT_SCAN_INTERVAL = 30
# Die ABUS-App fragt etwa alle 24 s ab. Schneller wollen wir die Anlage nicht belasten.
MIN_SCAN_INTERVAL = 24
MAX_SCAN_INTERVAL = 3600
