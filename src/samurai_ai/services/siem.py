"""Read-only SIEM query contracts; no transport or credential decryption."""

from __future__ import annotations

from samurai_ai.domain.telemetry import RenderedSiemQuery, SiemQueryContract
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.vault import VaultRepository


class SiemQueryError(ValueError):
    pass


class SiemQueryService:
    def __init__(self, operations: OperationService, vault: VaultRepository) -> None:
        self.operations = operations
        self.vault = vault

    def render(self, contract: SiemQueryContract) -> RenderedSiemQuery:
        self.operations.get(contract.operation_id)
        if (
            self.vault.visible_metadata_by_id(
                contract.operation_id, contract.credential_ref
            )
            is None
        ):
            raise SiemQueryError("SIEM credential reference is missing or not visible")
        return contract.render()


__all__ = ["SiemQueryError", "SiemQueryService"]
