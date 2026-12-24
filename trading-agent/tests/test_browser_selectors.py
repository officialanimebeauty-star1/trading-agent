from __future__ import annotations

import unittest

from olamyad_agent.browser.driver import FakeClock, FakeDriver
from olamyad_agent.browser.selectors import (
    DEFAULT_HEALTHCHECK_NAMES,
    LOGIN_PAGE_SELECTORS,
    REGISTRY_VERSION,
    SELECTORS,
    SelectorHealthError,
    SelectorTemplateError,
    get_spec,
    render_selector,
    run_healthcheck,
)


def loaded_driver() -> FakeDriver:
    driver = FakeDriver(clock=FakeClock())
    driver.launch("/tmp/profile")
    for name in DEFAULT_HEALTHCHECK_NAMES:
        driver.set_element(SELECTORS[name].selector)
    return driver


class TestRegistry(unittest.TestCase):
    def test_registry_is_consistent(self) -> None:
        self.assertGreater(len(SELECTORS), 10)
        for name, spec in SELECTORS.items():
            self.assertEqual(spec.name, name)
            self.assertTrue(spec.selector, name)
            self.assertTrue(spec.page, name)
            self.assertTrue(spec.description, name)
            # nothing is verified against the real platform yet
            self.assertFalse(spec.verified, name)

    def test_pages_are_known(self) -> None:
        pages = {spec.page for spec in SELECTORS.values()}
        self.assertEqual(pages, {"login", "trading", "positions", "account", "quotes"})

    def test_default_healthcheck_names_exclude_login(self) -> None:
        self.assertTrue(DEFAULT_HEALTHCHECK_NAMES)
        for name in DEFAULT_HEALTHCHECK_NAMES:
            self.assertNotIn(name, LOGIN_PAGE_SELECTORS)
            self.assertTrue(SELECTORS[name].critical)

    def test_no_withdraw_deposit_or_transfer_selectors_exist(self) -> None:
        for name, spec in SELECTORS.items():
            lower = (name + " " + spec.selector + " " + spec.description).lower()
            for token in ("withdraw", "deposit", "transfer"):
                self.assertNotIn(token, lower, f"{name} mentions {token}")

    def test_templated_specs_declare_placeholders(self) -> None:
        templated = [s for s in SELECTORS.values() if s.templated]
        self.assertGreaterEqual(len(templated), 4)
        for spec in templated:
            self.assertIn("{", spec.selector, spec.name)

    def test_registry_version_present(self) -> None:
        self.assertIn("unverified", REGISTRY_VERSION)

    def test_get_spec_unknown_raises(self) -> None:
        with self.assertRaises(KeyError):
            get_spec("does.not.exist")


class TestRenderSelector(unittest.TestCase):
    def test_plain_selector_returns_as_is(self) -> None:
        spec = SELECTORS["trading.buy_up_button"]
        self.assertEqual(render_selector("trading.buy_up_button"), spec.selector)

    def test_template_renders(self) -> None:
        rendered = render_selector("trading.asset_option", symbol="EURUSD")
        self.assertEqual(rendered, "[data-testid='asset-option'][data-symbol='EURUSD']")
        rendered = render_selector("positions.close_button_by_id", position_id="demo-pos-0001")
        self.assertIn("data-position-id='demo-pos-0001'", rendered)

    def test_template_requires_params(self) -> None:
        with self.assertRaises(SelectorTemplateError):
            render_selector("trading.asset_option")

    def test_template_rejects_injection(self) -> None:
        for bad in ("EUR'] button", "a\"b", "x=y", "", "a b", "a" * 100):
            with self.assertRaises(SelectorTemplateError, msg=repr(bad)):
                render_selector("trading.asset_option", symbol=bad)

    def test_template_rejects_bad_types(self) -> None:
        with self.assertRaises(SelectorTemplateError):
            render_selector("trading.expiry_option", expiry_s=True)
        with self.assertRaises(SelectorTemplateError):
            render_selector("trading.expiry_option", expiry_s=["60"])

    def test_unknown_template_param_rejected(self) -> None:
        with self.assertRaises(SelectorTemplateError):
            render_selector("trading.asset_option", nope="EURUSD")

    def test_expiry_option_renders_int(self) -> None:
        self.assertEqual(
            render_selector("trading.expiry_option", expiry_s=60),
            "[data-testid='expiry-option'][data-seconds='60']",
        )


class TestHealthcheck(unittest.TestCase):
    def test_healthy_page_passes(self) -> None:
        driver = loaded_driver()
        report = run_healthcheck(driver)
        self.assertTrue(report.ok)
        self.assertEqual(report.missing, ())
        self.assertEqual(set(report.checked), set(DEFAULT_HEALTHCHECK_NAMES))
        self.assertEqual(set(report.present), set(DEFAULT_HEALTHCHECK_NAMES))
        self.assertEqual(report.page_url, driver.current_url())
        self.assertEqual(report.registry_version, REGISTRY_VERSION)
        as_dict = report.as_dict()
        self.assertTrue(as_dict["ok"])
        self.assertEqual(as_dict["missing"], [])

    def test_missing_critical_selector_raises_and_halts(self) -> None:
        driver = loaded_driver()
        name = "trading.amount_input"
        driver.remove_element(SELECTORS[name].selector)
        with self.assertRaises(SelectorHealthError) as ctx:
            run_healthcheck(driver)
        report = ctx.exception.report
        self.assertFalse(report.ok)
        self.assertEqual([n for n, _ in report.missing], [name])
        self.assertEqual(report.missing[0][1], SELECTORS[name].selector)
        self.assertIn(name, str(ctx.exception))

    def test_hidden_critical_selector_counts_as_missing(self) -> None:
        driver = loaded_driver()
        name = "positions.panel"
        driver.set_element(SELECTORS[name].selector, visible=False)
        with self.assertRaises(SelectorHealthError):
            run_healthcheck(driver)

    def test_missing_optional_selector_is_only_a_warning(self) -> None:
        driver = loaded_driver()
        report = run_healthcheck(driver, names=("trading.order_form", "positions.empty_state"))
        self.assertTrue(report.ok)
        self.assertEqual(report.warnings, (("positions.empty_state", SELECTORS["positions.empty_state"].selector),))

    def test_raise_on_failure_false_returns_report(self) -> None:
        driver = loaded_driver()
        driver.remove_element(SELECTORS["trading.order_form"].selector)
        report = run_healthcheck(driver, raise_on_failure=False)
        self.assertFalse(report.ok)
        self.assertEqual([n for n, _ in report.missing], ["trading.order_form"])

    def test_named_subset_only_checks_those_selectors(self) -> None:
        driver = loaded_driver()
        driver.remove_element(SELECTORS["trading.order_form"].selector)  # not in subset
        report = run_healthcheck(driver, names=("account.balance", "positions.panel"))
        self.assertTrue(report.ok)
        self.assertEqual(report.checked, ("account.balance", "positions.panel"))
        queried = [args[0] for name, args, _ in driver.calls if name == "query"]
        self.assertEqual(
            set(queried),
            {SELECTORS["account.balance"].selector, SELECTORS["positions.panel"].selector},
        )

    def test_login_page_selectors_can_be_checked_explicitly(self) -> None:
        driver = loaded_driver()
        driver.set_element(SELECTORS["login.form"].selector, tag="form")
        report = run_healthcheck(driver, names=("login.form", "login.captcha_marker"))
        self.assertTrue(report.ok)
        self.assertEqual(len(report.warnings), 1)  # captcha marker absent is fine

    def test_unknown_name_in_healthcheck_raises_key_error(self) -> None:
        driver = loaded_driver()
        with self.assertRaises(KeyError):
            run_healthcheck(driver, names=("no.such.selector",))

    def test_healthcheck_reports_failed_after_driver_crash(self) -> None:
        driver = loaded_driver()
        driver.crash()
        report = run_healthcheck(driver, names=("account.balance",), raise_on_failure=False)
        self.assertFalse(report.ok)


if __name__ == "__main__":
    unittest.main()
