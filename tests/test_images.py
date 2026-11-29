"""app/images.py: uploads stored in the database, not on disk.

On Vercel the filesystem is read-only, so writing an upload into
app/static/resources/ made changing a profile photo a 500. These tests pin
that uploads land in the images table, are served from it, and that nothing
is written to the static folder any more.
"""

import datetime
import io
from datetime import timedelta

import pytest

from app import db, model
from app.images import MAX_BYTES, ImageService, image_url, sniff

from .conftest import complete_profile_form

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
GIF = b"GIF89a" + b"\x00" * 64
WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 64
SOON = (datetime.datetime.now() + timedelta(days=10)).replace(
    hour=18, minute=0, second=0, microsecond=0)


@pytest.fixture
def me(client):
    client.post("/auth/signup2", data=complete_profile_form())
    return db.session.execute(
        db.select(model.User).where(model.User.auth_provider_id == "user_clerk_1")
    ).scalar_one()


@pytest.fixture
def static_files(app):
    """The files in app/static/resources/, to prove nothing new lands there."""
    import pathlib
    folder = pathlib.Path(app.static_folder) / "resources"
    return lambda: sorted(p.name for p in folder.iterdir())


def upload_photo(client, data, name="me.png"):
    return client.post("/auth/edit-profile", data={"profile_pic": (io.BytesIO(data), name)},
                       content_type="multipart/form-data")


def images():
    return db.session.execute(db.select(model.StoredImage)).scalars().all()


# --- profile photos ---------------------------------------------------------------

def test_a_profile_photo_is_stored_in_the_database_and_served(client, me, static_files):
    before = static_files()

    response = upload_photo(client, PNG)

    assert response.status_code == 302
    (image,) = images()
    assert me.profile_photo_key == image.key
    assert (image.content_type, image.data, image.uploaded_by) == ("image/png", PNG, me.id)
    assert static_files() == before                       # nothing written to disk

    page = client.get(f"/profile/{me.id}").get_data(as_text=True)
    assert f'src="/media/{image.key}"' in page
    served = client.get(f"/media/{image.key}")
    assert served.data == PNG
    assert served.mimetype == "image/png"
    assert served.headers["X-Content-Type-Options"] == "nosniff"
    assert "immutable" in served.headers["Cache-Control"]


@pytest.mark.parametrize("data, extension, content_type", [
    (PNG, ".png", "image/png"), (JPEG, ".jpg", "image/jpeg"),
    (GIF, ".gif", "image/gif"), (WEBP, ".webp", "image/webp"),
])
def test_the_type_comes_from_the_bytes_not_the_name(client, me, data, extension, content_type):
    upload_photo(client, data, name="misleading.txt")
    (image,) = images()
    assert image.key.endswith(extension) and image.content_type == content_type


@pytest.mark.parametrize("data, name", [
    (b"#!/bin/sh\nrm -rf /", "payload.png"),
    (b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', "logo.svg"),
    (b"<html><script>alert(1)</script></html>", "photo.jpg"),
])
def test_anything_that_is_not_an_image_is_refused(client, me, data, name):
    response = upload_photo(client, data, name=name)
    assert response.status_code == 302
    assert images() == []
    assert me.profile_photo_key is None


def test_an_oversized_image_is_refused(app, me):
    from werkzeug.datastructures import FileStorage
    big = FileStorage(io.BytesIO(PNG + b"\x00" * MAX_BYTES), "big.png")
    key, errors = ImageService.store(big, me)
    assert key is None and errors == ["Images must be smaller than 5 MB."]


def test_replacing_a_photo_deletes_the_old_one(client, me):
    upload_photo(client, PNG)
    old = me.profile_photo_key
    upload_photo(client, JPEG)

    assert [i.key for i in images()] == [me.profile_photo_key]
    assert old != me.profile_photo_key
    assert client.get(f"/media/{old}").status_code == 404


def test_deleting_the_account_deletes_the_photo(client, me):
    upload_photo(client, PNG)
    client.post("/auth/account", data={"confirm": "DELETE"})
    assert images() == []


def test_a_photo_chosen_at_sign_up_is_stored(client):
    client.post("/auth/signup2", data={
        **complete_profile_form(), "profile_pic": (io.BytesIO(PNG), "me.png")},
        content_type="multipart/form-data")
    user = db.session.execute(db.select(model.User)).scalar_one()
    (image,) = images()
    assert user.profile_photo_key == image.key
    # Served while still finishing sign-up, for the header.
    assert client.get(f"/media/{image.key}").status_code == 200


def test_a_refused_sign_up_leaves_no_photo_behind(client):
    form = {**complete_profile_form(gender=""), "profile_pic": (io.BytesIO(PNG), "me.png")}
    client.post("/auth/signup2", data=form, content_type="multipart/form-data")
    assert images() == []


# --- activity images -----------------------------------------------------------------

def activity_form(**extra):
    return {"title": "Lake trip", "description": "A day out.", "meeting_point": "Thwing",
            "start_at": SOON.strftime("%Y-%m-%dT%H:%M"),
            "end_at": (SOON + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"),
            "max_attendees": "5", **extra}


def test_an_activity_image_is_stored_and_shown_on_its_card(client, me, static_files):
    before = static_files()
    response = client.post("/activity", data=activity_form(
        activity_image=(io.BytesIO(JPEG), "lake.jpg")), content_type="multipart/form-data")

    assert response.status_code == 302
    activity = db.session.execute(db.select(model.Activity)).scalar_one()
    (image,) = images()
    assert activity.image_key == image.key
    assert static_files() == before
    assert f'src="/media/{image.key}"' in client.get("/").get_data(as_text=True)


def test_a_refused_activity_form_leaves_no_image_behind(client, me):
    response = client.post("/activity", data=activity_form(
        title="", activity_image=(io.BytesIO(JPEG), "lake.jpg")),
        content_type="multipart/form-data")
    assert response.status_code == 400
    assert images() == []


def test_replacing_an_activity_image_deletes_the_old_one(client, me):
    client.post("/activity", data=activity_form(activity_image=(io.BytesIO(JPEG), "a.jpg")),
                content_type="multipart/form-data")
    activity = db.session.execute(db.select(model.Activity)).scalar_one()
    old = activity.image_key

    client.post(f"/edit_activity/{activity.id}",
                data={"activity_image": (io.BytesIO(PNG), "b.png")},
                content_type="multipart/form-data")

    assert [i.key for i in images()] == [activity.image_key]
    assert activity.image_key != old


# --- serving ---------------------------------------------------------------------------

def test_default_and_committed_images_still_come_from_static(app):
    with app.test_request_context():
        assert image_url(model.DEFAULT_PROFILE_PIC) == f"/static/resources/{model.DEFAULT_PROFILE_PIC}"
        assert image_url("0123abcd.png") == "/media/0123abcd.png"
        assert image_url(None) is None


def test_media_needs_a_signed_in_user(app, client, me):
    upload_photo(client, PNG)
    app.config["_SIGNED_IN"]["signed_in"] = False
    assert client.get(f"/media/{me.profile_photo_key}").status_code == 302


def test_an_unknown_key_is_a_404(client, me):
    assert client.get("/media/doesnotexist.png").status_code == 404


def test_sniff_rejects_lookalikes():
    assert sniff(b"PNG but not really") is None
    assert sniff(b"RIFF\x00\x00\x00\x00WAVE") is None     # RIFF, but audio
    assert sniff(b"") is None


def test_uploads_work_on_a_read_only_filesystem(client, me, monkeypatch):
    """The production failure, reproduced: on Vercel any write outside /tmp
    raises EROFS. With writes made to fail like that, the upload succeeds."""
    import errno
    import os
    from werkzeug.datastructures import FileStorage

    def read_only(*args, **kwargs):
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(FileStorage, "save", read_only)
    monkeypatch.setattr(os, "makedirs", read_only)

    response = upload_photo(client, PNG)

    assert response.status_code == 302
    assert client.get(f"/media/{me.profile_photo_key}").data == PNG
