"""Abre la ventana y guarda capturas (se usa en la compilación para revisar el diseño).

Capturas: presentación, Procesar con tres expedientes de ejemplo, la vista «Procesando»
simulada, Configuración (con claves propias y con la IA incluida en la suscripción) y el diálogo
de nombres. No procesa nada, no se conecta a nada ni toca la configuración real.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import ImageGrab  # noqa: E402

from marcadores import config, consumo  # noqa: E402
from marcadores.gui import Ventana  # noqa: E402

destino = Path(sys.argv[1])
config.guardar = lambda cfg: None  # no tocar la configuración real


def sin_red(*a, **k):
    raise consumo.ErrorConsumo("sin conexión (captura)")


consumo.saldo = sin_red
v = Ventana()
for nombre in (r"C:\Expedientes\Tomo I - Diligencias previas.pdf", r"C:\Expedientes\Tomo II - Instrucción.pdf",
               r"C:\Expedientes\Escritos de parte.pdf"):
    v.lista.insert("end", nombre)
v.attributes("-topmost", True)


def capturar(ruta, ventana):
    ventana.update()
    ventana.after(80)  # las tarjetas se repintan unos milisegundos después de cambiar de tamaño
    ventana.update()
    x, y = ventana.winfo_rootx(), ventana.winfo_rooty()
    caja = (x, y, x + ventana.winfo_width(), y + ventana.winfo_height())
    ImageGrab.grab(bbox=caja, all_screens=True).save(ruta)


def con_sufijo(sufijo):
    return destino.with_name(destino.stem + sufijo + ".png")


def paso0():
    dialogos = [w for w in v.winfo_children() if w.winfo_class() == "Toplevel"]
    if dialogos:  # pantalla de presentación (sin claves configuradas)
        capturar(con_sufijo("-presentacion"), dialogos[-1])
        dialogos[-1].destroy()
    v.after(500, paso1)


def paso1():
    capturar(destino, v)  # paso 1 del asistente: documentos
    v._ir_a_paso(2)
    capturar(con_sufijo("-paso2"), v)
    v._ir_a_paso(3)
    capturar(con_sufijo("-paso3"), v)
    v._ir_a_paso(1)
    # vista «Procesando» simulada: sin hilo ni consultas
    v._filas_proceso(["Tomo I - Diligencias previas", "Tomo II - Instrucción", "Escritos de parte"])
    v.pr_detalle.configure(text="Lectura con IA · Mistral lee, Claude clasifica")
    v._ver_proceso(True)
    v._avance("OCR con Mistral: páginas 41-60 (40 de 312 leídas)…", 0.36)
    v.after(800, paso2)


def paso2():
    capturar(con_sufijo("-procesando"), v)
    v._ver_proceso(False)
    v._configurar()  # muestra la pestaña «Configuración»
    v.after(1200, paso3)


def paso3():
    capturar(con_sufijo("-config"), v)
    v._ir_a_seccion("Inteligencia artificial")
    v.after(600, paso3b)


def paso3b():
    capturar(con_sufijo("-config-ia-propias"), v)
    # IA incluida en la suscripción, con un saldo de ejemplo
    v.cfg.licencia_clave = "SUM-" + "0" * 32
    v.cfg.modo_ia = "suscripcion"
    v.saldo, v.saldo_al_dia = {"disponibles": 2490, "incluidas": 1150, "recargadas": 1340, "cupo_mensual": 1500,
                               "plan": "estandar", "caduca_cupo": "2026-12-12", "reservadas": 0}, True
    v._modo_ia.set("suscripcion")
    v._pintar_licencia()
    v._rotulo_gemini()
    v._resumir()
    v._ir_a_seccion("Licencia")
    v.after(600, paso3c)


def paso3c():
    capturar(con_sufijo("-config-suscripcion"), v)
    v._ir_a_seccion("Inteligencia artificial")
    v.after(600, paso3d)


def paso3d():
    capturar(con_sufijo("-config-ia-suscripcion"), v)
    v._ir("procesar")
    v._ir_a_paso(2)
    capturar(con_sufijo("-paso2-suscripcion"), v)
    v._ir_a_paso(3)
    capturar(con_sufijo("-paso3-suscripcion"), v)
    v._filas_proceso(["Tomo I - Diligencias previas", "Tomo II - Instrucción"])
    v._ver_proceso(True)
    v._avance("Descontadas 258 páginas (2 no se pudieron leer y no se cobran). Le quedan 2.232.", 0.495)
    v._avance("OCR con Mistral: páginas 1-50 (0 de 120 leídas)…", 0.6)
    capturar(con_sufijo("-procesando-suscripcion"), v)
    v._ver_proceso(False)
    v._ir_a_paso(1)
    v._nombres()
    v.after(1200, paso4)


def paso4():
    dialogo = [w for w in v.winfo_children() if w.winfo_class() == "Toplevel"][-1]
    capturar(con_sufijo("-nombres"), dialogo)
    v.destroy()


v.after(1500, paso0)
v.mainloop()
