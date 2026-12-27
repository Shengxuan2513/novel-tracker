"""The dashboard is served locally and does not require a CDN or a source checkout."""
import os
import tempfile
from unittest.mock import patch

from aiohttp.test_utils import AioHTTPTestCase
from bs4 import BeautifulSoup

from core.web_server import WebApp


class TestDashboard(AioHTTPTestCase):
    async def get_application(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {"NOVEL_TRACKER_DATA_DIR": temp.name})
        env.start()
        self.addCleanup(env.stop)
        return WebApp().create_app()

    async def test_all_dashboard_resources_are_local(self):
        response = await self.client.get("/")
        assert response.status == 200
        html = BeautifulSoup(await response.text(), "html.parser")
        assert html.select_one("#extract-author")
        for anchor in html.select("nav a"):
            assert html.find(id="tab-" + anchor["href"][1:])
        resources = [node["src"] for node in html.select("script[src]")]
        resources.extend(node["href"] for node in html.select('link[rel="stylesheet"]'))
        assert len(resources) >= 2
        for url in resources:
            assert url.startswith("/assets/")
            asset = await self.client.get(url)
            assert asset.status == 200 and len(await asset.read()) > 100
        assert (await self.client.get("/assets/web_server.py")).status == 404

    async def test_relay_script_is_served_as_javascript(self):
        script = await self.client.get("/scripts/novel_relay.user.js")
        assert script.status == 200 and "javascript" in script.content_type
        assert "==UserScript==" in await script.text()

    async def test_local_only_service_explains_phone_connection(self):
        with patch("core.legado_bridge.get_local_ip", return_value="192.168.8.20"):
            response = await self.client.get("/api/legado/info")
        data = await response.json()
        assert data["lan_enabled"] is False
        assert data["webdav_url"].endswith("/webdav")
        assert data["opds_url"].endswith("/opds")
