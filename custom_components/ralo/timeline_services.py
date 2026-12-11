"""Timeline services: bounded image acquisition and account-scoped posting."""
from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import voluptuous as vol
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import ZaloCallError
from .const import DOMAIN

MAX_IMAGE = 15 * 1024 * 1024
IMAGE_KEYS = ("image_path", "image_url", "image_entity", "media_content_id")


def _invalid(key):
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


async def _download(hass, url):
    if urlsplit(url).scheme.lower() not in ("http", "https"):
        raise _invalid("timeline_image_url")
    async with async_get_clientsession(hass).get(
        url, timeout=aiohttp.ClientTimeout(total=30)
    ) as response:
        response.raise_for_status()
        if response.content_length is not None and response.content_length > MAX_IMAGE:
            raise _invalid("timeline_image_size")
        data = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            data.extend(chunk)
            if len(data) > MAX_IMAGE:
                raise _invalid("timeline_image_size")
        return bytes(data)


async def _image(hass, data):
    keys = [key for key in IMAGE_KEYS if key in data]
    if len(keys) > 1:
        raise _invalid("timeline_image_conflict")
    if not keys:
        return None
    key = keys[0]
    source = data[key]
    async with asyncio.timeout(30):
        if key == "image_path":
            def read():
                # Resolve symlinks before checking HA's allowlist and opening.
                path = str(Path(source).resolve())
                if not hass.config.is_allowed_path(path):
                    raise _invalid("timeline_image_path")
                with open(path, "rb") as stream:
                    return stream.read(MAX_IMAGE + 1)
            image = await hass.async_add_executor_job(read)
        elif key == "image_entity":
            from homeassistant.components.camera import async_get_image
            if not source.startswith("camera."):
                raise _invalid("timeline_image_camera")
            image = (await async_get_image(hass, source, timeout=30)).content
        else:
            if key == "media_content_id":
                from homeassistant.components import media_source
                from homeassistant.components.media_player import async_process_play_media_url
                if not source.startswith("media-source://"):
                    raise _invalid("timeline_image_media")
                media = await media_source.async_resolve_media(hass, source, None)
                source = async_process_play_media_url(hass, media.url)
            image = await _download(hass, source)
    if not image or len(image) > MAX_IMAGE:
        raise _invalid("timeline_image_size")
    return image


def async_register_timeline_services(hass, api_for_call):
    account_schema = {
        vol.Optional("account"): cv.string,
        vol.Optional("entry_id"): cv.string,
    }

    def api(call):
        wanted = call.data.get("account")
        if not wanted:
            return api_for_call(hass, call)[1]
        for entry_id, runtime in hass.data.get(DOMAIN, {}).items():
            candidate = getattr(runtime, "api", None)
            if candidate is not None and wanted in (entry_id, candidate.account):
                if call.data.get("entry_id") and call.data["entry_id"] != entry_id:
                    raise _invalid("timeline_account")
                return candidate
        raise _invalid("timeline_account")

    async def options(call):
        try:
            return await api(call).timeline_post_options()
        except ZaloCallError as err:
            raise HomeAssistantError(str(err)) from err

    async def post(call):
        client = api(call)
        body = {"text": call.data.get("message", ""), "privacy": call.data["privacy"]}
        for key in ("typo_preset", "tags", "location", "checkin"):
            if key in call.data:
                body[key] = call.data[key]
        try:
            image = await _image(hass, call.data)
            if image is not None:
                body["type"] = "photo"
                if "typo_preset" in body or body.get("checkin"):
                    raise _invalid("timeline_photo_options")
            result = await client.timeline_post(body, image)
        except (ZaloCallError, aiohttp.ClientError, OSError, TimeoutError) as err:
            raise HomeAssistantError(str(err)) from err
        return {**result, "fid": result.get("feed_id")}

    schema = {**account_schema,
        vol.Optional("message", default=""): cv.string,
        vol.Optional("privacy", default="only_me"): vol.In(("only_me", "friends")),
        vol.Optional("typo_preset"): cv.string,
        vol.Optional("tags"): [vol.All(vol.Coerce(int), vol.Range(min=1, max=2147483647))],
        vol.Optional("location"): vol.Schema({
            vol.Required("latitude"): vol.All(vol.Coerce(float), vol.Range(min=-90, max=90)),
            vol.Required("longitude"): vol.All(vol.Coerce(float), vol.Range(min=-180, max=180)),
            vol.Required("name"): cv.string,
        }),
        vol.Optional("checkin"): cv.boolean,
        **{vol.Optional(key): cv.string for key in IMAGE_KEYS},
    }
    hass.services.async_register(DOMAIN, "timeline_post", post,
        schema=vol.Schema(schema), supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "timeline_post_options", options,
        schema=vol.Schema(account_schema), supports_response=SupportsResponse.ONLY)
