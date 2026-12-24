from __future__ import annotations

import unittest

from sqlalchemy import select

from olamyad_agent.db.models import AuditLog, SystemState
from olamyad_agent.risk.kill_switch import (
    disengage_kill_switch,
    engage_kill_switch,
    is_kill_switch_engaged,
    set_active_mode,
)
from tests.support import make_session, make_sqlite_engine


class TestKillSwitch(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = make_sqlite_engine()
        self.session = make_session(self.engine)

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_default_off(self) -> None:
        self.assertFalse(is_kill_switch_engaged(self.session))

    def test_engage_persists_and_audits(self) -> None:
        engage_kill_switch(self.session, "daily loss limit breached", actor="risk_engine")
        self.session.commit()
        self.assertTrue(is_kill_switch_engaged(self.session))
        state = self.session.get(SystemState, 1)
        self.assertEqual(state.kill_switch_reason, "daily loss limit breached")
        self.assertIsNotNone(state.kill_switch_engaged_at)
        logs = self.session.scalars(select(AuditLog)).all()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].action, "engage")
        self.assertEqual(logs[0].actor, "risk_engine")
        self.assertEqual(logs[0].payload["reason"], "daily loss limit breached")

    def test_engage_survives_new_session(self) -> None:
        engage_kill_switch(self.session, "emergency stop")
        self.session.commit()
        self.session.close()
        fresh = make_session(self.engine)
        try:
            self.assertTrue(is_kill_switch_engaged(fresh))
        finally:
            fresh.close()

    def test_disengage_clears_and_audits(self) -> None:
        engage_kill_switch(self.session, "test")
        disengage_kill_switch(self.session, actor="user", reason="reviewed")
        self.session.commit()
        self.assertFalse(is_kill_switch_engaged(self.session))
        actions = [row.action for row in self.session.scalars(select(AuditLog)).all()]
        self.assertEqual(actions, ["engage", "disengage"])

    def test_set_active_mode_audits_change(self) -> None:
        set_active_mode(self.session, "analysis_only")
        self.session.commit()
        state = self.session.get(SystemState, 1)
        self.assertEqual(state.active_mode, "analysis_only")
        log = self.session.scalars(select(AuditLog)).one()
        self.assertEqual(log.payload, {"from": "signal", "to": "analysis_only"})


if __name__ == "__main__":
    unittest.main()
