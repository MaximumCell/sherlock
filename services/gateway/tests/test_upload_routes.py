"""POST /uploads, GET /uploads/url and the signed media route."""
import io
import time
import uuid

import pytest
from sherlock_core import config
from sherlock_core.storage_local import sign

USER = "00000000-0000-4000-8000-00000000000b"
OTHER = "00000000-0000-4000-8000-00000000000c"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32
GIF = b"GIF89a" + b"\x00" * 32


def post(client, headers, data, name="photo.jpg", ctype="image/jpeg"):
    return client.post("/uploads", headers=headers, files={"file": (name, io.BytesIO(data), ctype)})


@pytest.mark.parametrize("data, ext", [(PNG, "png"), (JPG, "jpg"), (WEBP, "webp"), (GIF, "gif")])
def test_upload_stores_under_the_callers_folder(client, store, as_user, data, ext):
    r = post(client, as_user, data, name="../../evil.php")
    assert r.status_code == 201, r.text
    value = r.json()["value"]
    assert value.startswith(f"storage://media/uploads/{USER}/") and value.endswith(f".{ext}")
    assert "evil" not in value
    path = value.removeprefix("storage://media/")
    assert store.objects[("media", path)] == data


def test_upload_rejects_non_images_even_with_an_image_content_type(client, as_user):
    r = post(client, as_user, b"<?php echo 1;", name="a.jpg", ctype="image/jpeg")
    assert r.status_code == 415
    assert post(client, as_user, b"", name="a.png", ctype="image/png").status_code == 415


def test_upload_size_limit(client, as_user):
    r = post(client, as_user, PNG + b"\x00" * 8_000_000)
    assert r.status_code == 413
    assert post(client, as_user, PNG + b"\x00" * 7_000_000).status_code == 201


def test_upload_needs_a_session_and_a_file(client, as_user):
    assert client.post("/uploads", files={"file": ("a.png", PNG, "image/png")}).status_code == 401
    assert client.post("/uploads", headers=as_user).status_code == 422


def test_anonymous_upload_follows_require_sign_in(client, as_anon, monkeypatch):
    monkeypatch.setattr(config, "REQUIRE_SIGN_IN", True)
    assert post(client, as_anon, PNG).status_code == 403
    monkeypatch.setattr(config, "REQUIRE_SIGN_IN", False)
    assert post(client, as_anon, PNG).status_code == 201


def test_url_is_for_the_owner_only(client, store, as_user, as_other):
    value = post(client, as_user, PNG).json()["value"]
    r = client.get("/uploads/url", params={"value": value}, headers=as_user)
    assert r.status_code == 200 and "url" in r.json()
    assert client.get("/uploads/url", params={"value": value}, headers=as_other).status_code == 404
    assert client.get("/uploads/url", params={"value": value}).status_code == 401
    missing = f"storage://media/uploads/{USER}/{uuid.uuid4()}.png"
    assert client.get("/uploads/url", params={"value": missing}, headers=as_user).status_code == 404
    assert client.get("/uploads/url", params={"value": "storage://media/../x"}, headers=as_user).status_code == 404
    assert client.get("/uploads/url", params={"value": "https://x.test/a.png"}, headers=as_user).status_code == 404


# ----------------------------------------------------------------------------- media
def signed_path(bucket, path, ttl=3600, secret="test-secret"):
    exp = int(time.time()) + ttl
    return f"/media/{bucket}/{path}?exp={exp}&sig={sign(bucket, path, exp, secret=secret)}"


def test_media_serves_a_signed_object_with_its_content_type(client, store, as_user):
    value = post(client, as_user, PNG).json()["value"]
    path = value.removeprefix("storage://media/")
    r = client.get(signed_path("media", path))          # no Authorization: the signature is the credential
    assert r.status_code == 200 and r.content == PNG
    assert r.headers["content-type"] == "image/png"
    assert r.headers["cache-control"] == "private, max-age=3600"


def test_media_refuses_bad_expired_and_foreign_signatures(client, store):
    store.put_object("media", f"uploads/{USER}/a.png", PNG)
    path = f"uploads/{USER}/a.png"
    good = signed_path("media", path)
    assert client.get(good).status_code == 200
    assert client.get(good[:-4] + "0000").status_code == 403                      # tampered sig
    assert client.get(f"/media/media/{path}").status_code == 403                  # no signature
    assert client.get(signed_path("media", path, ttl=-5)).status_code == 403      # expired
    assert client.get(signed_path("media", path, secret="other")).status_code == 403
    exp = int(time.time()) + 60
    other = f"uploads/{OTHER}/a.png"
    assert client.get(f"/media/media/{other}?exp={exp}&sig={sign('media', path, exp, secret='test-secret')}"
                      ).status_code == 403                                        # sig for another path
    assert client.get(signed_path("media", f"uploads/{USER}/missing.png")).status_code == 404
    assert client.get(f"/media/media/uploads/%2e%2e/x.png?exp={exp}&sig=00").status_code == 403
