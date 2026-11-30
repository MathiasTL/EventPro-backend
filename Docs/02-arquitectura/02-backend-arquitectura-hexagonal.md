# 02. Arquitectura Hexagonal en el Backend (FastAPI)

---

## 1. Fundamentos y Principios Rectores

La arquitectura del backend de **EventPro** adopta el patrón de **Arquitectura Hexagonal (Puertos y Adaptadores)** formulado por Alistair Cockburn. Su propósito fundamental es desacoplar las reglas de negocio de la infraestructura tecnológica, permitiendo que el núcleo del sistema sea:

1. **Independiente del Framework:** Las entidades y casos de uso no importan ni conocen a FastAPI, SQLAlchemy ni librerías de terceros. FastAPI es un adaptador de entrada; la lógica reside en el núcleo.
2. **Altamente Testeable:** El 100% de la lógica de cotizaciones, validaciones de adelantos y umbrales de shows se puede probar de forma unitaria con mocks o stubs en memoria sin levantar bases de datos ni servidores web.
3. **Sustituible en Infraestructura:** Cambiar PostgreSQL por MySQL, o cambiar el gateway de mensajería (por ejemplo, de Chatwoot a Meta directo) no altera una sola línea del dominio ni de los casos de uso.
4. **Regla de Dependencia Inviolable:** Las dependencias del código fuente apuntan **únicamente hacia adentro**, hacia el Dominio:
   $$\text{Infraestructura (Adaptadores)} \longrightarrow \text{Aplicación (Casos de Uso / Puertos)} \longrightarrow \text{Dominio (Entidades / Value Objects)}$$

---

## 2. Estructura de Directorios del Backend

La estructura del código en Python se organiza de acuerdo a las capas hexagonales:

```text
app/
├── core/                                 # Configuración global agnóstica de la app
│   ├── config.py                         # Settings con Pydantic-settings (.env)
│   ├── logging.py                        # Logging estructurado JSON con trace id (structlog)
│   └── security.py                       # Hashing Argon2id (pwdlib), tokens JWT (PyJWT)
│
├── domain/                               # CAPA 1: NÚCLEO DE DOMINIO (Zero dependencias externas)
│   ├── entities/                         # Modelos puros de dominio (clases Python / dataclasses)
│   │   ├── event.py                      # Entidad Evento con su ciclo de vida y reglas
│   │   ├── quote.py                      # Agregado Cotización: QuoteStatus, QuoteSource, QuoteExtraLine y máquina de estados
│   │   ├── client.py                     # Entidad Cliente (teléfono, nombre, DNI y RUC opcionales)
│   │   ├── outbox_message.py             # Agregado OutboxMessage: envío con reintentos y seguimiento de entrega
│   │   ├── contract.py                   # Entidad Contrato
│   │   ├── payment.py                    # Entidad Pago y validaciones
│   │   └── catalog.py                    # Entidades Paquete, Temática y Extra
│   ├── value_objects/                    # Objetos de valor inmutables
│   │   ├── money.py                      # Value Object Money (moneda y decimales exactos)
│   │   ├── phone_number.py               # PhoneNumber: normalización a E.164 (única fuente de la regla)
│   │   ├── mobility.py                   # MobilityTariff, RouteEstimate, RouteLocation, MobilityZone y MobilityResult
│   │   ├── liquidation.py                # ExtraCharge y Liquidation (resultado inmutable de la liquidación)
│   │   ├── outbox.py                     # OutboxStatus, DeliveryStatus, MessageType y RetrySchedule (espera creciente entre reintentos)
│   │   ├── location.py                   # Dirección, distrito, coordenadas GPS
│   │   └── time_window.py                # Intervalos de tiempo, inicio y fin de show
│   ├── services/                         # Servicios de Dominio (lógica que involucra múltiples entidades)
│   │   ├── financial_engine.py           # FinancialEngine: movilidad (tarifa, margen, contingencia por zona) y liquidación: Total, Adelanto (10%) y Saldo
│   │   ├── travel_interval_service.py    # Cálculo de tiempos mínimos de traslado entre shows
│   │   └── concurrency_evaluator.py      # Umbral de simultaneidad: solapamiento real [inicio, fin) de eventos con adelanto validado y no cancelados
│   └── exceptions/                       # Excepciones de negocio de dominio
│       ├── quote_exceptions.py           # InvalidQuoteStateError, QuoteExpiredError, RouteEstimationError
│       ├── messaging_exceptions.py       # ServiceWindowClosedError, MessagingUnavailableError
│       ├── outbox_exceptions.py          # InvalidOutboxStateError
│       └── resource_exceptions.py
│
├── application/                          # CAPA 2: CASOS DE USO Y PUERTOS (Orquestación)
│   ├── ports/                            # Interfaces abstractas (ABC en Python)
│   │   ├── input/                        # Puertos Primarios (Driving Ports - Casos de uso)
│   │   │   ├── quote_use_cases.py        # ICotizarEvento, IRecalcularMovilidad
│   │   │   ├── payment_use_cases.py      # IRegistrarAdelanto, IValidarComprobante
│   │   │   ├── contract_use_cases.py     # IGenerarContratoPdf, IFirmarContrato
│   │   │   ├── event_use_cases.py        # IAgendarEvento, IConfirmarCobroPreShow, ILiquidarEvento
│   │   │   ├── override_use_cases.py     # IAjustarMovilidadManual, IAprobarShowSimultaneo
│   │   │   └── financial_use_cases.py    # IGenerarReporteFinanciero
│   │   └── output/                       # Puertos Secundarios (Driven Ports - SPI)
│   │       ├── repositories.py           # IEventRepository, IContractRepository
│   │       ├── quote_repository_port.py  # IQuoteRepositoryPort (add, save, get_by_id; nunca confirma la transacción)
│   │       ├── client_repository_port.py # IClientRepositoryPort (get_by_id, get_by_phone, get_or_create)
│   │       ├── route_estimator_port.py   # IRouteEstimatorPort (distancia y duración de ida y vuelta; su fallo activa la contingencia por zona)
│   │       ├── messaging_port.py         # IMessagingPort (texto, listas interactivas, plantillas, adjuntos, estado de conversación y consulta de conversaciones y mensajes)
│   │       ├── outbox_repository_port.py   # IOutboxRepositoryPort (add, save, get_by_id, get_by_external_id, claim_due; nunca confirma la transacción)
│   │       ├── gateway_event_port.py        # IGatewayEventPort (interpreta un evento del gateway y consulta el estado de entrega de un mensaje)
│   │       ├── event_dedup_port.py          # IEventDedupPort (claim con TTL y release)
│   │       ├── gateway_event_queue_port.py  # IGatewayEventQueuePort (encola el evento para el worker)
│   │       ├── payment_gateway_port.py      # IPaymentGatewayPort (preferencia de Checkout Pro, consulta y búsqueda de pagos, vencer la preferencia)
│   │       ├── payment_link_repository_port.py # IPaymentLinkRepositoryPort (link de cada cotización; list_pollable y list_active_for_event_dates)
│   │       ├── payment_notification_queue_port.py # IPaymentNotificationQueuePort (encola el pago avisado por el webhook)
│   │       ├── mercado_pago_unit_of_work_port.py  # MercadoPagoTransaction y MercadoPagoUnitOfWork (una transacción por paso)
│   │       ├── quote_client_messages_port.py # IQuoteClientMessagesPort (mensaje al cliente de una cotización en la transacción del pago)
│   │       ├── payment_notifier_port.py     # IPaymentNotifierPort (sesión del bot y links anulados tras un pago fuera del turno)
│   │       ├── payment_attention_port.py    # IPaymentAttentionPort (aviso payment.attention_required al encargado)
│   │       ├── document_source_port.py      # IDocumentSourcePort (lee los bytes de los mensajes DOCUMENT)
│   │       ├── pdf_port.py               # IPdfGeneratorPort (compilación de contratos)
│   │       ├── storage_port.py           # IFileStoragePort (guardar imágenes y PDFs)
│   │       ├── signature_port.py         # SignaturePort (sello PAdES, hash y marca de tiempo del contrato)
│   │       └── cache_lock_port.py        # ICacheLockPort (locks distribuidos y caché)
│   ├── use_cases/                        # Implementaciones concretas de los casos de uso
│   │   ├── quote/
│   │   │   ├── create_quote.py
│   │   │   └── apply_mobility_override.py
│   │   ├── messaging/
│   │   │   ├── enqueue_message.py
│   │   │   ├── dispatch_due_messages.py
│   │   │   ├── record_delivery_status.py
│   │   │   ├── receive_gateway_event.py   # Deduplica y encola un evento firmado del webhook
│   │   │   ├── process_gateway_event.py   # Interpreta el evento y registra el aviso de entrega
│   │   │   ├── errors.py                  # GatewayEventNotQueuedError
│   │   │   └── retry_message.py
│   │   ├── payment/                       # E5 y link de Mercado Pago (spec 10)
│   │   │   ├── register_advance_payment.py
│   │   │   ├── register_payment_receipt.py    # Comprobante recibido por el bot (camino manual)
│   │   │   ├── verify_payment.py
│   │   │   ├── approve_overbooked_payment.py  # Sobrecupo y conflicto (decisión C6)
│   │   │   ├── refund_payment.py, audit_payment.py, get_payment.py, get_payment_evidence.py, list_payments.py
│   │   │   ├── create_payment_link.py         # Preferencia de Checkout Pro con la vigencia de D3
│   │   │   ├── process_mercado_pago_payment.py # Registro idempotente, validación, evento y mensaje al cliente
│   │   │   ├── receive_mercado_pago_notification.py # Deduplica y encola el aviso del webhook
│   │   │   ├── check_mercado_pago_payment.py  # "Ya pagué"
│   │   │   ├── poll_mercado_pago_payments.py  # Consulta periódica de los links vigentes
│   │   │   ├── void_conflicting_payment_links.py # Vence los links que el evento nuevo deja en CONFLICT
│   │   │   ├── quote_client_messages.py       # IQuoteClientMessagesPort sobre el outbox
│   │   │   └── review_reasons.py
│   │   ├── bot/
│   │   │   ├── bot_payments.py                # Link y "ya pagué" compartidos por los dos motores
│   │   │   └── payment_notifications.py       # BotPaymentNotifier
│   │   ├── contract/
│   │   │   ├── build_contract_pdf.py
│   │   │   └── sign_contract.py
│   │   ├── event/
│   │   │   ├── check_in_and_collect.py
│   │   │   └── settle_extra_time.py
│   │   └── financial/
│   │       └── get_financial_pnl.py   # US-21: consolidación al consultar
│   ├── services/
│   │   ├── audit_service.py
│   │   └── payment_attention_notifier.py # PaymentAttentionNotifier (evento SSE payment.attention_required)
│   └── dtos/                             # Data Transfer Objects agnósticos de la capa de aplicación
│       ├── quote_dto.py
│       ├── event_dto.py
│       └── gateway_event_dto.py              # DeliveryNotice, UnhandledGatewayEvent, DeliveryReport, GatewayEventOutcome
│
├── infrastructure/                       # CAPA 3: ADAPTADORES E IMPLEMENTACIONES TÉCNICAS
│   ├── adapters/
│   │   ├── primary/                      # Adaptadores de Entrada (Driving Adapters)
│   │   │   ├── web/                      # FastAPI Routers (Controladores HTTP)
│   │   │   │   ├── v1/
│   │   │   │   │   ├── quotes_router.py
│   │   │   │   │   ├── events_router.py
│   │   │   │   │   ├── contracts_router.py
│   │   │   │   ├── conversations_router.py   # /conversations/*: bandeja, mensajes, takeover, release y stream SSE
│   │   │   │   │   ├── financial_router.py
│   │   │   │   │   └── overrides_router.py
│   │   │   │   ├── health_router.py      # GET /health (fuera de /api/v1): estado de PostgreSQL y Redis
│   │   │   │   └── schemas/              # Pydantic Schemas (Request/Response HTTP)
│   │   │   ├── webhooks/                 # Controladores de Webhooks
│   │   │   │   ├── chatwoot_signature.py # Verificación pura de la firma HMAC y la ventana de tiempo
│   │   │   │   ├── chatwoot_webhook.py   # Receptor del webhook de cuenta de Chatwoot (solo red interna)
│   │   │   │   ├── mercado_pago_signature.py # Verificación pura de x-signature (HMAC sobre id, request-id y ts)
│   │   │   │   └── mercado_pago_webhook.py   # POST /api/v1/webhooks/mercado-pago (público, autenticado por firma)
│   │   │   └── jobs/                     # Tareas programadas y reintentos (arq, respaldado en Redis)
│   │   │       └── worker.py             # WorkerSettings: crons dispatch_outbox, expire_due_quotes y poll_mercado_pago_payments; trabajos process_gateway_event y process_mercado_pago_payment
│   │   │
│   │   └── secondary/                    # Adaptadores de Salida (Driven Adapters)
│   │       ├── persistence/              # Base de Datos Relacional (PostgreSQL)
│   │       │   ├── database.py           # Conexión SQLAlchemy / SessionFactory
│   │       │   ├── seed.py               # Sembrado idempotente de catálogo y roles (python -m ...persistence.seed)
│   │       │   ├── bootstrap_superadmin.py # Creación del primer SUPERADMIN desde variables de entorno
│   │       │   ├── models/               # Tablas SQLAlchemy (ORM Models)
│   │       │   │   ├── client_model.py
│   │       │   │   ├── event_model.py
│   │       │   │   ├── outbox_message_model.py
│   │       │   │   └── quote_model.py        # QuoteModel y QuoteExtraModel
│   │       │   ├── sqlalchemy_mercado_pago_unit_of_work.py # Una sesión y un commit por bloque
│   │       │   ├── session_bound_mercado_pago_unit_of_work.py # SAVEPOINT dentro de la transacción del turno del bot
│   │       │   ├── mappers/              # Transformadores ORM Model <--> Entidad de Dominio
│   │       │   └── repositories/         # Implementaciones concretas de los repositorios
│   │       │       ├── sqlalchemy_client_repository.py
│   │       │       ├── sqlalchemy_event_repository.py
│   │       │       ├── sqlalchemy_outbox_repository.py   # SqlAlchemyOutboxRepository y SqlAlchemyOutboxTransaction
│   │       │       ├── sqlalchemy_payment_repository.py  # Incluye insert_if_absent por mp_payment_id y el filtro attention
│   │       │       ├── sqlalchemy_payment_link_repository.py # IPaymentLinkRepositoryPort sobre quote_payment_links
│   │       │       └── sqlalchemy_quote_repository.py
│   │       ├── mobility/                 # Tabla de zonas por distrito y construcción de la tarifa desde la configuración
│   │       │   ├── district_zones.py
│   │       │   └── tariff.py
│   │       ├── external_services/        # Clientes HTTP hacia APIs de terceros
│   │       │   ├── fake_route_estimator_adapter.py # Estimador de rutas falso (hasta decidir el proveedor)
│   │       │   ├── fake_messaging_adapter.py       # Gateway de mensajería falso para E2/E5 y desarrollo
│   │       │   ├── fake_payment_gateway_adapter.py # IPaymentGatewayPort en memoria (pruebas)
│   │       │   ├── mercado_pago/         # Adaptador de Mercado Pago Checkout Pro (spec 10)
│   │       │   │   ├── mercado_pago_client.py      # Cliente HTTP: token, tope total por llamada y clasificación de errores
│   │       │   │   ├── mercado_pago_payloads.py    # Preferencia, pago y X-Idempotency-Key
│   │       │   │   └── mercado_pago_adapter.py     # MercadoPagoPaymentGatewayAdapter: IPaymentGatewayPort
│   │       │   ├── google_maps/          # Adaptador Google Maps Platform (Directions/Distance Matrix)
│   │       │   │   └── google_maps_adapter.py
│   │       │   └── chatwoot/             # Adaptador del gateway de mensajería (Application API de Chatwoot)
│   │       │       ├── chatwoot_client.py            # Cliente HTTP: token por operación y clasificación de errores
│   │       │       ├── chatwoot_payloads.py          # Nombres de campos y constructores/lectores de payloads
│   │       │       ├── chatwoot_messaging_adapter.py # IMessagingPort
│   │       │       └── chatwoot_event_gateway.py     # IGatewayEventPort
│   │       ├── documents/                # Generador de contratos
│   │       │   └── booking_pdf.py # Plantillas manual-v1 con ReportLab
│   │       ├── signature/                # Sello de firma electrónica
│   │       │   └── pades_signature_adapter.py # Adaptador propio PAdES (pyHanko + PKCS#12)
│   │       ├── storage/                  # Adaptador de almacenamiento
│   │       │   ├── document_source_adapter.py # StorageDocumentSource: IDocumentSourcePort sobre el almacenamiento de documentos
│   │       │   └── local_storage_adapter.py (o S3StorageAdapter)
│   │       ├── queue/                    # Cola de eventos del gateway
│   │       │   ├── arq_gateway_event_queue.py # IGatewayEventQueuePort sobre arq
│   │       │   └── arq_payment_notification_queue.py # IPaymentNotificationQueuePort: trabajo process_mercado_pago_payment
│   │       └── cache/                    # Adaptador de Redis
│   │           ├── redis_cache_adapter.py
│   │           └── redis_event_dedup_adapter.py # IEventDedupPort: SET NX EX / DEL
│   │
│   └── di/                               # Contenedor de Inyección de Dependencias
│       └── containers.py                 # Ensamblador de dependencias y proveedores FastAPI
│
└── main.py                               # Punto de entrada de la aplicación FastAPI (Lifespan & app)
```

---

## 3. Descripción Detallada de las Capas Hexagonales

### 3.1 Capa de Dominio (`app/domain`)
Es el corazón del software. Modela el negocio sin atarse a ninguna tecnología.
* **Entidades (`entities`):** Poseen identidad propia mutable a lo largo del tiempo (ej. `Event`, `Quote`, `Contract`). Contienen invariantes de negocio: no permiten estados imposibles (un evento no puede iniciarse sin cobro de saldo).
* **Objetos de Valor (`value_objects`):** Inmutables y sin identidad propia, modelan características del dominio:
  * `Money(amount: Decimal, currency: str = "PEN")`: Previene errores de coma flotante en cálculos de dinero.
  * `Coordinates(latitude: float, longitude: float)`: Georreferenciación exacta.
  * `QuoteStatus`, `PaymentStatus`, `EventStatus` y `ContractStatus`: cuatro enumeraciones estrictas e independientes, una por ciclo de vida. Sus valores son códigos en inglés `UPPER_SNAKE_CASE`, definidos de forma única en [RN, sección 3](../01-requisitos/04-reglas-de-negocio-y-control.md#3-máquinas-de-estados) (por ejemplo, `EventStatus`: `AWAITING_SIGNATURE`, `SCHEDULED`, `AWAITING_BALANCE`, `IN_PROGRESS`, `EXTENDED`, `SETTLED`, `CANCELLED`).
* **Servicios de Dominio (`services`):** Encapsulan operaciones que involucran varias entidades. Por ejemplo:
  * `FinancialEngine`: Ejecuta estrictamente las fórmulas:
    $$\text{Subtotal} = \text{Paquete} + \sum \text{Extras}$$
    $$\text{Adelanto} = 0.10 \times \text{Subtotal}$$
    $$\text{Total} = \text{Subtotal} + \text{Movilidad}$$
    $$\text{Saldo} = \text{Total} - \text{Adelanto}$$
    La movilidad se resuelve antes de liquidar: exención del cliente, estimador de rutas (escenario A) o monto fijo por zona (escenario C), según [RN-03](../01-requisitos/04-reglas-de-negocio-y-control.md) y la [especificación del núcleo de cotización](06-spec-e1-nucleo-cotizacion.md).

### 3.2 Capa de Aplicación (`app/application`)
Coordina los flujos de interacción del negocio.
* **Puertos de Entrada (*Driving Ports*):** Interfaces abstractas que definen qué operaciones ofrece el sistema a los clientes externos (REST, Webhooks, CLI).
* **Puertos de Salida (*Driven Ports*):** Interfaces abstractas que definen qué necesita el sistema del mundo exterior (guardar datos, consultar mapas, enviar mensajes, compilar PDFs).
* **Casos de Uso (*Use Cases*):** Clases que implementan un puerto de entrada. Cada caso de uso coordina:
  1. Carga de entidades a través de un puerto de salida (repositorio).
  2. Ejecución de lógica de dominio y cambio de estado de la entidad.
  3. Disparo de efectos secundarios a través de puertos de salida (ej. enviar un mensaje mediante `IMessagingPort`, persistir en base de datos).
  4. Retorno de un DTO con el resultado.

### 3.3 Capa de Infraestructura (`app/infrastructure`)

**US-18:** los casos de uso de extensión y liquidación reciben DTOs puros,
el puerto de eventos, el puerto de asignaciones, almacenamiento de evidencia y
un reloj. El dominio mantiene las transiciones y cálculos sin importar FastAPI,
Pydantic ni SQLAlchemy. El adaptador de eventos usa una sesión y un bloqueo de
fila para guardar conjuntamente el pago de E5, `event_extensions` y los
acumulados; no llama al `save()` de pagos, que confirma por separado. La
compensación del archivo se realiza por un puerto y solo después de comprobar
que el pago no quedó persistido. El cierre comprueba los cobros vinculados y usa
el mismo bloqueo que las extensiones para evitar actualizaciones perdidas.

La lectura real de ocupación usa `IEventOccupancyPort` y DTOs puros. El repositorio
de eventos implementa ese contrato con un adaptador SQLAlchemy y la misma sesión
que escribe el pago, detalle, acumulados y reservas `ACTIVE` (solo se prolonga su
fin, conservando márgenes e inicio). Los servicios puros de E3 comprueban stock,
solapamiento y traslado sobre ventanas operativas. El intervalo aplicado del
siguiente evento debe estar presente; no se supone cero cuando falta.

**Protocolo de escritura de disponibilidad:** adquirir primero
`pg_advisory_xact_lock(180018)`, después los bloqueos de fila de eventos, consultar
ocupación y confirmar en la misma transacción. El candado es global y transaccional;
evita carreras entre extensiones de eventos diferentes. Todos los futuros escritores
E3 que cambien cupos, asignaciones, stock o reservas deberán participar en este
protocolo y respetar el orden para mantener la protección. El cierre solo toma el
bloqueo del evento y no pide después el candado global.

La evidencia se valida y almacena antes de bloquear; su escritura, lectura y
eliminación se ejecutan mediante `asyncio.to_thread`. El contrato de almacenamiento
usa `EvidenceValidationError` neutral, traducido por Pagos y Eventos a
`422 invalid-file`; cada adaptador configura sus formatos. Los errores posteriores
al almacenamiento compensan el archivo, pero un commit incierto conserva la evidencia
y registra el incidente. Un formulario Pydantic único incluye el archivo y rechaza
campos adicionales; los errores HTTP sanitizados no contienen valores ni URLs internas.

Contiene las implementaciones técnicas concretas de los puertos.
* **Adaptadores Primarios (Controladores):**
  * `quotes_router.py`: Expone endpoints HTTP (`POST /api/v1/quotes`). Recibe payloads validados con Pydantic, invoca al caso de uso correspondiente e inyecta la respuesta serializada.
  * `chatwoot_webhook.py`: Endpoint `POST /api/v1/webhooks/chatwoot`, accesible solo por la red interna. Valida `X-Chatwoot-Signature` (HMAC-SHA256 sobre `"{timestamp}.{raw_body}"`, ventana de 5 minutos; falla cerrada con `401` si no hay secreto), descarta duplicados por `X-Chatwoot-Delivery` (con el resumen de la firma como respaldo), responde `200` y encola el evento en arq (`503` si no se pudo encolar). No interpreta el evento. El trabajo `process_gateway_event` del worker procesa hoy solo los avisos de entrega (`message_updated` salientes, vía `RecordDeliveryStatus`) y registra el resto; el enrutamiento de mensajes entrantes de conversaciones en `pending` hacia el chatbot y la publicación por SSE llegan con sus bloques.
  * `mercado_pago_webhook.py`: Endpoint `POST /api/v1/webhooks/mercado-pago`, público (el proxy no lo bloquea y no usa JWT). Ver 3.6.
  * `payments_router.py`: además de E5, `GET /api/v1/payments?attention=true` lista los pagos que necesitan a un encargado (ver 3.6).
  * `conversations_router.py`: Expone `/conversations/*` (bandeja, mensajes, `takeover`, `release`) y el stream SSE (`GET /conversations/stream`) para los roles `ENCARGADO` y `SUPERADMIN`; delega en casos de uso que consultan Chatwoot mediante `IMessagingPort`.
  * `jobs/worker.py` (`WorkerSettings` de **arq**): adaptador primario de tareas. Ejecuta, como proceso aparte (servicio `worker` de Docker Compose), el despacho y los reintentos de `outbox_messages` cada 5 segundos (hacia Chatwoot, ver 3.5), el vencimiento de cotizaciones (`expire_due_quotes`, cada minuto) y la consulta de pagos de Mercado Pago (`poll_mercado_pago_payments`, ver 3.6). Queda pendiente el job de reconciliación de mensajes entrantes (cada 5 minutos). US-21 consolida al consultar y no requiere job de reportes. Usa Redis como cola y no contiene lógica de negocio. Ver [ADR-08](04-adr-decisiones-arquitectura.md#adr-08-tareas-programadas-y-reintentos-con-arq).
* **Adaptadores Secundarios (Infraestructura de soporte):**
  * `SqlAlchemyQuoteRepository`: Implementa la interfaz `IQuoteRepository` usando transacciones de PostgreSQL.
  * `GoogleMapsAdapter`: Implementa `IMapsServicePort` llamando a la API REST de Google Maps con cliente asíncrono `httpx`.
  * `BookingPdfAdapter`: Implementa `IPdfGeneratorPort` renderizando plantillas versionadas a PDF descargable. ReportLab es síncrono y consume CPU, por lo que el adaptador ejecuta el renderizado en el *worker* de arq o en un *threadpool*, nunca en el *event loop* (RNF-01.3).
  * `ChatwootMessagingAdapter`: Implementa `IMessagingPort` sobre la Application API de Chatwoot con cliente asíncrono `httpx` (ver [ADR-10](04-adr-decisiones-arquitectura.md#adr-10-chatwoot-como-gateway-de-mensajería-oculto) y la [especificación del gateway](05-spec-chatwoot-gateway.md)).
  * `PadesSignatureAdapter`: Implementa `SignaturePort` (ver sección 3.4).
  * `MercadoPagoPaymentGatewayAdapter`: Implementa `IPaymentGatewayPort` sobre la API de Mercado Pago (ver sección 3.6).

### 3.4 Puerto de Firma Electrónica (`SignaturePort`)
`SignaturePort` es un **puerto de salida** (*driven port*) que encapsula el sellado del contrato. El caso de uso `sign_contract` valida el enlace y el OTP, y delega el sellado al puerto; el dominio solo conoce el resultado (PDF sellado, SHA-256 y metadatos), nunca la librería criptográfica.

* **Responsabilidades:** estampar la firma manuscrita en el PDF, sellarlo con PAdES, adjuntar una marca de tiempo RFC 3161 opcional y devolver el SHA-256 del PDF sellado.
* **Adaptador por defecto:** `PadesSignatureAdapter` (propio, ADR-07), basado en **pyHanko** y un certificado **PKCS#12** (`.p12`). En desarrollo se usa un `.p12` autofirmado; incorporar un certificado acreditado por INDECOPI es un cambio de configuración, no de dominio.
* **Adaptadores futuros documentados (opciones, no implementados):** Documenso (autoalojado), BoldSign y Llama.pe (proveedor acreditado). Cualquiera se integra implementando `SignaturePort` sin tocar el dominio ni los casos de uso.
* **Fuera del puerto:** el envío del enlace y del OTP por WhatsApp usa `IMessagingPort` (vía `outbox_messages`), y el almacenamiento de PDFs usa `IFileStoragePort`.

### 3.5 Cola de mensajes salientes (outbox)
Los casos de uso no llaman al gateway de mensajería: **encolan** el mensaje en `outbox_messages` dentro de su propia transacción (`EnqueueMessage`, sin `commit`) y un worker de arq lo entrega después. Así, una caída de Chatwoot no bloquea la operación de negocio ni pierde el mensaje (RNF-03.2). La [especificación](07-spec-e1-outbox-mensajeria.md) detalla las decisiones.

* **Puertos:** `IOutboxRepositoryPort` (`add`, `save`, `get_by_id`, `get_by_external_id`, `claim_due`; nunca confirma la transacción) e `IDocumentSourcePort` (lee los bytes de los mensajes `DOCUMENT`; el adaptador reutiliza el almacenamiento de documentos existente).
* **Agregado `OutboxMessage`:** `status` (`PENDING`, `SENT`, `FAILED`) indica si Chatwoot aceptó el mensaje; `delivery_status` (nulo, `DELIVERED`, `READ`, `FAILED`) indica si WhatsApp lo entregó al cliente y nunca retrocede. La espera entre intentos es de 30 s, 2 min, 10 min, 30 min y 2 h, y el sexto fallo deja el mensaje en `FAILED`.
* **Casos de uso** (`application/use_cases/messaging/`): `EnqueueMessage`, `DispatchDueMessages`, `RecordDeliveryStatus` (lo invoca `ProcessGatewayEvent` desde el trabajo del webhook), `ReceiveGatewayEvent`, `ProcessGatewayEvent` y `RetryMessage` (lo invocará el endpoint de «Reintentar»).
* **Despacho:** un cron de arq cada 5 s invoca `DispatchDueMessages`. El caso de uso reserva el lote con `SELECT … FOR UPDATE SKIP LOCKED` en una transacción corta que adelanta `next_attempt_at` en `OUTBOX_LEASE_SECONDS`, envía fuera de esa transacción y guarda el resultado de cada mensaje en otra transacción corta. La garantía es de entrega al menos una vez.
* **Errores:** `ServiceWindowClosedError` es permanente (`FAILED` inmediato); `MessagingUnavailableError` (incluidos los 4xx de Chatwoot, también el 422) y cualquier otro error son transitorios. Los registros nunca incluyen el contenido del mensaje.
* **Adaptador:** `get_messaging_port()` devuelve `ChatwootMessagingAdapter` cuando `CHATWOOT_BASE_URL` está definida y el adaptador falso en caso contrario (solo desarrollo y pruebas: `staging` y `production` exigen Chatwoot al validar la configuración). El worker advierte `worker_using_fake_messaging` solo cuando usa el falso.

### 3.6 Link de pago con Mercado Pago (spec 10)
El adelanto se cobra con un link de Checkout Pro por cotización. Las notas de implementación y las decisiones tomadas frente a la spec están en [11-notas-implementacion-mercado-pago.md](11-notas-implementacion-mercado-pago.md).

* **Puertos:**
  * `IPaymentGatewayPort`: `create_preference`, `get_payment`, `search_payments` (por `external_reference`, el id de la cotización) y `expire_preference`. Lanza `PaymentGatewayUnavailableError` (transitorio) o `PaymentGatewayRejectedError` (4xx).
  * `IPaymentLinkRepositoryPort`: el link de cada cotización en `quote_payment_links` (`add`, `save`, `get_by_quote_id`), los links vigentes que consulta el cron (`list_pollable`) y los que comparten fecha con un evento nuevo (`list_active_for_event_dates`). No confirma la transacción.
  * `MercadoPagoUnitOfWork`: una transacción por paso; las llamadas a Mercado Pago quedan siempre fuera de ella. `SessionBoundMercadoPagoUnitOfWork` usa un `SAVEPOINT` dentro del turno del bot para que el link, `PAYMENT_STARTED` y el resumen se confirmen juntos.
* **Adaptador:** `MercadoPagoPaymentGatewayAdapter` con `MercadoPagoClient` (`httpx`). Cada llamada tiene un tope total (`MERCADOPAGO_TIMEOUT_SECONDS`, 6 s) además del de conexión (2 s). Sin `MERCADOPAGO_ACCESS_TOKEN`, o con `MERCADOPAGO_ENABLED=false`, `get_payment_gateway_port()` devuelve `None`, se registra `mercado_pago_disabled` y el bot ofrece solo el camino manual. Las pruebas usan `FakePaymentGatewayAdapter`.
* **Webhook** `POST /api/v1/webhooks/mercado-pago`: valida `x-signature` (HMAC-SHA256 sobre `id:{data.id};request-id:{x-request-id};ts:{ts};`, ventana de 5 minutos; falla cerrada con `401` si no hay secreto), deduplica por `x-request-id` en Redis (48 h), encola el trabajo `process_mercado_pago_payment` y responde `200` (`RECEIVED` o `IGNORED`), o `503` si no pudo encolar. Límite de 120 solicitudes por minuto. No confía en el cuerpo: el worker consulta el pago en Mercado Pago.
* **Procesamiento único:** el webhook, el cron y "ya pagué" llaman a `ProcessMercadoPagoPayment(mp_payment_id)`. En una transacción toma el candado global de disponibilidad, inserta el pago con `insert_if_absent` (único por `mp_payment_id`), valida monto, moneda, referencia y `date_approved`, crea el evento con `EnsureQuoteEvent` o deja el pago en revisión con su `manual_review_reason`, y encola en el outbox la respuesta al cliente. Después del commit emite el contrato, vence los links que quedaron en `CONFLICT` y avisa al encargado.
* **Cron `poll_mercado_pago_payments`:** cada `MERCADOPAGO_POLL_INTERVAL_SECONDS` (60 s por defecto) recorre hasta 50 links `ACTIVE` cuyas cotizaciones están en `PAYMENT_STARTED`, o `EXPIRED` dentro del margen, y busca sus pagos. `unique=True`, un cerrojo del proceso y otro en Redis evitan ciclos simultáneos; tiempo máximo de 300 s. Es el único detector en modo de prueba, donde Mercado Pago no envía notificaciones. `expire_due_quotes` no vence una cotización con link activo hasta `expires_at + MERCADOPAGO_EXPIRY_GRACE_MINUTES`.
* **`BotPaymentNotifier`** (`IPaymentNotifierPort`): después del commit de un pago que llegó por el webhook o el cron, deja la sesión del bot en el paso correcto y avisa a los clientes cuyos links se anularon. No envía el aviso del pago, que ya salió en la transacción, ni deriva.
* **`PaymentAttentionNotifier`** (`IPaymentAttentionPort`): publica `payment.attention_required` por el mismo publicador SSE de la bandeja, con `payment_id`, `quote_id`, `reason` y `conversation_id`. Es de mejor esfuerzo y nunca lanza. El indicador persistente es `GET /api/v1/payments?attention=true` (`ENCARGADO` y `SUPERADMIN`).

---

## 4. Inyección de Dependencias y Desacoplamiento

FastAPI incluye un sistema nativo de inyección de dependencias (`Depends`) que encaja de forma natural con la Arquitectura Hexagonal.

### Flujo de Enlace:
1. El router HTTP inyecta el Caso de Uso a través de una función constructora en `app/infrastructure/di/containers.py`.
2. La función constructora instancia el Caso de Uso pasándole las implementaciones de infraestructura que satisfacen sus Puertos de Salida.
3. El Caso de Uso nunca sabe si el repositorio graba en PostgreSQL, SQLite o un diccionario en memoria para tests.

```python
# Ejemplo conceptual del flujo de Inyección en FastAPI
# app/infrastructure/adapters/primary/web/v1/quotes_router.py

from fastapi import APIRouter, Depends
from app.application.ports.input.quote_use_cases import ICreateQuoteUseCase
from app.infrastructure.di.containers import get_create_quote_use_case
from app.infrastructure.adapters.primary.web.schemas.quote_schemas import QuoteRequest, QuoteResponse

router = APIRouter(prefix="/quotes", tags=["Cotizaciones"])

@router.post("", response_model=QuoteResponse, status_code=201)
async def create_quote(
    payload: QuoteRequest,
    use_case: ICreateQuoteUseCase = Depends(get_create_quote_use_case)
):
    # La capa web solo traduce HTTP a DTO y delega al caso de uso
    result_dto = await use_case.execute(payload.to_dto())
    return QuoteResponse.from_dto(result_dto)
```


## US-21: cierre contable y consulta P&L

`FinancialReportingService` calcula utilidad y margen con `Money`/`Decimal` en
el dominio. Los DTOs y puertos `IGetFinancialPnlPort`, `IFinancialReportReadPort`
e `IEventFinancialReadPort` pertenecen a aplicación, sin Pydantic ni SQLAlchemy.
El puerto de eventos incorpora la lectura de costos y
`save_settlement(event, snapshot)`, con la misma sesión y bloqueo `FOR UPDATE`.

`SettleEventUseCase` valida la operación y las extensiones, lee paquete/extras/
movilidad en una sola sentencia, captura la hora del puerto `IClockPort` y confirma
estado e instantánea juntos. Un rechazo o fallo revierte y libera bloqueos.
La instantánea conserva el desglose con origen `SETTLEMENT`; no se actualiza por
cambios de catálogo y no se agregan gastos de elenco duplicados.

`SqlAlchemyFinancialRepository` consulta conteo e importes en una sentencia por
período `[inicio, fin)`, con left join para detectar instantáneas faltantes. No usa
joins de pagos y extras al calcular el reporte; evita multiplicar importes.
`GET /reports/financial/pnl` aplica RBAC fresco y RFC 7807, con
`409 financial-data-inconsistent` ante datos incompletos. La DI usa sesión por
petición. No hay caché, tabla de cierres por período ni notificaciones nuevas.

El ORM de cotizaciones conserva los defaults del baseline y utiliza
`evaluates_none()` para persistir `NULL` en distancia/minutos de contingencia.
Esto mantiene `alembic check` alineado sin alterar el esquema de E1.
