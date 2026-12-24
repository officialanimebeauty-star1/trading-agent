from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from olamyad_agent.browser.driver import DriverUnavailableError, FakeClock, FakeDriver
from olamyad_agent.browser.login_flow import (
    AuthState,
    LoginConfig,
    LoginFlow,
    ReauthRequiredError,
    default_login_config,
)
from olamyad_agent.browser.selectors import SELECTORS
from olamyad_agent.browser.session_store import SessionStore
from olamyad_agent.browser.status import AlertKind, CollectingAlertSink

LOGIN_URL = "https://platform.example.invalid/login"
AUTH_BALANCE = SELECTORS["account.balance"].selector
AUTH_MENU = SELECTORS["account.user_menu"].selector
LOGIN_FORM = SELECTORS["login.form"].selector
CAPTCHA = SELECTORS["login.captcha_marker"].selector


class FakeStorage:
    def __init__(self) -> None:
        self.saved: list[dict] = []

    def save(self, state) -> None:
        self.saved.append(state)


def make_config(**overrides) -> LoginConfig:
    base = {
        "login_url": LOGIN_URL,
        "authenticated_markers": (AUTH_BALANCE,),
        "login_form_markers": (LOGIN_FORM,),
        "captcha_markers": (CAPTCHA,),
        "poll_interval_s": 2.0,
        "timeout_s": 10.0,
    }
    base.update(overrides)
    return LoginConfig(**base)


class LoginFlowTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.driver = FakeDriver(clock=self.clock)
        self.driver.launch("/tmp/profile")
        self.sink = CollectingAlertSink()
        self.storage = FakeStorage()
        self.config = make_config()
        self.flow = LoginFlow(
            self.driver,
            self.config,
            alert_sink=self.sink,
            session_storage=self.storage,
        )

    def tearDown(self) -> None:
        pass


class TestLoginConfig(LoginFlowTestCase):
    def test_default_config_uses_registry_markers(self) -> None:
        config = default_login_config(LOGIN_URL)
        self.assertIn(AUTH_BALANCE, config.authenticated_markers)
        self.assertIn(AUTH_MENU, config.authenticated_markers)
        self.assertEqual(config.login_form_markers, (LOGIN_FORM,))
        self.assertEqual(config.captcha_markers, (CAPTCHA,))

    def test_config_validation(self) -> None:
        with self.assertRaises(ValueError):
            LoginConfig(login_url="", authenticated_markers=("x",))
        with self.assertRaises(ValueError):
            LoginConfig(login_url=LOGIN_URL, authenticated_markers=())
        with self.assertRaises(ValueError):
            make_config(poll_interval_s=0)
        with self.assertRaises(ValueError):
            make_config(timeout_s=-1)


class TestSessionDetection(LoginFlowTestCase):
    def test_initial_state_is_needs_login(self) -> None:
        self.assertEqual(self.flow.state, AuthState.NEEDS_LOGIN)

    def test_authenticated_marker_means_active(self) -> None:
        self.driver.set_element(AUTH_BALANCE, text="$10,000.00")
        self.assertTrue(self.flow.is_authenticated())
        self.assertEqual(self.flow.ensure_session().status, "authenticated")
        self.assertEqual(self.flow.state, AuthState.ACTIVE)
        self.assertEqual(self.driver.opened_urls, [])  # already active: no navigation

    def test_hidden_marker_is_not_authenticated(self) -> None:
        self.driver.set_element(AUTH_BALANCE, visible=False)
        self.assertFalse(self.flow.is_authenticated())
        self.assertEqual(self.flow.check_session(), AuthState.NEEDS_LOGIN)

    def test_second_marker_also_counts(self) -> None:
        flow = LoginFlow(
            self.driver,
            make_config(authenticated_markers=(AUTH_BALANCE, AUTH_MENU)),
        )
        self.driver.set_element(AUTH_MENU)
        self.assertTrue(flow.is_authenticated())

    def test_dead_driver_is_not_authenticated(self) -> None:
        self.driver.set_element(AUTH_BALANCE)
        self.driver.crash()
        self.assertFalse(self.flow.is_authenticated())
        with self.assertRaises(DriverUnavailableError):
            self.flow.wait_for_human_login()
        with self.assertRaises(DriverUnavailableError):
            self.flow.ensure_session()


class TestManualLoginWait(LoginFlowTestCase):
    def test_human_login_completes_and_saves_session(self) -> None:
        # the human logs in after ~6 seconds (3 polls)
        login_at = self.clock.now() + 6.0

        def human_sleeps(seconds: float) -> None:
            self.clock.sleep(seconds)
            if self.clock.now() >= login_at:
                self.driver.set_element(AUTH_BALANCE, text="$9,750.00")
                self.driver.cookies = [
                    {"name": "session_id", "value": "cookie-123", "domain": ".platform.example.invalid", "path": "/"}
                ]

        flow = LoginFlow(
            self.driver,
            self.config,
            sleep=human_sleeps,
            alert_sink=self.sink,
            session_storage=self.storage,
        )
        result = flow.wait_for_human_login()
        self.assertEqual(result.status, "authenticated")
        self.assertTrue(result.authenticated)
        self.assertEqual(result.state, AuthState.ACTIVE)
        self.assertTrue(result.session_saved)
        self.assertIsNone(result.alert)
        self.assertEqual(len(self.sink), 0)
        self.assertEqual(self.driver.opened_urls, [LOGIN_URL])
        self.assertEqual(len(self.storage.saved), 1)
        self.assertEqual(self.storage.saved[0]["cookies"][0]["value"], "cookie-123")
        self.assertEqual(flow.login_page_opens, 1)
        self.assertEqual(
            [(t.from_state, t.to_state) for t in flow.history],
            [
                (AuthState.NEEDS_LOGIN, AuthState.WAITING_FOR_HUMAN),
                (AuthState.WAITING_FOR_HUMAN, AuthState.ACTIVE),
            ],
        )

    def test_timeout_returns_to_needs_login_and_notifies(self) -> None:
        self.driver.page_builders[LOGIN_URL] = lambda d: d.set_element(LOGIN_FORM, tag="form")
        result = self.flow.wait_for_human_login()
        self.assertEqual(result.status, "timed_out")
        self.assertFalse(result.authenticated)
        self.assertEqual(result.state, AuthState.NEEDS_LOGIN)
        self.assertEqual(self.flow.state, AuthState.NEEDS_LOGIN)
        self.assertEqual(result.waited_s, 10.0)
        self.assertEqual(result.polls, 6)  # polls at 0,2,4,6,8,10
        self.assertIsNotNone(result.alert)
        self.assertEqual(result.alert.kind, AlertKind.NEEDS_REAUTH)
        self.assertEqual(result.alert.payload["login_url"], LOGIN_URL)
        self.assertEqual(len(self.sink.of_kind(AlertKind.NEEDS_REAUTH)), 1)
        self.assertEqual(
            [(t.from_state, t.to_state) for t in self.flow.history],
            [
                (AuthState.NEEDS_LOGIN, AuthState.WAITING_FOR_HUMAN),
                (AuthState.WAITING_FOR_HUMAN, AuthState.NEEDS_LOGIN),
            ],
        )

    def test_timeout_zero_polls_once(self) -> None:
        result = self.flow.wait_for_human_login(timeout_s=0)
        self.assertEqual(result.status, "timed_out")
        self.assertEqual(result.polls, 1)
        self.assertEqual(result.waited_s, 0.0)

    def test_success_right_after_open_no_wait(self) -> None:
        self.driver.page_builders[LOGIN_URL] = lambda d: d.set_element(AUTH_BALANCE)
        result = self.flow.wait_for_human_login()
        self.assertEqual(result.status, "authenticated")
        self.assertEqual(result.polls, 1)
        self.assertEqual(result.waited_s, 0.0)

    def test_already_authenticated_wait_is_noop(self) -> None:
        self.driver.set_element(AUTH_BALANCE)
        result = self.flow.wait_for_human_login()
        self.assertTrue(result.authenticated)
        self.assertEqual(self.driver.opened_urls, [])
        self.assertEqual(self.storage.saved, [])

    def test_save_session_can_be_disabled(self) -> None:
        self.driver.page_builders[LOGIN_URL] = lambda d: d.set_element(AUTH_BALANCE)
        result = self.flow.wait_for_human_login(save_session=False)
        self.assertTrue(result.authenticated)
        self.assertFalse(result.session_saved)
        self.assertEqual(self.storage.saved, [])

    def test_without_storage_nothing_is_saved(self) -> None:
        flow = LoginFlow(self.driver, self.config)
        self.driver.page_builders[LOGIN_URL] = lambda d: d.set_element(AUTH_BALANCE)
        result = flow.wait_for_human_login()
        self.assertTrue(result.authenticated)
        self.assertFalse(result.session_saved)


class TestCaptchaAndNoInteraction(LoginFlowTestCase):
    def test_captcha_is_reported_but_never_touched(self) -> None:
        self.driver.page_builders[LOGIN_URL] = lambda d: (
            d.set_element(LOGIN_FORM, tag="form"),
            d.set_element(CAPTCHA, tag="iframe"),
        )
        result = self.flow.wait_for_human_login(timeout_s=4)
        self.assertEqual(result.status, "timed_out")
        self.assertEqual(result.human_action_required, "captcha")
        self.assertEqual(self.driver.click_calls, [])
        self.assertEqual(self.driver.fill_calls, [])
        self.assertEqual(self.sink.alerts[0].payload["human_action_required"], "captcha")

    def test_flow_never_clicks_or_fills_anything(self) -> None:
        self.driver.set_element(LOGIN_FORM, tag="form")
        self.driver.set_element(SELECTORS["login.email_field"].selector, tag="input")
        self.driver.set_element(SELECTORS["login.submit_button"].selector, tag="button")
        self.driver.set_element(CAPTCHA, tag="iframe")

        def human_sleeps(seconds: float) -> None:
            self.clock.sleep(seconds)
            if self.clock.now() >= 4.0:
                self.driver.set_element(AUTH_BALANCE)

        flow = LoginFlow(self.driver, self.config, sleep=human_sleeps)
        flow.ensure_session()
        self.assertEqual(self.driver.click_calls, [])
        self.assertEqual(self.driver.fill_calls, [])
        call_names = {name for name, _, _ in self.driver.calls}
        self.assertNotIn("fill", call_names)
        self.assertNotIn("click", call_names)

    def test_source_has_no_credential_entry_calls(self) -> None:
        import inspect

        from olamyad_agent.browser import login_flow as module

        source = inspect.getsource(module)
        for forbidden in (".fill(", ".type(", "keyboard", "solve_captcha", "bypass"):
            self.assertNotIn(forbidden, source)


class TestReauthStateMachine(LoginFlowTestCase):
    def test_active_to_needs_login_to_active(self) -> None:
        # become active
        self.driver.set_element(AUTH_BALANCE)
        self.flow.ensure_session()
        self.assertEqual(self.flow.state, AuthState.ACTIVE)

        # session expires mid-run
        self.driver.remove_element(AUTH_BALANCE)
        with self.assertRaises(ReauthRequiredError) as ctx:
            self.flow.require_authenticated()
        self.assertEqual(ctx.exception.alert.kind, AlertKind.NEEDS_REAUTH)
        self.assertEqual(self.flow.state, AuthState.NEEDS_LOGIN)
        self.assertEqual(len(self.sink.of_kind(AlertKind.NEEDS_REAUTH)), 1)

        # human logs back in via the live view
        self.driver.page_builders[LOGIN_URL] = lambda d: d.set_element(LOGIN_FORM, tag="form")

        def human_sleeps(seconds: float) -> None:
            self.clock.sleep(seconds)
            self.driver.set_element(AUTH_BALANCE)

        flow = LoginFlow(
            self.driver,
            self.config,
            sleep=human_sleeps,
            alert_sink=self.sink,
            session_storage=self.storage,
        )
        flow._transition(AuthState.NEEDS_LOGIN, "carry over")  # already needs_login; no-op
        result = flow.wait_for_human_login(timeout_s=4)
        self.assertEqual(result.state, AuthState.ACTIVE)
        self.assertEqual(len(self.storage.saved), 1)
        self.assertEqual(
            [(t.from_state, t.to_state) for t in flow.history],
            [
                (AuthState.NEEDS_LOGIN, AuthState.WAITING_FOR_HUMAN),
                (AuthState.WAITING_FOR_HUMAN, AuthState.ACTIVE),
            ],
        )

    def test_reauth_cycle_on_single_flow_instance(self) -> None:
        flow = self.flow
        self.driver.set_element(AUTH_BALANCE)
        flow.ensure_session()
        self.assertEqual(flow.state, AuthState.ACTIVE)

        self.driver.remove_element(AUTH_BALANCE)
        alert = flow.mark_session_lost("token expired")
        self.assertIsNotNone(alert)
        self.assertEqual(flow.state, AuthState.NEEDS_LOGIN)

        # repeated loss detection is quiet
        self.assertIsNone(flow.mark_session_lost("again"))
        self.assertEqual(len(self.sink.alerts), 1)

        # human logs in again
        self.driver.page_builders[LOGIN_URL] = lambda d: d.set_element(AUTH_BALANCE)
        result = flow.wait_for_human_login()
        self.assertEqual(result.state, AuthState.ACTIVE)

        states = [(t.from_state, t.to_state) for t in flow.history]
        self.assertEqual(
            states,
            [
                (AuthState.NEEDS_LOGIN, AuthState.ACTIVE),
                (AuthState.ACTIVE, AuthState.NEEDS_LOGIN),
                (AuthState.NEEDS_LOGIN, AuthState.WAITING_FOR_HUMAN),
                (AuthState.WAITING_FOR_HUMAN, AuthState.ACTIVE),
            ],
        )

    def test_mark_session_lost_when_never_active_is_quiet(self) -> None:
        self.assertIsNone(self.flow.mark_session_lost())
        self.assertEqual(len(self.sink), 0)

    def test_require_authenticated_logged_out_raises_without_duplicate_alert(self) -> None:
        with self.assertRaises(ReauthRequiredError) as ctx:
            self.flow.require_authenticated()
        self.assertEqual(ctx.exception.alert.kind, AlertKind.NEEDS_REAUTH)
        self.assertEqual(len(self.sink), 0)

    def test_require_authenticated_when_active_returns(self) -> None:
        self.driver.set_element(AUTH_BALANCE)
        self.flow.require_authenticated()
        self.assertEqual(self.flow.state, AuthState.ACTIVE)


class TestSessionStoreIntegration(LoginFlowTestCase):
    def test_login_saves_encrypted_session_through_real_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.enc"
            store = SessionStore.with_key(path, b"k" * 32)
            flow = LoginFlow(self.driver, self.config, session_storage=store)
            self.driver.cookies = [
                {"name": "session_id", "value": "very-secret-cookie", "domain": ".platform.example.invalid", "path": "/"}
            ]
            self.driver.page_builders[LOGIN_URL] = lambda d: d.set_element(AUTH_BALANCE)
            result = flow.ensure_session()
            self.assertTrue(result.session_saved)
            raw = path.read_bytes()
            self.assertNotIn(b"very-secret-cookie", raw)
            loaded = store.load()
            self.assertEqual(loaded["cookies"][0]["value"], "very-secret-cookie")


if __name__ == "__main__":
    unittest.main()
