from __future__ import annotations

import os
import unittest
from unittest import mock

from sqlalchemy import select

from olamyad_agent.config import Settings
from olamyad_agent.db.models import AuditLog, SystemState
from olamyad_agent.execution.modes import (
    DEFAULT_EXECUTION_MODE_VALUE,
    ExecutionMode,
    ExplicitModeRequired,
    ModeError,
    get_execution_mode,
    kill_switch_engaged,
    set_execution_mode,
)
from olamyad_agent.risk.kill_switch import engage_kill_switch
from tests.support import make_session, make_sqlite_engine


class TestExecutionModes(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = make_sqlite_engine()
        self.session = make_session(self.engine)

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_default_is_manual_approval(self) -> None:
        self.assertEqual(get_execution_mode(self.session), ExecutionMode.MANUAL_APPROVAL)
        state = self.session.get(SystemState, 1)
        self.assertIsNotNone(state)
        self.assertEqual(state.execution_mode, "manual_approval")
        self.assertEqual(state.active_mode, "signal")  # access mode untouched

    def test_model_column_default_is_manual_approval(self) -> None:
        self.session.add(SystemState(id=1))
        self.session.commit()
        state = self.session.get(SystemState, 1)
        self.assertEqual(state.execution_mode, "manual_approval")

    def test_mode_switch_is_audited(self) -> None:
        set_execution_mode(self.session, ExecutionMode.SEMI_AUTO, reason="testing semi auto")
        self.assertEqual(get_execution_mode(self.session), ExecutionMode.SEMI_AUTO)
        log = self.session.scalars(select(AuditLog)).one()
        self.assertEqual(log.category, "config")
        self.assertEqual(log.action, "set_execution_mode")
        self.assertEqual(log.payload, {"from": "manual_approval", "to": "semi_auto", "explicit": False})
        self.assertEqual(log.reason, "testing semi auto")

    def test_autonomous_requires_explicit_flip(self) -> None:
        with self.assertRaises(ExplicitModeRequired):
            set_execution_mode(self.session, ExecutionMode.AUTONOMOUS)
        self.assertEqual(get_execution_mode(self.session), ExecutionMode.MANUAL_APPROVAL)
        self.assertIsNone(self.session.scalars(select(AuditLog)).first())

        state = set_execution_mode(self.session, "autonomous", explicit=True, actor="user")
        self.assertEqual(state.execution_mode, "autonomous")
        self.assertEqual(get_execution_mode(self.session), ExecutionMode.AUTONOMOUS)
        log = self.session.scalars(select(AuditLog)).one()
        self.assertEqual(log.payload, {"from": "manual_approval", "to": "autonomous", "explicit": True})

    def test_same_mode_is_noop_without_audit(self) -> None:
        set_execution_mode(self.session, "semi_auto")
        set_execution_mode(self.session, "semi_auto")
        logs = self.session.scalars(select(AuditLog)).all()
        self.assertEqual(len(logs), 1)

    def test_unknown_mode_rejected(self) -> None:
        with self.assertRaises(ModeError):
            set_execution_mode(self.session, "yolo")

    def test_kill_switch_helper_reflects_persistent_state(self) -> None:
        self.assertFalse(kill_switch_engaged(self.session))
        engage_kill_switch(self.session, "test")
        self.assertTrue(kill_switch_engaged(self.session))

    def test_config_default_and_env_override(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            settings = Settings(_env_file=None)
        self.assertEqual(settings.execution_mode, DEFAULT_EXECUTION_MODE_VALUE)
        with mock.patch.dict(os.environ, {"EXECUTION_MODE": "semi_auto"}, clear=True):
            settings = Settings(_env_file=None)
        self.assertEqual(settings.execution_mode, "semi_auto")
        with mock.patch.dict(os.environ, {"EXECUTION_MODE": "yolo"}, clear=True):
            with self.assertRaises(Exception):
                Settings(_env_file=None)

    def test_mode_survives_new_session(self) -> None:
        set_execution_mode(self.session, "semi_auto")
        self.session.commit()
        self.session.close()
        fresh = make_session(self.engine)
        try:
            self.assertEqual(get_execution_mode(fresh), ExecutionMode.SEMI_AUTO)
        finally:
            fresh.close()


if __name__ == "__main__":
    unittest.main()
