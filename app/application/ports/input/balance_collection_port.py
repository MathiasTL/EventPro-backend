from typing import Protocol

from app.application.dtos.balance_collection_dto import (
    BalanceCollectionDTO,
    CollectEventBalanceInput,
)
from app.application.dtos.event_schedule_dto import ScheduleActor


class ICollectEventBalancePort(Protocol):
    async def execute(
        self, dto: CollectEventBalanceInput, actor: ScheduleActor
    ) -> BalanceCollectionDTO: ...
