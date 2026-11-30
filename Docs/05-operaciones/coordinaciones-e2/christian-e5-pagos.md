# Christian — Integración E5 con E2

Seguir la [guía de integración E2](README.md). E5 adapta su flujo al puerto existente de E2, manteniendo la creación y reserva del evento del flujo conversacional en su propia orquestación.

## Contrato que debes proveer

- `event_id` existente, vinculado a la misma `quote_id` del pago, estado `AWAITING_SIGNATURE`, datos comerciales completos e importes consistentes.
- Pago `ADVANCE` que solo se verifica tras revisar evidencia y disponibilidad. E2 suma exclusivamente pagos `VERIFIED` vinculados al evento y a su cotización; requiere un adelanto positivo que alcance el importe exigido.
- Observaciones iniciales copiadas literalmente de `quotes.observations` a `events.client_observations` antes de emitir. La columna de cotización ya está integrada en develop mediante `0006_quote_observations`; E5 completa la copia en su creación del evento con Mathias/Nicolas.

## Punto de integración existente

[`IContractIssuer`](../../../app/application/ports/output/contract_port.py) expone:

```python
await issuer.prepare_payment_event(event_id, quote_id)
# Guardar la verificación del pago con flush, sin commit independiente.
await issuer.issue_for_event(event_id, verified_by_user_id)
# La unidad transaccional confirma pago, documentos, contrato y outbox juntos.
```

Usar los casos de uso y proveedores ya conectados en `VerifyPaymentUseCase`, `ApproveOverbookedPaymentUseCase` y `containers.py`. El pseudocódigo describe el contrato, no ordena agregar una segunda llamada a los flujos que ya emiten. `PATCH /payments/{id}/verify` acepta `event_id` opcional: si se omite en un `ADVANCE` del flujo conversacional, `EnsureQuoteEvent` crea el evento (con reservas y copia de observaciones) y convierte la cotización en la misma transacción; si se envía, debe existir y pertenecer a la cotización.

## Entregables de Christian

- [x] Completar o demostrar la creación del evento y sus reservas del flujo conversacional, compartiendo la transacción de verificación/emisión y los bloqueos de disponibilidad.
- [ ] Mantener `commit_on_save=False` para el repositorio de pagos participante; no quitar el emisor del proveedor de producción para evitar errores de integración.
- [ ] Adaptar entradas propias a UUID/estados/importes E2; rechazar evento de otra cotización y adelanto insuficiente.
- [ ] Conservar el flujo de aprobación/rechazo de sobrecupo; no marcar un contrato como firmado para saltarse la firma.
- [ ] Entregar evidencia de rollback si fallan PDF, documentos, auditoría o encolado; verificar que un reintento no duplica contrato ni mensaje.
- [ ] Coordinar con Diego los cambios que afecten a los proveedores compartidos de verificación o emisión.

## Cambios por el link de Mercado Pago (spec 10)

- **Aprobar ya no exige `event_id`.** `PATCH /payments/{id}/verify` y `POST /overrides/payments/{id}/approve-simultaneous` lo aceptan opcional: si falta, `EnsureQuoteEvent` crea el evento desde la cotización (origen `WHATSAPP`, `AWAITING_SIGNATURE`) bajo el candado de disponibilidad y la convierte en la misma transacción. Si se envía, debe pertenecer a la cotización.
- **Regla C6 al aprobar un pago en revisión.** Cada adelanto en `REQUIRES_MANUAL_APPROVAL` guarda su `manual_review_reason`:
  - `OVERBOOKED` (o sin motivo): se aprueba como siempre, sin revalidar.
  - `CONFLICT`, `MISMATCH` y `LATE_APPROVAL`: se revalida el cupo bajo el candado de disponibilidad. Si el horario sigue en `CONFLICT`, la aprobación se rechaza con `409 slot-still-in-conflict`, salvo que el encargado envíe `resolution_note` (máximo 1000 caracteres) con la solución acordada con el cliente; la nota queda en la auditoría.
- **Pagos verificados por el sistema.** Un pago `MERCADO_PAGO` aprobado y con cupo queda `VERIFIED` con `verified_by_user_id` nulo; la auditoría registra `MP_PAYMENT_VERIFIED` sin usuario y el contrato se emite con `issue_for_event(event_id, None)`. No tiene `evidence_path`: `GET /payments/{id}/evidence` responde `404`.
- **Duplicados.** Un segundo pago de Mercado Pago de una cotización ya pagada queda en `REFUND_PENDING` con motivo `DUPLICATE`, sin evento. El encargado lo devuelve a mano y lo cierra con el flujo existente (`PATCH /payments/{id}/refund`).
- **Pendientes del panel.** `GET /payments?attention=true` lista `PENDING_VERIFICATION`, `REQUIRES_MANUAL_APPROVAL` y `REFUND_PENDING` con su `manual_review_reason`; el evento SSE `payment.attention_required` avisa en tiempo real. Detalle en las [notas de implementación](../../02-arquitectura/11-notas-implementacion-mercado-pago.md).

E5 entrega el evento y la verificación en la transacción que consume E2. `/contracts/manual` conserva su creación atómica para contingencia; el flujo conversacional utiliza la orquestación de E5.
