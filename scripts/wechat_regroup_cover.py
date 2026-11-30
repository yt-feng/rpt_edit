"""Bind an editor-selected WeChat cover to reproducible permanent material."""
import base64
import hashlib
import html
import io
import json
from urllib.parse import urlsplit, urlunsplit

from PIL import Image, ImageOps

from push_portal_translated_to_wechat_drafts import parse_wechat_json, post_wechat_json, wechat_image_url_identity

MAX_BYTES = 8 * 1024 * 1024
MATERIAL_API = "https://api.weixin.qq.com/cgi-bin/material/"


def require(value, reason):
    if not value:
        raise ValueError(reason)


def response_bytes(response):
    require(response.status_code == 200, "cover_read_http_failed")
    data = bytearray()
    for chunk in response.iter_content(65536):
        data.extend(chunk)
        require(len(data) <= MAX_BYTES, "cover_image_too_large")
    return bytes(data)


def live_bytes(session, url, timeout):
    parsed = urlsplit(html.unescape(str(url)))
    require(parsed.scheme in {"http", "https"} and parsed.hostname in {"mmbiz.qpic.cn", "mmbiz.qlogo.cn"}
            and not (parsed.port or parsed.username or parsed.password or parsed.fragment), "invalid_live_cover_url")
    trusted = urlunsplit(parsed._replace(scheme="https"))
    with session.get(trusted, stream=True, allow_redirects=False, timeout=timeout) as response:
        return response_bytes(response)


def image_proof(data):
    try:
        with Image.open(io.BytesIO(data)) as image:
            require(image.format in {"JPEG", "PNG", "WEBP"} and getattr(image, "n_frames", 1) == 1
                    and image.width * image.height <= 24_000_000, "unsupported_live_cover_image")
            view = ImageOps.exif_transpose(image).convert("RGBA")
            pixels = hashlib.sha256(view.tobytes()).hexdigest()
            profile = hashlib.sha256(image.info.get("icc_profile") or b"").hexdigest()
            return {"sha256": hashlib.sha256(data).hexdigest(), "pixels": pixels, "icc": profile,
                    "width": view.width, "height": view.height, "format": image.format}
    except OSError:
        raise ValueError("unreadable_cover_image") from None


def same_image(proof, other):
    return other is not None and all(proof[key] == other[key] for key in ("width", "height", "pixels", "icc"))


def material_proof(session, token, media, timeout):
    with session.post(MATERIAL_API + "get_material", params={"access_token": token}, json={"media_id": media},
                      timeout=timeout, stream=True, allow_redirects=False) as response:
        data = response_bytes(response)
    if data.lstrip().startswith(b"{"):
        result = json.loads(data)
        require(result.get("errcode") == 40007, "cover_material_read_failed")
        return None
    return image_proof(data)


def recent_materials(session, token, timeout):
    # Recovery only needs a proved positive match. Missing results never permit
    # repeating an upload whose acknowledgement may have been lost.
    for offset in range(0, 500, 20):
        response = post_wechat_json(session, MATERIAL_API + "batchget_material?access_token=" + token,
                                    {"type": "image", "offset": offset, "count": 20}, timeout)
        result = parse_wechat_json(response, "cover material lookup")
        items = result.get("item", [])
        require(isinstance(items, list) and len(items) <= 20
                and all(isinstance(row, dict) and row.get("media_id") for row in items), "invalid_cover_material_listing")
        yield from items
        if len(items) < 20 or offset + len(items) >= result["total_count"]:
            break


def prepare(session, token, article, receipt_cover, timeout):
    url = article.get("thumb_url")
    data = live_bytes(session, url, timeout)
    proof = image_proof(data)
    proof.update(url=url, data=base64.b64encode(data).decode("ascii"), status="not_started", media_id="")
    candidate = material_proof(session, token, receipt_cover, timeout)
    if same_image(proof, candidate):
        proof.update(status="verified", media_id=receipt_cover)
    else:
        url_id = wechat_image_url_identity(url)
        for row in recent_materials(session, token, timeout):
            if wechat_image_url_identity(row.get("url") or "") == url_id:
                verified = material_proof(session, token, row["media_id"], timeout)
                if same_image(proof, verified):
                    proof.update(status="verified", media_id=row["media_id"])
                    break
    return proof


def ensure_material(proof, session, token, timeout, checkpoint):
    if proof["status"] == "verified":
        require(same_image(proof, material_proof(session, token, proof["media_id"], timeout)), "cover_material_changed")
        return
    data = base64.b64decode(proof["data"], validate=True)
    require(image_proof(data)["sha256"] == proof["sha256"], "private_cover_backup_changed")
    # WeChat accepts JPEG/PNG image material. Encode a static WebP losslessly
    # for upload and validate the conversion against the original pixels.
    ext = {"JPEG": "jpg", "PNG": "png", "WEBP": "png"}[proof["format"]]
    if proof["format"] == "WEBP":
        with Image.open(io.BytesIO(data)) as image:
            out = io.BytesIO()
            ImageOps.exif_transpose(image).convert("RGBA").save(out, format="PNG", icc_profile=image.info.get("icc_profile"))
            data = out.getvalue()
        require(same_image(proof, image_proof(data)), "cover_conversion_changed_pixels")
    filename = "wechat-live-cover-" + proof["sha256"] + "." + ext
    if proof["status"] == "upload_in_flight":
        matches = [row["media_id"] for row in recent_materials(session, token, timeout) if row.get("name") == filename
                   and same_image(proof, material_proof(session, token, row["media_id"], timeout))]
        require(len(matches) == 1, "cover_upload_ack_unresolved")
        proof.update(status="accepted", media_id=matches[0])
        checkpoint()
    if proof["status"] == "not_started":
        proof["status"] = "upload_in_flight"
        checkpoint()
        # One POST. On a transport error, retain the intent for catalog readback.
        with session.post(MATERIAL_API + "add_material", params={"access_token": token, "type": "image"},
                          files={"media": (filename, data, "image/jpeg" if ext == "jpg" else "image/png")},
                          timeout=timeout, allow_redirects=False) as response:
            result = parse_wechat_json(response, "live cover permanent upload")
        require(isinstance(result.get("media_id"), str) and result["media_id"], "cover_upload_ack_unresolved")
        proof.update(status="accepted", media_id=result["media_id"])
        checkpoint()
    require(proof["status"] == "accepted" and same_image(proof, material_proof(session, token, proof["media_id"], timeout)),
            "replacement_cover_pixels_changed")
    proof["status"] = "verified"
    checkpoint()
