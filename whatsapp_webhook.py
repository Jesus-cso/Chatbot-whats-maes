"""Webhook de WhatsApp Cloud API de Meta para el asistente MGIE."""
import os
import json
import hmac
import hashlib
import logging
import threading
import time
import unicodedata
from collections import defaultdict, deque

import requests
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import PlainTextResponse

import asistente_core as core

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("mgie.whatsapp")
app = FastAPI(title="Asistente MGIE - WhatsApp Cloud API", version="3.0.0")

WHATSAPP_TOKEN = (os.getenv("WHATSAPP_TOKEN") or "").strip()
PHONE_NUMBER_ID = (os.getenv("PHONE_NUMBER_ID") or "").strip()
VERIFY_TOKEN = (os.getenv("VERIFY_TOKEN") or "").strip()
META_APP_SECRET = (os.getenv("META_APP_SECRET") or "").strip()
GRAPH_API_VERSION = os.getenv("GRAPH_API_VERSION", "v23.0")
GRAPH_URL = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"

MAX_MENSAJES = int(os.getenv("WHATSAPP_MAX_MENSAJES", "12"))
MAX_INTENTOS = int(os.getenv("WHATSAPP_MAX_INTENTOS", "5"))
BLOQUEO_SEGUNDOS = int(os.getenv("WHATSAPP_BLOQUEO_SEGUNDOS", "60"))
LIMITE = int(os.getenv("WHATSAPP_RATE_LIMIT", "10"))
VENTANA = int(os.getenv("WHATSAPP_RATE_WINDOW", "60"))

sesiones = {}
lock_sesiones = threading.RLock()
_visitas = defaultdict(deque)
_ids_procesados = {}
_lock_rate = threading.Lock()


def _nueva_sesion():
    return {
        "rol": None,
        "autenticado": False,
        "pendiente_autenticacion": False,
        "identificador": None,
        "mensajes": deque(maxlen=MAX_MENSAJES),
        "intentos": 0,
        "bloqueado_hasta": 0.0,
        "ultima_actividad": time.time(),
    }


def obtener_sesion(numero):
    with lock_sesiones:
        if numero not in sesiones:
            sesiones[numero] = _nueva_sesion()
        return sesiones[numero]


def validar_firma_meta(cuerpo: bytes, firma: str) -> bool:
    if not META_APP_SECRET or not firma or not firma.startswith("sha256="):
        return False
    digest = hmac.new(META_APP_SECRET.encode(), cuerpo, hashlib.sha256).hexdigest()
    return hmac.compare_digest("sha256=" + digest, firma)


def _excede_limite(numero):
    ahora = time.time()
    with _lock_rate:
        q = _visitas[numero]
        while q and ahora - q[0] > VENTANA:
            q.popleft()
        if len(q) >= LIMITE:
            return True
        q.append(ahora)
        return False


def enviar_mensaje_whatsapp(numero, texto):
    if not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        logger.error("Faltan WHATSAPP_TOKEN o PHONE_NUMBER_ID.")
        return False
    if not texto:
        return False
    partes = [texto[i:i + 4000] for i in range(0, len(texto), 4000)]
    exito = True
    for parte in partes:
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": numero,
            "type": "text",
            "text": {"preview_url": False, "body": parte},
        }
        try:
            r = requests.post(
                GRAPH_URL,
                headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
                json=payload,
                timeout=20,
            )
            if not r.ok:
                logger.error("Meta API %s: %s", r.status_code, r.text[:500])
                exito = False
        except requests.RequestException:
            logger.exception("Error enviando mensaje a WhatsApp.")
            exito = False
    return exito


# Títulos de la lista de preguntas (WhatsApp admite máximo 24 caracteres).
TITULOS_FAQ = {
    core.ASPIRANTE: ["Duración y modalidad", "Materias", "Admisión y ficha", "Perfil de ingreso", "Campo laboral"],
    core.ESTUDIANTE: ["Cuatrimestre actual", "Reinscripciones", "Días sin clases", "Reinscripción en SIGAE", "Mis materias"],
}


def _enviar_interactivo(numero, interactivo, texto_alternativo):
    """Envía botones o listas; si Meta los rechaza, manda texto simple."""
    if WHATSAPP_TOKEN and PHONE_NUMBER_ID:
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": numero,
            "type": "interactive",
            "interactive": interactivo,
        }
        try:
            r = requests.post(
                GRAPH_URL,
                headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
                json=payload,
                timeout=20,
            )
            if r.ok:
                return True
            logger.error("Meta API %s: %s", r.status_code, r.text[:500])
        except requests.RequestException:
            logger.exception("Error enviando mensaje interactivo.")
    return enviar_mensaje_whatsapp(numero, texto_alternativo)


def enviar_botones(numero, texto, botones):
    """botones: lista de (id, título). Máximo 3, de hasta 20 caracteres."""
    interactivo = {
        "type": "button",
        "body": {"text": texto},
        "action": {"buttons": [{"type": "reply", "reply": {"id": i, "title": t}} for i, t in botones]},
    }
    opciones = "\n".join(f"• Escribe {i} para: {t}" for i, t in botones)
    return _enviar_interactivo(numero, interactivo, f"{texto}\n\n{opciones}")


def enviar_menu_perfil(numero):
    enviar_botones(
        numero,
        f"¡Hola! Soy el asistente virtual de la {core.NOMBRE_MAESTRIA} de la UPT.\n\n¿Cuál es tu perfil?",
        [("1", "Aspirante"), ("2", "Estudiante")],
    )


def enviar_preguntas_frecuentes(numero, rol):
    preguntas = core.PREGUNTAS_FRECUENTES[rol]
    filas = [
        {"id": f"faq_{i}", "title": TITULOS_FAQ[rol][i], "description": p[:72]}
        for i, p in enumerate(preguntas)
    ]
    filas.append({"id": "salir", "title": "Cerrar sesión", "description": "Salir o cambiar de perfil"})
    interactivo = {
        "type": "list",
        "body": {"text": "Elige una pregunta frecuente o escribe tu propia duda."},
        "action": {"button": "Ver preguntas", "sections": [{"title": "Preguntas frecuentes", "rows": filas}]},
    }
    texto = "Preguntas frecuentes:\n" + "\n".join(f"• {p}" for p in preguntas)
    _enviar_interactivo(numero, interactivo, texto)


def _comando(texto):
    """Minúsculas y sin acentos, para que «menú» y «menu» sean lo mismo."""
    sin_acentos = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return sin_acentos.strip().lower()


def _cerrar_sesion(numero):
    with lock_sesiones:
        sesiones[numero] = _nueva_sesion()


def procesar_autenticacion(numero, texto):
    sesion = obtener_sesion(numero)
    limpio = texto.strip().lower()
    if sesion["autenticado"]:
        return None

    if _comando(texto) in {"hola", "buenas", "inicio", "menu", "iniciar"}:
        sesion["rol"] = None
        sesion["pendiente_autenticacion"] = False
        enviar_menu_perfil(numero)
        return ""

    if limpio in {"1", "aspirante"}:
        sesion.update({"rol": core.ASPIRANTE, "autenticado": True, "pendiente_autenticacion": False})
        enviar_mensaje_whatsapp(numero, core.BIENVENIDA[core.ASPIRANTE])
        enviar_preguntas_frecuentes(numero, core.ASPIRANTE)
        return ""

    if limpio in {"2", "estudiante"}:
        sesion.update({"rol": core.ESTUDIANTE, "autenticado": False, "pendiente_autenticacion": True})
        return "Para verificar tu acceso como estudiante, escribe tu matrícula o correo institucional."

    if sesion.get("pendiente_autenticacion"):
        try:
            ok, error, identificador = core.validar_acceso_estudiante(texto)
        except core.ListaNoDisponible:
            return "En este momento no puedo consultar el registro de estudiantes. Inténtalo más tarde o contacta a coordinación."
        if ok:
            sesion.update({
                "rol": core.ESTUDIANTE,
                "autenticado": True,
                "pendiente_autenticacion": False,
                "identificador": identificador,
                "intentos": 0,
            })
            enviar_mensaje_whatsapp(numero, "¡Acceso validado! " + core.BIENVENIDA[core.ESTUDIANTE])
            enviar_preguntas_frecuentes(numero, core.ESTUDIANTE)
            return ""
        sesion["intentos"] += 1
        if sesion["intentos"] >= MAX_INTENTOS:
            sesion["bloqueado_hasta"] = time.time() + BLOQUEO_SEGUNDOS
            sesion["intentos"] = 0
            return f"Se alcanzó el límite de intentos. Espera {BLOQUEO_SEGUNDOS} segundos antes de intentar de nuevo."
        return error

    enviar_menu_perfil(numero)
    return ""


def procesar_mensaje(numero, texto):
    texto = (texto or "").strip()
    if not texto:
        return
    sesion = obtener_sesion(numero)
    sesion["ultima_actividad"] = time.time()

    if _comando(texto) in {"salir", "cerrar sesion", "cerrar"}:
        _cerrar_sesion(numero)
        enviar_mensaje_whatsapp(numero, "Tu sesión se ha cerrado. Escribe «hola» para comenzar nuevamente.")
        return

    if sesion.get("bloqueado_hasta", 0) > time.time():
        restante = int(sesion["bloqueado_hasta"] - time.time())
        enviar_mensaje_whatsapp(numero, f"Por seguridad, espera {restante} segundos antes de volver a intentar.")
        return

    respuesta_auth = procesar_autenticacion(numero, texto)
    if respuesta_auth is not None:
        # Cadena vacía: el menú correspondiente ya se envió.
        enviar_mensaje_whatsapp(numero, respuesta_auth)
        return

    if not sesion["autenticado"] or sesion["rol"] not in core.ROLES_VALIDOS:
        enviar_menu_perfil(numero)
        return

    if _comando(texto) in {"hola", "buenas", "inicio", "menu", "iniciar", "preguntas"}:
        enviar_preguntas_frecuentes(numero, sesion["rol"])
        return

    if texto.startswith("faq_"):
        preguntas = core.PREGUNTAS_FRECUENTES[sesion["rol"]]
        indice = texto[4:]
        if not indice.isdecimal() or int(indice) >= len(preguntas):
            enviar_preguntas_frecuentes(numero, sesion["rol"])
            return
        texto = preguntas[int(indice)]

    if len(texto) > core.MAX_CARACTERES_PREGUNTA:
        enviar_mensaje_whatsapp(numero, f"Tu mensaje es demasiado largo. El límite es de {core.MAX_CARACTERES_PREGUNTA} caracteres.")
        return

    historial = sesion["mensajes"]
    historial.append({"role": "user", "content": texto})
    respuesta, ok = core.responder(sesion["rol"], list(historial))
    if ok:
        historial.append({"role": "model", "content": respuesta})
    else:
        # Quita la pregunta fallida del historial para no contaminar el siguiente turno.
        if historial and historial[-1].get("role") == "user":
            historial.pop()
    enviar_mensaje_whatsapp(numero, respuesta)
    enviar_botones(numero, "¿Necesitas algo más?", [("preguntas", "Ver preguntas"), ("salir", "Cerrar sesión")])


def _mensaje_ya_procesado(message_id):
    if not message_id:
        return False
    ahora = time.time()
    with _lock_rate:
        expirados = [k for k, t in _ids_procesados.items() if ahora - t > 86400]
        for k in expirados:
            _ids_procesados.pop(k, None)
        if message_id in _ids_procesados:
            return True
        _ids_procesados[message_id] = ahora
        return False


@app.get("/webhook")
async def verificar_webhook(request: Request):
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and VERIFY_TOKEN and hmac.compare_digest(q.get("hub.verify_token", ""), VERIFY_TOKEN):
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(status_code=403, detail="Verificación de webhook fallida.")


@app.post("/webhook")
async def recibir_webhook(request: Request):
    cuerpo = await request.body()
    if not validar_firma_meta(cuerpo, request.headers.get("X-Hub-Signature-256", "")):
        raise HTTPException(status_code=401, detail="Firma inválida.")
    try:
        datos = json.loads(cuerpo)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="JSON inválido.")

    # Meta puede enviar notificaciones de estado sin mensajes entrantes.
    for entrada in datos.get("entry", []):
        for cambio in entrada.get("changes", []):
            valor = cambio.get("value", {})
            for mensaje in valor.get("messages", []):
                mid = mensaje.get("id")
                if _mensaje_ya_procesado(mid):
                    continue
                numero = mensaje.get("from")
                if not numero:
                    continue
                tipo = mensaje.get("type")
                if tipo not in {"text", "interactive"}:
                    enviar_mensaje_whatsapp(numero, "Por ahora puedo atender mensajes de texto. Escribe tu consulta.")
                    continue
                if tipo == "interactive":
                    pulsado = mensaje.get("interactive", {})
                    opcion = pulsado.get("button_reply") or pulsado.get("list_reply") or {}
                    texto = opcion.get("id", "")
                else:
                    texto = mensaje.get("text", {}).get("body", "")
                if texto:
                    try:
                        procesar_mensaje(numero, texto)
                    except Exception:
                        logger.exception("Error procesando mensaje entrante.")
                        enviar_mensaje_whatsapp(numero, "Ocurrió un problema al atender tu mensaje. Inténtalo nuevamente.")
    return {"status": "ok"}


@app.get("/")
async def estado():
    return {
        "servicio": "Asistente MGIE",
        "estado": "activo",
        "plataforma": "WhatsApp Cloud API de Meta",
        "contexto": core.obtener_estado_contexto(),
    }


@app.post("/admin/actualizar-contexto")
async def actualizar_contexto(request: Request):
    clave = os.getenv("ADMIN_SECRET", "")
    if not clave:
        raise HTTPException(status_code=503, detail="No se configuró ADMIN_SECRET.")
    if not hmac.compare_digest(request.headers.get("X-Admin-Secret", ""), clave):
        raise HTTPException(status_code=401, detail="No autorizado.")
    contexto = core.forzar_actualizacion_contexto()
    return {"actualizado": bool(contexto), "caracteres": len(contexto), "estado": core.obtener_estado_contexto()}