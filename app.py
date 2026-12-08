"""Interfaz Streamlit del asistente MGIE. Comparte lógica con WhatsApp mediante asistente_core."""
import os
import time
import logging
import streamlit as st
import asistente_core as core
from dotenv import load_dotenv
from pathlib import Path

load_dotenv(Path(__file__).resolve().parent / ".env", encoding="utf-8-sig")
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("mgie.streamlit")

st.set_page_config(page_title="Asistente MGIE", page_icon="🎓")
st.title("Asistente Virtual - Maestría en Gestión e Innovación Educativa (MGIE) 🎓")

ASPIRANTE = core.ASPIRANTE
ESTUDIANTE = core.ESTUDIANTE
MAX_PREGUNTAS_SESION = int(os.getenv("MAX_PREGUNTAS_SESION", "40"))
MAX_CARACTERES_PREGUNTA = core.MAX_CARACTERES_PREGUNTA
SESION_MINUTOS = float(os.getenv("SESION_MINUTOS", "5"))
FAQ_RETRASO_SEGUNDOS = float(os.getenv("FAQ_RETRASO_SEGUNDOS", "1"))

PREGUNTAS_FRECUENTES = {
    ASPIRANTE: [
        "¿Cuánto dura la maestría y en qué modalidad se imparte?",
        "¿Qué materias se llevan en cada cuatrimestre?",
        "¿Cómo es el proceso de admisión y cómo obtengo mi ficha para el examen?",
        "¿A quién va dirigida la maestría y cuál es el perfil de ingreso?",
        "¿En qué puedo trabajar al terminar la maestría?",
    ],
    ESTUDIANTE: [
        "¿Cuándo empieza y termina el cuatrimestre de septiembre a diciembre 2026?",
        "¿Cuándo son las inscripciones y reinscripciones de los próximos cuatrimestres?",
        "¿Qué días hay suspensión de labores y cuándo son las vacaciones?",
        "¿Cómo hago mi reinscripción en SIGAE?",
        "¿Qué materias me corresponden en cada cuatrimestre?",
    ],
}

def iniciar_sesion(rol, identificador=None):
    st.session_state.rol = rol
    st.session_state.identificador = identificador
    st.session_state.messages = [{"role": "assistant", "content": core.BIENVENIDA[rol]}]
    st.session_state.ultima_actividad = time.time()
    st.session_state.intentos = 0
    st.session_state.bloqueado_hasta = 0.0

def cerrar_sesion():
    for k in ("rol", "identificador", "messages", "ultima_actividad", "pregunta_pendiente"):
        st.session_state.pop(k, None)

def segundos_de_bloqueo():
    return max(int(st.session_state.get("bloqueado_hasta", 0) - time.time()), 0)

def registrar_intento_fallido():
    st.session_state.intentos = st.session_state.get("intentos", 0) + 1
    max_intentos = int(os.getenv("MAX_INTENTOS", "5"))
    segundos = int(os.getenv("SEGUNDOS_BLOQUEO", "60"))
    if st.session_state.intentos >= max_intentos:
        st.session_state.bloqueado_hasta = time.time() + segundos
        st.session_state.intentos = 0

if not core.GEMINI_API_KEY:
    st.error("El asistente no está disponible por un problema de configuración. Avisa a la coordinación.")
    st.stop()

if "rol" not in st.session_state:
    st.session_state.rol = None
    st.session_state.identificador = None

if st.session_state.rol is None:
    st.write("Consulta información oficial sobre la Maestría en Gestión e Innovación Educativa (MGIE).")
    st.subheader("¿Cómo quieres ingresar?")
    opcion = st.radio("Selecciona tu perfil:", ["Aspirante (quiero informes)", "Estudiante de la MGIE"], index=None)
    if opcion == "Aspirante (quiero informes)":
        if st.button("Continuar", type="primary"):
            iniciar_sesion(ASPIRANTE)
            st.rerun()
    elif opcion == "Estudiante de la MGIE":
        restante = segundos_de_bloqueo()
        if restante:
            st.error(f"Demasiados intentos fallidos. Espera {restante} segundos.")
        else:
            try:
                lista_ok = core.cargar_estudiantes_autorizados()
            except core.ListaNoDisponible:
                st.error("El acceso de estudiantes no está disponible. Inténtalo más tarde o contacta a coordinación.")
                st.stop()
            if lista_ok is None:
                st.warning("Modo de prueba activo: se valida únicamente el formato.")
            with st.form("form_estudiante"):
                dato = st.text_input("Matrícula o correo institucional")
                enviar = st.form_submit_button("Verificar", type="primary")
            if enviar:
                try:
                    ok, error, identificador = core.validar_acceso_estudiante(dato)
                except core.ListaNoDisponible:
                    ok, error, identificador = False, "No se pudo consultar el registro. Inténtalo más tarde.", None
                if ok:
                    iniciar_sesion(ESTUDIANTE, identificador)
                    st.rerun()
                else:
                    registrar_intento_fallido()
                    st.error(error)
    st.stop()

rol = st.session_state.rol
ahora = time.time()
if ahora - st.session_state.get("ultima_actividad", ahora) > SESION_MINUTOS * 60:
    cerrar_sesion()
    st.warning(f"Tu sesión se cerró por inactividad ({SESION_MINUTOS:g} minutos). Vuelve a ingresar.")
    st.rerun()
st.session_state.ultima_actividad = ahora

with st.sidebar:
    if rol == ESTUDIANTE:
        st.success(f"Estudiante verificado\n\n{st.session_state.identificador}")
    else:
        st.info("Perfil: Aspirante")
    st.caption(f"La sesión se cierra tras {SESION_MINUTOS:g} minutos sin actividad.")
    if st.button("Cambiar de perfil / Salir"):
        cerrar_sesion()
        st.rerun()

if "messages" not in st.session_state:
    st.session_state.messages = [{"role": "assistant", "content": core.BIENVENIDA[rol]}]

for message in st.session_state.messages:
    with st.chat_message(message["role"]):
        st.markdown(message["content"])

preguntas_hechas = sum(1 for m in st.session_state.messages if m["role"] == "user")
if preguntas_hechas >= MAX_PREGUNTAS_SESION:
    st.info("Llegaste al límite de preguntas de esta sesión. Usa «Cambiar de perfil / Salir» para iniciar otra.")
    st.stop()

def mostrar_preguntas_frecuentes():
    hechas = {m["content"] for m in st.session_state.messages if m["role"] == "user"}
    pendientes = [(i, q) for i, q in enumerate(PREGUNTAS_FRECUENTES[rol]) if q not in hechas]
    if pendientes:
        st.caption("Preguntas frecuentes (toca una para enviarla):" if not hechas else "Otras preguntas que te pueden servir:")
        for i, pregunta in pendientes:
            if st.button(pregunta, key=f"faq_{rol}_{i}", use_container_width=True):
                st.session_state.pregunta_pendiente = pregunta
                st.rerun()

pregunta_pendiente = st.session_state.pop("pregunta_pendiente", None)
entrada = st.chat_input("Escribe tu duda sobre la MGIE aquí...", max_chars=MAX_CARACTERES_PREGUNTA)
user_input = pregunta_pendiente or entrada
if not user_input:
    mostrar_preguntas_frecuentes()

if user_input:
    st.session_state.messages.append({"role": "user", "content": user_input})
    with st.chat_message("user"):
        st.markdown(user_input)
    with st.chat_message("assistant"):
        with st.spinner("Consultando información oficial..."):
            respuesta = core.responder(rol, st.session_state.messages)
        es_error = any(x in respuesta.lower() for x in (
            "no está disponible por un problema de configuración",
            "alta demanda",
            "ocurrió un problema al procesar",
            "intenta nuevamente",
        ))
        st.markdown(respuesta)
        st.session_state.messages.append({"role": "assistant", "content": respuesta, "error": es_error})
        if es_error:
            # El núcleo excluye los turnos fallidos al reconstruir historial.
            pass
        st.session_state.ultima_actividad = time.time()
    if FAQ_RETRASO_SEGUNDOS > 0:
        time.sleep(FAQ_RETRASO_SEGUNDOS)
    mostrar_preguntas_frecuentes()
