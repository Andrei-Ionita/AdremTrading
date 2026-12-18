import unittest

from playwright.sync_api import sync_playwright

from power_reading.scrapers.necaluxan_scraper import NecaluxanReadOnlyError, NecaluxanScraper


class NecaluxanNavigationTests(unittest.TestCase):
    cockpit = "https://www1.meteocontrol.de/vcom/default/cockpit/index/systemId/2139339"
    power_path = "/vcom/ppc/index/index/systemId/2139339"

    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.set_default_timeout(300)
        self.scraper = NecaluxanScraper(self.cockpit)
        self.visited = []

    def tearDown(self):
        self.page.close()

    def load(self, links):
        def respond(route):
            self.visited.append(route.request.url)
            route.fulfill(content_type="text/html", body=links)
        self.page.route("**/*", respond)
        self.page.goto(self.cockpit)

    def test_untitled_navigation_link(self):
        self.load(f'<a href="{self.power_path}">Power control</a>')
        self.scraper._open_power_control(self.page)
        self.assertEqual(self.page.url, "https://www1.meteocontrol.de" + self.power_path)
        self.assertEqual(len(self.visited), 2)

    def test_legacy_titled_navigation_link(self):
        self.load(f'<a title="Power control" href="{self.power_path}">Power control</a>')
        self.scraper._open_power_control(self.page)
        self.assertTrue(self.page.url.endswith(self.power_path))

    def test_hidden_duplicate_is_not_clicked(self):
        self.load(f'<a hidden href="{self.power_path}">Power control</a>'
                  f'<a href="{self.power_path}">Power control</a>')
        self.scraper._open_power_control(self.page)
        self.assertTrue(self.page.url.endswith(self.power_path))

    def test_ambiguous_visible_links_are_rejected(self):
        self.load(f'<a href="{self.power_path}">Power control</a>' * 2)
        with self.assertRaisesRegex(NecaluxanReadOnlyError, "Expected one"):
            self.scraper._open_power_control(self.page)
        self.assertEqual(self.visited, [self.cockpit])

    def test_missing_link_has_actionable_error(self):
        self.load('<button>Power control</button><button>Apply setpoint</button>')
        with self.assertRaisesRegex(NecaluxanReadOnlyError, "did not show"):
            self.scraper._open_power_control(self.page)
        self.assertEqual(self.visited, [self.cockpit])

    def test_wrong_plant_link_is_rejected(self):
        self.load('<a href="/vcom/ppc/index/index/systemId/999">Power control</a>')
        with self.assertRaisesRegex(NecaluxanReadOnlyError, "selected VCOM plant"):
            self.scraper._open_power_control(self.page)
        self.assertEqual(self.visited, [self.cockpit])

    def test_external_link_is_rejected(self):
        self.load(f'<a href="https://example.test{self.power_path}">Power control</a>')
        with self.assertRaisesRegex(NecaluxanReadOnlyError, "selected VCOM plant"):
            self.scraper._open_power_control(self.page)
        self.assertEqual(self.visited, [self.cockpit])


if __name__ == "__main__":
    unittest.main()
