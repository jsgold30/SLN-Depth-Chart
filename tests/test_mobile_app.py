import unittest
from urllib.parse import urljoin
from unittest.mock import patch

from bs4 import BeautifulSoup

import app


class MobileAppTests(unittest.TestCase):
    def test_home_advertises_a_standalone_app_with_install_icons(self):
        with app.app.test_client() as client:
            with patch.object(app, 'get_league_year', return_value=app.LEAGUE_YEAR_DEFAULT):
                home = client.get('/')

            self.assertEqual(home.status_code, 200)
            document = BeautifulSoup(home.data, 'html.parser')
            manifest_url = document.select_one('link[rel="manifest"]')['href']
            with client.get(manifest_url) as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.mimetype, 'application/manifest+json')
                manifest = response.get_json()

            self.assertEqual(manifest['start_url'], '/')
            self.assertEqual(manifest['scope'], '/')
            self.assertEqual(manifest['display'], 'standalone')
            icons = {icon['sizes']: icon['src'] for icon in manifest['icons']}
            for size in (192, 512):
                with self.subTest(size=size):
                    with client.get(urljoin(manifest_url, icons[f'{size}x{size}'])) as icon:
                        self.assertEqual(icon.status_code, 200)
                        self.assertEqual(icon.mimetype, 'image/png')
                        dimensions = icon.data[16:24]
                        self.assertEqual(dimensions, size.to_bytes(4, 'big') * 2)

            touch_icon = document.select_one('link[rel="apple-touch-icon"]')['href']
            with client.get(touch_icon) as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.mimetype, 'image/png')
