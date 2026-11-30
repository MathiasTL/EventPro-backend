"""Unidad de trabajo del cobro con Mercado Pago sobre SQLAlchemy: una sesión por transacción."""

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.ports.output.mercado_pago_unit_of_work_port import MercadoPagoTransaction

MercadoPagoTransactionBuilder = Callable[[AsyncSession], MercadoPagoTransaction]


class SqlAlchemyMercadoPagoUnitOfWork:
    """Abre una sesión, arma con ella los repositorios y confirma al salir sin error."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        build: MercadoPagoTransactionBuilder,
    ) -> None:
        self._session_factory = session_factory
        self._build = build

    def __call__(self) -> AbstractAsyncContextManager[MercadoPagoTransaction]:
        return self._open()

    @asynccontextmanager
    async def _open(self) -> AsyncIterator[MercadoPagoTransaction]:
        async with self._session_factory() as session, session.begin():
            yield self._build(session)
