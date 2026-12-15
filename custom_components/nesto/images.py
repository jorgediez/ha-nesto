"""Pictures for the panel's carousel (PROTOCOL.md section 15).

The panel asks for one picture at a time, naming the last one it got. The
pictures come from a folder the user chose in the media browser: one of Home
Assistant's own media folders, read from disk, or a folder another integration
offers, such as a photo album, fetched over HTTP. Each is turned upright, cut
to fill the size the panel asks for, and sent as a baseline JPEG, the only
kind the panel decodes.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
from io import BytesIO
import logging
from pathlib import Path
import random
import struct
from typing import Final

import aiohttp
from PIL import Image, ImageOps

from homeassistant.components import media_source
from homeassistant.components.media_player import (
    BrowseMedia,
    MediaClass,
    async_process_play_media_url,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

ORDER_NAME: Final = "name"
ORDER_SHUFFLE: Final = "shuffle"
ORDERS: Final = (ORDER_NAME, ORDER_SHUFFLE)

# The most the panel takes, decoded (section 21).
MAX_IMAGE_DATA: Final = 256 * 1024
# The biggest picture file read or fetched; larger ones are passed over.
MAX_PICTURE_FILE: Final = 30 * 1024 * 1024
# Seconds to fetch a picture from another integration.
FETCH_TIMEOUT: Final = 30.0
# The largest image a panel may ask for, each way.
MAX_SIZE: Final = 2048
# JPEG qualities tried in turn until the picture fits in MAX_IMAGE_DATA.
QUALITIES: Final = (85, 75, 65, 55, 45, 35, 25)
# Pictures tried for one request before giving up: one that can't be read is
# passed over for the next.
MAX_TRIES: Final = 5
# How deep folders are listed for the options form, and how many.
FOLDER_DEPTH: Final = 3
MAX_FOLDERS: Final = 200
# Where Home Assistant's own media folders are.
LOCAL_MEDIA: Final = f"{media_source.URI_SCHEME}{media_source.DOMAIN}"

# What Pillow raises for a file it can't read.
PICTURE_ERRORS: Final = (
    OSError,
    ValueError,
    SyntaxError,
    EOFError,
    struct.error,
    Image.DecompressionBombError,
)
# And what reading or fetching one may raise.
LOAD_ERRORS: Final = (
    HomeAssistantError,
    aiohttp.ClientError,
    TimeoutError,
    *PICTURE_ERRORS,
)


class PictureError(Exception):
    """The panel can't have a picture: `code` is the protocol's error code."""

    def __init__(self, code: str, message: str) -> None:
        """Keep the code for the answer."""
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Picture:
    """One picture in the folder."""

    media_id: str
    title: str

    @property
    def img_id(self) -> str:
        """Return the ID the panel gets: short, and no path in it."""
        return hashlib.sha256(self.media_id.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Encoded:
    """A picture ready for the panel."""

    img_id: str
    width: int
    height: int
    data: bytes


def encode(data: bytes, width: int, height: int) -> tuple[int, int, bytes]:
    """Return a picture as a baseline JPEG that fills width x height.

    Turned upright as its EXIF data says, scaled and cut to fill, and saved at
    the best quality that fits in MAX_IMAGE_DATA. Raises ValueError, or what
    Pillow raises, for a file it can't use. Runs in an executor.
    """
    with Image.open(BytesIO(data)) as image:
        # A JPEG can be decoded at 1/2, 1/4 or 1/8 of its size, which is much
        # faster for a photo; never smaller than either side asked for, which
        # might swap when the picture is turned.
        side = max(width, height)
        image.draft("RGB", (side, side))
        upright = ImageOps.exif_transpose(image).convert("RGB")
    picture = ImageOps.fit(upright, (width, height), Image.Resampling.LANCZOS)
    for quality in QUALITIES:
        out = BytesIO()
        picture.save(out, "JPEG", quality=quality, optimize=True, progressive=False)
        if out.tell() <= MAX_IMAGE_DATA:
            return picture.width, picture.height, out.getvalue()
    raise ValueError(f"doesn't fit in {MAX_IMAGE_DATA} bytes")


def _read_file(path: Path) -> bytes:
    """Read a picture from disk, unless it's too big. Runs in an executor."""
    with path.open("rb") as file:
        data = file.read(MAX_PICTURE_FILE + 1)
    if len(data) > MAX_PICTURE_FILE:
        raise ValueError(f"bigger than {MAX_PICTURE_FILE} bytes")
    return data


def _is_picture(item: BrowseMedia) -> bool:
    return not item.can_expand and (
        item.media_class == MediaClass.IMAGE
        or item.media_content_type.startswith("image/")
    )


async def async_list_pictures(hass: HomeAssistant, folder: str) -> list[Picture]:
    """Return the pictures directly in a folder, by name.

    Raises HomeAssistantError if the folder can't be browsed.
    """
    browsed = await media_source.async_browse_media(
        hass, folder, content_filter=_is_picture
    )
    pictures = [
        Picture(child.media_content_id, child.title)
        for child in browsed.children or ()
        if _is_picture(child)
    ]
    pictures.sort(key=lambda picture: (picture.title.casefold(), picture.media_id))
    return pictures


async def async_list_folders(hass: HomeAssistant) -> list[str]:
    """Return Home Assistant's own media folders, a few levels deep.

    For the options form, which also takes any other folder typed in.
    """
    folders: list[str] = []
    pending = [(LOCAL_MEDIA, 0)]
    while pending and len(folders) < MAX_FOLDERS:
        folder, depth = pending.pop(0)
        try:
            browsed = await media_source.async_browse_media(hass, folder)
        except HomeAssistantError:
            continue
        for child in browsed.children or ():
            if child.can_expand and len(folders) < MAX_FOLDERS:
                folders.append(child.media_content_id)
                if depth + 1 < FOLDER_DEPTH:
                    pending.append((child.media_content_id, depth + 1))
    return folders


class PictureFolder:
    """The carousel's pictures: one folder, gone round in order."""

    def __init__(self, hass: HomeAssistant, folder: str, order: str) -> None:
        """Initialise; the folder is read when the panel first asks."""
        self._hass = hass
        self.folder = folder
        self.order = order
        self.pictures: list[Picture] = []
        # Why the last picture couldn't be sent, and its kind: the message
        # names the picture, so diagnostics give only the kind.
        self.last_error: str | None = None
        self.last_error_type: str | None = None
        # The panel asks for one at a time; another panel's requests, or one
        # that timed out, wait their turn.
        self._lock = asyncio.Lock()

    async def async_next(self, after: str | None, width: int, height: int) -> Encoded:
        """Return the picture after `after`, or the first; raise PictureError."""
        async with self._lock:
            index = self._index_after(after)
            if index is None or index == 0:
                # Starting, or round again: the folder may have changed, and a
                # shuffled one gets a new order. Starting after a picture this
                # doesn't know yet, as after a restart, goes on from it.
                await self._async_refresh()
                index = self._index_after(after) if index is None else 0
                index = index or 0
            if not self.pictures:
                raise PictureError("no_images", f"No pictures in {self.folder}")
            tries = min(MAX_TRIES, len(self.pictures))
            for offset in range(tries):
                picture = self.pictures[(index + offset) % len(self.pictures)]
                try:
                    data = await self._async_load(picture)
                    size = await self._hass.async_add_executor_job(
                        encode, data, width, height
                    )
                except LOAD_ERRORS as err:
                    self._failed(picture, err)
                else:
                    self.last_error = self.last_error_type = None
                    return Encoded(picture.img_id, *size)
            raise PictureError(
                "no_images",
                f"None of {tries} pictures could be read: {self.last_error}",
            )

    def _index_after(self, after: str | None) -> int | None:
        """Return where the picture after `after` is, or None if not found."""
        if after is None:
            return None
        for index, picture in enumerate(self.pictures):
            if picture.img_id == after:
                return (index + 1) % len(self.pictures)
        return None

    async def _async_refresh(self) -> None:
        try:
            pictures = await async_list_pictures(self._hass, self.folder)
        except HomeAssistantError as err:
            self.last_error = f"can't open {self.folder}: {err}"
            self.last_error_type = type(err).__name__
            _LOGGER.warning("Pictures: %s", self.last_error)
            raise PictureError("internal", self.last_error) from err
        if self.order == ORDER_SHUFFLE:
            random.shuffle(pictures)
        self.pictures = pictures

    async def _async_load(self, picture: Picture) -> bytes:
        """Return a picture's file, from disk or over HTTP."""
        media = await media_source.async_resolve_media(
            self._hass, picture.media_id, None
        )
        if media.path is not None:
            return await self._hass.async_add_executor_job(_read_file, media.path)
        url = async_process_play_media_url(self._hass, media.url)
        session = async_get_clientsession(self._hass)
        async with (
            asyncio.timeout(FETCH_TIMEOUT),
            session.get(url, raise_for_status=True) as response,
        ):
            data = await response.content.read(MAX_PICTURE_FILE + 1)
        if len(data) > MAX_PICTURE_FILE:
            raise ValueError(f"bigger than {MAX_PICTURE_FILE} bytes")
        return data

    def _failed(self, picture: Picture, err: Exception) -> None:
        self.last_error = f"{picture.title}: {str(err) or type(err).__name__}"
        self.last_error_type = type(err).__name__
        _LOGGER.debug("Pictures: passing over %s", self.last_error)
