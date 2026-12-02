# 11. Notas de implementación: link de pago con Mercado Pago

---

Qué se implementó de la [Spec 10](10-spec-e1-link-pago-mercado-pago.md) en la rama `feat/e5-mercado-pago-link` (PR #64), en qué se apartó del texto y qué falta. La spec y los documentos que cambia ya describen el código (sección 10). La arquitectura está resumida en [02-backend-arquitectura-hexagonal.md §3.6](02-backend-arquitectura-hexagonal.md#36-link-de-pago-con-mercado-pago-spec-10) y la demo en [07-guia-demo-mercado-pago.md](../05-operaciones/07-guia-demo-mercado-pago.md).

## 1. Contradicciones entre la spec y el código

| # | Qué dice la spec | Qué había en el código | Cómo se resolvió |
| :--- | :--- | :--- | :--- |
| C1 | `verify_payment.py` y `approve_overbooked_payment.py` exigen `event_id` (§9, §9.1). | Desde el PR #58 los dos lo aceptan opcional y, si falta, crean el evento con `EnsureQuoteEvent`. | Sin cambio de código. Corregir la spec y la API (sección 10). |
| C2 | Hace falta un caso de uso y un puerto nuevos para crear el evento desde la cotización (§9.1). | Ya existían `EnsureQuoteEvent` e `IQuoteEventStore` (`lock_quote` toma el candado global y la fila; evento en `AWAITING_SIGNATURE` con id determinista). | Se reutilizaron. `ensure_event` ahora devuelve `QuoteEventResult(event_id, availability)` y recibe `accept`, el conjunto de estados de cupo que admite, para distinguir sobrecupo de conflicto (C6). |
| C3 | El bot no invoca `RegisterAdvancePayment` y las imágenes llegan como `ATTACHMENT_PLACEHOLDER` (§4.3, §9). | `PaymentReceiptHandler` y `RegisterPaymentReceiptUseCase` ya registraban la captura en los dos motores (`PaymentMethod.UNSPECIFIED`). | Lo nuevo fue activar la espera del pago al enviar el link: paso `BotStep.AWAITING_PAYMENT` en el motor de menús y `payment_started=True` en el agente. |
| C4 | El CHECK de `payment_method` es `YAPE, PLIN, BANK_TRANSFER, CASH` (§9.1). | La migración 0011 agregó `UNSPECIFIED`. | La 0012 conserva `UNSPECIFIED` y agrega `MERCADO_PAGO`. Su `downgrade` falla si hay pagos `MERCADO_PAGO`. |
| C5 | Cita líneas de `payment.py` (68, 84-89, 172). | Las líneas cambiaron. | Citar métodos en lugar de líneas: `Payment.verify_by_system`, `Payment.from_mercado_pago`, `Payment.mark_duplicate`. |
| C6 | `REQUIRES_MANUAL_APPROVAL` y `CONFLICT` terminan en el mismo estado de pago, con aviso distinto (§4.1.6). | `ensure_event` no distinguía el motivo y `ApproveOverbooked` creaba el evento sin revalidar el cupo. | Columna `manual_review_reason` y decisión del equipo (sección 2). |
| C7 | Un Yape tardío tras un pago con link "queda a criterio del constructor" (§9.1). | Con la cotización `CONVERTED`, `RegisterPaymentReceiptUseCase` fallaba y el turno terminaba derivado por error. | Lanza `QuoteAlreadyConvertedError`: no se registra un segundo adelanto, se borra el archivo, el bot responde que un encargado lo revisará y se avisa con motivo `DUPLICATE`. |
| C8 | `expire_due_quotes` no vence una cotización con link activo hasta `expires_at` + margen (§4.8). | `has_payment_in_review` ya evitaba vencer cotizaciones con un pago en `PENDING_VERIFICATION` o `REQUIRES_MANUAL_APPROVAL`. | Se agregó el margen y se mantuvo la guarda: cubren casos distintos. |
| C9 | Al enviar el link la cotización pasa a `PAYMENT_STARTED` sin `PayAdvanceUseCase` (§9.1). | `PayAdvanceUseCase` es idempotente sobre `PAYMENT_STARTED`. | Sin conflicto. Un test comprueba que el camino manual sigue funcionando sobre una cotización con link. |
| C10 | El aviso al cliente usa `conversation_links.quote_id` (§9.1). | `IConversationLinkRepositoryPort` solo buscaba por conversación. | Método nuevo `find_by_quote_id` (el vínculo más reciente gana). |
| C11 | — | `02-backend-arquitectura-hexagonal.md` listaba `payment/process_advance_payment.py`, que no existe. | Documento corregido con los archivos reales. |
| C12 | §9.1 trata el pago duplicado solo cuando el segundo es de Mercado Pago. | Con un Yape en `PENDING_VERIFICATION` y luego un pago con link aprobado, verificar el Yape reutilizaba el evento (`ensure_event`) y dejaba dos adelantos `VERIFIED` (revisión del PR #64). | Regla y migración 0014 (sección 3): toda ruta que verifica o aprueba un adelanto falla con `409 advance-already-verified` si ya hay otro verificado. El encargado marca el que sobra como `DUPLICATE` o lo rechaza. |

## 2. Decisión C6: aprobar un pago en conflicto

Cada adelanto en revisión guarda su motivo en `payments.manual_review_reason`: `OVERBOOKED`, `CONFLICT`, `MISMATCH`, `LATE_APPROVAL` o `DUPLICATE`.

Al aprobar con `POST /overrides/payments/{id}/approve-simultaneous`:

- **`OVERBOOKED`, o sin motivo:** se aprueba como hasta ahora, sin revalidar el cupo.
- **`CONFLICT`, `MISMATCH` y `LATE_APPROVAL`:** se revalida el cupo bajo el candado global de disponibilidad. En los dos últimos el cupo nunca se evaluó.
  - Si el horario está libre o en sobrecupo, se aprueba.
  - Si sigue en `CONFLICT`, la aprobación se rechaza con `409 slot-still-in-conflict`, salvo que el encargado envíe `resolution_note` (hasta 1000 caracteres) con la solución acordada con el cliente. La nota queda en la auditoría de la aprobación.

## 3. Modelo de datos (migraciones 0012 a 0015)

**Tabla `quote_payment_links`, en lugar de columnas en `quotes`.** Una cotización tiene a lo sumo un link y el link tiene su propio ciclo de vida (anulado por conflicto, D5), así que se separó en una tabla:

| Columna | Tipo | Notas |
| :--- | :--- | :--- |
| `id` | UUID | PK. |
| `quote_id` | UUID | FK a `quotes`, **única**: no se crea un segundo link para la misma cotización (D4). |
| `preference_id` | VARCHAR(64) | Id de la preferencia en Mercado Pago, único. |
| `checkout_url` | TEXT | `init_point` de la preferencia. |
| `expires_at` | TIMESTAMPTZ | Vigencia calculada según D3. |
| `status` | VARCHAR(10) | `ACTIVE` o `VOIDED` (`ck_quote_payment_links_status`). |
| `voided_at` | TIMESTAMPTZ | Obligatorio si y solo si `VOIDED` (`ck_quote_payment_links_voided_at`). |
| `created_at` | TIMESTAMPTZ | |
| `last_polled_at` | TIMESTAMPTZ | Última consulta del cron; nulo si nunca se consultó. Migración 0015 (revisión del PR #64, punto 2). |

Índice `ix_quote_payment_links_status_expires_at` para la consulta periódica. El cron recorre los links primero los nunca consultados y luego por `last_polled_at` más antiguo; los links que ya existían quedan en nulo al migrar y van primero. Un link vencido sigue `ACTIVE` hasta que pasa el margen: el vencimiento se lee de `expires_at`.

**Columnas nuevas de `payments`:**

| Columna | Tipo | Notas |
| :--- | :--- | :--- |
| `mp_payment_id` | VARCHAR(32) | Id del pago en Mercado Pago. Índice único `uq_payments_mp_payment_id` (idempotencia, §4.9). |
| `mp_date_approved` | TIMESTAMPTZ | `date_approved` de Mercado Pago, que decide la validez frente a la vigencia del link (§4.8). |
| `manual_review_reason` | VARCHAR(20) | Motivo de la revisión manual (C6). |

`evidence_path` pasa a admitir nulos. Restricciones:

| CHECK | Regla |
| :--- | :--- |
| `ck_payments_payment_method` | `YAPE`, `PLIN`, `BANK_TRANSFER`, `CASH`, `UNSPECIFIED` o `MERCADO_PAGO`. |
| `ck_payments_evidence_by_method` | `evidence_path` es nulo si y solo si el medio es `MERCADO_PAGO`. |
| `ck_payments_mp_payment_id_by_method` | `mp_payment_id` existe si y solo si el medio es `MERCADO_PAGO`. |
| `ck_payments_mercado_pago_advance` | Un pago `MERCADO_PAGO` es `ADVANCE` y tiene `mp_date_approved`. |
| `ck_payments_manual_review_reason` | Nulo, o un `ADVANCE` con uno de los cinco motivos. |

Un pago de Mercado Pago aprobado con cupo queda `VERIFIED` con `verified_by_user_id` nulo. La migración 0013 agrega la acción de auditoría `MP_PAYMENT_VERIFIED`, registrada sin usuario.

**Un solo adelanto `VERIFIED` por cotización (C12).** La migración 0014 crea el índice único parcial `uq_payments_verified_advance` sobre `payments(quote_id)` `WHERE concept = 'ADVANCE' AND validation_status = 'VERIFIED'`. Antes de crearlo comprueba que no haya duplicados y, si los hay, falla con las cotizaciones afectadas. Su `downgrade` borra el índice. En la aplicación, `VerifyPayment`, `ApproveOverbooked` (sobrecupo, conflicto con `resolution_note` o `event_id` explícito) y la confirmación manual revisan la regla bajo el candado de la cotización cuando lo toman. El índice resuelve la carrera sin candado (`event_id` explícito): el repositorio traduce la violación a `AdvanceAlreadyVerifiedError`. `ProcessMercadoPagoPayment` ya marcaba el pago como duplicado cuando había un adelanto verificado. Si pierde esa carrera, repite la transacción una vez y el pago queda como duplicado.

## 4. API

| Método y ruta | Acceso | Comportamiento |
| :--- | :--- | :--- |
| `POST /api/v1/webhooks/mercado-pago` | Público, sin JWT; lo autentica la firma | Valida `x-signature` (HMAC-SHA256 sobre `id:{data.id};request-id:{x-request-id};ts:{ts};`, ventana de 5 minutos) y responde `401` si la firma no es válida o no hay secreto configurado. Deduplica por `x-request-id` durante 48 h, encola el trabajo y responde `200` (`RECEIVED`, o `IGNORED` si no es un pago). Responde `503` si no pudo encolar, para que Mercado Pago reintente. Límite de 120 solicitudes por minuto. No confía en el cuerpo: el worker consulta el pago. |
| `GET /api/v1/payments?attention=true` | `ENCARGADO`, `SUPERADMIN` (otros roles: `403`) | Solo pagos `PENDING_VERIFICATION`, `REQUIRES_MANUAL_APPROVAL` y `REFUND_PENDING`, con `manual_review_reason`. Se combina con los demás filtros. Es el indicador persistente de §4.5. |
| `PATCH /api/v1/payments/{id}/verify` | Sin cambios | `event_id` opcional (C1). `409 advance-already-verified` si la cotización ya tiene otro adelanto verificado. Nuevo `status: "DUPLICATE"`: con otro adelanto verificado, pasa a `REFUND_PENDING` con motivo `DUPLICATE` y queda registrado el encargado que decidió; sin otro verificado responde `409`. Luego se devuelve con `PATCH /payments/{id}/refund` (C12). `VERIFIED` responde `409 quote-not-convertible` si la cotización ya no admite el evento. |
| `POST /api/v1/overrides/payments/{id}/approve-simultaneous` | Sin cambios | `event_id` opcional; `resolution_note` opcional y `409 slot-still-in-conflict` (C6). `APPROVE` responde `409 advance-already-verified` si ya hay otro adelanto verificado y `409 quote-not-convertible` si la cotización ya no admite el evento; `REJECT` lo lleva a `REFUND_PENDING` como siempre (C12). |
| `PATCH /api/v1/payments/{id}/refund` | Sin cambios | `refund_method` es opcional: si no viene, se usa el medio del pago. Acepta `MERCADO_PAGO` (un duplicado del link se devuelve por el mismo medio); `UNSPECIFIED` sigue siendo `422`. La respuesta incluye `refund_method`. El medio no se guarda: queda en la respuesta y en el log `payment_refunded`. `POST /payments/advance` sigue rechazando `MERCADO_PAGO` (revisión del PR #64, punto 8). |
| `GET /api/v1/payments/{id}/evidence` | Sin cambios | `404` para un pago `MERCADO_PAGO`, que no tiene imagen. |
| `GET /api/v1/payments` y `GET /api/v1/payments/{id}` | Sin cambios | Campos nuevos `approvable` y `approvable_reason` (sección 8, decisión pendiente §4.8/D4). `approvable_reason`: `PAYMENT_NOT_PENDING`, `QUOTE_NOT_CONVERTIBLE` o `ADVANCE_ALREADY_VERIFIED`. |

## 5. Evento `payment.attention_required`

Nuevo valor de `ConversationEventType`. Viaja por el mismo canal SSE que la bandeja (`GET /conversations/stream`, `ENCARGADO` y `SUPERADMIN`):

```json
{"v": 1, "event": "payment.attention_required",
 "data": {"payment_id": "…" , "quote_id": "…", "reason": "CONFLICT", "conversation_id": 123}}
```

`payment_id` y `conversation_id` pueden ser nulos. Motivos (`PaymentAttentionReason`) para los siete casos de §4.5:

| Caso de §4.5 | `reason` | Lo publica |
| :--- | :--- | :--- |
| Captura recibida | `RECEIPT_RECEIVED` (`DUPLICATE` si la cotización ya estaba pagada, C7) | El bot |
| Dijo que pagó y no hay pago | `PAYMENT_NOT_FOUND` | El bot, en cada "ya pagué" sin pago |
| Sobrecupo | `OVERBOOKED` | `ProcessMercadoPagoPayment` |
| Conflicto | `CONFLICT` | `ProcessMercadoPagoPayment` |
| Discrepancia | `MISMATCH` (monto, moneda o referencia) o `LATE_APPROVAL` (`date_approved` posterior al link) | `ProcessMercadoPagoPayment` |
| Duplicado en `REFUND_PENDING` | `DUPLICATE` | `ProcessMercadoPagoPayment` |
| Falla del contrato tras un pago aprobado | `CONTRACT_FAILED` | `ProcessMercadoPagoPayment` |
| Link no creado o vigencia menor de 1 hora | `LINK_FAILED` o `LINK_TOO_SHORT` | El bot |

Se publica después de confirmar y solo desde la llamada que registró el pago: reprocesar el mismo pago no repite el aviso. Un pago en otra moneda o con monto no positivo no se puede registrar y la consulta periódica lo vería cada minuto; se avisa una vez por pago (deduplicación en Redis de 24 h).

## 6. Tiempos

| Valor | Elegido | Motivo |
| :--- | :--- | :--- |
| `MERCADOPAGO_TIMEOUT_SECONDS` | 6 s, tope total por llamada | `httpx` limita cada fase por separado; el cliente corta la llamada completa. |
| `MERCADOPAGO_CONNECT_TIMEOUT_SECONDS` | 2 s | Debe caber en el total (se valida al arrancar). |
| Trabajo `process_gateway_event` del worker | 60 s (antes 30 s) | Peor turno del agente: 20 s de modelo + "ya pagué" con tres llamadas a Mercado Pago (3 × 6 s) + unos 10 s de base de datos y contrato = 48 s. |
| Cerrojo del turno del bot (`LOCK_TTL_SECONDS`) | 60 s (antes 30 s) | Dura lo mismo que el trabajo, para que otro mensaje del cliente no entre a mitad del turno. |
| Cron `poll_mercado_pago_payments` | 300 s de tiempo máximo, páginas de 50, cada 60 s; el ciclo se detiene solo a los 240 s | Un ciclo recorre todas las páginas de links. Si el tiempo no alcanza, se detiene antes del tope, registra `mercado_pago_poll_time_budget_exhausted` y el ciclo siguiente sigue por los no consultados o los de consulta más antigua (`last_polled_at`). Un link que falla también queda marcado y no bloquea a los demás. Dos cerrojos (proceso y Redis) y `unique=True` evitan ciclos simultáneos. |
| Margen de `expire_due_quotes` | 5 min | Igual o mayor que el intervalo de consulta (se valida al arrancar). |

Un test verifica que el peor turno quepa en el trabajo y que el cerrojo dure al menos lo mismo.

## 7. Comportamiento que cambia respecto de la spec

- **`PAYMENT_ATTENTION_HANDOFF` (revisión del PR #64, true por defecto).** El panel en `main` aún no escucha `payment.attention_required`, así que con la bandera en true cada aviso de pago también deriva la conversación a un encargado, como en develop, con motivo `PAYMENT_RECEIPT` y la nota del caso en el resumen. Deriva en estos casos:
  - en el turno del bot: comprobante recibido (o con un adelanto ya pendiente, o sobre una cotización pagada), link que no se pudo crear o con vigencia corta, y "ya pagué" que registra un pago en revisión o duplicado;
  - fuera del turno (webhook y cron, `BotPaymentNotifier`): sobrecupo, conflicto, discrepancia, aprobación tardía, duplicado y contrato fallido. Ahí el cliente ya recibió su mensaje por el outbox, así que solo se deriva.

  Un pago que ya estaba registrado no vuelve a derivar. El pago en otra moneda, que no se registra, solo publica el aviso. Con Mercado Pago desactivado y la bandera en true, el flujo del comprobante es idéntico al de develop: lo comprueba `tests/application/develop_receipt_flow.json`, generado ejecutando el mismo guion sobre `origin/develop`. Con false rige lo que sigue (fase 7). En los dos valores, un comprobante que no se pudo guardar deriva y la insistencia en "ya pagué" sin pago deriva.
- **Comprobante rechazado (§4.3.6, revisión del PR #64).**
  - `PATCH /payments/{id}/verify` con `REJECTED` encola al cliente, en la misma transacción del rechazo, el motivo y el link de pago si sigue vigente (no anulado ni vencido). Sin link, le pide enviar otro comprobante.
  - Sin conversación vinculada a la cotización no se envía nada y queda el log `payment_rejection_not_notified`.
  - La sesión del bot vuelve a esperar el pago: en el menú, `AWAITING_PAYMENT` con link vigente o `PAID` sin él; en el agente, `payment_state` vacío y el mensaje en el historial. Así puede pagar de nuevo o enviar otro comprobante. Si la conversación la atiende un encargado (sin sesión), no cambia nada.
- **Con la bandera en false, los avisos de pago no derivan.** Una captura, un pago en revisión o duplicado y un link no creado publican `payment.attention_required` y el bot sigue en la conversación: en el motor de menús existe el paso `PAYMENT_IN_REVIEW` y el agente guarda `payment_state`. Solo se deriva a un encargado cuando el cliente insiste ("ya pagué" por segunda vez sin pago, US-27, motivo `PAYMENT_RECEIPT`), pide hablar con uno o el comprobante no se pudo guardar. Afecta a §4.2 (punto 4), §4.3 (punto 3) y §4.5.
- **Comprobante que no se pudo guardar (revisión del PR #64).** Si falla la descarga del adjunto (`MessagingUnavailableError`, `ResourceNotFoundError`) o el almacenamiento, no se crea el pago y el bot no dice que quedó registrado. Responde que un encargado revisará el archivo, deriva con motivo `PAYMENT_RECEIPT` y una nota en el resumen ("No se pudo descargar el adjunto del comprobante" o "No se pudo guardar el comprobante"), y publica `payment.attention_required` (`RECEIPT_RECEIVED`, sin `payment_id`), igual que develop antes de la fase 7. Si ya hay un adelanto pendiente, la captura nueva no se registra y la respuesta dice que ya hay un comprobante en revisión, no que se recibió este. El prompt del agente le prohíbe confirmar comprobantes por su cuenta.
- **El mensaje al cliente va en la transacción del pago.** "Pago aprobado", "estamos confirmando tu fecha" y el aviso de duplicado se encolan en el outbox en la misma transacción que registra el pago (§4.9). Si el trabajo se corta tras el commit, el mensaje no se pierde. El webhook, el cron y "ya pagué" no lo duplican: un pago ya registrado recibe un recordatorio distinto.
- **La sesión del bot** vive en Redis y no entra en esa transacción. Se actualiza después del commit (`BotPaymentNotifier`); si eso falla, el siguiente mensaje del cliente la corrige con el estado guardado del adelanto.
- **Sin credenciales o con la función desactivada** no hay aviso al encargado: es configuración (§8), no una falla.
- **"Ya pagué" sin pasarela (revisión del PR #64).** Sin Mercado Pago no hay dónde buscar el pago: la comprobación devuelve `GATEWAY_DISABLED` y los dos motores responden lo mismo que develop (`ALREADY_PAID`, enviar la captura). No cuentan el intento, no avisan al encargado y no derivan a la segunda vez.
- **Qué cuenta como "ya pagué".** Una negación a una o dos palabras del verbo lo descarta ("aún no pagué", "todavía no he pagado", "no hice el pago", "no está pagado"); "no pude pagar" nunca contó. "Cancelé" y "cancelamos" ya no cuentan, porque también significan anular la reserva. Los casos positivos y negativos están en `tests/application/test_review_open_points.py`.

## 8. Pendientes

- **Decisión pendiente del equipo: §4.8 frente a D4.** La spec se contradice:
  - §4.8 pide aceptar un pago que Mercado Pago aprobó dentro de la vigencia del link, aunque se detecte después de vencer la cotización.
  - D4 dice que una cotización `EXPIRED` no vuelve a `CONVERTED`.

  El código aplica D4: ese pago queda en revisión (`LATE_APPROVAL`) y aprobarlo siempre falla, igual que el de una cotización `CANCELLED` u otra que ya no admite el evento (`MISMATCH`). La única salida es devolverlo, lo que roza el antiobjetivo de devolver como camino normal. Pasa solo si el pago se detecta después del margen del cron (sin webhook y sin "ya pagué").

  Solución mínima aplicada, sin elegir entre las dos (revisión del PR #64, punto 4):
  - `GET /payments` y `GET /payments/{id}` devuelven `approvable` y `approvable_reason`. Es `false` con `QUOTE_NOT_CONVERTIBLE` cuando la cotización no está `PAYMENT_STARTED` y no tiene evento; también con `ADVANCE_ALREADY_VERIFIED` o `PAYMENT_NOT_PENDING`, cuando aprobar fallaría por otra razón.
  - Si igual se aprueba, verificar o aprobar el sobrecupo responde `409 quote-not-convertible`, con un mensaje que dice que corresponde devolver el pago.
  - La devolución sigue igual: `REJECT` en `approve-simultaneous` lo deja en `REFUND_PENDING` y `PATCH /payments/{id}/refund` lo marca `REFUNDED`.

  Si el equipo elige §4.8, habría que permitir `EXPIRED` → `CONVERTED` solo para un pago con `date_approved` dentro de la vigencia del link (y revisar D4 y RN-09). Si elige D4, la spec debe cambiar §4.8.
- **Casos que solo llegan por SSE.** El indicador persistente (`?attention=true`) cubre los pagos en `PENDING_VERIFICATION`, `REQUIRES_MANUAL_APPROVAL` y `REFUND_PENDING`. No quedan en ningún indicador, si nadie estaba conectado:
  - `CONTRACT_FAILED`: el pago ya está `VERIFIED`.
  - `PAYMENT_NOT_FOUND`, `LINK_FAILED` y `LINK_TOO_SHORT`: no hay un pago.
  - El pago en otra moneda, que no se registra.

  Cubrirlos exige guardarlos en algún lado; §9.1 pide no crear una tabla nueva. **Decisión pendiente del equipo.**
- **Plantilla `pago_aprobado` de WhatsApp.** Fuera de la ventana de 24 h el aviso del outbox se rechaza como cualquier texto. La plantilla enviada a revisión el 2026-11-11 (§11) sigue sin aprobación confirmada y el aviso aún no la usa.
- **Aviso de link anulado.** Al cliente cuyo link se anula por conflicto se le avisa después del commit, de mejor esfuerzo; no va en la transacción del pago.
- **Frontend (otro repositorio).** El backend ya expone todo lo siguiente; falta el panel:
  - Suscriptor del evento SSE `payment.attention_required` e insignia o filtro "pendiente de validar" con `GET /payments?attention=true`.
  - Pedir `resolution_note` al aprobar un pago en conflicto y mostrar el `409 slot-still-in-conflict`.
  - Ofrecer «Aprobar» solo si `approvable` es `true`; con `QUOTE_NOT_CONVERTIBLE`, ofrecer la devolución y mostrar el `409 quote-not-convertible`; con `ADVANCE_ALREADY_VERIFIED`, ofrecer «Marcar como duplicado».
  - Acción «Marcar como duplicado» (`status: "DUPLICATE"`) en `VerifyPaymentModal.tsx` y mensaje para el `409 advance-already-verified` (C12).
  - Devolución: `refund_method` es opcional (si no se envía, se usa el medio del pago) y admite `MERCADO_PAGO`; el panel puede dejar de exigirlo.
  - Quitar el campo "ID del evento" en `panel-sobrecupo/payments.tsx` y `VerifyPaymentModal.tsx`.
  - `MERCADO_PAGO` en `PaymentMethod`, `PAYMENT_METHODS` y `PAYMENT_METHOD_LABELS`.
  - Mostrar `mp_payment_id`, `mp_date_approved` y `manual_review_reason` en lugar de la imagen.
  - **Después:** con el suscriptor y el indicador en producción, poner `PAYMENT_ATTENTION_HANDOFF=false` para que los avisos de pago dejen de derivar la conversación (sección 7).
- **Por comprobar en la demo:** `X-Idempotency-Key` al crear la preferencia e `init_point` frente a `sandbox_init_point` ([guía de la demo, sección 6](../05-operaciones/07-guia-demo-mercado-pago.md#6-pendientes-de-comprobar-en-la-demo)).

## 9. Resultados de la demo

Completar tras la demo: idempotencia de la preferencia, link de prueba (`init_point` o `sandbox_init_point`) y rechazo de pagos sobre un link vencido (§11).

## 10. Documentos actualizados

La Spec 10 y los documentos del PR #44 ya están en develop. En este PR se actualizaron para describir el código; la revisión del PR #64 (punto 9) lo comprueba con `tests/application/test_review_open_points.py`.

**Hecho en este PR**

| Documento | Cambio |
| :--- | :--- |
| `01-requisitos/01-vision-alcance-y-actores.md` | §3.1 describe el link en un mensaje propio, la confirmación consultando el pago, los casos que van al encargado y el camino solo manual sin credenciales. Actor nuevo: Mercado Pago. El cliente puede pagar con el link y el encargado valida, rechaza o devuelve adelantos. |
| `01-requisitos/04-reglas-de-negocio-y-control.md` | RN-09.3: resumen y link en dos mensajes, sin botón «Pagar adelanto»; el camino manual se pide escribiendo "Yape" o "transferencia"; el botón queda solo sin credenciales. RN-09.4 y PC-11 hablan del camino manual. Se agregan la guarda de pagos en revisión del cron (C8), la decisión pendiente §4.8/D4, el cobro de un link anulado, la confirmación por tres vías y "ya pagué", el aviso al rechazar y RN-04.8 y RN-04.9 (C6 y C12). RN-10.5 y PC-13 describen `PAYMENT_ATTENTION_HANDOFF`. La transición `SENT` → `PAYMENT_STARTED` incluye el envío del link. |
| `03-datos/02-diccionario-de-datos.md` | Tabla `quote_payment_links` (sección 2.24, con `last_polled_at`); `quotes` no tiene columnas nuevas. En `payments`: tipos reales de `mp_payment_id`, `mp_date_approved` y `manual_review_reason`, los cinco CHECK, `evidence_path` nulo e índice `uq_payments_verified_advance`. Acción `MP_PAYMENT_VERIFIED`. Sin "Por definir". |
| `04-api/01-especificacion-endpoints-rest.md` | `POST /webhooks/mercado-pago` con firma, ventana, deduplicación, límite y respuestas `200`, `401`, `429` y `503`; orden de idempotencia corregido (candado antes de insertar). `GET /payments?attention=true`, campos de Mercado Pago, `approvable` y `approvable_reason`. En verificar: `DUPLICATE`, `409 advance-already-verified`, `409 quote-not-convertible` y el aviso al cliente al rechazar. En aprobar: `resolution_note`, `409 slot-still-in-conflict` y la revalidación según el motivo. `refund_method` opcional. Evento SSE `payment.attention_required` y tres errores nuevos en el catálogo. |
| `04-api/02-matriz-rbac-y-seguridad.md` | Ruta del webhook, firma, ventana de 5 minutos, falla cerrada, deduplicación, límite de 120 por minuto (contado antes de la firma) y filtro `attention=true`. |
| `01-requisitos/02-requerimientos-funcionales.md` | RF-08: el link va en un segundo mensaje sin botón; el botón «Pagar adelanto» queda solo sin Mercado Pago; la cotización pasa a `PAYMENT_STARTED` al enviar el link. |
| `01-requisitos/05-historias-de-usuario.md` | US-07: criterios con link, sin Mercado Pago y al pedir el camino manual escribiendo "Yape" o "transferencia". |
| `03-datos/01-diagrama-entidad-relacion.md` | Entidad `quote_payment_links` (con `last_polled_at`) y su relación con `quotes`; en `payments`, `MERCADO_PAGO`, `evidence_path` nulo, `mp_payment_id`, `mp_date_approved`, `manual_review_reason`, sus CHECK y `uq_payments_verified_advance`. |
| `02-arquitectura/10-spec-e1-link-pago-mercado-pago.md` | Estado de implementación. Sección 12: C1 a C12 resueltas, decisión C6, `PAYMENT_ATTENTION_HANDOFF` y la decisión pendiente §4.8/D4. §4.9 con el orden real, §10 con lo elegido y notas de implementación en §4.2, §4.3, §4.5 y §8. |

**Queda pendiente**

- Decisión del equipo sobre §4.8 frente a D4 (sección 8); al tomarla hay que ajustar la Spec 10, RN-09 y, si se elige §4.8, el código.
- `02-arquitectura/08-spec-e1-contrato-cotizacion.md`: sin cambios pendientes; §6, pregunta 1, ya figura como resuelta por D4.
