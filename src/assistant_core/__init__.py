"""Personal computer-use assistant core (Phases 1-2)."""

from assistant_core.controller import TaskController
from assistant_core.desktop_win import WindowsDesktopDriver
from assistant_core.device import DeviceDriver
from assistant_core.fake_device import FakeDevice
from assistant_core.keystore import (
    InMemorySecretStore,
    OSKeyringStore,
    SecretStore,
    delete_api_key,
    get_api_key,
    get_or_create_db_key,
    set_api_key,
)
from assistant_core.llm import LLMAdapter, LiteLLMAdapter, MockLLMAdapter, ModelConfig
from assistant_core.memory_guard import detect_secret, rank_relevant_memory
from assistant_core.policy import PolicyConfig, PolicyGate, load_policy
from assistant_core.schemas import (
    ActionProposal,
    ActionResult,
    ForegroundContext,
    MemoryFact,
    MessageRecord,
    PolicyDecision,
    PolicyResult,
    RoutineRecord,
    RoutineStep,
    Screenshot,
    StepRecord,
    TaskPlan,
    TaskRecord,
    TaskState,
    UIElement,
    parse_action_json,
)
from assistant_core.sqlite_store import EncryptedSQLiteStore
from assistant_core.store import InMemoryTaskStore, TaskStore

__all__ = [
    "ActionProposal",
    "ActionResult",
    "DeviceDriver",
    "EncryptedSQLiteStore",
    "FakeDevice",
    "ForegroundContext",
    "InMemorySecretStore",
    "InMemoryTaskStore",
    "LLMAdapter",
    "LiteLLMAdapter",
    "MemoryFact",
    "MessageRecord",
    "MockLLMAdapter",
    "ModelConfig",
    "OSKeyringStore",
    "PolicyConfig",
    "PolicyDecision",
    "PolicyGate",
    "PolicyResult",
    "RoutineRecord",
    "RoutineStep",
    "Screenshot",
    "SecretStore",
    "StepRecord",
    "TaskController",
    "TaskPlan",
    "TaskRecord",
    "TaskState",
    "TaskStore",
    "UIElement",
    "WindowsDesktopDriver",
    "delete_api_key",
    "detect_secret",
    "get_api_key",
    "get_or_create_db_key",
    "load_policy",
    "parse_action_json",
    "rank_relevant_memory",
    "set_api_key",
]
