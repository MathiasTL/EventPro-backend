from datetime import timedelta

from app.application.ports.output.clock_port import IClockPort
from app.application.ports.output.quote_repository_port import IQuoteRepositoryPort


class ExpireDueQuotesUseCase:
    def __init__(
        self,
        quotes: IQuoteRepositoryPort,
        clock: IClockPort,
        *,
        link_grace: timedelta = timedelta(0),
    ) -> None:
        if link_grace < timedelta(0):
            raise ValueError("link_grace no puede ser negativo")
        self._quotes = quotes
        self._clock = clock
        # Margen de una cotización con link de Mercado Pago activo (spec 10, 4.8).
        self._link_grace = link_grace

    async def execute(self) -> int:
        now = self._clock.utcnow()
        count = 0
        for quote in await self._quotes.find_due(now, link_grace=self._link_grace):
            # Nueva lectura después de bloquear la cotización: protege también pagos
            # confirmados mientras la consulta inicial esperaba una transacción concurrente.
            if await self._quotes.has_payment_in_review(quote.id):
                continue
            quote.expire(now)
            await self._quotes.save(quote)
            count += 1
        return count
