"""Uploaded images, stored in the database: ImageService.

The design's ImageService, which auth._save_profile_pic and
main._save_activity_image used to stand in for by writing files into
app/static/resources/. That cannot work in the deployment: Vercel's
filesystem is read-only apart from /tmp, and /tmp does not outlive the
function instance, so every upload there was a 500 (and would have vanished
anyway). Storing the bytes in PostgreSQL (model.StoredImage) needs no extra
service or credentials and behaves the same locally, in tests and on Vercel.

The key stays what Activity.image_key and User.profile_photo_key already
hold -- a random hex name with the extension -- so nothing else in the
schema changes. image_url() serves a key from app/static/resources/ when
that file exists (the default photos, and images committed before this),
and from main.media otherwise.

NFR-SECU-008:
  - The key is random, never the uploaded name.
  - The type is decided by the file's own first bytes, not its name or the
    browser's Content-Type, and only PNG, JPEG, GIF and WEBP are accepted.
    SVG is not, because it can carry script.
  - Served with that type and X-Content-Type-Options: nosniff.
  - Decoded and re-encoded as WEBP, so what is stored is only pixels: EXIF
    (including GPS, NFR-REL-001), comments and anything appended to the file
    are dropped. The EXIF orientation is applied first, so a phone photo
    still stands the right way up without it.
"""

import io
import os
import uuid
from functools import lru_cache

from flask import current_app, url_for
from PIL import Image, ImageOps

from . import db
from . import model

# Uploads are capped by MAX_CONTENT_LENGTH (5 MB) for the whole request;
# this is the same limit per image, checked again here in case that changes.
MAX_BYTES = 5 * 1024 * 1024

# (magic bytes test, extension, content type)
_SIGNATURES = (
    (lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"), ".png", "image/png"),
    (lambda b: b.startswith(b"\xff\xd8\xff"), ".jpg", "image/jpeg"),
    (lambda b: b[:6] in (b"GIF87a", b"GIF89a"), ".gif", "image/gif"),
    (lambda b: b[:4] == b"RIFF" and b[8:12] == b"WEBP", ".webp", "image/webp"),
)

NOT_AN_IMAGE = "Images must be a PNG, JPG, GIF or WEBP file."

# Far larger than any photo needs; refuses a small file that decodes to an
# enormous image (a decompression bomb) before it is decoded.
MAX_PIXELS = 40_000_000


def sniff(data):
    """(extension, content type) from the file's own bytes, or None."""
    for test, extension, content_type in _SIGNATURES:
        if test(data):
            return extension, content_type
    return None


@lru_cache(maxsize=1024)
def _is_static(static_folder, key):
    return os.path.isfile(os.path.join(static_folder, "resources", key))


def image_url(key):
    """Where the browser fetches an image key from (a Jinja global too)."""
    if not key:
        return None
    if _is_static(current_app.static_folder, key):
        return url_for("static", filename="resources/" + key)
    return url_for("main.media", key=key)


def reencode(data):
    """The image in data re-encoded as WEBP with no metadata, or None when
    it cannot be decoded. Animated GIF and WEBP keep their frames."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > MAX_PIXELS:
                return None
            animated = getattr(image, "n_frames", 1) > 1
            out = io.BytesIO()
            if animated:
                # Frames are copied as decoded; save() writes no EXIF or XMP
                # unless it is passed, so none is carried over.
                image.save(out, "WEBP", save_all=True, quality=85,
                           duration=image.info.get("duration", 100),
                           loop=image.info.get("loop", 0))
            else:
                image = ImageOps.exif_transpose(image)
                if image.mode not in ("RGB", "RGBA"):
                    image = image.convert("RGBA" if image.has_transparency_data else "RGB")
                image.save(out, "WEBP", quality=85)
            return out.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        # Pillow's errors for truncated, corrupt or unsupported files.
        return None


class ImageService:

    @staticmethod
    def store(upload, uploader):
        """Store an uploaded file. Returns (key, errors).

        Joins the caller's transaction and does not commit, so an upload
        that comes with a refused form is rolled back with it instead of
        being left behind.
        """
        data = upload.read(MAX_BYTES + 1)
        if not data:
            return None, ["That file is empty."]
        if len(data) > MAX_BYTES:
            return None, ["Images must be smaller than 5 MB."]
        # The signature check refuses obvious non-images (SVG, HTML, scripts)
        # without handing them to a decoder at all.
        if sniff(data) is None:
            return None, [NOT_AN_IMAGE]
        data = reencode(data)
        if data is None:
            return None, [NOT_AN_IMAGE]

        key = f"{uuid.uuid4().hex}.webp"
        db.session.add(model.StoredImage(
            key=key, content_type="image/webp", data=data, size=len(data),
            uploaded_by=uploader.id if uploader is not None else None))
        return key, []

    @staticmethod
    def get(key):
        return db.session.get(model.StoredImage, key)

    @staticmethod
    def discard(key):
        """Delete a stored image that is no longer used. Static files and
        unknown keys are left alone. Joins the caller's transaction."""
        image = db.session.get(model.StoredImage, key) if key else None
        if image is not None:
            db.session.delete(image)
