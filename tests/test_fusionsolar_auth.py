import unittest
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

from power_reading.scrapers.fusionsolar_scraper import (
    FusionSolarAuthenticationError,
    FusionSolarVerificationRequired,
    FusionSolarConsentRequired,
    FusionSolarScraper,
    PowerSnapshot,
)


class FusionSolarAuthenticationTests(unittest.TestCase):
    def scraper(self, **kwargs):
        return FusionSolarScraper('https://example.test/unisso/login.action',
                                 username='test-user', password='test-secret', **kwargs)

    def test_stuck_session_retries_once_in_clean_profile_and_cleans_up(self):
        scraper = self.scraper()
        snapshot = PowerSnapshot(0.0, None, None, '2026-10-02T10:00:00Z', 'test', '')
        profiles = []

        def read(profile, *, restore_session=True):
            profiles.append(profile)
            if len(profiles) == 1:
                raise FusionSolarAuthenticationError('login stuck')
            self.assertTrue(profile.is_dir())
            self.assertFalse(restore_session)
            return snapshot

        with patch.object(scraper, '_scrape_once', side_effect=read):
            self.assertIs(scraper.scrape_once(), snapshot)
        self.assertEqual(profiles[0], scraper.user_data_dir)
        self.assertNotEqual(profiles[1], scraper.user_data_dir)
        self.assertFalse(profiles[1].exists())

    def test_successful_session_does_not_retry(self):
        scraper = self.scraper()
        with patch.object(scraper, '_scrape_once', return_value=object()) as read:
            scraper.scrape_once()
        read.assert_called_once_with(scraper.user_data_dir)

    def test_clean_login_failure_is_bounded_and_cleans_up(self):
        scraper = self.scraper()
        with patch.object(scraper, '_scrape_once', side_effect=FusionSolarAuthenticationError('failed')) as read:
            with self.assertRaises(FusionSolarAuthenticationError):
                scraper.scrape_once()
        self.assertEqual(read.call_count, 2)
        self.assertFalse(read.call_args.args[0].exists())

    def test_saved_session_only_never_logs_in_with_clean_profile(self):
        scraper = self.scraper(use_saved_session_only=True)
        with patch.object(scraper, '_scrape_once', side_effect=FusionSolarAuthenticationError('failed')) as read:
            with self.assertRaises(FusionSolarAuthenticationError):
                scraper.scrape_once()
        self.assertEqual(read.call_count, 1)

    def test_missing_credentials_do_not_retry(self):
        scraper = FusionSolarScraper('https://example.test')
        with patch.object(scraper, '_scrape_once', side_effect=FusionSolarAuthenticationError('missing')) as read:
            with self.assertRaises(FusionSolarAuthenticationError):
                scraper.scrape_once()
        self.assertEqual(read.call_count, 1)

    def test_non_authentication_errors_do_not_trigger_login_retries(self):
        scraper = self.scraper()
        with patch.object(scraper, '_scrape_once', side_effect=ValueError('invalid power')) as read:
            with self.assertRaises(ValueError):
                scraper.scrape_once()
        self.assertEqual(read.call_count, 1)

    def test_login_timeout_is_not_silently_accepted_or_leaked(self):
        page = Mock()
        page.locator.return_value.count.return_value = 0
        page.url = 'https://example.test/unisso/login.action?token=private'
        page.wait_for_function.side_effect = PlaywrightTimeoutError('private details')
        with self.assertRaises(FusionSolarAuthenticationError) as error:
            self.scraper()._wait_for_authenticated_page(page)
        self.assertNotIn('private', str(error.exception))
        self.assertNotIn('http', str(error.exception))

    def test_login_does_not_continue_when_page_not_ready(self):
        page = Mock()
        page.wait_for_function.side_effect = PlaywrightTimeoutError('timeout')
        scraper = self.scraper()
        with patch.object(scraper, '_click_login') as login:
            with self.assertRaises(FusionSolarAuthenticationError):
                scraper._maybe_login(page)
        login.assert_not_called()

    def test_unsuccessful_submit_is_not_treated_as_authenticated(self):
        page = Mock(url='https://example.test/unisso/login.action')
        page.locator.return_value.count.return_value = 0
        page.wait_for_function.side_effect = [True, PlaywrightTimeoutError('timeout')]
        scraper = self.scraper()
        with patch.object(scraper, '_click_login') as login:
            with self.assertRaisesRegex(FusionSolarAuthenticationError, 'authenticated plant portal'):
                scraper._maybe_login(page)
        login.assert_called_once()

    def test_authenticated_session_does_not_resubmit_credentials(self):
        page = Mock(url='https://example.test/cloud.html#/home/list')
        page.locator.return_value.count.return_value = 0
        scraper = self.scraper()
        with patch.object(scraper, '_click_login') as login:
            scraper._maybe_login(page)
        login.assert_not_called()

    def test_browser_uses_recovery_profile_and_closes_before_retry(self):
        scraper = self.scraper()
        playwright = MagicMock()
        launch = playwright.__enter__.return_value.chromium.launch_persistent_context
        with tempfile.TemporaryDirectory() as directory, patch(
            'power_reading.scrapers.fusionsolar_scraper.sync_playwright', return_value=playwright
        ), patch.object(scraper, '_maybe_login', side_effect=FusionSolarAuthenticationError('failed')):
            with self.assertRaises(FusionSolarAuthenticationError):
                scraper._scrape_once(Path(directory))
            self.assertEqual(launch.call_args.kwargs['user_data_dir'], str(Path(directory).resolve()))
        launch.return_value.close.assert_called_once_with()

    def test_saved_session_is_authenticated_before_extracting_power(self):
        scraper = self.scraper(use_saved_session_only=True)
        playwright = MagicMock()
        with tempfile.TemporaryDirectory() as directory, patch(
            'power_reading.scrapers.fusionsolar_scraper.sync_playwright', return_value=playwright
        ), patch.object(scraper, '_wait_for_authenticated_page', side_effect=FusionSolarAuthenticationError('expired')), patch.object(
            scraper, '_extract_current_power_from_table'
        ) as extract:
            with self.assertRaises(FusionSolarAuthenticationError):
                scraper._scrape_once(Path(directory))
        extract.assert_not_called()

    def test_plant_list_waits_for_requested_plant_not_only_app_shell(self):
        page = Mock(url='https://example.test/cloud.html#/home/list')
        scraper = self.scraper(plant_name='CEF HORECO Costesti')
        scraper._wait_for_plant_list(page)
        self.assertEqual(page.wait_for_function.call_args.kwargs['arg'], 'cef horeco costesti')
        self.assertEqual(page.wait_for_function.call_args.kwargs['timeout'], 15000)

    def test_elnet_requires_plant_list_power_even_when_overview_is_available(self):
        scraper = self.scraper(plant_name='Elnet Biomasa.GR')
        playwright = MagicMock()
        context = playwright.__enter__.return_value.chromium.launch_persistent_context.return_value
        with tempfile.TemporaryDirectory() as directory, patch(
            'power_reading.scrapers.fusionsolar_scraper.sync_playwright', return_value=playwright
        ), patch.object(scraper, '_open_session'), patch.object(
            scraper, '_read_validated_overview_active_power', return_value=(305.421, 'overview')
        ) as overview, patch.object(
            scraper, '_extract_current_power_with_plants_fallback', side_effect=[212.52, 0.0, None]
        ):
            result = scraper._scrape_once(Path(directory))
            self.assertEqual(result.pv_kw, 212.52)
            self.assertEqual(result.source, 'table-current-power-forced')
            self.assertEqual(scraper._scrape_once(Path(directory)).pv_kw, 0)
            with self.assertRaisesRegex(RuntimeError, 'Current Power is unavailable'):
                scraper._scrape_once(Path(directory))
            overview.assert_not_called()
            self.assertEqual(context.close.call_count, 3)

    def test_elnet_opens_list_view_and_uses_its_split_header(self):
        scraper = self.scraper(plant_name='Elnet Biomasa.GR')
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content("""
                    <table><tr><th>Active power (kW)</th></tr><tr><td>999</td></tr></table>
                    <script>
                    window.onhashchange = () => {
                      if (location.hash !== '#/home/list') return;
                      document.body.insertAdjacentHTML('beforeend', `
                        <div class="dpdesign-table">
                          <table><thead><tr><th>Plant Name</th><th>Capacity (kWp)</th>
                            <th>Current Power (kW)</th></tr></thead></table>
                          <table><tbody><tr><td>Elnet Biomasa.GR</td><td>3,123.120</td>
                            <td>212.52</td></tr></tbody></table>
                        </div>`);
                    };
                    </script>
                """)
                self.assertEqual(scraper._extract_current_power_with_plants_fallback(page), 212.52)
                page.locator('.dpdesign-table th').last.evaluate("e => e.textContent = 'Yield (kWh)'")
                self.assertIsNone(scraper._extract_current_power_from_table(page))
            finally:
                browser.close()

    def test_elnet_table_requires_matching_plant_and_current_power_column(self):
        scraper = self.scraper(plant_name='Elnet Biomasa.GR')
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                for header, cell, expected in (
                    ('Current Power (kW)', '212.52', 212.52),
                    ('Current Power (kW)', '0.305', 0.305),
                    ('Current Power (kW)', '1,234.56 kW', 1234.56),
                    ('Current Power (kW)', '0.225 MW', None),
                    ('Current Power', '212.52', None),
                    ('Putere activă (kW)', '1.234,56', 1234.56),
                    ('Current Power (kW)', '--', None),
                    ('Current Power (MW)', '0.21', None),
                    ('Yield today (kWh)', '952.47', None),
                ):
                    with self.subTest(header=header, cell=cell):
                        page.set_content(f"""
                            <table><thead><tr><th>Plant</th><th>Capacity</th><th>{header}</th></tr></thead>
                            <tbody><tr><td>Elnet Biomasa.GR</td><td>2700 kW</td><td>{cell}</td></tr>
                            <tr><td>Elnet Biomasa.GR 2</td><td>10 kW</td><td>9</td></tr></tbody></table>
                        """)
                        self.assertEqual(scraper._extract_current_power_from_table(page), expected)
            finally:
                browser.close()

    def test_overview_wait_accepts_requested_station_instead_of_requiring_table(self):
        page = Mock(url='https://example.test/cloud.html#/view/station/NE=123/overview')
        self.scraper(plant_name='Elnet Biomasa.GR')._wait_for_plant_list(page)
        script = page.wait_for_function.call_args.args[0]
        self.assertIn("location.hash.startsWith('#/view/station/')", script)
        self.assertIn("text.includes(plant)", script)
        self.assertIn("['active power', 'output power', 'current power']", script)
        self.assertEqual(page.wait_for_function.call_args.kwargs['arg'], 'elnet biomasa.gr')

    def test_missing_plant_row_fails_explicitly(self):
        page = Mock(url='https://example.test/uniportal/pvmswebsite/cloud.html#/home/list')
        page.wait_for_function.side_effect = PlaywrightTimeoutError('private details')
        with self.assertRaisesRegex(RuntimeError, 'requested plant row'):
            self.scraper(plant_name='CEF HORECO Costesti')._wait_for_plant_list(page)

    def test_public_portal_redirect_is_an_auth_failure_not_missing_plant(self):
        page = Mock(url='https://eu5.fusionsolar.huawei.com/uniportal/pvmswebsite/cloud.html#/home/list')

        def redirected(*args, **kwargs):
            page.url = 'https://eu5.fusionsolar.huawei.com/uniportal/portal'
            raise PlaywrightTimeoutError('private details')

        page.wait_for_function.side_effect = redirected
        with self.assertRaises(FusionSolarAuthenticationError):
            self.scraper(plant_name='CEF HORECO Costesti')._wait_for_plant_list(page)

    def test_login_without_verification_clicks_button(self):
        page, button, password = Mock(), Mock(), Mock()
        page.locator.return_value.count.return_value = 0
        button.count.return_value = 1
        self.scraper()._click_login(page, button, password)
        button.first.click.assert_called_once_with()

    def test_login_without_button_submits_with_enter(self):
        page, button, password = Mock(), Mock(), Mock()
        page.locator.return_value.count.return_value = 0
        button.count.return_value = 0
        self.scraper()._click_login(page, button, password)
        password.first.press.assert_called_once_with('Enter')

    def test_visible_verification_prevents_login_submission(self):
        page, button, password = Mock(), Mock(), Mock()
        page.locator.return_value.count.return_value = 1
        with self.assertRaises(FusionSolarVerificationRequired):
            self.scraper()._click_login(page, button, password)
        button.first.click.assert_not_called()
        password.first.press.assert_not_called()

    def test_verification_challenge_never_retries_in_clean_session(self):
        scraper = self.scraper()
        with patch.object(scraper, '_scrape_once', side_effect=FusionSolarVerificationRequired('verification')) as read:
            with self.assertRaises(FusionSolarVerificationRequired):
                scraper.scrape_once()
        self.assertEqual(read.call_count, 1)

    def test_verification_after_submission_is_not_an_auth_timeout(self):
        page = Mock()
        page.wait_for_function.side_effect = PlaywrightTimeoutError('timeout')
        page.locator.return_value.count.return_value = 1
        with self.assertRaises(FusionSolarVerificationRequired):
            self.scraper()._wait_for_authenticated_page(page)

    def test_updated_agreements_are_not_an_auth_retry(self):
        scraper = self.scraper()
        with patch.object(scraper, '_scrape_once', side_effect=FusionSolarConsentRequired('review required')) as read:
            with self.assertRaises(FusionSolarConsentRequired):
                scraper.scrape_once()
        self.assertEqual(read.call_count, 1)

    def test_update_notice_is_reported_without_clicking_agree(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.route('https://example.test/**', lambda route: route.fulfill(
                    content_type='text/html', body='''
                    <h2>Update Notice</h2>
                    <p>To provide better services, we have updated our Privacy Statement and User Agreement.</p>
                    <p>Please read the Privacy Statement carefully and agree to the User Agreement.</p>
                    <button onclick="window.accepted=true">Agree</button>
                    <script>window.accepted=false;</script>
                    '''))
                page.goto('https://example.test/uniportal/pvmswebsite/cloud.html#/home/list')
                with self.assertRaisesRegex(FusionSolarConsentRequired, 'review and acceptance'):
                    self.scraper(plant_name='CEF HORECO Costesti')._wait_for_plant_list(page)
                self.assertFalse(page.evaluate('window.accepted'))
            finally:
                browser.close()

    def test_consent_result_handle_is_disposed(self):
        page = Mock(url='https://example.test/uniportal/pvmswebsite/cloud.html#/home/list')
        handle = page.wait_for_function.return_value
        handle.json_value.return_value = 'consent-required'
        with self.assertRaises(FusionSolarConsentRequired):
            self.scraper(plant_name='CEF HORECO Costesti')._wait_for_plant_list(page)
        handle.dispose.assert_called_once()


if __name__ == '__main__':
    unittest.main()
