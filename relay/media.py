"""Media allow-list. Declared type, file extension and file bytes must all agree."""
import os
import re


class Rejected(Exception):
    """Unsupported or mismatched media: nothing was sent."""


def _office(*exts):
    return {e: ("zip", e) for e in exts}


# kind -> declared MIME -> (sniffed family, canonical extension)
_IMAGE = {"image/jpeg": ("jpeg", "jpg"), "image/png": ("png", "png")}
_VIDEO = {"video/mp4": ("mp4", "mp4"), "video/x-matroska": ("mkv", "mkv"),
          "video/avi": ("avi", "avi"), "video/x-msvideo": ("avi", "avi")}
_AUDIO = {"audio/ogg": ("ogg", "ogg"), "audio/mpeg": ("mp3", "mp3"), "audio/mp3": ("mp3", "mp3"),
          "audio/mp4": ("mp4", "m4a"), "audio/m4a": ("mp4", "m4a"), "audio/aac": ("aac", "aac"),
          "audio/amr": ("amr", "amr"), "audio/wav": ("wav", "wav"),
          "audio/x-wav": ("wav", "wav"), "audio/flac": ("flac", "flac")}
_OOXML = "application/vnd.openxmlformats-officedocument."
_DOCUMENT = {
    **_IMAGE, **_VIDEO, **_AUDIO,
    "application/pdf": ("pdf", "pdf"), "application/zip": ("zip", "zip"),
    _OOXML + "wordprocessingml.document": ("zip", "docx"),
    _OOXML + "spreadsheetml.sheet": ("zip", "xlsx"),
    _OOXML + "presentationml.presentation": ("zip", "pptx"),
    "application/vnd.oasis.opendocument.text": ("zip", "odt"),
    "application/vnd.oasis.opendocument.spreadsheet": ("zip", "ods"),
    "application/msword": ("ole", "doc"), "application/vnd.ms-excel": ("ole", "xls"),
    "application/vnd.ms-powerpoint": ("ole", "ppt"),
    "text/plain": ("text", "txt"), "text/csv": ("text", "csv"),
}
ALLOWED = {"image": _IMAGE, "video": _VIDEO, "audio": _AUDIO,
           "voice": {"audio/ogg": ("ogg", "ogg")}, "document": _DOCUMENT,
           "sticker": {"image/webp": ("webp", "webp")}}
_ALIASES = {"jpg": {"jpg", "jpeg"}, "m4a": {"m4a", "mp4"}, "ogg": {"ogg", "opus", "oga"}}


def plan(kind, mime, filename):
    """Check what was declared before downloading. Returns (mime, family, safe name)."""
    mime = mime.split(";")[0].strip().lower() if isinstance(mime, str) else ""
    if mime not in ALLOWED[kind]:
        raise Rejected("unsupported type")
    family, ext = ALLOWED[kind][mime]
    stem = "file"
    if kind == "document" and isinstance(filename, str) and filename:
        base = os.path.basename(filename.replace("\\", "/"))
        given_stem, given_ext = os.path.splitext(base)
        if given_ext and given_ext[1:].lower() not in _ALIASES.get(ext, {ext}):
            raise Rejected("extension does not match type")
        # No quotes, control characters or separators reach the multipart header.
        stem = re.sub(r"[^\w .()-]", "_", given_stem)[:80].strip(" .") or "file"
    return mime, family, f"{stem}.{ext}"


def sniff(data):
    head = data[:128]
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:4] == b"RIFF":
        return {b"WEBP": "webp", b"WAVE": "wav", b"AVI ": "avi"}.get(head[8:12])
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand.startswith(b"3g") or brand in (b"qt  ", b"heic", b"heix", b"mif1", b"avif"):
            return None
        return "mp4"
    if head.startswith(b"\x1aE\xdf\xa3"):
        return "mkv" if b"matroska" in head else None
    for magic, family in ((b"OggS", "ogg"), (b"ID3", "mp3"), (b"#!AMR", "amr"),
                          (b"fLaC", "flac"), (b"%PDF-", "pdf"), (b"PK\x03\x04", "zip"),
                          (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "ole")):
        if head.startswith(magic):
            return family
    if len(head) > 1 and head[0] == 0xFF:
        if head[1] in (0xF1, 0xF9):
            return "aac"
        if head[1] in (0xFB, 0xF3, 0xF2):
            return "mp3"
    if b"\0" not in data:
        try:
            data.decode("utf-8")
            return "text"
        except UnicodeDecodeError:
            pass
    return None


def verify(data, kind, family):
    found = sniff(data)
    if found != family:
        raise Rejected("file bytes do not match the declared type")
    if kind == "voice" and b"OpusHead" not in data[:128]:
        raise Rejected("voice note is not Ogg Opus")
