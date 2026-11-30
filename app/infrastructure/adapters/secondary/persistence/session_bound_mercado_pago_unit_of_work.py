"""Unidad de trabajo de Mercado Pago dentro de una transacción ajena (la del turno del bot).

``CreatePaymentLink`` corre en la misma transacción en que el bot crea la cotización y encola el
resumen: así ve la cotización aún sin confirmar, y el link, el paso a ``PAYMENT_STARTED`` y los
mensajes se confirman juntos (spec 10, sección 10). Cada bloque es un ``SAVEPOINT``: si falla, solo
se deshace lo suyo y la transacción del bot sigue sana, de modo que el resumen sale igual.
Nunca confirma: el ``commit`` es de la unidad de trabajo del bot.
"""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.output.mercado_pago_unit_of_work_port import MercadoPagoTransaction
from app.infrastructure.adapters.secondary.persistence.sqlalchemy_mercado_pago_unit_of_work import (  # noqa: E501
    MercadoPagoTransactionBuilder,
)


class SessionBoundMercadoPagoUnitOfWork:
    def __init__(self, session: AsyncSession, build: MercadoPagoTransactionBuilder) -> None:
        self._session = session
        self._build = build

    def __call__(self) -> AbstractAsyncContextManager[MercadoPagoTransaction]:
        return self._open()

    @asynccontextmanager
    async def _open(self) -> AsyncIterator[MercadoPagoTransaction]:
        async with self._session.begin_nested():
            yield self._build(self._session)
