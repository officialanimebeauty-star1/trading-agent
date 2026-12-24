from __future__ import annotations

import unittest

from olamyad_agent.notifications import (
    EXPLANATIONS,
    NotificationConfigError,
    NotificationEvent,
    NotificationKind,
    TelegramNotifier,
    TelegramTransportError,
)

PAYLOADS: dict[NotificationKind, dict[str, object]] = {
    NotificationKind.NEW_SIGNAL: {
        "signal_id": 11,
        "symbol": "BTC/USDT",
        "direction": "long",
        "timeframe": "1h",
        "entry_zone_low": 99.0,
        "entry_zone_high": 101.0,
        "stop_loss": 98.0,
        "tp1": 105.0,
        "tp2": 110.0,
        "tp3": 115.0,
        "rr": 2.5,
    },
    NotificationKind.ORDER_FILLED: {
        "order_id": 7,
        "signal_id": 11,
        "symbol": "BTC/USDT",
        "side": "buy",
        "quantity": 0.1,
        "price": 100.25,
        "fee": 0.05,
        "mode": "manual_approval",
        "position_id": 3,
    },
    NotificationKind.POSITION_CLOSED: {
        "position_id": 3,
        "symbol": "BTC/USDT",
        "direction": "long",
        "exit_price": 105.0,
        "realized_pnl": 12.5,
        "reason": "tp1",
        "outcome": "win",
    },
    NotificationKind.RISK_LIMIT_REACHED: {
        "signal_id": 12,
        "symbol": "BTC/USDT",
        "side": "buy",
        "primary_code": "max_open_positions",
        "rejection_codes": ["max_open_positions"],
    },
    NotificationKind.KILL_SWITCH: {
        "reason": "emergency stop",
        "actor": "user",
        "cancelled_orders": [1, 2],
    },
    NotificationKind.ORDER_REJECTED: {
        "order_id": 9,
        "symbol": "BTC/USDT",
        "side": "buy",
        "reason": "kill_switch",
    },
    NotificationKind.RECONCILIATION_MISMATCH: {
        "mismatches": ["internal position 1 BTC/USDT missing at broker"],
    },
}

EXPECTED_DETAILS: dict[NotificationKind, tuple[str, ...]] = {
    NotificationKind.NEW_SIGNAL: ("symbol=BTC/USDT", "direction=long", "stop_loss=98", "rr=2.5"),
    NotificationKind.ORDER_FILLED: ("quantity=0.1", "price=100.25", "mode=manual_approval"),
    NotificationKind.POSITION_CLOSED: ("realized_pnl=12.5", "reason=tp1", "outcome=win"),
    NotificationKind.RISK_LIMIT_REACHED: ("primary_code=max_open_positions", "symbol=BTC/USDT"),
    NotificationKind.KILL_SWITCH: ("reason=emergency stop", "cancelled_orders=1,2"),
    NotificationKind.ORDER_REJECTED: ("order_id=9", "reason=kill_switch"),
    NotificationKind.RECONCILIATION_MISMATCH: ("mismatches=internal position 1 BTC/USDT missing at broker",),
}


class FakeTransport:
    def __init__(self, response: object = None, exc: Exception | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self.response = {"ok": True} if response is None else response
        self.exc = exc

    def __call__(self, url: str, payload: dict[str, object], *, timeout: float):
        self.calls.append({"url": url, "payload": payload, "timeout": timeout})
        if self.exc is not None:
            raise self.exc
        return self.response


class TestTelegramNotifications(unittest.TestCase):
    def _notifier(self, transport) -> TelegramNotifier:
        return TelegramNotifier(token="token123", chat_id="4242", transport=transport)

    def test_notify_sends_exact_payload_through_injected_transport(self) -> None:
        transport = FakeTransport(response={"ok": True, "result": {"message_id": 1}})
        notifier = self._notifier(transport)
        event = NotificationEvent(
            kind=NotificationKind.ORDER_FILLED,
            message="BTC/USDT buy 0.1 filled at 100.25",
            payload=PAYLOADS[NotificationKind.ORDER_FILLED],
            severity="info",
        )
        response = notifier.notify(event)
        self.assertEqual(response["ok"], True)
        self.assertEqual(len(transport.calls), 1)
        call = transport.calls[0]
        self.assertEqual(call["url"], "https://api.telegram.org/bottoken123/sendMessage")
        self.assertEqual(call["timeout"], 10.0)
        payload = call["payload"]
        self.assertEqual(payload["chat_id"], "4242")
        self.assertEqual(payload["disable_web_page_preview"], True)
        self.assertEqual(payload["text"], notifier.format_text(event))
        self.assertIn("[order_filled] BTC/USDT buy 0.1 filled at 100.25", payload["text"])
        self.assertIn(EXPLANATIONS[NotificationKind.ORDER_FILLED], payload["text"])

    def test_every_kind_message_includes_required_explanation_and_details(self) -> None:
        transport = FakeTransport()
        notifier = self._notifier(transport)
        for kind in NotificationKind:
            with self.subTest(kind=kind):
                payload = PAYLOADS[kind]
                event = NotificationEvent(kind=kind, message=f"msg-{kind.value}", payload=payload)
                text = notifier.format_text(event)
                # header carries kind + original message
                self.assertIn(f"[{kind.value}] msg-{kind.value}", text)
                # required explanation is always present
                self.assertIn(EXPLANATIONS[kind], text)
                self.assertIn(kind, EXPLANATIONS)
                # key facts from the payload are rendered
                for expected in EXPECTED_DETAILS[kind]:
                    self.assertIn(expected, text)
                # build_payload and notify use the same formatted text
                built = notifier.build_payload(event)
                self.assertEqual(built["text"], text)

    def test_each_kind_sends_through_transport_with_kind_in_text(self) -> None:
        transport = FakeTransport()
        notifier = self._notifier(transport)
        for kind in NotificationKind:
            notifier.notify(
                NotificationEvent(kind=kind, message="hello", payload=PAYLOADS[kind])
            )
        self.assertEqual(len(transport.calls), len(list(NotificationKind)))
        sent_kinds = [
            call["payload"]["text"].split("]", 1)[0].lstrip("[") for call in transport.calls
        ]
        self.assertEqual(sent_kinds, [kind.value for kind in NotificationKind])
        for call in transport.calls:
            text = call["payload"]["text"]
            self.assertTrue(any(explanation in text for explanation in EXPLANATIONS.values()))

    def test_transport_error_is_wrapped(self) -> None:
        transport = FakeTransport(exc=OSError("network down"))
        notifier = self._notifier(transport)
        with self.assertRaises(TelegramTransportError) as ctx:
            notifier.notify(
                NotificationEvent(kind=NotificationKind.KILL_SWITCH, message="stop", payload={})
            )
        self.assertIn("network down", str(ctx.exception))
        self.assertEqual(len(transport.calls), 1)

    def test_missing_config_raises_before_transport_is_called(self) -> None:
        transport = FakeTransport()
        notifier = TelegramNotifier.from_env({}, transport=transport)
        with self.assertRaises(NotificationConfigError):
            notifier.notify(
                NotificationEvent(kind=NotificationKind.NEW_SIGNAL, message="x", payload={})
            )
        self.assertEqual(transport.calls, [])

    def test_from_env_wires_transport_and_defaults(self) -> None:
        transport = FakeTransport()
        notifier = TelegramNotifier.from_env(
            {"TELEGRAM_BOT_TOKEN": "abc", "TELEGRAM_CHAT_ID": "99"}, transport=transport
        )
        notifier.notify(
            NotificationEvent(kind=NotificationKind.NEW_SIGNAL, message="hi", payload=PAYLOADS[NotificationKind.NEW_SIGNAL])
        )
        self.assertEqual(transport.calls[0]["url"], "https://api.telegram.org/botabc/sendMessage")
        self.assertEqual(transport.calls[0]["payload"]["chat_id"], "99")


if __name__ == "__main__":
    unittest.main()
