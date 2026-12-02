# 01. Visión, Alcance y Actores del Sistema (EventPro)

---

## 1. Contexto del Negocio y Problemática

### 1.1 Contexto Organizacional
**EventPro** es una solución integral diseñada para una promotora de eventos con sede en Lima, Perú, registrada en la SUNAT bajo persona natural con negocio (RUC personal). La gestión administrativa, operativa y comercial está a cargo de **dos encargados (administradores)**.

La promotora comercializa servicios de entretenimiento para eventos sociales y corporativos (cumpleaños, shows de 30/40/50 años, baby showers, eventos infantiles, etc.). Su oferta comprende:
* **Paquetes principales:** Shows de Hora Loca, servicios de DJ, Maestros de Ceremonia (MC), shows infantiles, baby showers.
* **Infraestructura y ambientación:** Decoraciones temáticas, estructuras de toldos, iluminación y sonido.
* **Extras llamativos:** Personajes temáticos especiales, muñecos gigantes (ej. gorila gigante), bailarines adicionales, efectos especiales.

El modelo operativo se fundamenta en la contratación de **artistas, elencos y proveedores freelance** (bailarines, animadores, decoradores, técnicos de toldos, DJs), quienes no forman parte de una planilla fija, sino que son convocados y remunerados por evento/servicio prestado.

### 1.2 Diagnóstico del Estado Actual (As-Is)
Antes de la implementación de EventPro, la operación sufría de cuellos de botella críticos:
1. **Atención y cotización manual por WhatsApp:** Respuestas lentas y no estandarizadas a los clientes; cálculo artesanal de tarifas y costos de transporte (consultas subjetivas o sondeos en apps de movilidad tipo inDrive).
2. **Generación lenta y propensa a errores de contratos:** El encargado clonaba y editaba archivos Word/PDF antiguos, aumentando el riesgo de inconsistencias legales o datos errados.
3. **Falta de visibilidad de agenda y recursos:** La asignación de personal y reservas dependía exclusivamente de la memoria y el criterio de los administradores, sin alertas de sobreventa ni verificación formal de inventario de toldos/decoración.
4. **Pérdida de observaciones del cliente:** Preferencias de música, bailes prohibidos o directrices específicas quedaban aisladas en chats de WhatsApp y no llegaban al elenco.
5. **Opacidad financiera:** Ausencia de consolidación automática de ingresos, costos de elencos/materiales y utilidad neta semanal o mensual.

---

## 2. Visión del Producto (To-Be)

**EventPro** automatiza el ciclo de vida comercial y operacional de la promotora: desde el primer contacto en WhatsApp vía chatbot, el cálculo determinístico de cotizaciones y movilidad, la validación de anticipos y generación de contratos digitales en PDF con firma electrónica, hasta la visualización en cronograma y tableros financieros. 

Al mismo tiempo, incorpora **mecanismos de control y aprobación humana** en puntos neurálgicos, garantizando que el negocio preserve su flexibilidad y toma de decisiones ante eventualidades o alta concurrencia.

---

## 3. Alcance del Sistema (Scope)

### 3.1 Dentro del Alcance (In Scope - MVP / Fase 1)
* **Canal Conversacional (WhatsApp mediante Chatwoot como gateway de mensajería oculto, ADR-10):** Saludo automático, presentación de catálogo estructurado de paquetes, temáticas y extras, captura de datos del cliente, fecha, hora y ubicación del evento.
* **Traspaso a Encargado y Bandeja de Conversaciones:** El bot deriva la conversación a un encargado cuando el cliente lo pide, cuando no logra entenderlo o ante un error; los encargados toman la conversación, responden desde la plataforma EventPro (respetando la ventana de servicio de 24 h de WhatsApp), la devuelven al bot y ven las actualizaciones en tiempo real. Chatwoot nunca es visible para los usuarios.
* **Motor de Cotización y Cálculo de Movilidad:** Integración con Google Maps Platform (Distance Matrix / Directions) para el cálculo de distancia y tiempo (ida y vuelta) con recargo comercial (+15%) y posibilidad de exención si el cliente provee movilidad.
* **Control de Disponibilidad y Reglas de Despacho:** Validación de elencos freelance e inventario de mobiliario; cálculo de tiempos de traslado entre eventos y aprobación manual cuando se supere el umbral de shows simultáneos (solapamiento real de intervalos, por defecto más de 3 eventos con adelanto validado).
* **Gestión de Pagos y Comprobantes:** Registro de anticipos (10% sobre servicios base) mediante un **link de pago de Mercado Pago** (Checkout Pro) que el bot envía en un mensaje propio después del resumen de la cotización. La aprobación se confirma consultando el pago en Mercado Pago (notificación, consulta periódica o el aviso «ya pagué» del cliente), nunca por el contenido del aviso (spec 10). Como camino manual alternativo, billeteras digitales (Yape / Plin) o transferencias bancarias, con subida de capturas y flujo de verificación con reintentos. Los pagos que no se pueden confirmar solos (sobrecupo, conflicto de horario, discrepancia, pago tardío o duplicado) quedan para un encargado en el panel. Si Mercado Pago está desactivado o sin credenciales, el bot ofrece solo el camino manual.
* **Contratos Inteligentes en PDF y Firma Electrónica:** Emisión automatizada del contrato PDF con desglose estricto de conceptos y soporte para modo manual de respaldo; firma electrónica propia (enlace por WhatsApp, OTP, firma manuscrita y sello PAdES).
* **Cronograma Operativo Centralizado:** Tablero calendarizado con filtros temporales y visualización prominente de observaciones del cliente por evento.
* **Protocolo de Ejecución y Liquidación en Vivo:** Regla estricta de cobro del saldo pendiente antes de iniciar el show, registro de extensiones de tiempo post-evento y cierre contable de servicio.
* **Módulo Financiero y Dashboard Analítico:** Consolidación semanal y mensual de ingresos, costos fijos directos y margen de utilidad neta.

### 3.2 Fuera del Alcance (Out of Scope - Fases Posteriores)
* Emisión automática de comprobantes electrónicos SUNAT (Boletas / Facturas electrónicas vía PSE/OSE). En esta fase los cobros quedan registrados como transacciones internas.
* Cobros mediante otras pasarelas de pago (por ejemplo, Stripe, Culqi, Niubiz, Izipay). El cobro del adelanto por link de Mercado Pago está dentro del alcance (sección 3.1); el saldo se sigue cobrando en el lugar el día del evento.
* Aplicación móvil nativa (iOS / Android) y PWA instalable. Los operadores y los clientes usan la **web móvil** (diseño *mobile-first*, ver RNF-06); la instalación como PWA queda para una fase posterior.

---

## 4. Perfiles y Actores del Sistema

| Actor | Tipo | Descripción y Responsabilidades |
| :--- | :--- | :--- |
| **Cliente** | Externo (Humano) | Usuario interesado en contratar servicios. Interactúa mediante WhatsApp para consultar catálogo, cotizar (la revisión de la cotización ocurre en el chat), pagar el adelanto con el link de Mercado Pago o subir comprobantes de pago; solo usa la web móvil para pagar en Mercado Pago y para revisar y firmar electrónicamente el contrato. |
| **Chatbot / Servicio de Mensajería** | Automatizado (Sistema) | Servicio conversacional que procesa los eventos recibidos del gateway de mensajería (webhook de Chatwoot), guía al cliente a través del flujo guiado, recopila parámetros del evento y deriva la conversación a un encargado cuando corresponde. |
| **Chatwoot (gateway de mensajería)** | Externo (Servicio, oculto) | Servicio autoalojado entre Meta WhatsApp Cloud API y EventPro: conserva mensajes, medios y estados de entrega. Ningún usuario interactúa con su interfaz. |
| **Encargado / Administrador** | Interno (Humano) | Uno de los 2 responsables del negocio. Cuenta con privilegios completos para aprobar shows simultáneos, validar, rechazar o devolver adelantos (incluidos los pagos con link que quedan en revisión), atender conversaciones derivadas desde la bandeja, aplicar *overrides* de movilidad o tiempo de traslado, emitir contratos en modo manual y auditar métricas financieras. |
| **Personal de Elenco / Operador** | Interno / Freelance | Artistas, animadores, DJs y armadores de toldos. Ejecutan el servicio en campo y, desde la web móvil en su teléfono, consultan su agenda del día, registran el cobro del saldo in-situ (con foto de evidencia) e informan extensiones de tiempo de show. |
| **Google Maps API** | Externo (Servicio) | Servicio externo consumido para geolocalización, cálculo de distancias y tiempos de tránsito en Lima Metropolitana y Callao. |
| **Mercado Pago** | Externo (Servicio) | Pasarela de pago del link del adelanto (Checkout Pro). EventPro crea la preferencia, recibe sus notificaciones firmadas y consulta cada pago antes de registrarlo; el saldo no se cobra por esta vía. |
