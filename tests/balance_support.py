"""Dobles para probar el cobro del saldo sin infraestructura."""

from copy import deepcopy
from decimal import Decimal

from app.application.dtos.balance_collection_dto import CollectEventBalanceInput
from app.domain.entities.payment import PaymentMethod
from app.domain.value_objects.money import Money
from tests.extension_support import PNG_BYTES, FakeExtensionRepository
from tests.start_event_support import RecordingPayments

OUTSTANDING = Decimal("980.50")


def balance_input(event_id, **changes):
    values = dict(
        event_id=event_id,
        amount=OUTSTANDING,
        payment_method=PaymentMethod.YAPE,
        evidence_data=PNG_BYTES,
        evidence_content_type="image/png",
        evidence_filename="receipt.png",
    )
    values.update(changes)
    return CollectEventBalanceInput(**values)


class FakeBalanceRepository(FakeExtensionRepository):
    async def save_balance_collection(self, event, payment):
        if self.fail_save:
            raise RuntimeError("No se pudo persistir")
        self.payments.append(deepcopy(payment))
        self.saves.append(deepcopy(event))
        self.events[event.id] = deepcopy(event)


class RepositoryPayments(RecordingPayments):
    """Suma los cobros BALANCE del repositorio falso y registra el orden de lectura."""

    def __init__(self, repo, totals=None):
        super().__init__(totals)
        self.repo = repo
        self.loads_at_read = []

    async def get_verified_balance_total(self, event_id):
        self.loads_at_read.append(len(self.repo.loads))
        base = await super().get_verified_balance_total(event_id)
        return base + sum(
            (p.amount for p in self.repo.payments if p.event_id == event_id), Money.zero()
        )
