"""OCR en el propio equipo con LiteParse (Tesseract), sin enviar las páginas a nadie.

Ventajas: gratis, rápido (décimas de segundo por página) y las imágenes no salen del ordenador.
Límite conocido: en escaneos limpios lee muy bien, pero con ruido, baja resolución, sellos
encima del texto o manuscritos falla mucho más que un OCR en la nube.

Por eso cada página lleva la confianza media que da el propio motor. Las que quedan por debajo
de `CONFIANZA_MINIMA`, o no devuelven texto sin estar en blanco, se pasan al OCR de respaldo
(Mistral) si hay uno configurado; así solo se pagan las páginas difíciles. Sin respaldo, se
dejan con lo que se haya leído y se avisa de cuántas son dudosas.

LiteParse descarga los datos del idioma (unos 18 MB) la primera vez que se usa.
"""
from __future__ import annotations

import json
from pathlib import Path

import pymupdf as fitz

from .ocr_mistral import _trozo
from .registro import log

IDIOMA = "spa"
PAGINAS_POR_TANDA = 20
CONFIANZA_MINIMA = 0.85  # medido: escaneo limpio ≈ 0,91; escaneo ruidoso (lee mal) ≈ 0,80
PALABRAS_MINIMAS = 3  # una hoja con trazo y menos palabras que esto no se da por leída


class OCRNoDisponible(RuntimeError):
    """LiteParse no está instalado o no ha podido cargar los datos del idioma."""


def _lineas_y_texto(pagina) -> tuple[str, list, float]:
    """(texto en orden de lectura, líneas [texto, ymin, xmin, ymax, xmax] en milésimas, confianza)."""
    ancho, alto = float(pagina.width) or 1.0, float(pagina.height) or 1.0
    items = [i for i in pagina.text_items if (i.text or "").strip()]
    items.sort(key=lambda i: (i.y, i.x))
    renglones: list[list] = []
    for item in items:  # mismo renglón: empieza a menos de medio alto de letra del anterior
        if renglones and abs(item.y - renglones[-1][0].y) < 0.6 * max(item.height, renglones[-1][0].height, 1):
            renglones[-1].append(item)
        else:
            renglones.append([item])
    lineas, textos = [], []
    for renglon in renglones:
        renglon.sort(key=lambda i: i.x)
        texto = " ".join(" ".join(i.text.split()) for i in renglon)
        x0, y0 = min(i.x for i in renglon), min(i.y for i in renglon)
        x1, y1 = max(i.x + i.width for i in renglon), max(i.y + i.height for i in renglon)
        lineas.append([texto, round(1000 * y0 / alto), round(1000 * x0 / ancho),
                       round(1000 * y1 / alto), round(1000 * x1 / ancho)])
        textos.append(texto)
    pesos = [(len(i.text), i.confidence) for i in items if i.confidence is not None]
    total = sum(p for p, _ in pesos)
    confianza = sum(p * c for p, c in pesos) / total if total else 0.0
    return "\n".join(textos), lineas, confianza


class OCRLocal:
    """Misma interfaz que OCRMistral.leer, para que el resto del programa no distinga."""

    economico = False

    def __init__(self, respaldo=None, idioma: str = IDIOMA, carpeta_idiomas: str | None = None, motor=None):
        self.respaldo = respaldo  # OCRMistral o None
        self.idioma = idioma
        self.carpeta_idiomas = carpeta_idiomas
        self._motor = motor  # para las pruebas
        self.firma = f"local:liteparse:{idioma}:1"

    def _leer_tanda(self, contenido: bytes):
        if self._motor is None:
            try:
                from liteparse import LiteParse
            except ImportError as e:
                raise OCRNoDisponible("La lectura local no está disponible en esta instalación.") from e
            opciones = dict(quiet=True, ocr_enabled=True, ocr_language=self.idioma, continue_on_page_error=True)
            if self.carpeta_idiomas:
                opciones["tessdata_path"] = self.carpeta_idiomas
            self._motor = LiteParse(**opciones)
        try:
            return self._motor.parse(contenido).pages
        except Exception as e:  # sin datos del idioma, PDF que no se deja leer…
            raise OCRNoDisponible(f"La lectura local ha fallado: {str(e)[:200]}") from e

    def leer(self, pdf: fitz.Document, indices: list[int], cache: Path, huella: str,
             aviso=lambda m: None, cancelar=None, respaldo: str = "") -> dict[int, tuple[str, list]]:
        """Devuelve {página (1..n): (texto, líneas)} y guarda lo leído para no repetirlo."""
        from .paginas import hoja_en_blanco, tinta_doble

        hechas, confianzas = self._cargar(cache, huella)
        tintas = {i: tinta_doble(pdf[i]) for i in indices}
        for i in indices:
            if hoja_en_blanco(tintas[i]):
                hechas[i + 1], confianzas[i + 1] = ("", []), 1.0
        pendientes = [i for i in indices if (i + 1) not in hechas]
        if pendientes:
            aviso(f"Lectura local: {len(pendientes)} páginas en este equipo, sin enviarlas a ningún servicio…")
        for n in range(0, len(pendientes), PAGINAS_POR_TANDA):
            if cancelar is not None and cancelar.is_set():
                from .ocr_gemini import ConsultaCancelada

                raise ConsultaCancelada()
            grupo = pendientes[n:n + PAGINAS_POR_TANDA]
            try:
                paginas = self._leer_tanda(_trozo(pdf, grupo))
            except OCRNoDisponible as e:
                log.warning("Lectura local: %s", e)
                aviso(f"{e} Estas páginas las leerá el servicio de respaldo, si lo hay.")
                break
            for pos, pagina in enumerate(paginas[:len(grupo)]):
                texto, lineas, confianza = _lineas_y_texto(pagina)
                hechas[grupo[pos] + 1], confianzas[grupo[pos] + 1] = (texto, lineas), confianza
            self._guardar(cache, huella, hechas, confianzas)
            aviso(f"Lectura local: {min(n + PAGINAS_POR_TANDA, len(pendientes))} de {len(pendientes)} páginas…")

        dudosas = [i for i in indices if not hoja_en_blanco(tintas[i]) and (
            (i + 1) not in hechas or confianzas.get(i + 1, 0.0) < CONFIANZA_MINIMA
            or len(hechas[i + 1][0].split()) < PALABRAS_MINIMAS)]
        log.info("Lectura local: %d páginas, %d en blanco, %d dudosas (confianza < %.2f)", len(indices),
                 sum(1 for i in indices if hoja_en_blanco(tintas[i])), len(dudosas), CONFIANZA_MINIMA)
        if dudosas and self.respaldo is not None:
            aviso(f"Lectura local: {len(dudosas)} páginas difíciles pasan al OCR de Mistral.")
            mejores = self.respaldo.leer(pdf, dudosas, cache.with_name(cache.name + ".respaldo"), huella,
                                         aviso=aviso, cancelar=cancelar, respaldo=respaldo)
            for pagina, valor in mejores.items():
                if valor[0].strip():
                    hechas[pagina] = valor
        elif dudosas:
            aviso(f"Lectura local: {len(dudosas)} páginas se han leído con poca fiabilidad "
                  "(escaneo de baja calidad). Con una clave de Mistral se releerían solas.")
        return {k: v for k, v in hechas.items() if (k - 1) in indices}

    # --- caché -------------------------------------------------------------
    def _cargar(self, cache: Path, huella: str) -> tuple[dict, dict]:
        try:
            datos = json.loads(cache.read_text(encoding="utf-8"))
            if datos.get("huella") == huella and datos.get("firma") == self.firma:
                paginas = datos["paginas"]
                return ({int(k): (v["texto"], v["lineas"]) for k, v in paginas.items()},
                        {int(k): float(v.get("confianza", 0.0)) for k, v in paginas.items()})
        except Exception:
            pass
        return {}, {}

    def _guardar(self, cache: Path, huella: str, hechas: dict, confianzas: dict) -> None:
        cache.write_text(json.dumps({"huella": huella, "firma": self.firma, "paginas": {
            str(k): {"texto": t, "lineas": l, "confianza": round(confianzas.get(k, 0.0), 3)}
            for k, (t, l) in sorted(hechas.items())}}, ensure_ascii=False), encoding="utf-8")

    def probar(self) -> str:
        """Lee una página de prueba para comprobar que el motor y los datos del idioma funcionan."""
        with fitz.open() as prueba:
            pagina = prueba.new_page()
            pagina.insert_text((72, 120), "Prueba de lectura local", fontsize=22)
            pix = pagina.get_pixmap(dpi=150, colorspace=fitz.csGRAY)
        with fitz.open() as escaneo:
            hoja = escaneo.new_page()
            hoja.insert_image(hoja.rect, pixmap=pix)
            contenido = escaneo.tobytes()
        texto, lineas, confianza = _lineas_y_texto(self._leer_tanda(contenido)[0])
        return (f"Funciona: la lectura local ha leído «{texto[:60]}» (confianza {confianza:.2f}) "
                f"y {'da' if lineas else 'no da'} la posición del texto.")
