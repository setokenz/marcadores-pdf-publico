"""IA incluida en la suscripción: lectura y clasificación por el servicio de Táctica Legal.

El usuario no pone claves de ningún proveedor. Antes de cada expediente el programa reserva sus
páginas en el servidor de licencias (ver consumo.py) y recibe una clave temporal y la dirección
del servicio. El servicio habla como los proveedores que ya se usaban:

- clasificación: `POST {url}/v1/chat/completions` (formato de OpenAI, con esquema JSON), igual
  que el clasificador de Mistral, del que se reutiliza todo salvo la dirección y el modelo;
- lectura de páginas escaneadas: `POST {url}/v1/ocr`, igual que Mistral OCR.

El servicio no ofrece el modo económico (lotes) de Mistral: aquí nunca se usa.

PENDIENTE DE COMPROBAR con el servicio real: que admite el esquema JSON estricto (si no, se pide
JSON simple) y que el OCR devuelve la posición de los bloques. «Probar el servicio», en
Configuración, lo comprueba con una página.
"""
from __future__ import annotations

from . import ocr_gemini as og
from .clasificador_mistral import AnalizadorMistral
from .consumo import ErrorConsumo, miles
from .ocr_mistral import MODELO as MODELO_OCR, ConfiguracionMistral, ErrorMistral, OCRMistral

MODELO_CLASIFICACION = "claude-haiku-5-5"
ETIQUETA_PRUEBA = "Prueba del servicio"
SIN_RESERVA = ("No se ha podido preparar el servicio incluido en la suscripción (no hay ninguna "
               "reserva de páginas abierta). Vuelva a pulsar Procesar.")
RECHAZADO = ("El servicio de Táctica Legal ha rechazado la consulta (error {codigo}). Vuelva a pulsar "
             "Procesar; si se repite, avise a soporte.")
TOPE = ("Se ha alcanzado el tope de uso previsto para este expediente. Lo ya leído queda guardado: "
        "vuelva a pulsar Procesar para continuar.")
SATURADO = ("El servicio está saturado y no ha admitido más consultas tras repetirlas durante unos "
            "10 minutos. Lo ya leído queda guardado: vuelva a pulsar Procesar dentro de un rato.")


def _base(url: str) -> str:
    """La dirección del servicio sin barra final ni «/v1» (se añade en cada llamada)."""
    url = (url or "").strip().rstrip("/")
    return url[:-3].rstrip("/") if url.endswith("/v1") else url


def _es_tope(e: Exception) -> bool:
    return "budget" in str(e).lower()


class OCRPasarela(OCRMistral):
    """Mistral OCR a través del servicio. Sin clave hasta que se abre una reserva."""

    def __init__(self, modelo: str = MODELO_OCR):
        self.clave = ""
        self.servidor = self.url = ""
        self.economico = False  # el servicio no ofrece el modo por lotes
        self.horas = 1
        self.modelo = modelo or MODELO_OCR
        self.con_bloques = True
        # misma firma que con clave propia: es el mismo modelo, y lo ya leído no se repite
        self.firma = f"mistral:{self.modelo}"

    def usar(self, url: str, clave: str) -> None:
        self.clave = clave or ""
        self.servidor = _base(url)
        self.url = self.servidor + "/v1/ocr" if self.servidor else ""

    def _pedir(self, pdf_bytes: bytes, paginas: str, cancelar=None, aviso=lambda m: None) -> dict:
        if not (self.clave and self.url):
            raise ErrorConsumo(SIN_RESERVA)
        try:
            return super()._pedir(pdf_bytes, paginas, cancelar, aviso)
        except ConfiguracionMistral as e:
            raise ConfiguracionMistral(e.code, RECHAZADO.format(codigo=e.code)) from e
        except ErrorMistral as e:
            if _es_tope(e):
                raise ErrorConsumo(TOPE, str(e)[:300]) from e
            raise


class AnalizadorPasarela(AnalizadorMistral):
    """Clasifica con el servicio de la suscripción. La dirección y la clave llegan con cada reserva."""

    nombre = "pasarela"
    servicio = "El servicio"
    tokens_base = 3000  # como con Claude directo: margen para un razonamiento breve
    esquema_tolerante = True  # no se sabe con qué texto rechazaría el esquema: se prueba sin él

    def __init__(self, paginas_por_lote: int = 8, paralelo: int = 4, usar_texto: bool = True,
                 lectura_local: bool = False, modelo: str = MODELO_CLASIFICACION):
        self._iniciar_comun(modelo or MODELO_CLASIFICACION, paginas_por_lote, 150, paralelo, usar_texto)
        self.firma = f"pasarela:{self.modelo}:1"
        self.clave = self.url = ""
        self._estricto = True
        self.ocr_pasarela = OCRPasarela()
        if lectura_local:  # se lee en este equipo; al servicio, solo las páginas difíciles
            from .ocr_local import OCRLocal

            self.ocr_externo = OCRLocal(respaldo=self.ocr_pasarela)
        else:
            self.ocr_externo = self.ocr_pasarela

    def usar_pasarela(self, url: str, clave: str) -> None:
        """Dirección y clave temporal de la reserva en curso; vacías, para que no se pueda consultar."""
        base = _base(url)
        self.clave = clave or ""
        self.url = base + "/v1/chat/completions" if base else ""
        self.ocr_pasarela.usar(url, clave)

    def _consultar(self, partes: list, indices: list[int]) -> list[dict]:
        if not (self.clave and self.url):
            raise ErrorConsumo(SIN_RESERVA)
        try:
            return super()._consultar(partes, indices)
        except ConfiguracionMistral as e:
            raise ConfiguracionMistral(e.code, RECHAZADO.format(codigo=e.code)) from e
        except og.CuotaAgotada as e:
            raise og.CuotaAgotada(SATURADO) from e
        except ErrorMistral as e:
            if _es_tope(e):
                raise ErrorConsumo(TOPE, str(e)[:300]) from e
            raise


def probar_servicio(contador) -> str:
    """Reserva una página, lee y clasifica una página de prueba por el servicio y liquida.

    Devuelve un informe en lenguaje llano; si algo falla, añade el error técnico tal cual, para
    poder reenviarlo. Cuesta una página (ninguna si no funciona nada).
    """
    reserva = contador.reservar(1, etiqueta=ETIQUETA_PRUEBA,
                                desglose={"paginas_archivo": 1, "ya_leidas": 0, "en_blanco": 0, "sin_ia": 0})
    analizador = AnalizadorPasarela(paginas_por_lote=1, paralelo=1)
    analizador.usar_pasarela(reserva.url, reserva.clave)
    lineas, bien = [], 0

    def tecnico(e: Exception) -> str:
        detalle = getattr(e, "detalle", "") or ""
        texto = f"{type(e).__name__}: {e}" + (f" [{detalle}]" if detalle else "")
        origen = e
        while origen.__cause__ is not None:
            origen = origen.__cause__
        if origen is not e:  # lo que respondió el servicio, tal cual
            texto += f" [{type(origen).__name__}: {origen}]"
        return texto.replace(reserva.clave, "…")[:600]

    try:
        try:
            _texto, posiciones = analizador.ocr_pasarela.leer_prueba()
            lineas.append("Lectura de páginas: funciona. " + (
                "Devuelve la posición del texto." if posiciones else
                "No devuelve la posición del texto: será buscable, pero sin colocar sobre cada párrafo."))
            bien += 1
        except Exception as e:
            lineas.append(f"Lectura de páginas: NO funciona.\n   Error técnico: {tecnico(e)}")
        try:
            analizador.probar()
            lineas.append("Clasificación: funciona " + (
                "(el servicio admite el esquema estricto)." if analizador._estricto else
                "(el servicio no admite el esquema estricto; se usa JSON simple)."))
            bien += 1
        except Exception as e:
            lineas.append(f"Clasificación: NO funciona.\n   Error técnico: {tecnico(e)}")
    finally:
        try:
            contador.liquidar(reserva, 1 if bien else 0, 0 if bien else 1)
            quedan = contador.disponibles
            lineas.append(("Se ha descontado 1 página." if bien else "No se ha descontado ninguna página.")
                          + (f" Le quedan {miles(quedan)}." if quedan is not None else ""))
        except Exception as e:
            lineas.append("No se ha podido anotar el consumo de la prueba; se ajustará solo en su cuenta.\n"
                          f"   Error técnico: {tecnico(e)}")
    cabecera = {2: "El servicio funciona.", 1: "El servicio funciona solo en parte.",
                0: "El servicio no funciona."}[bien]
    return cabecera + "\n\n" + "\n".join(lineas)
