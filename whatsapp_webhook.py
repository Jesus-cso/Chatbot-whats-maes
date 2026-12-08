
import os
import json
import hmac
import hashlib
import logging
import threading

from collections import defaultdict, deque
from typing import Optional

import requests

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import PlainTextResponse
from dotenv import load_dotenv

import asistente_core as core

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="Asistente MGIE - WhatsApp Cloud API",
    version="2.0.0"
)

# =========================================================
# CONFIGURACIÓN META
# =========================================================

WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID", "")
VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "")
META_APP_SECRET = os.getenv("META_APP_SECRET", "")

GRAPH_API_VERSION = os.getenv(
    "GRAPH_API_VERSION",
    "v23.0"
)

GRAPH_URL = (
    f"https://graph.facebook.com/"
    f"{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"
)

# =========================================================
# SESIONES
# =========================================================

sesiones = defaultdict(lambda: {
    "rol": "aspirante",
    "autenticado": False,
    "mensajes": deque(maxlen=12),
})

bloqueo_sesiones = threading.Lock()


def obtener_sesion(numero: str) -> dict:
    with bloqueo_sesiones:
        return sesiones[numero]


# =========================================================
# SEGURIDAD: FIRMA DE META
# =========================================================

def validar_firma_meta(cuerpo: bytes, firma: Optional[str]) -> bool:

    if not META_APP_SECRET:
        logger.error("META_APP_SECRET no está configurado.")
        return False

    if not firma or not firma.startswith("sha256="):
        return False

    digest = hmac.new(
        META_APP_SECRET.encode("utf-8"),
        cuerpo,
        hashlib.sha256
    ).hexdigest()

    firma_esperada = "sha256=" + digest

    return hmac.compare_digest(
        firma_esperada,
        firma
    )


# =========================================================
# ENVÍO DE MENSAJES
# =========================================================

def enviar_mensaje_whatsapp(
    numero: str,
    texto: str
) -> bool:

    if not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        logger.error("Faltan credenciales de WhatsApp.")
        return False

    if not texto:
        return False

    # WhatsApp limita el tamaño de los mensajes.
    partes = [
        texto[i:i + 4000]
        for i in range(0, len(texto), 4000)
    ]

    exito = True

    for parte in partes:

        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": numero,
            "type": "text",
            "text": {
                "preview_url": False,
                "body": parte
            }
        }

        try:
            respuesta = requests.post(
                GRAPH_URL,
                headers={
                    "Authorization": f"Bearer {WHATSAPP_TOKEN}",
                    "Content-Type": "application/json"
                },
                json=payload,
                timeout=20
            )

            if not respuesta.ok:
                logger.error(
                    "Error Meta %s: %s",
                    respuesta.status_code,
                    respuesta.text
                )
                exito = False

        except requests.RequestException:
            logger.exception("Error enviando mensaje.")
            exito = False

    return exito


# =========================================================
# AUTENTICACIÓN
# =========================================================

def procesar_autenticacion(numero: str, texto: str) -> Optional[str]:

    sesion = obtener_sesion(numero)

    if sesion["autenticado"]:
        return None

    if texto.strip().lower() in (
        "hola",
        "buenas",
        "inicio",
        "menú",
        "menu"
    ):
        return (
            "¡Hola! Soy el asistente virtual de la MGIE de la UPT.\n\n"
            "Para continuar, dime si eres:\n\n"
            "1. Aspirante\n"
            "2. Estudiante"
        )

    if texto.strip() in ("1", "2"):
        if texto.strip() == "1":
            sesion["rol"] = "aspirante"
            sesion["autenticado"] = True

            return (
                "¡Bienvenido/a! Has ingresado como aspirante "
                "de la MGIE.\n\n¿En qué puedo ayudarte?"
            )

        sesion["rol"] = "estudiante"
        sesion["pendiente_autenticacion"] = True

        return (
            "Para verificar tu acceso como estudiante, "
            "escribe tu matrícula o correo institucional."
        )

    if sesion.get("pendiente_autenticacion"):

        estudiante = core.validar_acceso_estudiante(texto)

        if estudiante:
            sesion["rol"] = "estudiante"
            sesion["autenticado"] = True
            sesion["pendiente_autenticacion"] = False

            nombre = estudiante.get("nombre", "")

            return (
                f"¡Acceso validado, {nombre}!\n\n"
                "Ya puedes consultar información académica."
            )

        return (
            "No pude validar tus datos. "
            "Verifica tu matrícula o correo institucional "
            "e inténtalo nuevamente."
        )

    return (
        "Para comenzar, escribe:\n"
        "1. Aspirante\n"
        "2. Estudiante"
    )


# =========================================================
# PROCESAMIENTO DE MENSAJES
# =========================================================

def procesar_mensaje(numero: str, texto: str):

    sesion = obtener_sesion(numero)

    texto = texto.strip()

    if not texto:
        return

    if texto.lower() in ("salir", "cerrar sesión", "cerrar sesion"):
        sesion.clear()
        sesion.update({
            "rol": "aspirante",
            "autenticado": False,
            "mensajes": deque(maxlen=12)
        })

        enviar_mensaje_whatsapp(
            numero,
            "Tu sesión se ha cerrado. "
            "Escribe hola para comenzar nuevamente."
        )
        return

    respuesta_auth = procesar_autenticacion(numero, texto)

    if respuesta_auth is not None:
        enviar_mensaje_whatsapp(numero, respuesta_auth)
        return

    if not sesion["autenticado"]:
        enviar_mensaje_whatsapp(
            numero,
            "Primero selecciona tu perfil. Escribe 1 para aspirante "
            "o 2 para estudiante."
        )
        return

    historial = sesion["mensajes"]

    historial.append({
        "role": "user",
        "content": texto
    })

    respuesta = core.responder(
        sesion["rol"],
        list(historial)
    )

    historial.append({
        "role": "model",
        "content": respuesta
    })

    enviar_mensaje_whatsapp(numero, respuesta)


# =========================================================
# WEBHOOK: VERIFICACIÓN
# =========================================================

@app.get("/webhook")
async def verificar_webhook(request: Request):

    parametros = request.query_params

    modo = parametros.get("hub.mode")
    token = parametros.get("hub.verify_token")
    challenge = parametros.get("hub.challenge")

    if modo == "subscribe" and token == VERIFY_TOKEN:
        return PlainTextResponse(challenge or "")

    raise HTTPException(
        status_code=403,
        detail="Verificación de webhook fallida."
    )


# =========================================================
# WEBHOOK: RECEPCIÓN
# =========================================================

@app.post("/webhook")
async def recibir_webhook(request: Request):

    cuerpo = await request.body()

    firma = request.headers.get("X-Hub-Signature-256")

    if not validar_firma_meta(cuerpo, firma):
        raise HTTPException(
            status_code=401,
            detail="Firma inválida."
        )

    try:
        datos = json.loads(cuerpo)
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=400,
            detail="JSON inválido."
        )

    try:
        entradas = datos.get("entry", [])

        for entrada in entradas:
            for cambio in entrada.get("changes", []):

                valor = cambio.get("value", {})

                mensajes = valor.get("messages", [])

                for mensaje in mensajes:

                    numero = mensaje.get("from")

                    if not numero:
                        continue

                    # Solo procesamos mensajes de texto.
                    if mensaje.get("type") != "text":
                        enviar_mensaje_whatsapp(
                            numero,
                            "Por ahora puedo atender mensajes de texto. "
                            "Escribe tu consulta."
                        )
                        continue

                    texto = (
                        mensaje.get("text", {}).get("body", "")
                    )

                    if texto:
                        procesar_mensaje(numero, texto)

    except Exception:
        logger.exception("Error procesando webhook.")

    # Meta espera HTTP 200 para confirmar recepción.
    return {"status": "ok"}


# =========================================================
# RUTA DE SALUD
# =========================================================

@app.get("/")
async def estado():

    contexto = core.obtener_estado_contexto()

    return {
        "servicio": "Asistente MGIE",
        "estado": "activo",
        "plataforma": "WhatsApp Cloud API de Meta",
        "contexto": contexto
    }


# =========================================================
# ACTUALIZACIÓN MANUAL DE DOCUMENTOS
# =========================================================

@app.post("/admin/actualizar-contexto")
async def actualizar_contexto(request: Request):

    # Protege esta ruta con una clave administrativa.
    clave = os.getenv("ADMIN_SECRET", "")

    if not clave:
        raise HTTPException(
            status_code=503,
            detail="No se configuró ADMIN_SECRET."
        )

    autorizacion = request.headers.get(
        "X-Admin-Secret",
        ""
    )

    if not hmac.compare_digest(autorizacion, clave):
        raise HTTPException(
            status_code=401,
            detail="No autorizado."
        )

    contexto = core.forzar_actualizacion_contexto()

    return {
        "actualizado": bool(contexto),
        "caracteres": len(contexto)
    }
