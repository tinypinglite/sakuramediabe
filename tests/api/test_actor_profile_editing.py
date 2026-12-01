from io import BytesIO

from PIL import Image as PillowImage

from src.config.config import settings
from src.model import Actor, Image


def _png_bytes() -> bytes:
    output = BytesIO()
    PillowImage.new("RGB", (12, 8), (120, 30, 30)).save(output, format="PNG")
    return output.getvalue()


def _gif_bytes() -> bytes:
    output = BytesIO()
    PillowImage.new("P", (12, 8), 1).save(output, format="GIF")
    return output.getvalue()


def test_actor_display_name_and_profile_patching(client, auth_headers):
    actor = Actor.create(name="来源名称", alias_name="来源别名", gender=1)

    initial = client.get(f"/actors/{actor.id}", headers=auth_headers)
    assert initial.status_code == 200 and initial.json()["display_name"] == "来源名称"

    patched = client.patch(
        f"/actors/{actor.id}",
        headers=auth_headers,
        json={
            "display_name_override": "我的显示名",
            "birthday": "1998-04-12",
            "height_cm": 160,
        },
    )
    assert patched.status_code == 200
    payload = patched.json()
    assert payload["display_name"] == "我的显示名"
    assert payload["name"] == "来源名称"
    assert payload["gender"] == 1
    assert payload["birthday"] == "1998-04-12"
    assert payload["height_cm"] == 160
    assert payload["mutation_revision"] == 1
    assert payload["manual_fields"] == ["birthday", "height_cm"]

    # 仅改本地显示名不递增 mutation_revision，采用 last-write-wins。
    renamed = client.patch(
        f"/actors/{actor.id}",
        headers=auth_headers,
        json={"display_name_override": "第二次"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["display_name"] == "第二次"
    assert renamed.json()["mutation_revision"] == 1


def test_actor_profile_image_upload_clear_and_reject_gif(
    client, auth_headers, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path / "assets"))
    source_image = Image.create(origin="actors/source.webp")
    actor = Actor.create(name="演员", profile_image=source_image)

    upload = client.put(
        f"/actors/{actor.id}/profile-image",
        headers=auth_headers,
        files={"file": ("avatar.png", _png_bytes(), "image/png")},
    )
    assert upload.status_code == 200
    uploaded = upload.json()
    assert uploaded["has_profile_image_override"] is True
    assert uploaded["profile_image"]["origin"].startswith("/files/images/actors/manual/")
    override = Actor.get_by_id(actor.id).profile_image_override
    assert override is not None and (tmp_path / "assets" / override.origin).is_file()

    cleared = client.delete(f"/actors/{actor.id}/profile-image", headers=auth_headers)
    assert cleared.status_code == 200
    assert cleared.json()["has_profile_image_override"] is False
    assert cleared.json()["profile_image"]["id"] == source_image.id
    assert Image.get_or_none(Image.id == override.id) is None
    assert not (tmp_path / "assets" / override.origin).exists()

    rejected = client.put(
        f"/actors/{actor.id}/profile-image",
        headers=auth_headers,
        files={"file": ("avatar.gif", _gif_bytes(), "image/gif")},
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "invalid_actor_profile_image"
