"""Páginas de la suscripción: saldo, reserva y liquidación en el servidor de licencias.

Con la IA «incluida en la suscripción» el usuario no pone claves de ningún proveedor: cada
página que se procesa descuenta una página de su plan. El recorrido con cada expediente es:

1. `reservar`: se apartan las páginas que se van a procesar. El servidor devuelve una clave
   temporal y la dirección del servicio de IA de Táctica Legal (valen 48 horas y tienen un tope
   de gasto). Si no quedan páginas suficientes, no se empieza.
2. Se procesa el expediente con esa clave temporal (ver pasarela.py).
3. `liquidar`: se dice cuántas páginas se han leído de verdad y se devuelven las demás. Una
   reserva sin liquidar la cierra sola el servidor a las 48 horas.

Al servidor se le envían el nombre del expediente, los recuentos de páginas y el identificador
de este equipo, para que el titular vea el detalle de su consumo. Nunca el contenido.

Ni la clave de la cuenta ni la clave temporal aparecen en los mensajes de error ni en el registro.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime

from . import licencia
from .registro import log

ETIQUETA_MAXIMA = 120
PLANES = {"basico": "Básico", "estandar": "Estándar", "profesional": "Profesional"}
PAUSA_LIQUIDAR = 3  # segundos antes de repetir una liquidación que no ha llegado


class ErrorConsumo(Exception):
    """No se ha podido reservar o liquidar. El texto es para el usuario; `detalle`, el dato
    técnico (sin claves) para quien tenga que revisarlo."""

    def __init__(self, mensaje: str, detalle: str = "", codigo: int | None = None):
        super().__init__(mensaje)
        self.detalle = detalle
        self.codigo = codigo


class SinPaginas(ErrorConsumo):
    """El expediente necesita más páginas de las que quedan en el plan."""

    def __init__(self, disponibles: int, necesarias: int):
        super().__init__(
            f"Este expediente necesita {miles(necesarias)} {_pl(necesarias, 'página', 'páginas')} y le "
            f"{_pl(disponibles, 'queda', 'quedan')} {miles(disponibles)}. Recargue o amplíe su plan en "
            "el portal de su cuenta.", "HTTP 402 paginas_insuficientes", 402)
        self.disponibles = disponibles
        self.necesarias = necesarias


@dataclass
class Reserva:
    id: str
    clave: str = field(repr=False)  # clave temporal del servicio: no se muestra ni se anota
    url: str = ""
    disponibles: int = 0
    paginas: int = 0


def miles(n: int) -> str:
    """2490 → «2.490»."""
    return f"{int(n):,}".replace(",", ".")


def _pl(n: int, singular: str, plural: str) -> str:
    return singular if n == 1 else plural


def _entero(valor) -> int:
    try:
        return max(0, int(valor))
    except (TypeError, ValueError):
        return 0


def _pedir(metodo: str, ruta: str, clave: str, cuerpo: dict | None = None,
           abrir=urllib.request.urlopen, tiempo: float = 20) -> dict:
    """Petición al servidor de licencias. Lanza ErrorConsumo con un texto claro si no se puede."""
    clave = (clave or "").strip()
    if not clave:
        raise ErrorConsumo("Falta la clave de su cuenta. Actívela en Configuración → Licencia.")
    cabeceras = {"Authorization": f"Bearer {clave}", "Accept": "application/json",
                 "User-Agent": "MarcadoresPDF"}
    datos = None
    if cuerpo is not None:
        datos = json.dumps(cuerpo).encode("utf-8")
        cabeceras["Content-Type"] = "application/json"
    peticion = urllib.request.Request(licencia.SERVIDOR + ruta, data=datos, method=metodo, headers=cabeceras)
    try:
        with abrir(peticion, timeout=tiempo) as r:
            respuesta = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            error = json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            error = {}
        if not isinstance(error, dict):
            error = {}
        motivo = str(error.get("error") or "")[:80].replace(clave, "…")
        detalle = f"HTTP {e.code} {motivo}".strip() + f" en {ruta}"
        if e.code == 402:
            raise SinPaginas(_entero(error.get("disponibles")), _entero(error.get("necesarias"))) from None
        textos = {
            401: "El servidor no reconoce la clave de su cuenta. Compruébela en Configuración → Licencia.",
            429: "Demasiadas peticiones seguidas. Espere un minuto y vuelva a probar.",
            502: "El servicio de inteligencia artificial no está disponible en este momento. "
                 "Vuelva a intentarlo dentro de unos minutos.",
        }
        if motivo == "puesto_no_activado":
            texto = ("Este equipo no está activado en su licencia. Pulse «Activar» en "
                     "Configuración → Licencia.")
        elif e.code == 403:
            texto = ("Su licencia no está activa. Revísela en Configuración → Licencia o en el portal "
                     "de su cuenta.")
        else:
            texto = textos.get(e.code, f"El servidor de licencias ha respondido con un error ({e.code}).")
        raise ErrorConsumo(texto, detalle, e.code) from None
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise ErrorConsumo("No se ha podido conectar con el servidor de licencias. Compruebe la "
                           "conexión a internet.", f"{type(e).__name__} en {ruta}") from None
    except ValueError:
        raise ErrorConsumo("El servidor de licencias ha dado una respuesta que no se entiende.",
                           f"respuesta ilegible en {ruta}") from None
    if not isinstance(respuesta, dict):
        raise ErrorConsumo("El servidor de licencias ha dado una respuesta que no se entiende.",
                           f"respuesta ilegible en {ruta}")
    return respuesta


def saldo(clave: str, abrir=urllib.request.urlopen) -> dict:
    """Páginas de la cuenta: {disponibles, incluidas, recargadas, cupo_mensual, plan, caduca_cupo, reservadas}."""
    return _pedir("GET", "/v1/paginas/saldo", clave, abrir=abrir)


def reservar(clave: str, huella: str, paginas: int, etiqueta: str = "", desglose: dict | None = None,
             abrir=urllib.request.urlopen) -> Reserva:
    """Aparta `paginas` páginas y devuelve la clave temporal del servicio. Lanza SinPaginas si no llegan."""
    cuerpo = {"paginas": int(paginas), "huella": huella}
    if etiqueta:
        cuerpo["etiqueta"] = etiqueta[:ETIQUETA_MAXIMA]
    if desglose:
        cuerpo["desglose"] = desglose
    r = _pedir("POST", "/v1/paginas/reservar", clave, cuerpo, abrir=abrir)
    if not (r.get("reserva") and r.get("clave") and r.get("url")):
        raise ErrorConsumo("El servidor de licencias no ha dado acceso al servicio. Vuelva a "
                           "intentarlo dentro de unos minutos.", "reserva sin clave o sin dirección")
    return Reserva(str(r["reserva"]), str(r["clave"]), str(r["url"]), _entero(r.get("disponibles")),
                   int(paginas))


def liquidar(clave: str, reserva: str, usadas: int, no_leidas: int = 0,
             abrir=urllib.request.urlopen) -> dict:
    """Cierra la reserva: se cobran `usadas` y se devuelve el resto. Se puede repetir sin cobrar dos veces."""
    cuerpo = {"reserva": reserva, "paginas_usadas": int(usadas)}
    if no_leidas:
        cuerpo["no_leidas"] = int(no_leidas)
    return _pedir("POST", "/v1/paginas/liquidar", clave, cuerpo, abrir=abrir)


class ContadorPaginas:
    """Lo que el proceso necesita para una tanda de expedientes: reservar, liquidar y llevar la cuenta."""

    def __init__(self, clave: str, huella: str, abrir=urllib.request.urlopen, dormir=time.sleep):
        self._clave = clave
        self.huella = huella
        self._abrir = abrir
        self._dormir = dormir
        self.disponibles: int | None = None  # último saldo que ha dicho el servidor
        self.descontadas = 0  # páginas cobradas en esta tanda
        self.no_leidas = 0
        self.sin_liquidar = 0  # reservas que no se han podido cerrar (las cierra el servidor)

    def reservar(self, paginas: int, etiqueta: str = "", desglose: dict | None = None) -> Reserva:
        r = reservar(self._clave, self.huella, paginas, etiqueta, desglose, abrir=self._abrir)
        self.disponibles = r.disponibles
        log.info("Páginas: reserva %s de %d páginas", r.id, paginas)
        return r

    def liquidar(self, reserva: Reserva, usadas: int, no_leidas: int = 0) -> dict:
        try:
            try:
                r = liquidar(self._clave, reserva.id, usadas, no_leidas, abrir=self._abrir)
            except ErrorConsumo as e:
                if e.codigo not in (None, 502):  # solo se repite si no ha llegado o el servicio no estaba
                    raise
                self._dormir(PAUSA_LIQUIDAR)
                r = liquidar(self._clave, reserva.id, usadas, no_leidas, abrir=self._abrir)
        except ErrorConsumo:
            self.sin_liquidar += 1
            raise
        self.descontadas += _entero(r.get("paginas_usadas", usadas))
        self.no_leidas += int(no_leidas)
        if r.get("disponibles") is not None:
            self.disponibles = _entero(r["disponibles"])
        log.info("Páginas: reserva %s liquidada con %d usadas y %d no leídas", reserva.id, usadas, no_leidas)
        return r

    def resumen(self) -> str:
        """Una línea con lo descontado en toda la tanda, para el mensaje final."""
        if not (self.descontadas or self.no_leidas or self.sin_liquidar):
            return "No se ha descontado ninguna página."
        texto = frase_descuento(self.descontadas, self.no_leidas, self.disponibles)
        if self.sin_liquidar:
            texto += " Parte del consumo se ajustará solo en su cuenta en un máximo de 48 horas."
        return texto


def frase_reserva(total: int, ya_leidas: int, en_blanco: int, a_cobrar: int) -> str:
    """«312 páginas: 40 ya leídas y 12 en blanco no se descuentan. Se reservan 260 páginas.»"""
    partes = []
    if ya_leidas:
        partes.append(f"{miles(ya_leidas)} ya {_pl(ya_leidas, 'leída', 'leídas')}")
    if en_blanco:
        partes.append(f"{miles(en_blanco)} en blanco")
    texto = f"{miles(total)} {_pl(total, 'página', 'páginas')}"
    if partes:
        texto += f": {' y '.join(partes)} no se {_pl(ya_leidas + en_blanco, 'descuenta', 'descuentan')}"
    if not a_cobrar:
        return texto + ". No se descuenta ninguna página."
    return texto + f". Se {_pl(a_cobrar, 'reserva', 'reservan')} {miles(a_cobrar)} {_pl(a_cobrar, 'página', 'páginas')}."


def frase_descuento(usadas: int, no_leidas: int, disponibles: int | None) -> str:
    """«Descontadas 258 páginas (2 no se pudieron leer y no se cobran). Le quedan 892.»"""
    texto = (f"{_pl(usadas, 'Descontada', 'Descontadas')} {miles(usadas)} {_pl(usadas, 'página', 'páginas')}"
             if usadas else "No se ha descontado ninguna página")
    if no_leidas:
        texto += (f" ({miles(no_leidas)} no se {_pl(no_leidas, 'pudo', 'pudieron')} leer y no se "
                  f"{_pl(no_leidas, 'cobra', 'cobran')})")
    texto += "."
    if disponibles is not None:
        texto += f" Le {_pl(disponibles, 'queda', 'quedan')} {miles(disponibles)}."
    return texto


def texto_saldo(datos: dict | None, ultimo_dato: bool = False) -> str:
    """«Plan Estándar · 2.490 páginas disponibles (1.150 de este mes y 1.340 recargadas) · se
    renuevan el 12-12-2026». Con `ultimo_dato`, lo que se sabía la última vez que hubo conexión."""
    if not datos or datos.get("disponibles") is None:
        return ""
    disponibles = _entero(datos.get("disponibles"))
    partes = []
    plan = PLANES.get(str(datos.get("plan") or ""))
    if plan:
        partes.append(f"Plan {plan}")
    texto = f"{miles(disponibles)} {_pl(disponibles, 'página disponible', 'páginas disponibles')}"
    incluidas, recargadas = _entero(datos.get("incluidas")), _entero(datos.get("recargadas"))
    if incluidas and recargadas:
        texto += (f" ({miles(incluidas)} de este mes y {miles(recargadas)} "
                  f"{_pl(recargadas, 'recargada', 'recargadas')})")
    if ultimo_dato:
        texto += " (último dato)"
    partes.append(texto)
    try:
        caduca = datetime.fromisoformat(str(datos.get("caduca_cupo") or "").replace("Z", "+00:00"))
        if _entero(datos.get("cupo_mensual")) or incluidas:
            partes.append(f"se renuevan el {caduca.astimezone():%d-%m-%Y}")
    except ValueError:
        pass
    return " · ".join(partes)


def saldo_del_testigo(testigo: str) -> dict | None:
    """Lo que el último justificante de la licencia decía de las páginas (para cuando no hay conexión)."""
    carga = licencia.leer_testigo(testigo) if testigo else None
    if not carga or carga.get("paginas_disponibles") is None:
        return None
    return {"disponibles": _entero(carga.get("paginas_disponibles")), "plan": carga.get("plan")}
