"""Listas de mídia e de lives do Instagram não podem fazer queries por linha.

O serializer de mídia embute `items` (carrossel) e `product_tags`; o de live
embute `comments`. Sem prefetch, cada linha custava 1 query por relação.
"""
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.instagram.models import (
    InstagramAccount, InstagramLive, InstagramLiveComment, InstagramMedia,
    InstagramMediaItem, InstagramProductTag,
)

User = get_user_model()


def _items(r):
    return r.data["results"] if isinstance(r.data, dict) and "results" in r.data else r.data


class MidiaELiveNMaisUmTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="ig_m1", password="x", email="m1@x.com")
        self.acc = InstagramAccount.objects.create(
            user=self.user, username="m1", access_token="t", instagram_business_id="ig_m1")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _media(self, i):
        m = InstagramMedia.objects.create(
            account=self.acc, instagram_media_id=f"mid{i}", media_type="CAROUSEL_ALBUM")
        for n in range(2):
            InstagramMediaItem.objects.create(
                media=m, instagram_media_id=f"it{i}-{n}", media_type="IMAGE",
                media_url="https://x.com/a.jpg", order=n)
        InstagramProductTag.objects.create(
            media=m, product_id=f"p{i}", product_name="Prod", position_x=0.1, position_y=0.2)
        return m

    def _live(self, i):
        lv = InstagramLive.objects.create(account=self.acc, title=f"live{i}")
        for n in range(2):
            InstagramLiveComment.objects.create(
                live=lv, comment_id=f"c{i}-{n}", username="u", text=f"c{n}", created_at=timezone.now())
        return lv

    def _count(self, url):
        with CaptureQueriesContext(connection) as ctx:
            r = self.client.get(url)
        self.assertEqual(r.status_code, 200, r.content)
        return len(ctx), _items(r)

    def test_midia_queries_constantes(self):
        for i in range(2):
            self._media(i)
        q2, _ = self._count("/api/v1/instagram/media/")
        for i in range(2, 8):
            self._media(i)
        q8, items = self._count("/api/v1/instagram/media/")
        self.assertEqual(len(items), 8)
        self.assertEqual(q2, q8)
        self.assertEqual(len(items[0]["items"]), 2)
        self.assertEqual(len(items[0]["product_tags"]), 1)

    def test_feed_queries_constantes(self):
        for i in range(2):
            self._media(i)
        q2, _ = self._count("/api/v1/instagram/media/feed/")
        for i in range(2, 8):
            self._media(i)
        q8, _ = self._count("/api/v1/instagram/media/feed/")
        self.assertEqual(q2, q8)

    def test_live_queries_constantes(self):
        for i in range(2):
            self._live(i)
        q2, _ = self._count("/api/v1/instagram/live/")
        for i in range(2, 8):
            self._live(i)
        q8, items = self._count("/api/v1/instagram/live/")
        self.assertEqual(len(items), 8)
        self.assertEqual(q2, q8)
        self.assertEqual(len(items[0]["comments"]), 2)
