"""Einrichtung über die Oberfläche."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import (
    CONF_CODE,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    SecvestApi,
    SecvestAuthError,
    SecvestError,
    SecvestInstallerError,
)
from .const import (
    CONF_CODE_ARM_REQUIRED,
    CONF_FINGERPRINT,
    CONF_INTERNAL_MODE,
    CONF_STATUS_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_STATUS_INTERVAL,
    DOMAIN,
    INTERNAL_MODE_HOME,
    INTERNAL_MODE_NIGHT,
    MAX_SCAN_INTERVAL,
    MAX_STATUS_INTERVAL,
    MIN_SCAN_INTERVAL,
    MIN_STATUS_INTERVAL,
)
from .coordinator import SecvestConfigEntry

PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

CREDENTIALS = {
    vol.Required(CONF_USERNAME): str,
    vol.Required(CONF_PASSWORD): PASSWORD,
}
CONNECTION_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=65535)
        ),
        **CREDENTIALS,
    }
)


def _seconds(minimum: int, maximum: int) -> vol.All:
    return vol.All(
        NumberSelector(
            NumberSelectorConfig(
                min=minimum,
                max=maximum,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="s",
            )
        ),
        vol.Coerce(int),
    )


OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_INTERNAL_MODE, default=INTERNAL_MODE_HOME): SelectSelector(
            SelectSelectorConfig(
                options=[INTERNAL_MODE_HOME, INTERNAL_MODE_NIGHT],
                translation_key="internal_mode",
            )
        ),
        vol.Required(CONF_STATUS_INTERVAL, default=DEFAULT_STATUS_INTERVAL): _seconds(
            MIN_STATUS_INTERVAL, MAX_STATUS_INTERVAL
        ),
        vol.Required(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): _seconds(
            MIN_SCAN_INTERVAL, MAX_SCAN_INTERVAL
        ),
        vol.Optional(CONF_CODE): PASSWORD,
        vol.Required(CONF_CODE_ARM_REQUIRED, default=False): bool,
    }
)


async def _connect(data: dict[str, Any]) -> tuple[str | None, str | None]:
    """Prüft die Zugangsdaten mit einer Anfrage: (Fingerprint, Fehler)."""
    api = SecvestApi(
        data[CONF_HOST], data[CONF_PORT], data[CONF_USERNAME], data[CONF_PASSWORD]
    )
    try:
        async with api.sequence():
            await api.get_partitions()
    except SecvestAuthError:
        return None, "invalid_auth"
    except SecvestInstallerError:
        return None, "installer"
    except SecvestError:
        return None, "cannot_connect"
    finally:
        await api.close()
    return api.fingerprint, None


class SecvestConfigFlow(ConfigFlow, domain=DOMAIN):
    """Einrichten, ändern und neu anmelden."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: SecvestConfigEntry) -> SecvestOptionsFlow:
        """Optionen: Intervall und Code."""
        return SecvestOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Adresse und Zugangsdaten."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input[CONF_HOST] = user_input[CONF_HOST].strip()
            self._async_abort_entries_match({CONF_HOST: user_input[CONF_HOST]})
            fingerprint, error = await _connect(user_input)
            if error is None:
                return self.async_create_entry(
                    title=f"Secvest ({user_input[CONF_HOST]})",
                    data={**user_input, CONF_FINGERPRINT: fingerprint},
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                CONNECTION_SCHEMA, _without_password(user_input)
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Neue Adresse oder neue Zugangsdaten."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input[CONF_HOST] = user_input[CONF_HOST].strip()
            fingerprint, error = await _connect(user_input)
            if error is None:
                return self.async_update_reload_and_abort(
                    entry, data_updates={**user_input, CONF_FINGERPRINT: fingerprint}
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                CONNECTION_SCHEMA, _without_password(user_input or entry.data)
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Zugangsdaten abgelehnt oder Zertifikat geändert."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Fragt Benutzer und Passwort neu ab."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            fingerprint, error = await _connect({**entry.data, **user_input})
            if error is None:
                return self.async_update_reload_and_abort(
                    entry, data_updates={**user_input, CONF_FINGERPRINT: fingerprint}
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(CREDENTIALS), _without_password(user_input or entry.data)
            ),
            errors=errors,
        )


class SecvestOptionsFlow(OptionsFlowWithReload):
    """Abfrageintervall und Code für Home Assistant."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Einziger Schritt."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                OPTIONS_SCHEMA, self.config_entry.options
            ),
        )


def _without_password(data: Mapping[str, Any] | None) -> dict[str, Any]:
    return {k: v for k, v in (data or {}).items() if k != CONF_PASSWORD}
