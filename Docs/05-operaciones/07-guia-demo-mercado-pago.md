# 07. Guía de la demo del link de pago con Mercado Pago

---

Cómo preparar y ejecutar la demo del cobro del adelanto con Mercado Pago Checkout Pro ([Spec 10](../02-arquitectura/10-spec-e1-link-pago-mercado-pago.md), §8). Las decisiones de implementación están en las [notas de implementación](../02-arquitectura/11-notas-implementacion-mercado-pago.md).

## 1. Variables de entorno

Van en `.env` (ver `.env.example`, bloque "Link de pago del adelanto"). Las usan la `api` y el `worker`: hay que reiniciar los dos al cambiarlas.

| Variable | Valor en la demo | Notas |
| :--- | :--- | :--- |
| `MERCADOPAGO_ENABLED` | `true` | En `false`, o sin token, no se crean links y el bot ofrece solo Yape o transferencia. |
| `MERCADOPAGO_ACCESS_TOKEN` | Access Token de las credenciales de prueba | Secreto. Nunca en el repositorio. |
| `MERCADOPAGO_WEBHOOK_SECRET` | Clave secreta de las notificaciones | Secreto. Sin ella el webhook responde `401` a todo. |
| `MERCADOPAGO_NOTIFICATION_URL` | `https://<túnel>/api/v1/webhooks/mercado-pago` | Debe ser HTTPS. Obligatoria con token en `staging` y `production`. |
| `MERCADOPAGO_BACK_URL` | Vacío u otra página HTTPS | Página a la que vuelve el cliente tras pagar. |
| `MERCADOPAGO_API_BASE_URL` | `https://api.mercadopago.com` | Debe ser HTTPS. |
| `MERCADOPAGO_TIMEOUT_SECONDS` | `6` | Tope total de cada llamada. |
| `MERCADOPAGO_CONNECT_TIMEOUT_SECONDS` | `2` | No puede superar el tope total. |
| `MERCADOPAGO_POLL_INTERVAL_SECONDS` | `60` | Debe dividir 60 (5, 10, 15, 20, 30) o ser un múltiplo de 60 que divida una hora. Para la demo conviene `15` o `30`. |
| `MERCADOPAGO_EXPIRY_GRACE_MINUTES` | `5` | Debe cubrir al menos un intervalo de consulta. |
| `MERCADOPAGO_MIN_LINK_MINUTES` | `60` | Con menos vigencia no se crea el link (evento muy cercano). |

La aplicación valida estas reglas al arrancar y no inicia si alguna falla. Al arrancar sin token, `api` y `worker` registran `mercado_pago_disabled`.

## 2. Credenciales de prueba

1. Entrar a [Mercado Pago Developers](https://www.mercadopago.com.pe/developers/panel/app) con la cuenta de Perú y crear una aplicación de tipo Checkout Pro (o usar la existente).
2. En **Credenciales de prueba**, copiar el **Access Token** a `MERCADOPAGO_ACCESS_TOKEN`. La Public Key no se usa: el backend crea la preferencia y el cliente paga en la página de Mercado Pago.
3. En **Webhooks**, configurar la URL de producción o de prueba con la URL del túnel (sección 4), marcar el evento **Pagos** y copiar la **clave secreta** a `MERCADOPAGO_WEBHOOK_SECRET`.
4. Para pagar, crear en **Cuentas de prueba** un usuario comprador y abrir el link con esa cuenta (o en una ventana privada sin sesión de Mercado Pago). No se puede pagar con la misma cuenta que vende.

## 3. Pago de prueba

Tarjeta de la spec: Visa `4009 1753 3280 6176`, CVV `123`, vencimiento `11/30`. El nombre del titular decide el resultado:

| Titular | Resultado esperado |
| :--- | :--- |
| `APRO` | Pago aprobado: el evento se crea, la cotización pasa a `CONVERTED` y el bot responde "Pago aprobado". |
| `OTHE` | Pago rechazado: no se registra nada y el link sigue vigente. |

Para el resto de los datos (documento, correo) sirven los de la cuenta de prueba.

**Los pagos con credenciales de prueba no envían notificaciones.** En la demo el pago se detecta de dos formas:

- **Consulta periódica:** el cron `poll_mercado_pago_payments` del `worker` revisa los links vigentes cada `MERCADOPAGO_POLL_INTERVAL_SECONDS`. En el log aparece `mercado_pago_poll_done` con `processed=1`. Con 60 s, el aviso al cliente tarda hasta un minuto más el despacho del outbox (5 s).
- **"Ya pagué":** el cliente escribe "ya pagué" en WhatsApp y el bot busca el pago en el momento. Si el cron ya lo procesó, el bot responde que el pago ya está aprobado, sin repetir el aviso.

Guion sugerido: cotizar por WhatsApp, abrir el link, pagar con `APRO`, escribir "ya pagué" y mostrar en el panel el evento en `AWAITING_SIGNATURE` y el contrato enviado. Repetir con `OTHE` para mostrar el rechazo.

## 4. URL pública para el webhook

Mercado Pago necesita una URL HTTPS pública. En local se expone la `api` (puerto `8000`) con un túnel:

```bash
# Opción 1: cloudflared (sin cuenta, URL temporal)
cloudflared tunnel --url http://localhost:8000

# Opción 2: ngrok (requiere cuenta y authtoken)
ngrok http 8000
```

La URL que imprime el túnel, más `/api/v1/webhooks/mercado-pago`, va en `MERCADOPAGO_NOTIFICATION_URL` y en el panel de Webhooks. La URL de cloudflared y la de ngrok gratuito cambian en cada arranque: hay que actualizar las dos cada vez y reiniciar `api` y `worker`.

Con el proxy (`docker-compose.proxy.yml`) la ruta ya es pública por Caddy y no hace falta túnel: Caddy solo bloquea el webhook de Chatwoot y no registra la cabecera `X-Signature` en su log.

## 5. Probar la firma con "Simular"

Como el modo de prueba no envía notificaciones, la firma se prueba desde el panel:

1. En **Webhooks**, pulsar **Simular**, elegir el evento **Pagos**, la URL del túnel y un `data.id` cualquiera.
2. Resultado esperado con la clave correcta: `200` con `{"status": "RECEIVED"}`. El worker intenta consultar ese pago; si el id no existe registra `mercado_pago_payment_not_found` y no cambia nada.
3. Con otra clave en `MERCADOPAGO_WEBHOOK_SECRET`, el mismo envío debe dar `401` (`invalid-webhook-signature`).
4. Una notificación repetida (mismo `x-request-id`) responde `200` sin encolar de nuevo. Una de otro tipo responde `200` con `IGNORED`.

La firma es HMAC-SHA256 de `id:{data.id};request-id:{x-request-id};ts:{ts};` con la clave secreta, y se rechazan las notificaciones con `ts` fuera de una ventana de 5 minutos. El endpoint admite 120 solicitudes por minuto.

## 6. Pendientes de comprobar en la demo

- [ ] **`X-Idempotency-Key` al crear la preferencia.** El backend lo envía (`eventpro-preference-{quote_id}`) para que reintentar la creación no duplique el link. La documentación de Mercado Pago lo describe para pagos, no para preferencias. Comprobar si la API lo acepta sin error y si dos creaciones seguidas devuelven la misma preferencia. Si lo rechaza, quitar la cabecera en `mercado_pago_client.py`; la unicidad de `quote_payment_links.quote_id` ya impide un segundo link en la base.
- [ ] **`init_point` frente a `sandbox_init_point`.** El link que se envía es `init_point`. Con credenciales de prueba y usuarios de prueba, comprobar que ese link abre el checkout de prueba y acepta la tarjeta. Si solo funciona `sandbox_init_point`, leer ese campo en `parse_preference` (`mercado_pago_payloads.py`) cuando el token sea de prueba.

Anotar el resultado de cada punto en las [notas de implementación](../02-arquitectura/11-notas-implementacion-mercado-pago.md) (sección 9).

## 7. Si algo falla

| Síntoma | Causa probable |
| :--- | :--- |
| El bot ofrece solo Yape | Falta el token o `MERCADOPAGO_ENABLED=false` (log `mercado_pago_disabled`), o Mercado Pago no respondió (`payment_link_gateway_unavailable`). Revisar el aviso `LINK_FAILED` en el panel. |
| "No pudimos generar tu link" con un evento cercano | La vigencia del link (D3) deja menos de `MERCADOPAGO_MIN_LINK_MINUTES`: el bot da el camino manual y el encargado recibe `LINK_TOO_SHORT`. |
| El pago no se detecta | ¿Corre el `worker`? Buscar `mercado_pago_poll_done`. Si `checked=0`, la cotización no está en `PAYMENT_STARTED` o su link ya no está `ACTIVE`. |
| El pago quedó en revisión | Revisar `manual_review_reason` en `GET /api/v1/payments?attention=true`: `MISMATCH` (monto o moneda), `LATE_APPROVAL`, `OVERBOOKED` o `CONFLICT`. |
| "Simular" devuelve `401` | Clave secreta distinta o reloj del equipo desfasado más de 5 minutos. |
