"""The carousel's pictures: the encoder, the folder, the panel's requests, the
options step, and the carousel's settings (PROTOCOL.md section 15)."""

from __future__ import annotations

import base64
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from PIL import Image
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.nesto import images
from custom_components.nesto.client import CannotConnect
from custom_components.nesto.const import (
    CONF_MODE,
    CONF_PICTURE_FOLDER,
    CONF_PICTURE_ORDER,
    MODE_MANUAL,
)
from custom_components.nesto.diagnostics import async_get_config_entry_diagnostics
from custom_components.nesto.images import (
    LOCAL_MEDIA,
    MAX_IMAGE_DATA,
    ORDER_NAME,
    ORDER_SHUFFLE,
    PictureFolder,
    encode,
)
from custom_components.nesto.room import SECTIONS
from homeassistant.components.media_source import PlayMedia
from homeassistant.components.number import DOMAIN as NUMBER_DOMAIN
from homeassistant.components.select import (
    ATTR_OPTION,
    ATTR_OPTIONS,
    DOMAIN as SELECT_DOMAIN,
    SERVICE_SELECT_OPTION,
)
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError

from .common import ClientFactory, make_hello
from .test_display import configs, entity_id

FOLDER = f"{LOCAL_MEDIA}/local/photos"
CAPS = {"beeper": True, "input": ["ring", "press"], "image_formats": ["jpeg"]}


def picture(
    size: tuple[int, int] = (64, 48),
    colour: tuple[int, int, int] = (200, 30, 30),
    kind: str = "JPEG",
    **save: Any,
) -> bytes:
    out = BytesIO()
    mode = "RGBA" if kind == "PNG" else "RGB"
    Image.new(mode, size, colour).save(out, kind, **save)
    return out.getvalue()


def opened(data: bytes) -> Image.Image:
    image = Image.open(BytesIO(data))
    image.load()
    return image


# The encoder -----------------------------------------------------------------


def test_encode_fills_the_size_as_a_baseline_jpeg() -> None:
    width, height, data = encode(picture((640, 480)), 320, 320)
    assert (width, height) == (320, 320)
    image = opened(data)
    assert image.format == "JPEG"
    assert image.size == (320, 320)
    assert not image.info.get("progressive")
    assert image.mode == "RGB"


def test_encode_takes_other_formats_and_small_pictures() -> None:
    width, height, data = encode(picture((20, 10), kind="PNG"), 320, 240)
    assert (width, height) == (320, 240)
    assert opened(data).size == (320, 240)


def test_encode_turns_a_picture_upright() -> None:
    """A landscape photo taken upright comes out cut from the portrait."""
    image = Image.new("RGB", (80, 40))
    # Left half red, right half blue, then saved as "rotate 90 to show".
    for x in range(80):
        for y in range(40):
            image.putpixel((x, y), (255, 0, 0) if x < 40 else (0, 0, 255))
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotated 90 degrees clockwise to show
    out = BytesIO()
    image.save(out, "JPEG", exif=exif, quality=95)
    _, _, data = encode(out.getvalue(), 40, 80)
    shown = opened(data)
    top, bottom = shown.getpixel((20, 5)), shown.getpixel((20, 75))
    assert top[0] > 200 > top[2]  # red on top
    assert bottom[2] > 200 > bottom[0]  # blue below


def test_encode_lowers_the_quality_until_it_fits() -> None:
    noise = Image.frombytes("RGB", (900, 900), bytes(range(256)) * 9492 + b"\0" * 252)
    out = BytesIO()
    noise.save(out, "PNG")
    _, _, data = encode(out.getvalue(), 900, 900)
    assert len(data) <= MAX_IMAGE_DATA


def test_encode_gives_up_on_what_cant_fit() -> None:
    with (
        patch.object(images, "MAX_IMAGE_DATA", 10),
        pytest.raises(ValueError, match="doesn't fit"),
    ):
        encode(picture(), 32, 32)


@pytest.mark.parametrize("data", [b"", b"not a picture", picture()[:200]])
def test_encode_refuses_a_broken_file(data: bytes) -> None:
    with pytest.raises(images.PICTURE_ERRORS):
        encode(data, 32, 32)


# The panel's requests --------------------------------------------------------


@pytest.fixture
def media(hass: HomeAssistant, tmp_path: Path) -> Path:
    """Home Assistant's media folder, with three pictures in photos/."""
    hass.config.media_dirs = {"local": str(tmp_path)}
    photos = tmp_path / "photos"
    (photos / "inside").mkdir(parents=True)
    (photos / "b.jpg").write_bytes(picture(colour=(0, 200, 0)))
    (photos / "a.png").write_bytes(picture(kind="PNG"))
    (photos / "c.jpg").write_bytes(picture(colour=(0, 0, 200)))
    (photos / "notes.txt").write_text("not a picture")
    (photos / "inside" / "deeper.jpg").write_bytes(picture())
    (tmp_path / "empty").mkdir()
    return photos


async def set_up(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    clients: ClientFactory,
    caps: dict[str, Any] | None = None,
    **options: Any,
) -> MockConfigEntry:
    clients.hello = make_hello(caps=CAPS if caps is None else caps)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options=options)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.fixture
async def carousel(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    clients: ClientFactory,
    media: Path,
) -> MockConfigEntry:
    """A panel that shows pictures, with the photos folder chosen."""
    entry = await set_up(
        hass,
        config_entry,
        clients,
        **{CONF_PICTURE_FOLDER: FOLDER, CONF_PICTURE_ORDER: ORDER_NAME},
    )
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


_ids = iter(range(100, 1000))


async def ask(
    hass: HomeAssistant, clients: ClientFactory, **fields: Any
) -> dict[str, Any]:
    """Ask for a picture as the panel does; return the answer's arguments."""
    request = {
        "t": "image",
        "id": next(_ids),
        "source": "carousel",
        "width": 320,
        "height": 320,
        **fields,
    }
    request = {key: value for key, value in request.items() if value is not None}
    respond: AsyncMock = clients.last.respond
    respond.reset_mock()
    clients.last.on_message(request)
    await hass.async_block_till_done(wait_background_tasks=True)
    respond.assert_awaited_once()
    args, kwargs = respond.call_args
    assert args[0] == request["id"]
    if len(args) > 1:
        return {"error": args[1]}
    return kwargs["image"]


def colour_of(image: dict[str, Any]) -> tuple[int, int, int]:
    return opened(base64.b64decode(image["data"])).getpixel((160, 160))


async def test_the_carousel_goes_round_by_name(
    hass: HomeAssistant, carousel: MockConfigEntry, clients: ClientFactory
) -> None:
    first = await ask(hass, clients)
    assert first["format"] == "jpeg"
    assert (first["width"], first["height"]) == (320, 320)
    assert len(base64.b64decode(first["data"])) <= MAX_IMAGE_DATA
    second = await ask(hass, clients, after=first["img_id"])
    third = await ask(hass, clients, after=second["img_id"])
    again = await ask(hass, clients, after=third["img_id"])
    # a.png red, b.jpg green, c.jpg blue; not the text file or the folder inside.
    assert colour_of(first)[0] > 150
    assert colour_of(second)[1] > 150
    assert colour_of(third)[2] > 150
    assert again["img_id"] == first["img_id"]
    assert len({first["img_id"], second["img_id"], third["img_id"]}) == 3
    assert "photos" not in first["img_id"]


async def test_the_carousel_takes_the_size_asked_for(
    hass: HomeAssistant, carousel: MockConfigEntry, clients: ClientFactory
) -> None:
    image = await ask(hass, clients, width=240, height=160)
    assert (image["width"], image["height"]) == (240, 160)
    assert opened(base64.b64decode(image["data"])).size == (240, 160)


async def test_an_unknown_picture_starts_from_the_top(
    hass: HomeAssistant, carousel: MockConfigEntry, clients: ClientFactory
) -> None:
    first = await ask(hass, clients)
    assert (await ask(hass, clients, after="gone"))["img_id"] == first["img_id"]


async def test_the_folder_is_read_again_each_round(
    hass: HomeAssistant, carousel: MockConfigEntry, clients: ClientFactory, media: Path
) -> None:
    first = await ask(hass, clients)
    second = await ask(hass, clients, after=first["img_id"])
    (media / "d.jpg").write_bytes(picture())
    third = await ask(hass, clients, after=second["img_id"])
    # Not yet: d.jpg joins when the carousel goes round again.
    assert (await ask(hass, clients, after=third["img_id"]))["img_id"] == first[
        "img_id"
    ]
    seen = {first["img_id"]}
    after = first["img_id"]
    for _ in range(3):
        after = (await ask(hass, clients, after=after))["img_id"]
        seen.add(after)
    assert len(seen) == 4


async def test_a_picture_that_cant_be_read_is_passed_over(
    hass: HomeAssistant, carousel: MockConfigEntry, clients: ClientFactory, media: Path
) -> None:
    (media / "a.png").write_bytes(b"broken")
    first = await ask(hass, clients)
    assert colour_of(first)[1] > 150  # b.jpg
    pictures = carousel.runtime_data.pictures
    assert pictures.last_error is None


async def test_no_picture_that_can_be_read(
    hass: HomeAssistant, carousel: MockConfigEntry, clients: ClientFactory, media: Path
) -> None:
    for name in ("a.png", "b.jpg", "c.jpg"):
        (media / name).write_bytes(b"broken")
    assert await ask(hass, clients) == {"error": "no_images"}
    assert carousel.runtime_data.pictures.last_error.startswith("c.jpg")


async def test_shuffled(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    clients: ClientFactory,
    media: Path,
) -> None:
    await set_up(
        hass,
        config_entry,
        clients,
        **{CONF_PICTURE_FOLDER: FOLDER, CONF_PICTURE_ORDER: ORDER_SHUFFLE},
    )
    with patch.object(images.random, "shuffle", lambda items: items.reverse()):
        first = await ask(hass, clients)
    assert colour_of(first)[2] > 150  # c.jpg first
    await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    "fields",
    [
        {"source": "album_art"},
        {"source": None},
        {"width": 0},
        {"height": 4096},
        {"width": "320"},
        {"width": True},
        {"after": 5},
    ],
)
async def test_a_bad_request(
    hass: HomeAssistant,
    carousel: MockConfigEntry,
    clients: ClientFactory,
    fields: dict[str, Any],
) -> None:
    assert await ask(hass, clients, **fields) == {"error": "bad_request"}


async def test_no_folder_chosen(
    hass: HomeAssistant, init_integration: MockConfigEntry, clients: ClientFactory
) -> None:
    assert init_integration.runtime_data.pictures is None
    assert await ask(hass, clients) == {"error": "no_images"}


async def test_an_empty_folder(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    clients: ClientFactory,
    media: Path,
) -> None:
    await set_up(
        hass,
        config_entry,
        clients,
        **{CONF_PICTURE_FOLDER: f"{LOCAL_MEDIA}/local/empty"},
    )
    assert await ask(hass, clients) == {"error": "no_images"}
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_folder_thats_gone(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    clients: ClientFactory,
    media: Path,
) -> None:
    await set_up(
        hass,
        config_entry,
        clients,
        **{CONF_PICTURE_FOLDER: f"{LOCAL_MEDIA}/local/gone"},
    )
    assert await ask(hass, clients) == {"error": "internal"}
    assert config_entry.runtime_data.pictures.last_error_type is not None
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_picture_that_cant_be_sent(
    hass: HomeAssistant, carousel: MockConfigEntry, clients: ClientFactory
) -> None:
    clients.last.respond.side_effect = CannotConnect("closed")
    clients.last.on_message(
        {"t": "image", "id": 1, "source": "carousel", "width": 32, "height": 32}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    clients.last.respond.assert_awaited_once()
    assert carousel.state is ConfigEntryState.LOADED


async def test_pictures_from_another_integration(
    hass: HomeAssistant,
    carousel: MockConfigEntry,
    clients: ClientFactory,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A picture with no file on disk is fetched from its URL."""
    aioclient_mock.get("http://photos.test/1.jpg", content=picture(colour=(0, 0, 250)))
    aioclient_mock.get("http://photos.test/2.jpg", status=404)
    pictures = carousel.runtime_data.pictures
    listed = [
        images.Picture("media-source://photos/1", "1"),
        images.Picture("media-source://photos/2", "2"),
    ]

    async def resolve(_hass: HomeAssistant, media_id: str, _target: Any) -> PlayMedia:
        return PlayMedia(f"http://photos.test/{media_id[-1]}.jpg", "image/jpeg")

    with (
        patch.object(images, "async_list_pictures", AsyncMock(return_value=listed)),
        patch.object(images.media_source, "async_resolve_media", resolve),
    ):
        first = await ask(hass, clients)
        assert colour_of(first)[2] > 150
        # 2 can't be fetched, so 1 comes again.
        assert (await ask(hass, clients, after=first["img_id"]))["img_id"] == first[
            "img_id"
        ]
    assert pictures.last_error is None


async def test_a_picture_too_big_to_fetch(
    hass: HomeAssistant,
    carousel: MockConfigEntry,
    clients: ClientFactory,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.get("http://photos.test/1.jpg", content=picture())
    listed = [images.Picture("media-source://photos/1", "1")]

    async def resolve(_hass: HomeAssistant, media_id: str, _target: Any) -> PlayMedia:
        return PlayMedia("http://photos.test/1.jpg", "image/jpeg")

    with (
        patch.object(images, "MAX_PICTURE_FILE", 10),
        patch.object(images, "async_list_pictures", AsyncMock(return_value=listed)),
        patch.object(images.media_source, "async_resolve_media", resolve),
    ):
        assert await ask(hass, clients) == {"error": "no_images"}
    assert "bigger than" in carousel.runtime_data.pictures.last_error


async def test_a_file_too_big_to_read(
    hass: HomeAssistant, carousel: MockConfigEntry, clients: ClientFactory
) -> None:
    with patch.object(images, "MAX_PICTURE_FILE", 10):
        assert await ask(hass, clients) == {"error": "no_images"}


async def test_media_source_fails(hass: HomeAssistant, media: Path) -> None:
    folder = PictureFolder(hass, FOLDER, ORDER_NAME)
    with (
        patch.object(
            images.media_source,
            "async_browse_media",
            AsyncMock(side_effect=HomeAssistantError("no media source")),
        ),
        pytest.raises(images.PictureError) as caught,
    ):
        await folder.async_next(None, 32, 32)
    assert caught.value.code == "internal"
    with patch.object(
        images.media_source,
        "async_browse_media",
        AsyncMock(side_effect=HomeAssistantError("no media source")),
    ):
        assert await images.async_list_folders(hass) == []


async def test_diagnostics_name_no_folder_or_picture(
    hass: HomeAssistant, carousel: MockConfigEntry, clients: ClientFactory
) -> None:
    await ask(hass, clients)
    result = await async_get_config_entry_diagnostics(hass, carousel)
    assert result["pictures"] == {
        "local": True,
        "order": ORDER_NAME,
        "count": 3,
        "last_error": None,
    }
    assert "photos" not in str(result)


# The options step ------------------------------------------------------------


async def open_pictures(hass: HomeAssistant, entry: MockConfigEntry) -> dict:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["items", "pictures"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "pictures"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "pictures"
    return result


def suggested(result: dict) -> dict[str, Any]:
    return {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
    }


async def test_options_list_the_media_folders(
    hass: HomeAssistant, media: Path, init_integration: MockConfigEntry
) -> None:
    result = await open_pictures(hass, init_integration)
    assert suggested(result) == {CONF_PICTURE_FOLDER: "", CONF_PICTURE_ORDER: "name"}
    selector = result["data_schema"].schema[CONF_PICTURE_FOLDER].config
    assert selector["custom_value"] is True
    assert sorted(
        (option["value"], option["label"]) for option in selector["options"]
    ) == [
        (f"{LOCAL_MEDIA}/local/empty", "local/empty"),
        (f"{LOCAL_MEDIA}/local/photos", "local/photos"),
        (f"{LOCAL_MEDIA}/local/photos/inside", "local/photos/inside"),
    ]


async def test_options_save_the_folder_and_keep_the_items(
    hass: HomeAssistant, media: Path, init_integration: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(
        init_integration, options={CONF_MODE: MODE_MANUAL, "lights": ["light.lamp"]}
    )
    result = await open_pictures(hass, init_integration)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_PICTURE_FOLDER: f" {FOLDER} ", CONF_PICTURE_ORDER: ORDER_SHUFFLE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert init_integration.options == {
        CONF_MODE: MODE_MANUAL,
        "lights": ["light.lamp"],
        CONF_PICTURE_FOLDER: FOLDER,
        CONF_PICTURE_ORDER: ORDER_SHUFFLE,
    }
    pictures = init_integration.runtime_data.pictures
    assert (pictures.folder, pictures.order) == (FOLDER, ORDER_SHUFFLE)
    # The form shows what was saved.
    assert suggested(await open_pictures(hass, init_integration)) == {
        CONF_PICTURE_FOLDER: FOLDER,
        CONF_PICTURE_ORDER: ORDER_SHUFFLE,
    }


async def test_options_take_no_folder(
    hass: HomeAssistant, media: Path, init_integration: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(
        init_integration, options={CONF_PICTURE_FOLDER: FOLDER}
    )
    result = await open_pictures(hass, init_integration)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_PICTURE_ORDER: ORDER_NAME}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert init_integration.options[CONF_PICTURE_FOLDER] == ""
    assert init_integration.runtime_data.pictures is None


@pytest.mark.parametrize(
    ("folder", "error"),
    [
        (f"{LOCAL_MEDIA}/local/gone", "folder_not_found"),
        ("not a media source id", "folder_not_found"),
        (f"{LOCAL_MEDIA}/local/empty", "no_pictures"),
    ],
)
async def test_options_refuse_a_folder_with_no_pictures(
    hass: HomeAssistant,
    media: Path,
    init_integration: MockConfigEntry,
    folder: str,
    error: str,
) -> None:
    result = await open_pictures(hass, init_integration)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_PICTURE_FOLDER: folder, CONF_PICTURE_ORDER: ORDER_NAME},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_PICTURE_FOLDER: error}
    assert suggested(result)[CONF_PICTURE_FOLDER] == folder


async def test_saving_the_items_keeps_the_pictures(
    hass: HomeAssistant, media: Path, init_integration: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(
        init_integration,
        options={CONF_PICTURE_FOLDER: FOLDER, CONF_PICTURE_ORDER: ORDER_SHUFFLE},
    )
    result = await hass.config_entries.options.async_init(init_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "items"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_MODE: MODE_MANUAL}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {name: {} for name in SECTIONS}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert init_integration.options[CONF_PICTURE_FOLDER] == FOLDER
    assert init_integration.options[CONF_PICTURE_ORDER] == ORDER_SHUFFLE
    assert init_integration.options[CONF_MODE] == MODE_MANUAL


# The carousel's settings -----------------------------------------------------


async def test_a_panel_without_pictures_isnt_offered_the_carousel(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    mode = hass.states.get(
        entity_id(hass, init_integration, SELECT_DOMAIN, "standby_mode")
    )
    assert mode.attributes[ATTR_OPTIONS] == ["clock", "off"]
    for domain, key in (
        (NUMBER_DOMAIN, "standby_carousel_interval_s"),
        (SWITCH_DOMAIN, "standby_carousel_clock"),
    ):
        state = hass.states.get(entity_id(hass, init_integration, domain, key))
        assert state.state == STATE_UNAVAILABLE


async def test_a_panel_with_pictures_is_offered_the_carousel(
    hass: HomeAssistant, carousel: MockConfigEntry, clients: ClientFactory
) -> None:
    mode = entity_id(hass, carousel, SELECT_DOMAIN, "standby_mode")
    assert hass.states.get(mode).attributes[ATTR_OPTIONS] == [
        "clock",
        "carousel",
        "off",
    ]
    interval = entity_id(hass, carousel, NUMBER_DOMAIN, "standby_carousel_interval_s")
    clock = entity_id(hass, carousel, SWITCH_DOMAIN, "standby_carousel_clock")
    assert hass.states.get(interval).state == "15"
    assert hass.states.get(clock).state == "on"

    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: mode, ATTR_OPTION: "carousel"},
        blocking=True,
    )
    await hass.services.async_call(
        NUMBER_DOMAIN,
        "set_value",
        {ATTR_ENTITY_ID: interval, "value": 60},
        blocking=True,
    )
    await hass.services.async_call(
        SWITCH_DOMAIN, "turn_off", {ATTR_ENTITY_ID: clock}, blocking=True
    )
    standby = configs(clients)[-1]["standby"]
    assert standby["mode"] == "carousel"
    assert standby["carousel"] == {"interval_s": 60, "clock": False}


async def test_the_carousel_stays_shown_once_chosen(
    hass: HomeAssistant, config_entry: MockConfigEntry, clients: ClientFactory
) -> None:
    """A panel back on older firmware keeps the chosen mode listed."""
    await set_up(hass, config_entry, clients, caps={"beeper": True})
    coordinator = config_entry.runtime_data
    coordinator.settings.set(("standby", "mode"), "carousel")
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    mode = hass.states.get(entity_id(hass, config_entry, SELECT_DOMAIN, "standby_mode"))
    assert mode.state == "carousel"
    assert "carousel" in mode.attributes[ATTR_OPTIONS]
    await hass.config_entries.async_unload(config_entry.entry_id)
