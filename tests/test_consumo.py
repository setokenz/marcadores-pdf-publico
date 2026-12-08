"""Páginas de la suscripción: cliente del servidor, reserva y liquidación alrededor de cada
expediente y lectura por el servicio (sin red: servidor y servicio simulados)."""
import io
import json
import logging
import threading
import urllib.error

import pymupdf as fitz
import pytest

from marcadores import config, consumo, ocr_mistral, pasarela
from marcadores.entrada import recoger
from marcadores.proceso import Cancelado, crear_analizador, procesar, procesar_varios
from test_proceso import MistralCompleto

CLAVE = "SUM-" + "0123456789abcdef" * 2
TEMPORAL = "sk-clave-temporal-de-prueba"
SERVICIO = "https://servicio.ejemplo.test"


# --- cliente del servidor de licencias ---------------------------------------
class Respuesta(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Servidor:
    """Imita las rutas de páginas: anota lo recibido y responde lo que se le diga."""

    def __init__(self, respuestas):
        self.respuestas = list(respuestas)  # dict (200) o (código, dict) o una excepción
        self.recibido = []

    def __call__(self, peticion, timeout):
        self.recibido.append({"ruta": peticion.full_url, "metodo": peticion.get_method(),
                              "auth": peticion.headers["Authorization"],
                              "cuerpo": json.loads(peticion.data) if peticion.data else None})
        r = self.respuestas.pop(0)
        if isinstance(r, Exception):
            raise r
        if isinstance(r, tuple):
            raise urllib.error.HTTPError(peticion.full_url, r[0], "x", {}, io.BytesIO(json.dumps(r[1]).encode()))
        return Respuesta(json.dumps(r).encode())


def test_saldo_reserva_y_liquidacion():
    servidor = Servidor([
        {"disponibles": 2490, "incluidas": 1150, "recargadas": 1340, "cupo_mensual": 1500,
         "plan": "estandar", "caduca_cupo": "2026-12-12", "reservadas": 0},
        {"reserva": "res-1", "clave": TEMPORAL, "url": SERVICIO, "disponibles": 2230},
        {"reserva": "res-1", "estado": "liquidada", "paginas_reservadas": 260, "paginas_usadas": 258,
         "devueltas": 2, "disponibles": 2232}])
    datos = consumo.saldo(CLAVE, abrir=servidor)
    assert consumo.texto_saldo(datos) == ("Plan Estándar · 2.490 páginas disponibles (1.150 de este mes y "
                                          "1.340 recargadas) · se renuevan el 12-12-2026")
    contador = consumo.ContadorPaginas(CLAVE, "huella-1", abrir=servidor)
    desglose = {"paginas_archivo": 312, "ya_leidas": 40, "en_blanco": 12, "sin_ia": 0}
    reserva = contador.reservar(260, etiqueta="Tomo I " + "x" * 200, desglose=desglose)
    assert (reserva.id, reserva.clave, reserva.url, contador.disponibles) == ("res-1", TEMPORAL, SERVICIO, 2230)
    assert TEMPORAL not in repr(reserva)
    r = contador.liquidar(reserva, 258, 2)
    assert r["devueltas"] == 2 and contador.disponibles == 2232 and contador.descontadas == 258
    assert contador.resumen() == ("Descontadas 258 páginas (2 no se pudieron leer y no se cobran). "
                                  "Le quedan 2.232.")
    saldo, reservar, liquidar = servidor.recibido
    assert saldo["ruta"].endswith("/v1/paginas/saldo") and saldo["metodo"] == "GET" and saldo["cuerpo"] is None
    assert all(p["auth"] == f"Bearer {CLAVE}" for p in servidor.recibido)
    assert reservar["ruta"].endswith("/v1/paginas/reservar")
    assert reservar["cuerpo"] == {"paginas": 260, "huella": "huella-1", "desglose": desglose,
                                  "etiqueta": ("Tomo I " + "x" * 200)[:120]}
    assert liquidar["ruta"].endswith("/v1/paginas/liquidar")
    assert liquidar["cuerpo"] == {"reserva": "res-1", "paginas_usadas": 258, "no_leidas": 2}


def test_sin_paginas_suficientes():
    servidor = Servidor([(402, {"error": "paginas_insuficientes", "disponibles": 120, "necesarias": 260})])
    with pytest.raises(consumo.SinPaginas) as e:
        consumo.reservar(CLAVE, "h", 260, "Tomo I", abrir=servidor)
    assert (e.value.disponibles, e.value.necesarias) == (120, 260)
    assert str(e.value) == ("Este expediente necesita 260 páginas y le quedan 120. Recargue o amplíe su "
                            "plan en el portal de su cuenta.")
    assert isinstance(e.value, consumo.ErrorConsumo)


@pytest.mark.parametrize("respuesta, texto", [
    ((403, {"error": "licencia_no_activa"}), "licencia no está activa"),
    ((403, {"error": "puesto_no_activado"}), "equipo no está activado"),
    ((401, {"error": "no_autorizado"}), "no reconoce la clave"),
    ((502, {"error": "pasarela_no_disponible"}), "no está disponible en este momento"),
    ((429, {}), "Espere un minuto"),
    ((400, {"error": f"clave {CLAVE} mal"}), r"error \(400\)"),
    (urllib.error.URLError(f"sin red hacia {CLAVE}"), "No se ha podido conectar"),
    (TimeoutError(), "No se ha podido conectar"),
])
def test_errores_con_texto_claro_y_sin_claves(respuesta, texto, caplog):
    caplog.set_level(logging.DEBUG, logger="marcadores")
    with pytest.raises(consumo.ErrorConsumo, match=texto) as e:
        consumo.reservar(CLAVE, "h", 10, abrir=Servidor([respuesta]))
    assert not isinstance(e.value, consumo.SinPaginas)
    for visible in (str(e.value), e.value.detalle, repr(e.value), caplog.text):
        assert CLAVE not in visible and "SUM-" not in visible
    assert e.value.__cause__ is None  # la petición (con la clave en su cabecera) no viaja en el error


def test_respuestas_raras_y_falta_de_clave():
    with pytest.raises(consumo.ErrorConsumo, match="no ha dado acceso"):
        consumo.reservar(CLAVE, "h", 10, abrir=Servidor([{"reserva": "r", "disponibles": 5}]))
    with pytest.raises(consumo.ErrorConsumo, match="no se entiende"):
        consumo.saldo(CLAVE, abrir=lambda p, timeout: Respuesta(b"<html>"))
    with pytest.raises(consumo.ErrorConsumo, match="Falta la clave"):
        consumo.saldo("", abrir=Servidor([]))


def test_liquidar_se_repite_una_vez_si_no_llega(caplog):
    caplog.set_level(logging.DEBUG, logger="marcadores")
    pausas = []
    servidor = Servidor([(502, {"error": "pasarela_no_disponible"}), {"paginas_usadas": 5, "disponibles": 95}])
    contador = consumo.ContadorPaginas(CLAVE, "h", abrir=servidor, dormir=pausas.append)
    reserva = consumo.Reserva("res-2", TEMPORAL, SERVICIO, 100, 5)
    assert contador.liquidar(reserva, 5)["disponibles"] == 95 and pausas == [consumo.PAUSA_LIQUIDAR]
    # si tampoco llega a la segunda, se avisa a quien llama y queda anotado como pendiente
    contador = consumo.ContadorPaginas(CLAVE, "h", abrir=Servidor([TimeoutError(), TimeoutError()]),
                                       dormir=pausas.append)
    with pytest.raises(consumo.ErrorConsumo):
        contador.liquidar(reserva, 5)
    assert contador.sin_liquidar == 1 and "48 horas" in contador.resumen()
    assert CLAVE not in caplog.text and TEMPORAL not in caplog.text


def test_frases_para_el_usuario():
    assert consumo.frase_reserva(312, 40, 12, 260) == ("312 páginas: 40 ya leídas y 12 en blanco no se "
                                                       "descuentan. Se reservan 260 páginas.")
    assert consumo.frase_reserva(1, 0, 0, 1) == "1 página. Se reserva 1 página."
    assert consumo.frase_reserva(8, 8, 0, 0) == "8 páginas: 8 ya leídas no se descuentan. No se descuenta ninguna página."
    assert consumo.frase_descuento(258, 2, 892) == ("Descontadas 258 páginas (2 no se pudieron leer y no "
                                                    "se cobran). Le quedan 892.")
    assert consumo.frase_descuento(1, 0, None) == "Descontada 1 página."
    assert consumo.texto_saldo({"disponibles": 120, "plan": None}, ultimo_dato=True) == (
        "120 páginas disponibles (último dato)")
    assert consumo.texto_saldo(None) == "" and consumo.saldo_del_testigo("") is None


# --- reserva y liquidación alrededor de cada expediente -----------------------
class ContadorFalso:
    def __init__(self, saldo=1000, al_reservar=None, al_liquidar=None):
        self.saldo, self.al_reservar, self.al_liquidar = saldo, al_reservar, al_liquidar
        self.reservas, self.liquidaciones = [], []
        self.disponibles = saldo

    def reservar(self, paginas, etiqueta="", desglose=None):
        self.reservas.append({"paginas": paginas, "etiqueta": etiqueta, "desglose": desglose})
        if self.al_reservar:
            self.al_reservar(paginas)
        return consumo.Reserva(f"res-{len(self.reservas)}", TEMPORAL, SERVICIO, self.saldo - paginas, paginas)

    def liquidar(self, reserva, usadas, no_leidas=0):
        self.liquidaciones.append((reserva.id, usadas, no_leidas))
        if self.al_liquidar:
            self.al_liquidar()
        self.saldo -= usadas
        self.disponibles = self.saldo
        return {"reserva": reserva.id, "paginas_usadas": usadas, "disponibles": self.saldo}


class Servicio(MistralCompleto):
    """El servicio de la suscripción: como Mistral, pero anota a qué dirección y con qué clave se llama."""

    def __init__(self, **k):
        super().__init__(**k)
        self.llamadas = []

    def __call__(self, url, clave, cuerpo, tiempo=300):
        self.llamadas.append((url, clave))
        return super().__call__(url, clave, cuerpo, tiempo)


def _expediente(tmp_path, nombre="tomo.pdf", escaneadas=8, blancas=(2, 9)):
    """Escaneo de `escaneadas` páginas con trazo, más hojas en blanco en las posiciones dadas."""
    pdf = fitz.open()
    for n in range(escaneadas + len(blancas)):
        pagina = pdf.new_page()
        if n not in blancas:
            for k in range(12):
                pagina.draw_rect(fitz.Rect(70, 90 + 22 * k, 520, 98 + 22 * k), color=None, fill=(0.1, 0.1, 0.1))
    pdf.save(tmp_path / nombre)
    return recoger([tmp_path / nombre])[0]


def _analizador(monkeypatch, servicio):
    monkeypatch.setattr(ocr_mistral, "_enviar", servicio)
    return pasarela.AnalizadorPasarela(paginas_por_lote=4, paralelo=1)


def _paginas_enviadas_al_ocr(servicio):
    import base64

    total = 0
    for cuerpo in servicio.pedidas:
        with fitz.open(stream=base64.b64decode(cuerpo["document"]["document_url"].split(",", 1)[1]),
                       filetype="pdf") as trozo:
            total += trozo.page_count
    return total


def test_se_reservan_solo_las_paginas_que_se_van_a_leer(tmp_path, monkeypatch):
    exp = _expediente(tmp_path)
    servicio, contador, avisos = Servicio(), ContadorFalso(), []
    analizador = _analizador(monkeypatch, servicio)
    docs = procesar(exp, tmp_path / "s", analizador, contador=contador, aviso=lambda m, f: avisos.append(m))
    assert docs and (tmp_path / "s" / "tomo - marcadores.pdf").exists()
    # 10 páginas, 2 en blanco: se reservan 8, con el nombre del expediente y el desglose
    assert contador.reservas == [{"paginas": 8, "etiqueta": "tomo", "desglose": {
        "paginas_archivo": 10, "ya_leidas": 0, "en_blanco": 2, "sin_ia": 0}}]
    assert contador.liquidaciones == [("res-1", 8, 0)]
    assert "10 páginas: 2 en blanco no se descuentan. Se reservan 8 páginas." in avisos
    assert "Descontadas 8 páginas. Le quedan 992." in avisos
    # todo va al servicio con la clave temporal; nada a los proveedores directos
    assert {u for u, _ in servicio.llamadas} == {SERVICIO + "/v1/ocr", SERVICIO + "/v1/chat/completions"}
    assert {c for _, c in servicio.llamadas} == {TEMPORAL}
    assert servicio.chats[0]["model"] == "claude-haiku-5-5" and servicio.pedidas[0]["model"] == "mistral-ocr-latest"
    # las hojas en blanco no consumen IA: ni lectura ni clasificación
    assert _paginas_enviadas_al_ocr(servicio) == 8
    enviado = "\n".join(c["messages"][1]["content"] for c in servicio.chats)
    assert enviado.count("PÁGINA ") == 8 and "PÁGINA 3 ·" not in enviado and "PÁGINA 10 ·" not in enviado
    # al terminar no queda ninguna clave puesta: sin otra reserva no se puede consultar
    assert analizador.clave == "" and analizador.ocr_pasarela.clave == ""

    # segunda pasada: todo leído, no se reserva nada ni se llama al servicio
    llamadas = len(servicio.llamadas)
    avisos.clear()
    procesar(exp, tmp_path / "s", analizador, contador=contador, aviso=lambda m, f: avisos.append(m))
    assert len(contador.reservas) == 1 and len(contador.liquidaciones) == 1 and len(servicio.llamadas) == llamadas
    assert "10 páginas: 10 ya leídas no se descuentan. No se descuenta ninguna página." in avisos


def test_las_paginas_que_no_se_pueden_leer_no_se_cobran(tmp_path, monkeypatch):
    def corta_la_5(cuerpo):  # la página 5 nunca da resultado
        if "PÁGINA 5 ·" in cuerpo["messages"][1]["content"]:
            return {"choices": [{"finish_reason": "length", "message": {"content": "{\"pag"}}]}

    exp = _expediente(tmp_path, blancas=())
    contador, avisos = ContadorFalso(), []
    procesar(exp, tmp_path / "s", _analizador(monkeypatch, Servicio(fallo_chat=corta_la_5)), contador=contador,
             aviso=lambda m, f: avisos.append(m))
    assert contador.reservas[0]["paginas"] == 8 and contador.liquidaciones == [("res-1", 7, 1)]
    assert "Descontadas 7 páginas (1 no se pudo leer y no se cobra). Le quedan 993." in avisos
    # al repetir, solo se reserva la que falló
    procesar(exp, tmp_path / "s", _analizador(monkeypatch, Servicio()), contador=contador)
    assert contador.reservas[1]["paginas"] == 1
    assert contador.reservas[1]["desglose"] == {"paginas_archivo": 8, "ya_leidas": 7, "en_blanco": 0, "sin_ia": 0}


def test_las_escaneadas_que_el_ocr_no_devuelve_no_se_cobran(tmp_path, monkeypatch):
    from marcadores.ocr_mistral import ErrorMistral

    def ocr_caido(cuerpo):
        if "document" in cuerpo:
            raise ErrorMistral(400, "HTTP 400: documento no admitido")

    exp = _expediente(tmp_path, escaneadas=3, blancas=())
    contador = ContadorFalso()
    procesar(exp, tmp_path / "s", _analizador(monkeypatch, Servicio(fallo=ocr_caido)), contador=contador)
    assert contador.liquidaciones == [("res-1", 0, 3)]


def test_se_liquida_tambien_si_falla_o_se_cancela(tmp_path, monkeypatch):
    from marcadores import salidas

    exp = _expediente(tmp_path, blancas=())
    contador = ContadorFalso()

    def falla(*a, **k):
        raise ValueError("fallo simulado al escribir")

    original = salidas.escribir_excel
    monkeypatch.setattr(salidas, "escribir_excel", falla)
    with pytest.raises(ValueError, match="fallo simulado"):
        procesar(exp, tmp_path / "s", _analizador(monkeypatch, Servicio()), contador=contador)
    assert contador.liquidaciones == [("res-1", 8, 0)]  # leídas y cobradas; al repetir no se pagan otra vez
    monkeypatch.setattr(salidas, "escribir_excel", original)

    # cancelación a mitad: se liquida lo que se llegó a leer (el primer lote de 4)
    exp2 = _expediente(tmp_path, nombre="otro.pdf", blancas=())
    cancelar = threading.Event()
    servicio = Servicio(fallo_chat=lambda cuerpo: cancelar.set())
    with pytest.raises(Cancelado):
        procesar(exp2, tmp_path / "s2", _analizador(monkeypatch, servicio), contador=contador, cancelar=cancelar)
    assert contador.liquidaciones[-1] == ("res-2", 4, 0)


def test_un_fallo_al_liquidar_no_pierde_el_resultado(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="marcadores")

    def sin_red():
        raise consumo.ErrorConsumo("No se ha podido conectar con el servidor de licencias.")

    exp = _expediente(tmp_path)
    avisos = []
    docs = procesar(exp, tmp_path / "s", _analizador(monkeypatch, Servicio()),
                    contador=ContadorFalso(al_liquidar=sin_red), aviso=lambda m, f: avisos.append(m))
    assert docs and (tmp_path / "s" / "tomo - marcadores.pdf").exists()
    assert any("Se ajustará solo en su cuenta" in a for a in avisos)
    assert "no se pudo liquidar la reserva res-1" in caplog.text and TEMPORAL not in caplog.text

    # y si el proceso ya había fallado, el error que llega es el del proceso, no el de liquidar
    from marcadores import salidas

    monkeypatch.setattr(salidas, "escribir_pdf", lambda *a, **k: (_ for _ in ()).throw(ValueError("error original")))
    exp2 = _expediente(tmp_path, nombre="otro.pdf")
    with pytest.raises(ValueError, match="error original"):
        procesar(exp2, tmp_path / "s2", _analizador(monkeypatch, Servicio()),
                 contador=ContadorFalso(al_liquidar=sin_red))


def test_sin_paginas_detiene_el_lote_sin_llamar_a_nadie(tmp_path, monkeypatch):
    def agotado(paginas):
        raise consumo.SinPaginas(5, paginas)

    expedientes = [_expediente(tmp_path, "a.pdf"), _expediente(tmp_path, "b.pdf")]
    servicio, contador = Servicio(), ContadorFalso(al_reservar=agotado)
    with pytest.raises(consumo.SinPaginas, match="necesita 8 páginas y le quedan 5"):
        procesar_varios(expedientes, lambda e: tmp_path / "s" / e.nombre, _analizador(monkeypatch, servicio),
                        contador=contador)
    assert len(contador.reservas) == 1 and contador.liquidaciones == []  # el segundo ni se intenta
    assert servicio.llamadas == []


def test_varios_expedientes_cada_uno_con_su_reserva(tmp_path, monkeypatch):
    expedientes = [_expediente(tmp_path, "a.pdf"), _expediente(tmp_path, "b.pdf", escaneadas=3, blancas=())]
    contador = ContadorFalso()
    fallidos = procesar_varios(expedientes, lambda e: tmp_path / "s" / e.nombre,
                               _analizador(monkeypatch, Servicio()), contador=contador)
    assert not fallidos
    assert [(r["etiqueta"], r["paginas"]) for r in contador.reservas] == [("a", 8), ("b", 3)]
    assert contador.liquidaciones == [("res-1", 8, 0), ("res-2", 3, 0)]


def test_con_claves_propias_o_sin_ia_no_se_toca_el_contador(tmp_path, monkeypatch):
    from marcadores.clasificador_local import AnalizadorBasico
    from marcadores.clasificador_mistral import AnalizadorMistral
    from test_proceso import crear_pdf

    exp = _expediente(tmp_path)
    monkeypatch.setattr(ocr_mistral, "_enviar", MistralCompleto())
    propio = AnalizadorMistral("clave-de-prueba", paginas_por_lote=4, paralelo=1)
    propio.ocr_externo = ocr_mistral.OCRMistral("clave-de-prueba")
    contador = ContadorFalso()
    procesar(exp, tmp_path / "s", propio, contador=contador)
    crear_pdf(tmp_path / "texto.pdf")
    procesar(recoger([tmp_path / "texto.pdf"])[0], tmp_path / "b", AnalizadorBasico(), contador=contador)
    assert contador.reservas == [] and contador.liquidaciones == []


def test_sin_reserva_el_servicio_no_se_llama(tmp_path, monkeypatch):
    exp = _expediente(tmp_path)
    servicio = Servicio()
    with pytest.raises(consumo.ErrorConsumo, match="no hay ninguna reserva de páginas abierta"):
        procesar(exp, tmp_path / "s", _analizador(monkeypatch, servicio))  # sin contador
    assert servicio.llamadas == []


def test_errores_del_servicio_con_texto_claro(monkeypatch):
    from marcadores.ocr_gemini import Lote
    from marcadores.ocr_mistral import ConfiguracionMistral, ErrorMistral

    def responde(codigo, texto):
        def enviar(url, clave, cuerpo, tiempo=300):
            raise ErrorMistral(codigo, f"HTTP {codigo}: {texto}")
        return enviar

    analizador = pasarela.AnalizadorPasarela(paralelo=1)
    analizador.usar_pasarela(SERVICIO + "/v1/", TEMPORAL)  # con o sin «/v1», la dirección es la misma
    assert analizador.url == SERVICIO + "/v1/chat/completions"
    assert analizador.ocr_pasarela.url == SERVICIO + "/v1/ocr"
    partes = Lote()
    partes.append("PÁGINA 1 · TEXTO YA RECONOCIDO (no transcribir):\nAUTO")
    monkeypatch.setattr(ocr_mistral, "_enviar", responde(401, "token no válido"))
    with pytest.raises(ConfiguracionMistral, match="servicio de Táctica Legal ha rechazado") as e:
        analizador._consultar(partes, [0])
    assert e.value.code == 401  # detiene el lote, como una clave rechazada
    with pytest.raises(ConfiguracionMistral, match="servicio de Táctica Legal ha rechazado"):
        analizador.ocr_pasarela._pedir(b"%PDF", "1")
    monkeypatch.setattr(ocr_mistral, "_enviar", responde(400, "Budget has been exceeded"))
    with pytest.raises(consumo.ErrorConsumo, match="tope de uso"):
        analizador._consultar(partes, [0])
    with pytest.raises(consumo.ErrorConsumo, match="tope de uso"):
        analizador.ocr_pasarela._pedir(b"%PDF", "1")


def test_la_clave_no_llega_al_error_aunque_el_servidor_la_repita(monkeypatch):
    def abrir(peticion, timeout):
        raise urllib.error.HTTPError(peticion.full_url, 401, "x", {},
                                     io.BytesIO(f"clave no válida: {TEMPORAL}".encode()))

    monkeypatch.setattr(ocr_mistral.urllib.request, "urlopen", abrir)
    with pytest.raises(ocr_mistral.ErrorMistral) as e:
        ocr_mistral._http("POST", SERVICIO + "/v1/ocr", TEMPORAL, {})
    assert TEMPORAL not in str(e.value) and "clave no válida" in str(e.value)


# --- configuración -------------------------------------------------------------
def test_crear_analizador_con_la_ia_de_la_suscripcion():
    from marcadores.clasificador_claude import AnalizadorClaude
    from marcadores.ocr_local import OCRLocal

    assert config.Config().modo_ia == "propias"  # quien ya usa el programa sigue con sus claves
    # sin ninguna clave de proveedor, y aunque estuviera marcado el modo económico
    a = crear_analizador(config.Config(modo_ia="suscripcion", mistral_economico=True, mistral_clave="m"))
    assert isinstance(a, pasarela.AnalizadorPasarela) and a.modelo == "claude-haiku-5-5"
    assert a.firma == "pasarela:claude-haiku-5-5:1"
    assert a.ocr_externo is a.ocr_pasarela and a.ocr_pasarela.economico is False
    assert a.ocr_pasarela.modelo == "mistral-ocr-latest" and a.clave == "" and a.ocr_pasarela.clave == ""
    # leyendo en este equipo: al servicio solo van las páginas difíciles
    a = crear_analizador(config.Config(modo_ia="suscripcion", motor_ocr="local", mistral_economico=True))
    assert isinstance(a.ocr_externo, OCRLocal) and a.ocr_externo.respaldo is a.ocr_pasarela
    assert a.ocr_pasarela.economico is False
    a.usar_pasarela(SERVICIO, TEMPORAL)
    assert a.ocr_externo.respaldo.url == SERVICIO + "/v1/ocr" and a.ocr_externo.respaldo.clave == TEMPORAL
    # el modo básico y las claves propias no cambian
    assert type(crear_analizador(config.Config(modo="basico", modo_ia="suscripcion"))).__name__ == "AnalizadorBasico"
    assert isinstance(crear_analizador(config.Config(claude_clave="k")), AnalizadorClaude)


# --- «Probar el servicio» ------------------------------------------------------
def test_probar_el_servicio(monkeypatch):
    from marcadores.ocr_mistral import ErrorMistral

    servicio, contador = Servicio(), ContadorFalso(saldo=500)
    monkeypatch.setattr(ocr_mistral, "_enviar", servicio)
    informe = pasarela.probar_servicio(contador)
    assert informe.startswith("El servicio funciona.")
    assert "Lectura de páginas: funciona. Devuelve la posición del texto." in informe
    assert "Clasificación: funciona (el servicio admite el esquema estricto)." in informe
    assert "Se ha descontado 1 página. Le quedan 499." in informe
    assert contador.reservas[0]["paginas"] == 1 and contador.reservas[0]["etiqueta"] == "Prueba del servicio"
    assert contador.liquidaciones == [("res-1", 1, 0)] and {c for _, c in servicio.llamadas} == {TEMPORAL}

    # sin posiciones y sin esquema estricto: funciona, y lo dice
    def sin_esquema(cuerpo):
        if cuerpo["response_format"]["type"] == "json_schema":
            raise ErrorMistral(400, "HTTP 400: parámetro no admitido")

    monkeypatch.setattr(ocr_mistral, "_enviar", Servicio(con_bloques=False, fallo_chat=sin_esquema))
    informe = pasarela.probar_servicio(ContadorFalso())
    assert "No devuelve la posición del texto" in informe and "se usa JSON simple" in informe

    # si no funciona nada: el error técnico tal cual (sin la clave) y no se cobra
    def caido(url, clave, cuerpo, tiempo=300):
        raise ErrorMistral(404, f"HTTP 404: ruta desconocida para {clave}")

    monkeypatch.setattr(ocr_mistral, "_enviar", caido)
    contador = ContadorFalso()
    informe = pasarela.probar_servicio(contador)
    assert informe.startswith("El servicio no funciona.") and informe.count("Error técnico:") == 2
    assert "HTTP 404: ruta desconocida" in informe and TEMPORAL not in informe
    assert "No se ha descontado ninguna página." in informe and contador.liquidaciones == [("res-1", 0, 1)]
