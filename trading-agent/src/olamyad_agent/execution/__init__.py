"""Execution layer (Phase 5a): broker protocol, paper broker, OMS, modes, positions."""

from .broker import (
    Broker,
    BrokerBalance,
    BrokerError,
    BrokerFill,
    BrokerOrder,
    BrokerOrderRequest,
    BrokerPosition,
    InvalidOrderError,
    OrderNotFoundError,
    PaperBroker,
    TrailingSpec,
    UnknownSymbolError,
)
from .modes import (
    DEFAULT_EXECUTION_MODE_VALUE,
    ExecutionMode,
    ExplicitModeRequired,
    ModeError,
    get_execution_mode,
    kill_switch_engaged,
    parse_execution_mode,
    set_execution_mode,
)
from .oms import OMS, ExecutionResult, OMSAlert, ReconciliationReport
from .position_manager import ClosedPositionResult, ExitCheck, PositionManager

__all__ = [
    "Broker",
    "BrokerBalance",
    "BrokerError",
    "BrokerFill",
    "BrokerOrder",
    "BrokerOrderRequest",
    "BrokerPosition",
    "ClosedPositionResult",
    "DEFAULT_EXECUTION_MODE_VALUE",
    "ExecutionMode",
    "ExecutionResult",
    "ExitCheck",
    "ExplicitModeRequired",
    "InvalidOrderError",
    "ModeError",
    "OMS",
    "OMSAlert",
    "OrderNotFoundError",
    "PaperBroker",
    "PositionManager",
    "ReconciliationReport",
    "TrailingSpec",
    "UnknownSymbolError",
    "get_execution_mode",
    "kill_switch_engaged",
    "parse_execution_mode",
    "set_execution_mode",
]
