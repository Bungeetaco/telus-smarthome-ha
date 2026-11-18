"""Config flow for TELUS SmartHome+ (headless email/password login)."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import TelusApiError, TelusAuthError, TelusSmartHomeApi
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_AUTH_DOMAIN,
    CONF_AUTO_SAVE,
    CONF_BRIDGE_TOKEN,
    CONF_BRIDGE_URL,
    CONF_HOUSEHOLD_ID,
    CONF_KEEP_DAYS,
    CONF_PASSWORD,
    CONF_PROFILE_ID,
    CONF_REFRESH_TOKEN,
    CONF_SAVE_FOLDER,
    CONF_USERNAME,
    DEFAULT_AUTH_DOMAIN,
    DEFAULT_KEEP_DAYS,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


class TelusConfigFlow(ConfigFlow, domain=DOMAIN):
    """Email/password login, like a typical cloud integration."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return TelusOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            session = async_get_clientsession(self.hass)
            api = TelusSmartHomeApi(
                session,
                username=user_input[CONF_USERNAME],
                password=user_input[CONF_PASSWORD],
                auth_domain=user_input.get(CONF_AUTH_DOMAIN, DEFAULT_AUTH_DOMAIN),
            )
            bridge = (user_input.get(CONF_BRIDGE_URL) or "").strip()
            if bridge and not await _bridge_reachable(self.hass, bridge):
                errors[CONF_BRIDGE_URL] = "bridge_unreachable"
            try:
                if not errors:
                    await api.async_login()
                    await api.async_bootstrap()
            except TelusAuthError as err:
                _LOGGER.warning("Login failed: %s", err)
                errors["base"] = "invalid_auth"
            except TelusApiError as err:
                _LOGGER.warning("API error during login: %s", err)
                errors["base"] = "cannot_connect"
            if not errors:
                await self.async_set_unique_id(api.household_id or user_input[CONF_USERNAME])
                self._abort_if_unique_id_configured()
                tokens = api.tokens
                return self.async_create_entry(
                    title=f"TELUS SmartHome+ ({user_input[CONF_USERNAME]})",
                    data={
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_AUTH_DOMAIN: user_input.get(
                            CONF_AUTH_DOMAIN, DEFAULT_AUTH_DOMAIN
                        ),
                        CONF_ACCESS_TOKEN: tokens["access_token"],
                        CONF_REFRESH_TOKEN: tokens["refresh_token"],
                        CONF_PROFILE_ID: api.profile_id,
                        CONF_HOUSEHOLD_ID: api.household_id,
                        CONF_BRIDGE_URL: bridge or None,
                    },
                )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME): str,
                    vol.Required(CONF_PASSWORD): str,
                    vol.Optional(CONF_AUTH_DOMAIN, default=DEFAULT_AUTH_DOMAIN): str,
                    vol.Optional(CONF_BRIDGE_URL): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """The stored password was rejected (coordinator: ConfigEntryAuthFailed).

        Without this step HA starts no reauth flow at all, and the entry stays
        dead with no prompt until it is deleted and re-added."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])

        if user_input is not None:
            api = TelusSmartHomeApi(
                async_get_clientsession(self.hass),
                username=entry.data.get(CONF_USERNAME),
                password=user_input[CONF_PASSWORD],
                auth_domain=entry.data.get(CONF_AUTH_DOMAIN, DEFAULT_AUTH_DOMAIN),
            )
            try:
                await api.async_login()
            except TelusAuthError as err:
                _LOGGER.warning("Login failed: %s", err)
                errors["base"] = "invalid_auth"
            except TelusApiError as err:
                _LOGGER.warning("API error during login: %s", err)
                errors["base"] = "cannot_connect"
            if not errors:
                tokens = api.tokens
                return self.async_update_reload_and_abort(
                    entry,
                    data={
                        **entry.data,
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_ACCESS_TOKEN: tokens["access_token"],
                        CONF_REFRESH_TOKEN: tokens["refresh_token"],
                    },
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            description_placeholders={
                "username": entry.data.get(CONF_USERNAME) or ""
            },
            errors=errors,
        )


class TelusOptionsFlow(OptionsFlowWithReload):
    """Bridge URL + recorded-clip saving options.

    WithReload instead of an update listener in __init__.py: with a listener
    the reauth step's async_update_reload_and_abort reloads the entry twice,
    and HA 2026.12 stops accepting that pairing."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            folder = (user_input.get(CONF_SAVE_FOLDER) or "").strip()
            user_input[CONF_SAVE_FOLDER] = folder
            bridge = (user_input.get(CONF_BRIDGE_URL) or "").strip()
            user_input[CONF_BRIDGE_URL] = bridge
            user_input[CONF_BRIDGE_TOKEN] = (user_input.get(CONF_BRIDGE_TOKEN) or "").strip()
            if folder:
                # Same rule the saver applies on every use (clips.save_base);
                # checked first so the write probe never creates a directory
                # outside the media tree.
                from .clips import save_base

                try:
                    await self.hass.async_add_executor_job(
                        save_base, self.hass, folder
                    )
                except ValueError:
                    errors[CONF_SAVE_FOLDER] = "outside_media"
                else:
                    if not await self.hass.async_add_executor_job(
                        _can_write, folder
                    ):
                        errors[CONF_SAVE_FOLDER] = "cannot_write"
            if bridge and not await _bridge_reachable(self.hass, bridge):
                errors[CONF_BRIDGE_URL] = "bridge_unreachable"
            if not errors:
                return self.async_create_entry(title="", data=user_input)

        opts = self.config_entry.options
        current = opts.get(
            CONF_BRIDGE_URL, self.config_entry.data.get(CONF_BRIDGE_URL, "")
        )
        return self.async_show_form(
            step_id="init",
            errors=errors,
            data_schema=vol.Schema(
                {
                    # suggested_value, not default: the frontend omits an
                    # emptied optional text field, and a default would put the
                    # old value straight back, so these could never be cleared.
                    vol.Optional(
                        CONF_BRIDGE_URL,
                        description={"suggested_value": current or ""},
                    ): str,
                    vol.Optional(
                        CONF_BRIDGE_TOKEN,
                        description={
                            "suggested_value": opts.get(CONF_BRIDGE_TOKEN, "")
                        },
                    ): str,
                    vol.Optional(
                        CONF_AUTO_SAVE, default=opts.get(CONF_AUTO_SAVE, False)
                    ): bool,
                    vol.Optional(
                        CONF_SAVE_FOLDER,
                        description={
                            "suggested_value": opts.get(CONF_SAVE_FOLDER, "")
                        },
                    ): str,
                    vol.Optional(
                        CONF_KEEP_DAYS,
                        default=opts.get(CONF_KEEP_DAYS, DEFAULT_KEEP_DAYS),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=3650)),
                }
            ),
        )


async def _bridge_reachable(hass, url: str) -> bool:
    """GET {url}/health within 5 s. The #1 support issue was a bridge URL that
    pointed at a loopback-only or unreachable host; catch it at config time."""
    import asyncio

    import aiohttp

    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    try:
        async with asyncio.timeout(5):
            async with async_get_clientsession(hass).get(
                f"{url.rstrip('/')}/health"
            ) as resp:
                return resp.status in (200, 503)  # 503 = bridge up but sick
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        _LOGGER.warning("Camera bridge %s not reachable: %s", url, err)
        return False


def _can_write(folder: str) -> bool:
    """True if we can create `folder` and write a file in it."""
    import os

    try:
        os.makedirs(folder, exist_ok=True)
        probe = os.path.join(folder, ".telus_write_test")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False
