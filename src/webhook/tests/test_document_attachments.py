"""Tests for inbound document attachments (text and office documents).

The webhook Lambda forwards only attachment metadata in the SQS payload
(``v: 1``, ``kind: "document"``) and adds the optional ``category`` and
``extension`` fields. Files are never downloaded by the Lambda.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import handler
from helpers import make_deps, make_event, make_update

TWENTY_MB = 20 * 1024 * 1024
MISSING = object()


def invoke(harness, event):
    harness.use()
    return handler.lambda_handler(event, None)


def make_document(
    file_name: Any = "notes.md",
    mime_type: Any = MISSING,
    *,
    file_id: Any = "doc-1",
    file_unique_id: Any = "uniq-1",
    file_size: Any = 1234,
    **extra: Any,
) -> dict[str, Any]:
    document: dict[str, Any] = {}
    if file_id is not MISSING:
        document["file_id"] = file_id
    if file_unique_id is not MISSING:
        document["file_unique_id"] = file_unique_id
    if file_name is not MISSING:
        document["file_name"] = file_name
    if mime_type is not MISSING:
        document["mime_type"] = mime_type
    if file_size is not MISSING:
        document["file_size"] = file_size
    document.update(extra)
    return document


def document_update(
    document: Any,
    *,
    caption: str | None = None,
    message_overrides: dict[str, Any] | None = None,
    **update_kwargs: Any,
) -> dict[str, Any]:
    overrides: dict[str, Any] = {"document": document}
    if caption is not None:
        overrides["caption"] = caption
    if message_overrides:
        overrides.update(message_overrides)
    return make_update(text=None, message_overrides=overrides, **update_kwargs)


def send(update: dict[str, Any], harness=None):
    harness = harness or make_deps()
    response = invoke(harness, make_event(update))
    return harness, response


def single_payload(harness) -> dict[str, Any]:
    assert len(harness.sqs.sent) == 1
    return json.loads(harness.sqs.sent[0]["MessageBody"])


def assert_ignored(harness, response) -> None:
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"ok": True}
    assert harness.sqs.sent == []
    assert harness.tuya.ensure_calls == 0
    assert harness.urlopen.requests == []


def assert_enqueued_without_attachment(harness, response, expected_text: str) -> None:
    assert response["statusCode"] == 200
    payload = single_payload(harness)
    assert payload["text"] == expected_text
    assert "attachments" not in payload


# --- Text documents: .md / .markdown across MIME types ---

MD_MIME_TYPES = [
    pytest.param("text/markdown", id="text_markdown"),
    pytest.param("text/x-markdown", id="text_x_markdown"),
    pytest.param("text/plain", id="text_plain"),
    pytest.param("application/octet-stream", id="octet_stream"),
    pytest.param(None, id="mime_none"),
    pytest.param(MISSING, id="mime_missing"),
]


@pytest.mark.parametrize("extension", [".md", ".markdown"])
@pytest.mark.parametrize("mime_type", MD_MIME_TYPES)
@pytest.mark.parametrize("caption", [None, "resume isso"], ids=["no_caption", "caption"])
def test_markdown_document_is_enqueued_regardless_of_mime_type(extension, mime_type, caption):
    document = make_document(f"resposta{extension}", mime_type)

    harness, response = send(document_update(document, caption=caption))

    assert response["statusCode"] == 200
    payload = single_payload(harness)
    assert payload["v"] == 1
    assert payload["text"] == (caption or "")
    expected = {
        "kind": "document",
        "file_id": "doc-1",
        "file_unique_id": "uniq-1",
        "file_name": f"resposta{extension}",
        "file_size": 1234,
        "category": "text",
        "extension": extension,
    }
    if isinstance(mime_type, str):
        expected["mime_type"] = mime_type
    assert payload["attachments"] == [expected]
    assert harness.tuya.ensure_calls == 1


# --- Other text documents ---


@pytest.mark.parametrize(
    ("file_name", "mime_type", "extension"),
    [
        ("notes.txt", "text/plain", ".txt"),
        ("notes.txt", MISSING, ".txt"),
        ("export.csv", "text/csv", ".csv"),
        ("export.csv", "application/vnd.ms-excel", ".csv"),
        ("export.csv", "application/octet-stream", ".csv"),
        ("data.json", "application/json", ".json"),
        ("data.json", MISSING, ".json"),
    ],
)
@pytest.mark.parametrize("caption", [None, "analisa"], ids=["no_caption", "caption"])
def test_text_documents_are_enqueued_with_text_category(
    file_name, mime_type, extension, caption
):
    harness, response = send(
        document_update(make_document(file_name, mime_type), caption=caption)
    )

    assert response["statusCode"] == 200
    payload = single_payload(harness)
    assert payload["text"] == (caption or "")
    attachment = payload["attachments"][0]
    assert attachment["kind"] == "document"
    assert attachment["category"] == "text"
    assert attachment["extension"] == extension
    assert attachment["file_name"] == file_name


# --- Office documents ---


@pytest.mark.parametrize(
    ("file_name", "mime_type", "extension"),
    [
        ("statement.pdf", "application/pdf", ".pdf"),
        ("statement.pdf", "application/octet-stream", ".pdf"),
        ("contract.docx", MISSING, ".docx"),
        (
            "contract.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".docx",
        ),
        (
            "sheet.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ".xlsx",
        ),
        ("legacy.xls", "application/vnd.ms-excel", ".xls"),
        (
            "slides.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            ".pptx",
        ),
    ],
)
@pytest.mark.parametrize("caption", [None, "converte"], ids=["no_caption", "caption"])
def test_office_documents_are_enqueued_with_office_category(
    file_name, mime_type, extension, caption
):
    harness, response = send(
        document_update(make_document(file_name, mime_type), caption=caption)
    )

    assert response["statusCode"] == 200
    payload = single_payload(harness)
    assert payload["text"] == (caption or "")
    attachment = payload["attachments"][0]
    assert attachment["kind"] == "document"
    assert attachment["category"] == "office"
    assert attachment["extension"] == extension


@pytest.mark.parametrize(
    ("file_name", "category", "extension"),
    [
        ("REPORT.PDF", "office", ".pdf"),
        ("README.MD", "text", ".md"),
        ("Planilha.XLSX", "office", ".xlsx"),
        ("Notes.Markdown", "text", ".markdown"),
        ("Doc.DocX", "office", ".docx"),
        ("Old.XLS", "office", ".xls"),
        ("Deck.PPTX", "office", ".pptx"),
        ("DATA.JSON", "text", ".json"),
        ("LIST.CSV", "text", ".csv"),
        ("TEXT.TXT", "text", ".txt"),
    ],
)
def test_uppercase_extensions_are_normalized_to_lowercase(file_name, category, extension):
    harness, _ = send(document_update(make_document(file_name, "application/octet-stream")))

    attachment = single_payload(harness)["attachments"][0]
    assert attachment["category"] == category
    assert attachment["extension"] == extension
    assert attachment["file_name"] == file_name


def test_supported_extension_wins_over_conflicting_mime_type():
    harness, _ = send(document_update(make_document("notes.md", "image/png")))

    attachment = single_payload(harness)["attachments"][0]
    assert attachment["category"] == "text"
    assert attachment["extension"] == ".md"


def test_archive_with_double_extension_uses_last_extension():
    harness, _ = send(document_update(make_document("backup.tar.md", MISSING)))

    attachment = single_payload(harness)["attachments"][0]
    assert attachment["extension"] == ".md"


# --- Extensionless documents: MIME fallback ---


@pytest.mark.parametrize(
    ("mime_type", "category"),
    [
        ("text/plain", "text"),
        ("text/markdown", "text"),
        ("text/csv", "text"),
        ("TEXT/PLAIN", "text"),
        ("text/plain; charset=utf-8", "text"),
        ("application/json", "text"),
        ("application/pdf", "office"),
        ("application/pdf; version=1.7", "office"),
        ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "office"),
        ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "office"),
        ("application/vnd.ms-excel", "office"),
        (
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "office",
        ),
    ],
)
@pytest.mark.parametrize(
    "file_name", [MISSING, None, "", "README", "README.", ".md"],
    ids=["missing", "none", "empty", "no_dot", "trailing_dot", "dotfile"],
)
@pytest.mark.parametrize("caption", [None, "leia"], ids=["no_caption", "caption"])
def test_extensionless_documents_fall_back_to_mime_type(
    mime_type, category, file_name, caption
):
    harness, response = send(
        document_update(make_document(file_name, mime_type), caption=caption)
    )

    assert response["statusCode"] == 200
    payload = single_payload(harness)
    assert payload["text"] == (caption or "")
    attachment = payload["attachments"][0]
    assert attachment["category"] == category
    assert "extension" not in attachment
    assert attachment["mime_type"] == mime_type


@pytest.mark.parametrize(
    "mime_type",
    [
        "application/octet-stream",
        "application/zip",
        "application/msword",
        "application/x-msdownload",
        "video/mp4",
        "audio/mpeg",
        None,
        MISSING,
    ],
)
@pytest.mark.parametrize("file_name", [MISSING, "README"], ids=["missing", "no_extension"])
def test_extensionless_documents_with_unsupported_mime_are_ignored(mime_type, file_name):
    harness, response = send(document_update(make_document(file_name, mime_type)))

    assert_ignored(harness, response)


# --- Oversized documents ---


@pytest.mark.parametrize("file_size", [TWENTY_MB + 1, TWENTY_MB * 2, 50 * 1024 * 1024])
@pytest.mark.parametrize(
    ("file_name", "category"),
    [("big.md", "text"), ("big.pdf", "office"), ("big.xlsx", "office")],
)
def test_oversized_documents_are_still_enqueued_with_file_size(
    file_size, file_name, category
):
    harness, response = send(
        document_update(make_document(file_name, "application/octet-stream", file_size=file_size))
    )

    assert response["statusCode"] == 200
    attachment = single_payload(harness)["attachments"][0]
    assert attachment["file_size"] == file_size
    assert attachment["category"] == category


@pytest.mark.parametrize("file_size", [TWENTY_MB, TWENTY_MB - 1, 0])
def test_documents_at_or_below_twenty_megabytes_keep_file_size(file_size):
    harness, _ = send(document_update(make_document("ok.pdf", "application/pdf", file_size=file_size)))

    assert single_payload(harness)["attachments"][0]["file_size"] == file_size


@pytest.mark.parametrize("file_size", [MISSING, None, "1234", True, 1.5])
def test_invalid_or_missing_file_size_is_omitted(file_size):
    harness, _ = send(document_update(make_document("ok.md", MISSING, file_size=file_size)))

    assert "file_size" not in single_payload(harness)["attachments"][0]


# --- file_name sanitization ---


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        ("notes\nfinal.md", "notes final.md"),
        ("notes\r\nfinal.md", "notes final.md"),
        ("notes\tfinal.md", "notes final.md"),
        ("[draft] notes.md", "draft notes.md"),
        ("a[b]c.md", "a b c.md"),
        ("bell\x07name.md", "bell name.md"),
        ("del\x7fname.md", "del name.md"),
        ("null\x00name.md", "null name.md"),
        ("  spaced   out  .md", "spaced out .md"),
        ("relat\u00f3rio final.md", "relat\u00f3rio final.md"),
    ],
)
def test_document_file_name_is_sanitized(raw_name, expected):
    harness, _ = send(document_update(make_document(raw_name, MISSING)))

    attachment = single_payload(harness)["attachments"][0]
    assert attachment["file_name"] == expected
    assert attachment["category"] == "text"
    assert attachment["extension"] == ".md"


def test_long_document_file_name_is_capped_at_200_characters():
    raw_name = "a" * 300 + ".pdf"

    harness, _ = send(document_update(make_document(raw_name, "application/pdf")))

    attachment = single_payload(harness)["attachments"][0]
    assert len(attachment["file_name"]) == 200
    assert attachment["file_name"].endswith("\u2026")
    assert attachment["extension"] == ".pdf"
    assert attachment["category"] == "office"


def test_document_file_name_of_exactly_200_characters_is_not_truncated():
    raw_name = "b" * 196 + ".md"

    harness, _ = send(document_update(make_document(raw_name, MISSING)))

    assert single_payload(harness)["attachments"][0]["file_name"] == raw_name


@pytest.mark.parametrize("raw_name", ["[]", "\n\n", "   ", "[\x00]"])
def test_file_name_that_becomes_empty_after_sanitization_is_omitted(raw_name):
    harness, response = send(document_update(make_document(raw_name, "text/plain")))

    # No extension survives, so the text/plain MIME fallback still accepts it.
    assert response["statusCode"] == 200
    attachment = single_payload(harness)["attachments"][0]
    assert "file_name" not in attachment
    assert attachment["category"] == "text"


@pytest.mark.parametrize("raw_name", [123, ["notes.md"], {"name": "notes.md"}])
def test_non_string_file_name_is_ignored_and_mime_fallback_applies(raw_name):
    harness, _ = send(document_update(make_document(raw_name, "application/pdf")))

    attachment = single_payload(harness)["attachments"][0]
    assert "file_name" not in attachment
    assert attachment["category"] == "office"


def test_image_document_file_name_is_also_sanitized():
    harness, _ = send(
        document_update(make_document("IMG\n[1].png", "image/png"))
    )

    attachment = single_payload(harness)["attachments"][0]
    assert attachment["file_name"] == "IMG 1 .png"
    assert attachment["category"] == "image"


# --- Rejected types ---


@pytest.mark.parametrize(
    ("file_name", "mime_type"),
    [
        ("archive.zip", "application/zip"),
        ("archive.zip", "application/octet-stream"),
        ("setup.exe", "application/x-msdownload"),
        ("installer.dmg", "application/octet-stream"),
        ("legacy.doc", "application/msword"),
        ("legacy.doc", MISSING),
        ("LEGACY.DOC", "application/msword"),
        ("archive.rar", MISSING),
        ("archive.7z", "application/x-7z-compressed"),
        ("program.py", "text/x-python"),
        ("page.html", "text/html"),
        ("backup.tar.gz", "application/gzip"),
        ("unknown.xyz", "application/octet-stream"),
        ("mail.msg", "application/vnd.ms-outlook"),
        ("clip.mp4", "video/mp4"),
        ("photo.heic", "application/octet-stream"),
    ],
)
@pytest.mark.parametrize("caption", [None, "abre isso"], ids=["no_caption", "caption"])
def test_unsupported_documents_are_not_forwarded_as_attachments(
    file_name, mime_type, caption
):
    harness, response = send(
        document_update(make_document(file_name, mime_type), caption=caption)
    )

    if caption is None:
        assert_ignored(harness, response)
    else:
        # Historical behavior: a caption alone is still enqueued, without the file.
        assert_enqueued_without_attachment(harness, response, caption)


def test_unsupported_extension_does_not_fall_back_to_supported_mime_type():
    harness, response = send(document_update(make_document("archive.zip", "application/pdf")))

    assert_ignored(harness, response)


EMPTY_DOCUMENTS = [
    pytest.param({}, id="empty_object"),
    pytest.param({"file_name": "notes.md"}, id="missing_file_id"),
    pytest.param({"file_id": "", "file_name": "notes.md"}, id="empty_file_id"),
    pytest.param({"file_id": 123, "file_name": "notes.md"}, id="non_string_file_id"),
    pytest.param({"file_id": None, "file_name": "a.pdf"}, id="null_file_id"),
    pytest.param("notes.md", id="document_not_object"),
    pytest.param(None, id="document_null"),
    pytest.param([], id="document_list"),
]


@pytest.mark.parametrize("document", EMPTY_DOCUMENTS)
def test_malformed_documents_without_caption_are_ignored(document):
    harness, response = send(document_update(document))

    assert_ignored(harness, response)


# --- Contract and metadata ---


def test_document_without_optional_metadata_only_has_required_fields():
    document = make_document("notes.md", MISSING, file_unique_id=MISSING, file_size=MISSING)

    harness, _ = send(document_update(document))

    assert single_payload(harness)["attachments"] == [
        {
            "kind": "document",
            "file_id": "doc-1",
            "file_name": "notes.md",
            "category": "text",
            "extension": ".md",
        }
    ]


def test_document_payload_keeps_version_one_and_raw_update():
    update = document_update(make_document("data.xlsx", MISSING), caption="planilha")

    harness, _ = send(update)

    payload = single_payload(harness)
    assert payload["v"] == 1
    assert payload["raw_update"] == update
    assert payload["profile"] == "admin"
    assert set(payload) == {
        "v",
        "profile",
        "chat_id",
        "chat_type",
        "from_id",
        "message_id",
        "message_thread_id",
        "text",
        "raw_update",
        "attachments",
    }


def test_document_with_blank_caption_is_enqueued_with_blank_text():
    harness, _ = send(document_update(make_document("notes.md", MISSING), caption="   "))

    payload = single_payload(harness)
    assert payload["text"] == "   "
    assert payload["attachments"][0]["category"] == "text"


def test_document_from_unauthorized_user_is_ignored():
    harness, response = send(
        document_update(make_document("notes.md", MISSING), from_id=999)
    )

    assert_ignored(harness, response)


def test_document_with_invalid_secret_is_rejected():
    harness = make_deps()
    event = make_event(document_update(make_document("notes.md", MISSING)), secret="wrong")

    response = invoke(harness, event)

    assert response["statusCode"] == 403
    assert harness.sqs.sent == []


def test_document_file_name_and_caption_are_never_logged(caplog):
    caplog.set_level("DEBUG")
    send(
        document_update(
            make_document("secret-file-name-42.md", MISSING), caption="secret-caption-42"
        )
    )

    assert "secret-file-name-42" not in caplog.text
    assert "secret-caption-42" not in caplog.text


def test_document_does_not_trigger_telegram_file_download():
    # PC already on: the only possible HTTP calls would be Telegram file downloads.
    harness, _ = send(
        document_update(make_document("notes.pdf", "application/pdf")),
        make_deps(already_on=True),
    )

    assert len(harness.sqs.sent) == 1
    assert harness.urlopen.requests == []


# --- Forum topics, replies and commands ---


def test_document_in_forum_topic_keeps_message_thread_id():
    harness, _ = send(
        document_update(
            make_document("notes.md", MISSING),
            caption="no t\u00f3pico",
            chat_type="supergroup",
            chat_id=-100123,
            message_overrides={"message_thread_id": 230, "is_topic_message": True},
        )
    )

    payload = single_payload(harness)
    assert payload["message_thread_id"] == 230
    assert payload["attachments"][0]["extension"] == ".md"


def test_document_with_invalid_message_thread_id_is_ignored():
    harness, response = send(
        document_update(
            make_document("notes.md", MISSING),
            message_overrides={"message_thread_id": "230"},
        )
    )

    assert_ignored(harness, response)


def test_document_sent_as_reply_keeps_reply_context():
    reply = {
        "message_id": 300,
        "from": {"id": 999000, "is_bot": True},
        "text": "Qual arquivo?",
    }
    harness, _ = send(
        document_update(
            make_document("notes.pdf", "application/pdf"),
            message_overrides={"reply_to_message": reply},
        )
    )

    payload = single_payload(harness)
    assert payload["reply_to"]["message_id"] == 300
    assert payload["reply_to"]["text"] == "Qual arquivo?"
    assert payload["attachments"][0]["category"] == "office"


def test_replying_to_previous_markdown_document_still_only_adds_media_label():
    # Out of scope for v1: replying to an earlier .md does not download it.
    reply = {
        "message_id": 327,
        "from": {"id": 999000, "is_bot": True},
        "document": {"file_id": "old-md", "file_name": "old.md", "mime_type": "text/markdown"},
    }
    harness, _ = send(make_update(text="resume", message_overrides={"reply_to_message": reply}))

    payload = single_payload(harness)
    assert payload["reply_to"]["media"] == "[documento: old.md]"
    assert "attachments" not in payload


def test_stop_command_as_document_caption_is_not_treated_as_command():
    harness, _ = send(document_update(make_document("notes.md", MISSING), caption="/stop"))

    payload = single_payload(harness)
    assert payload["text"] == "/stop"
    assert payload["attachments"][0]["category"] == "text"


# --- Regressions: photos, image documents and text ---


def test_photo_payload_is_unchanged_and_has_no_category():
    photo = [
        {"file_id": "small", "width": 90, "height": 90},
        {"file_id": "large", "file_unique_id": "u2", "width": 1280, "height": 960, "file_size": 5},
    ]
    harness, _ = send(make_update(text=None, message_overrides={"photo": photo, "caption": "oi"}))

    payload = single_payload(harness)
    assert payload["text"] == "oi"
    assert payload["attachments"] == [
        {"kind": "photo", "file_id": "large", "file_unique_id": "u2", "width": 1280, "height": 960, "file_size": 5}
    ]


@pytest.mark.parametrize("mime_type", ["image/jpeg", "image/png", "IMAGE/WEBP"])
def test_image_documents_are_still_accepted_with_image_category(mime_type):
    harness, _ = send(
        document_update(make_document("IMG_1.JPG", mime_type), caption="foto")
    )

    payload = single_payload(harness)
    assert payload["text"] == "foto"
    attachment = payload["attachments"][0]
    assert attachment["kind"] == "document"
    assert attachment["category"] == "image"
    assert attachment["extension"] == ".jpg"
    assert attachment["mime_type"] == mime_type


def test_image_document_without_file_name_has_image_category_without_extension():
    harness, _ = send(document_update(make_document(MISSING, "image/png")))

    attachment = single_payload(harness)["attachments"][0]
    assert attachment["category"] == "image"
    assert "extension" not in attachment


def test_image_mime_with_unsupported_extension_keeps_historical_acceptance():
    harness, _ = send(document_update(make_document("scan.zip", "image/png")))

    assert single_payload(harness)["attachments"][0]["category"] == "image"


def test_plain_text_message_still_has_no_attachments():
    harness, _ = send(make_update(text="s\u00f3 texto"))

    payload = single_payload(harness)
    assert payload["text"] == "s\u00f3 texto"
    assert "attachments" not in payload


def test_text_reply_context_is_unchanged():
    reply = {"message_id": 10, "from": {"id": 111, "is_bot": False}, "text": "antes"}
    harness, _ = send(make_update(text="depois", message_overrides={"reply_to_message": reply}))

    payload = single_payload(harness)
    assert payload["reply_to"] == {
        "message_id": 10,
        "from_is_bot": False,
        "source": "text",
        "text": "antes",
    }
    assert "attachments" not in payload


def test_topic_text_message_still_passes_thread_id():
    harness, _ = send(
        make_update(
            chat_type="supergroup",
            chat_id=-100123,
            text="oi",
            message_overrides={"message_thread_id": 42},
        )
    )

    payload = single_payload(harness)
    assert payload["message_thread_id"] == 42
    assert "attachments" not in payload


# --- Pure classification helpers ---


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        ("a.md", ".md"),
        ("a.MD", ".md"),
        ("a.tar.gz", ".gz"),
        (".md", ""),
        ("a.", ""),
        ("noext", ""),
        ("", ""),
        (None, ""),
        ("dir/a.pdf", ".pdf"),
        ("dir\\\\a.xlsx", ".xlsx"),
        ("  a.csv  ", ".csv"),
        ("a.p df", ""),
    ],
)
def test_filename_extension_helper(raw_name, expected):
    assert handler._filename_extension(raw_name) == expected


@pytest.mark.parametrize(
    ("mime_type", "expected"),
    [
        ("Application/PDF", "application/pdf"),
        ("text/plain; charset=UTF-8", "text/plain"),
        ("  text/csv ", "text/csv"),
        (None, ""),
        (5, ""),
    ],
)
def test_normalized_mime_type_helper(mime_type, expected):
    assert handler._normalized_mime_type(mime_type) == expected


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        ({"file_name": "a.md"}, ("text", ".md")),
        ({"file_name": "a.pdf"}, ("office", ".pdf")),
        ({"file_name": "a.png", "mime_type": "image/png"}, ("image", ".png")),
        ({"mime_type": "image/png"}, ("image", "")),
        ({"mime_type": "application/pdf"}, ("office", "")),
        ({"file_name": "a.doc"}, None),
        ({"file_name": "a.zip", "mime_type": "text/plain"}, None),
        ({}, None),
    ],
)
def test_classify_document_helper(document, expected):
    assert handler._classify_document(document) == expected
