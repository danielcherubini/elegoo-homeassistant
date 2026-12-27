"""Jupiter history pixel decoding and encoded-image compatibility."""

import base64
from io import BytesIO

import pytest
from PIL import Image

from custom_components.elegoo_printer.jupiter2.thumbnail import history_thumbnails


def test_rgb565_preserves_channels_and_pixel_order():
    """Little-endian 565 pixels become a real PNG with the expected orientation."""
    record = {
        "image_b64": base64.b64encode(bytes.fromhex("00f8e0071f00ffff")).decode(),
        "image_w": 2,
        "image_h": 2,
    }
    (thumbnail,) = history_thumbnails([record])
    header, encoded = thumbnail.split(",", 1)
    assert header == "data:image/png;base64"
    with Image.open(BytesIO(base64.b64decode(encoded))) as image:
        image.load()
        assert image.format == "PNG"
        assert image.size == (2, 2)
        assert list(image.getdata()) == [
            (255, 0, 0),
            (0, 255, 0),
            (0, 0, 255),
            (255, 255, 255),
        ]


@pytest.mark.parametrize("format_name", ["JPEG", "PNG"])
def test_encoded_images_keep_their_real_mime_type(format_name):
    """Existing encoded thumbnails remain readable and are not encoded again."""
    buffer = BytesIO()
    Image.new("RGB", (2, 2), "red").save(buffer, format=format_name)
    encoded = base64.b64encode(buffer.getvalue()).decode()
    assert history_thumbnails([{"image_b64": encoded}]) == [
        f"data:image/{format_name.lower()};base64,{encoded}"
    ]


@pytest.mark.parametrize(
    ("width", "height"),
    [(None, None), (0, 1), (-1, 1), (1, 2), (True, 1), ("1", 1), (1025, 1025)],
)
def test_invalid_raw_dimensions_do_not_publish_an_image(width, height):
    """Unknown or inconsistent raw pixel layouts must not become broken images."""
    assert history_thumbnails(
        [{"image_b64": "APg=", "image_w": width, "image_h": height}]
    ) == [None]


@pytest.mark.parametrize("encoded", ["!invalid!", "/9j/", "bm90IGFuIGltYWdl"])
def test_invalid_image_content_is_ignored(encoded):
    """Invalid base64, truncated JPEGs and non-image bytes are not advertised."""
    assert history_thumbnails([{"image_b64": encoded}]) == [None]


def test_raw_pixels_can_start_with_jpeg_marker():
    """A pixel value coinciding with a file signature is still raw RGB565."""
    (thumbnail,) = history_thumbnails(
        [{"image_b64": "/9g=", "image_w": 1, "image_h": 1}]
    )
    assert thumbnail.startswith("data:image/png;base64,")
