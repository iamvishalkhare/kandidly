from app.core.storage import image_mime


def test_photos_are_labelled_by_content():
    assert image_mime(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert image_mime(b"\xff\xd8\xff\xe0\x00\x10JFIF") == "image/jpeg"  # Safari
    assert image_mime(b"\x89PNG\r\n\x1a\n") == "image/png"
