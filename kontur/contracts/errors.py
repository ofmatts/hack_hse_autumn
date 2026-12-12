from .ports import DomainError


class StorageUnavailable(RuntimeError):
    """Stop dispatching. An interrupted write may have committed."""


class PlanningError(DomainError):
    def __init__(self, code: str, trace_id: str):
        super().__init__(code, "Не удалось создать план.")
        self.trace_id = trace_id
