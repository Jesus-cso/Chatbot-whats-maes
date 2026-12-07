"""
Webhook de WhatsApp Cloud API (Meta).
"""

import os
import re
import hmac
import time
import hashlib
import logging
import threading

import httpx
from fastapi import FastAPI, Request, Response, BackgroundTasks, HTTPException

import asistente_core as core

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
log = logging.getLogger("whatsapp")

WHATSAPP_TOKEN = (os.getenv("WHATSAPP_TOKEN") or "").strip()
PHONE_NUMBER_ID = (os.getenv("PHONE_NUMBER_ID") or "").strip()
VERIFY_TOKEN = (os.getenv("VERIFY_TOKEN") or "").strip()
APP_SECRET = (os.getenv("APP_SECRET") or "").strip()

GRAPH_VERSION = os.getenv("GRAPH_VERSION", "v21.0")
SESION_MINUTOS = float(os.getenv("SESION_MINUTOS", "30"))

MAX_INTENTOS = 5
SEGUNDOS_BLOQUEO = 60
MAX_MENSAJE = 4000
MAX_DUPLICADOS = 10000
HORAS_LIMPIEZA_SESION = 24

app = FastAPI(title="Asistente MGIE - WhatsApp")

URL_ENVIO = (
    f"https://graph.facebook.com/{GRAPH_VERSION}/"
    f"{PHONE_NUMBER_ID}/messages"
)

SESIONES = {}
_VISTOS = {}
_LOCKS = {}  # un lock por usuario para no mezclar mensajes seguidos
_lock = threading.RLock()


# ---------------- CONFIGURACIÓN ----------------

def configuracion_valida():
    if not WHATSAPP_TOKEN:
        log.error("Falta WHATSAPP_TOKEN")
        return False

    if not PHONE_NUMBER_ID:
        log.error("Falta PHONE_NUMBER_ID")
        return False

    return True


# ---------------- ENVÍO DE MENSAJES ----------------

def _post(payload):
    if not configuracion_valida():
        return False

    try:
        response = httpx.post(
            URL_ENVIO,
            headers={
                "Authorization": f"Bearer {WHATSAPP_TOKEN}",
                "Content-Type": "application/json"
            },
            json={
                "messaging_product": "whatsapp",
                **payload
            },
            timeout=20
        )

        if response.status_code >= 400:
            log.error(
                "Meta rechazó el mensaje: HTTP %s - %s",
                response.status_code,
                response.text[:500]
            )
            return False

        return True

    except httpx.TimeoutException:
        log.error("Tiempo de espera agotado enviando mensaje")
    except httpx.RequestError:
        log.exception("Error de conexión con WhatsApp")

    return False


def _a_formato_whatsapp(texto):
    texto = re.sub(r"\*\*(.+?)\*\*", r"*\1*", texto)
    texto = re.sub(r"^#{1,6}\s*", "", texto, flags=re.MULTILINE)
    return texto


def enviar_texto(to, texto):
    texto = _a_formato_whatsapp(str(texto or ""))

    if not texto.strip():
        return False

    correcto = True

    while texto:
        trozo = texto[:MAX_MENSAJE]
        texto = texto[MAX_MENSAJE:]

        if not _post({
            "to": to,
            "type": "text",
            "text": {
                "body": trozo,
                "preview_url": False
            }
        }):
            correcto = False
            break

    return correcto


def enviar_menu(to, encabezado=None):
    cuerpo = (
        (encabezado + "\n\n" if encabezado else "")
        + "Asistente Virtual de la Maestría en Gestión e Innovación Educativa (MGIE) 🎓\n"
        + "¿Cómo quieres ingresar?\n\n"
        + "También puedes escribir tu duda directamente."
    )

    return _post({
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": cuerpo},
            "action": {
                "buttons": [
                    {
                        "type": "reply",
                        "reply": {
                            "id": "rol_aspirante",
                            "title": "Aspirante"
                        }
                    },
                    {
                        "type": "reply",
                        "reply": {
                            "id": "rol_estudiante",
                            "title": "Estudiante"
                        }
                    }
                ]
            }
        }
    })


def texto_faq(rol):
    preguntas = core.PREGUNTAS_FRECUENTES[rol]

    lineas = [
        f"{i}. {pregunta}"
        for i, pregunta in enumerate(preguntas, 1)
    ]

    return (
        "Preguntas frecuentes:\n\n"
        + "\n".join(lineas)
        + "\n\nEscribe *menú* para cambiar de perfil."
    )


# ---------------- SESIONES ----------------

def _nueva_sesion():
    return {
        "estado": "menu",
        "rol": None,
        "id": None,
        "messages": [],
        "ultima": time.time(),
        "intentos": 0,
        "bloqueado_hasta": 0
    }


def _obtener_sesion(numero):
    with _lock:
        if numero not in SESIONES:
            SESIONES[numero] = _nueva_sesion()

        return SESIONES[numero]


def _reiniciar(s):
    intentos = s["intentos"]
    bloqueado = s["bloqueado_hasta"]

    s.update(_nueva_sesion())

    s["intentos"] = intentos
    s["bloqueado_hasta"] = bloqueado


def _lock_usuario(numero):
    with _lock:
        return _LOCKS.setdefault(numero, threading.Lock())


def _limpiar_sesiones():
    """Elimina sesiones inactivas para que la memoria no crezca sin fin."""
    ahora = time.time()
    limite = ahora - HORAS_LIMPIEZA_SESION * 3600

    with _lock:
        viejos = [
            n for n, s in SESIONES.items()
            if s["ultima"] < limite and s["bloqueado_hasta"] < ahora
        ]

        for n in viejos:
            SESIONES.pop(n, None)
            _LOCKS.pop(n, None)


def _iniciar_aspirante(s):
    with _lock:
        s.update({
            "estado": "chat",
            "rol": core.ASPIRANTE,
            "id": None,
            "messages": []
        })


def _parece_identificacion(texto):
    return bool(
        core.MATRICULA_REGEX.fullmatch(texto.upper())
        or core.REGEX_CORREO.fullmatch(texto)
    )


# ---------------- SEGURIDAD DE ACCESO ----------------

def _sigue_bloqueado(numero, s):
    restante = int(s["bloqueado_hasta"] - time.time())

    if restante > 0:
        enviar_texto(
            numero,
            f"Demasiados intentos fallidos. "
            f"Espera {restante} segundos."
        )
        return True

    return False


def _pedir_identificacion(numero, s):
    if _sigue_bloqueado(numero, s):
        return

    with _lock:
        s["estado"] = "esperando_id"

    enviar_texto(
        numero,
        "Escribe tu *matrícula* o tu *correo institucional* "
        "para verificar que eres estudiante.\n\n"
        "Escribe *menú* para volver."
    )


def _verificar_estudiante(numero, s, dato):
    if _sigue_bloqueado(numero, s):
        return

    try:
        ok, error, ident = core.validar_acceso_estudiante(dato)

    except core.ListaNoDisponible:
        enviar_texto(
            numero,
            "El acceso de estudiantes no está disponible. "
            "Inténtalo más tarde o contacta a coordinación."
        )
        return

    if ok:
        with _lock:
            s.update({
                "estado": "chat",
                "rol": core.ESTUDIANTE,
                "id": ident,
                "messages": [],
                "intentos": 0
            })

        enviar_texto(
            numero,
            "✅ Verificación exitosa.\n"
            + core.BIENVENIDA[core.ESTUDIANTE]
        )

        enviar_texto(numero, texto_faq(core.ESTUDIANTE))

    else:
        with _lock:
            s["intentos"] += 1

            if s["intentos"] >= MAX_INTENTOS:
                s["bloqueado_hasta"] = (
                    time.time() + SEGUNDOS_BLOQUEO
                )
                s["intentos"] = 0

        enviar_texto(numero, error)


# ---------------- PROCESAMIENTO ----------------

SALUDOS = (
    "menu", "menú", "salir", "inicio", "hola",
    "buenas", "buenos días", "buenos dias",
    "buenas tardes", "buenas noches"
)

AVISO_ASPIRANTE = (
    "ℹ️ Te atiendo como *aspirante*. "
    "Si eres estudiante, envía tu *matrícula* "
    "o tu *correo institucional* cuando quieras."
)


def procesar(numero, texto, boton_id):
    s = _obtener_sesion(numero)

    with _lock:
        expiro = (
            s["estado"] == "chat"
            and time.time() - s["ultima"] > SESION_MINUTOS * 60
        )

        if expiro:
            _reiniciar(s)

        s["ultima"] = time.time()

    if expiro:
        enviar_menu(
            numero,
            f"Tu sesión se cerró por inactividad "
            f"({SESION_MINUTOS:g} minutos)."
        )
        return

    t = (texto or "").strip()
    comando = t.lower().strip("¡!¿?.,; ")

    # Selección de perfil
    if boton_id == "rol_aspirante" or comando == "aspirante":
        _iniciar_aspirante(s)

        enviar_texto(
            numero,
            core.BIENVENIDA[core.ASPIRANTE]
            + "\n\n" + AVISO_ASPIRANTE
        )

        enviar_texto(numero, texto_faq(core.ASPIRANTE))
        return

    if boton_id == "rol_estudiante" or comando == "estudiante":
        _pedir_identificacion(numero, s)
        return

    # Menú global
    if comando in SALUDOS + ("cancelar",):
        with _lock:
            _reiniciar(s)

        enviar_menu(numero)
        return

    # Identificación
    if s["estado"] == "esperando_id":
        _verificar_estudiante(numero, s, t)
        return

    if s["rol"] != core.ESTUDIANTE and _parece_identificacion(t):
        _verificar_estudiante(numero, s, t)
        return

    primera_directa = False

    if s["estado"] == "menu":
        if not t:
            enviar_menu(numero)
            return

        _iniciar_aspirante(s)
        primera_directa = True

    if not t:
        enviar_texto(
            numero,
            "Por ahora solo puedo leer mensajes de texto. "
            "Escribe tu duda sobre la Maestría en Gestión e Innovación Educativa (MGIE)."
        )
        return

    rol = s["rol"]

    if t.isdigit() and 1 <= int(t) <= len(
        core.PREGUNTAS_FRECUENTES[rol]
    ):
        t = core.PREGUNTAS_FRECUENTES[rol][int(t) - 1]

    t = t[:core.MAX_CARACTERES_PREGUNTA]

    with _lock:
        preguntas = sum(
            1 for m in s["messages"]
            if m["role"] == "user"
        )

        if preguntas >= core.MAX_PREGUNTAS_SESION:
            enviar_texto(
                numero,
                "Llegaste al límite de preguntas de esta sesión. "
                "Escribe *menú* para iniciar otra."
            )
            return

        s["messages"].append({
            "role": "user",
            "content": t
        })

        historial = list(s["messages"])

    respuesta, ok = core.responder(rol, historial)

    with _lock:
        s["messages"].append({
            "role": "assistant",
            "content": respuesta,
            "error": not ok
        })

        s["ultima"] = time.time()

    enviar_texto(numero, respuesta)

    if primera_directa:
        enviar_texto(numero, AVISO_ASPIRANTE)


# ---------------- WEBHOOK ----------------

@app.get("/")
@app.head("/")
def raiz():
    return {"status": "ok", "servicio": "asistente-maestria-whatsapp"}


@app.get("/webhook")
async def verificar(request: Request):
    q = request.query_params

    if (
        q.get("hub.mode") == "subscribe"
        and VERIFY_TOKEN
        and hmac.compare_digest(
            q.get("hub.verify_token", ""),
            VERIFY_TOKEN
        )
    ):
        return Response(
            content=q.get("hub.challenge", ""),
            media_type="text/plain"
        )

    raise HTTPException(
        status_code=403,
        detail="Token de verificación inválido"
    )


def _firma_valida(cuerpo, cabecera):
    if not APP_SECRET:
        log.error("APP_SECRET no configurado")
        return False

    esperado = "sha256=" + hmac.new(
        APP_SECRET.encode(),
        cuerpo,
        hashlib.sha256
    ).hexdigest()

    return hmac.compare_digest(esperado, cabecera or "")


def _registrar_mensaje(message_id):
    if not message_id:
        return False

    ahora = time.time()

    with _lock:
        expirados = [
            k for k, v in _VISTOS.items()
            if ahora - v > 3600
        ]

        for k in expirados:
            _VISTOS.pop(k, None)

        if message_id in _VISTOS:
            return False

        if len(_VISTOS) >= MAX_DUPLICADOS:
            antiguo = min(_VISTOS, key=_VISTOS.get)
            _VISTOS.pop(antiguo, None)

        _VISTOS[message_id] = ahora

    return True


def _tarea(numero, texto, boton_id):
    try:
        # Un mensaje a la vez por usuario, en orden
        with _lock_usuario(numero):
            procesar(numero, texto, boton_id)

    except Exception:
        log.exception("Error procesando mensaje")

        try:
            enviar_texto(
                numero,
                "Ocurrió un error inesperado. "
                "Intenta de nuevo en un momento."
            )
        except Exception:
            log.exception("No se pudo enviar el mensaje de error")


@app.post("/webhook")
async def recibir(request: Request, tareas: BackgroundTasks):
    cuerpo = await request.body()

    if not _firma_valida(
        cuerpo,
        request.headers.get("X-Hub-Signature-256", "")
    ):
        raise HTTPException(
            status_code=403,
            detail="Firma inválida"
        )

    _limpiar_sesiones()

    try:
        datos = await request.json()
    except Exception:
        raise HTTPException(
            status_code=400,
            detail="JSON inválido"
        )

    if datos.get("object") != "whatsapp_business_account":
        return {"status": "ignored"}

    for entrada in datos.get("entry", []):
        for cambio in entrada.get("changes", []):
            valor = cambio.get("value", {})

            for st in valor.get("statuses", []):
                if st.get("status") == "failed":
                    log.error(
                        "Mensaje no entregado: %s",
                        st.get("errors")
                    )

            for msg in valor.get("messages", []):
                message_id = msg.get("id")

                if not _registrar_mensaje(message_id):
                    continue

                numero = msg.get("from", "")
                tipo = msg.get("type")

                texto = ""
                boton_id = None

                if tipo == "text":
                    texto = msg.get("text", {}).get("body", "")

                elif tipo == "interactive":
                    inter = msg.get("interactive", {})

                    boton = (
                        inter.get("button_reply")
                        or inter.get("list_reply")
                        or {}
                    )

                    boton_id = boton.get("id")

                if numero:
                    tareas.add_task(
                        _tarea,
                        numero,
                        texto,
                        boton_id
                    )

    return {"status": "ok"}