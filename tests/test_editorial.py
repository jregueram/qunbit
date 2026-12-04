"""Titulares y miniaturas de la edición económica, con fuentes de prueba locales."""

from datetime import datetime, timezone
import io
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from werkzeug.test import Client
from werkzeug.wrappers import Response

from agents import editorial
from agents.registry import Registry
from backend.identity import Accounts, Settings
from backend.server import Application
from paper_trading.v2_engine import Engine

PHOTO = "https://ichef.bbci.co.uk/ace/240/cpsprodpb/fixture-uno.jpg"
STORY = "https://www.bbc.com/news/articles/fixture-uno"
DATE = "Thu, 03 Dec 2026 10:00:00 GMT"


def feed(rows):
    root = ET.Element("rss")
    channel = ET.SubElement(root, "channel")
    for title, link, stamp, photo in rows:
        item = ET.SubElement(channel, "item")
        for key, value in (
            ("title", title),
            ("link", link),
            ("pubDate", stamp),
            ("description", "  Resumen   de muestra. "),
        ):
            ET.SubElement(item, key).text = value
        if photo:
            ET.SubElement(item, editorial.MEDIA + "thumbnail", url=photo)
    return ET.tostring(root, encoding="utf-8")


class Editorial(unittest.TestCase):
    def setUp(self):
        editorial.read_photo.cache_clear()
        self.addCleanup(editorial.read_photo.cache_clear)

    def test_titles_provenance_filter_and_age(self):
        articles = editorial.parse(
            feed(
                [
                    (
                        "  Noticia    publicada ",
                        STORY + "?ref=test#section",
                        DATE,
                        PHOTO,
                    ),
                    ("Duplicado", STORY, DATE, None),
                    ("Externa", "https://example.com/news/1", DATE, PHOTO),
                    ("Sin fecha", STORY + "2", "fecha desconocida", None),
                    ("Sin imagen", STORY + "3", DATE, "https://example.com/image.jpg"),
                    (
                        "Publicación futura",
                        STORY + "4",
                        "Thu, 03 Dec 2026 18:00:00 GMT",
                        None,
                    ),
                ]
            )
        )
        captured = datetime(2026, 12, 3, 12, tzinfo=timezone.utc).timestamp()
        record = {"data": articles, "timestamp": captured}
        base = {"source": "ECB", "items": []}
        result = editorial.decorate(base, record, captured + 60)
        self.assertEqual(base["items"], [])
        self.assertEqual(
            [x["title"] for x in result["items"]], ["Noticia publicada", "Sin imagen"]
        )
        story = result["items"][0]
        self.assertEqual(story["url"], STORY)
        self.assertEqual(story["source"], editorial.SOURCE)
        self.assertEqual(story["summary"], "Resumen de muestra.")
        self.assertEqual(
            story["image_url"], "/api/news/photo/" + editorial.photo_id(PHOTO)
        )
        self.assertNotIn("image_url", result["items"][1])
        self.assertLess(story["published_at"], story["received_at"])
        self.assertEqual(result["editorial"]["status"], "fresh")
        self.assertEqual(
            editorial.decorate(base, record, captured + 3600)["editorial"]["status"],
            "stale",
        )
        self.assertEqual(
            editorial.decorate(base, record, captured - 1)["editorial"]["status"],
            "unavailable",
        )

    def test_thumbnail_types_size_and_cache(self):
        for body, mime in [
            (b"\xff\xd8\xfffixture", "image/jpeg"),
            (b"\x89PNG\r\n\x1a\nfixture", "image/png"),
            (b"RIFF1234WEBPfixture", "image/webp"),
        ]:
            editorial.read_photo.cache_clear()
            with patch("agents.sources.read_public", return_value=body) as transport:
                self.assertEqual(editorial.read_photo(PHOTO), (mime, body))
                self.assertEqual(editorial.read_photo(PHOTO), (mime, body))
                transport.assert_called_once_with(PHOTO, 512000)
        editorial.read_photo.cache_clear()
        with patch("agents.sources.read_public", return_value=b"<html>"):
            with self.assertRaises(ValueError):
                editorial.read_photo(PHOTO)
        with patch("agents.sources.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(b"x" * 512001)
            with self.assertRaisesRegex(ValueError, "grande"):
                editorial.read_photo(PHOTO)
        with patch("agents.sources.read_public") as transport:
            with self.assertRaises(ValueError):
                editorial.read_photo("https://example.com/news/image.png")
            transport.assert_not_called()

    def test_photo_requires_session_and_observed_identifier(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            settings = Settings("http://127.0.0.1:8765")
            accounts = Accounts(folder / "identity.sqlite3", settings)
            credentials = {
                "email": "test@example.com",
                "password": secrets.token_urlsafe(24),
            }
            accounts.email_register(**credentials)
            roles = Registry(folder / "agents.sqlite3")
            roles.source_cache = SimpleNamespace(
                records={"editorial": {"data": [{"thumbnail": PHOTO}]}}
            )
            app = Application(settings, accounts, Engine(folder, roles), roles)
            client = Client(app, Response)
            path = "/api/news/photo/" + editorial.photo_id(PHOTO)
            self.assertEqual(
                client.get(path, base_url=settings.origin).status_code, 401
            )
            self.assertEqual(
                client.post(
                    "/api/login",
                    json=credentials,
                    base_url=settings.origin,
                    headers={"Origin": settings.origin},
                ).status_code,
                200,
            )
            with patch(
                "agents.sources.read_public", return_value=b"\xff\xd8\xffknown"
            ) as loader:
                unknown = client.get(
                    "/api/news/photo/" + "f" * 64, base_url=settings.origin
                )
                self.assertEqual(unknown.status_code, 404)
                loader.assert_not_called()
                response = client.get(path, base_url=settings.origin)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, b"\xff\xd8\xffknown")
                self.assertEqual(response.content_type, "image/jpeg")
                self.assertEqual(
                    response.headers["Cache-Control"], "private, max-age=900"
                )


if __name__ == "__main__":
    unittest.main()
