import threading
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from execution.multi_user_runner import MultiUserCTraderRunner

_REGISTRY_LOCK = threading.Lock()
_ACTIVE_RUNNER: Optional["MultiUserCTraderRunner"] = None


def register_runner(runner: "MultiUserCTraderRunner") -> None:
    global _ACTIVE_RUNNER
    with _REGISTRY_LOCK:
        _ACTIVE_RUNNER = runner


def get_active_runner() -> Optional["MultiUserCTraderRunner"]:
    with _REGISTRY_LOCK:
        return _ACTIVE_RUNNER
