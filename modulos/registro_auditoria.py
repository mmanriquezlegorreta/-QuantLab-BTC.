"""
Registro de auditoría de decisiones del modelo y operaciones ejecutadas.

Decisiones de diseño relevantes para auditoría académica:

1. Todas las marcas de tiempo se guardan en UTC con zona horaria
   (`datetime.now(timezone.utc)`). Esto es consistente con el histórico de
   precios y evita comparaciones erróneas entre fechas naive y aware.

2. La lectura tolera líneas corruptas (por ejemplo, por un corte de energía
   durante la escritura). Cada línea inválida se ignora y se cuenta. El
   contador de errores se expone mediante `cargar_registros_con_estado()`,
   que devuelve `(registros, estado)`. `cargar_registros()` mantiene la
   firma y el valor de retorno originales para compatibilidad.

3. Se registran tres tipos de eventos:
   - `decision`: la señal del modelo y la acción tomada (BUY, SELL, HOLD).
   - `operacion`: una compra o venta ejecutada con sus datos completos.
   - `sistema`: eventos del sistema (inicio, cambio de umbrales, etc.).
     Estos eventos pueden incluir un campo `detalle` con información
     estructurada adicional.

4. Cada entrada incluye la fuente del precio usado y la tasa de comisión
   aplicada. Esto permite auditar académicamente cualquier decisión a
   posteriori, incluso si los parámetros de la app cambiaron después.

5. Retrocompatibilidad: los registros antiguos que no tienen los campos
   nuevos se leen con `None` en esos campos (o `{}` en el caso de
   `detalle`). No se reescribe el archivo existente.
"""
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Optional, Tuple

RAIZ = Path(__file__).resolve().parent.parent
ARCHIVO_LOG = RAIZ / "data" / "registro_auditoria.jsonl"


# ---------------------------------------------------------------------------
# Utilidades internas
# ---------------------------------------------------------------------------
def _marca_tiempo_utc() -> str:
    """Devuelve la marca de tiempo actual en UTC con zona horaria, en ISO 8601."""
    return datetime.now(timezone.utc).isoformat()


def _escribir_entrada(entrada: Dict) -> None:
    """Añade una entrada al archivo JSONL, creando el directorio si no existe."""
    ARCHIVO_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(ARCHIVO_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entrada, ensure_ascii=False) + "\n")


def _plantilla_entrada() -> Dict:
    """
    Devuelve la plantilla con todas las claves posibles de una entrada.

    Incluye `detalle` para no perder la información estructurada de los
    eventos de sistema. Se devuelve un nuevo diccionario en cada llamada
    para evitar mutaciones accidentales compartidas.
    """
    return {
        "marca_tiempo": None,
        "tipo": "decision",       # por compatibilidad con registros antiguos
        "modelo": None,
        "prediccion": None,
        "senal": None,
        "precio": None,
        "fuente_precio": None,
        "ejecutado": None,
        "nota": "",
        "tasa_comision_aplicada": None,
        "lado": None,
        "cantidad": None,
        "comision": None,
        "pnl": None,
        "detalle": {},            # <-- campo añadido para eventos de sistema
    }


def _normalizar_entrada(entrada: Dict) -> Dict:
    """
    Garantiza que una entrada leída tenga todas las claves esperadas.

    Los registros antiguos no tienen `fuente_precio`, `tasa_comision_aplicada`,
    `modelo` ni `detalle`. Se rellenan con `None` (o `{}` para `detalle`)
    para que el código que los consume no falle con `KeyError`.
    """
    plantilla = _plantilla_entrada()
    entrada_normalizada = dict(plantilla)
    entrada_normalizada.update({k: v for k, v in entrada.items() if k in plantilla})
    return entrada_normalizada


# ---------------------------------------------------------------------------
# API pública: escritura
# ---------------------------------------------------------------------------
def registrar_decision(
    prediccion: float,
    senal: str,
    precio: float,
    ejecutado: str,
    nota: str = "",
    *,
    modelo: Optional[str] = "lstm",
    fuente_precio: Optional[str] = "cierre_csv",
    tasa_comision_aplicada: Optional[float] = None,
) -> None:
    """
    Registra una decisión del modelo y la acción tomada por el usuario.

    Parámetros:
    - prediccion: rendimiento estimado (fracción, ej. 0.002 = 0.2%).
    - senal: "BUY", "SELL" o "HOLD" (señal del modelo).
    - precio: precio usado para la decisión.
    - ejecutado: acción realmente ejecutada ("BUY", "SELL", "HOLD", "IGNORAR").
    - nota: texto libre.
    - modelo: "lstm" o "regresion_lineal".
    - fuente_precio: "cierre_csv", "apertura_dia_siguiente", "en_vivo", etc.
    - tasa_comision_aplicada: tasa vigente en el momento de la decisión.
    """
    entrada = {
        "marca_tiempo": _marca_tiempo_utc(),
        "tipo": "decision",
        "modelo": modelo,
        "prediccion": float(prediccion) if prediccion is not None else None,
        "senal": senal,
        "precio": float(precio) if precio is not None else None,
        "fuente_precio": fuente_precio,
        "ejecutado": ejecutado,
        "nota": nota or "",
        "tasa_comision_aplicada": (
            float(tasa_comision_aplicada)
            if tasa_comision_aplicada is not None
            else None
        ),
    }
    _escribir_entrada(entrada)


def registrar_operacion(
    lado: str,
    precio: float,
    cantidad: float,
    comision: float,
    *,
    pnl: Optional[float] = None,
    tasa_comision_aplicada: Optional[float] = None,
    fuente_precio: Optional[str] = "cierre_csv",
    modelo: Optional[str] = "lstm",
    nota: str = "",
) -> None:
    """
    Registra una operación ejecutada (compra o venta) con sus datos completos.
    """
    entrada = {
        "marca_tiempo": _marca_tiempo_utc(),
        "tipo": "operacion",
        "modelo": modelo,
        "lado": lado,
        "precio": float(precio),
        "cantidad": float(cantidad),
        "comision": float(comision),
        "pnl": float(pnl) if pnl is not None else None,
        "tasa_comision_aplicada": (
            float(tasa_comision_aplicada)
            if tasa_comision_aplicada is not None
            else None
        ),
        "fuente_precio": fuente_precio,
        "nota": nota or "",
    }
    _escribir_entrada(entrada)


def registrar_evento_sistema(descripcion: str, detalle: Optional[Dict] = None) -> None:
    """
    Registra un evento del sistema (inicio de sesión, cambio de parámetros, etc.).

    El campo `detalle` permite adjuntar información estructurada adicional.
    Se conserva al leer gracias a que está incluido en la plantilla de
    normalización.
    """
    entrada = {
        "marca_tiempo": _marca_tiempo_utc(),
        "tipo": "sistema",
        "nota": descripcion,
        "detalle": detalle or {},
    }
    _escribir_entrada(entrada)


# ---------------------------------------------------------------------------
# API pública: lectura
# ---------------------------------------------------------------------------
def cargar_registros_con_estado() -> Tuple[List[Dict], Dict]:
    """
    Devuelve la lista de registros del archivo de auditoría junto con un
    diccionario de estado sobre la lectura.

    El diccionario de estado contiene:
    - `lineas_totales`: número total de líneas en el archivo.
    - `lineas_validas`: número de líneas que se parsearon correctamente.
    - `lineas_corruptas`: número de líneas que no se pudieron parsear.
    - `lineas_vacias`: número de líneas en blanco.
    - `numeros_linea_corruptas`: lista con los números de línea (1-indexados)
      que fallaron al parsearse.

    Nunca lanza excepción por líneas corruptas: las cuenta y continúa.
    """
    estado = {
        "lineas_totales": 0,
        "lineas_validas": 0,
        "lineas_corruptas": 0,
        "lineas_vacias": 0,
        "numeros_linea_corruptas": [],
    }

    if not ARCHIVO_LOG.exists():
        return [], estado

    registros: List[Dict] = []
    with open(ARCHIVO_LOG, "r", encoding="utf-8") as f:
        for numero_linea, linea in enumerate(f, start=1):
            estado["lineas_totales"] += 1
            linea = linea.strip()
            if not linea:
                estado["lineas_vacias"] += 1
                continue
            try:
                entrada = json.loads(linea)
                if isinstance(entrada, dict):
                    registros.append(_normalizar_entrada(entrada))
                    estado["lineas_validas"] += 1
                else:
                    estado["lineas_corruptas"] += 1
                    estado["numeros_linea_corruptas"].append(numero_linea)
            except json.JSONDecodeError:
                estado["lineas_corruptas"] += 1
                estado["numeros_linea_corruptas"].append(numero_linea)
                continue
    return registros, estado


def cargar_registros() -> List[Dict]:
    """
    Devuelve la lista de registros del archivo de auditoría.

    Mantiene la firma y el valor de retorno originales para compatibilidad
    con `app.py` y con código existente. Para consultar el número de líneas
    corruptas o vacías, usar `cargar_registros_con_estado()`.
    """
    registros, _ = cargar_registros_con_estado()
    return registros


def resumen_por_senal() -> Dict[str, int]:
    """
    Devuelve un conteo de decisiones por señal, para la pestaña de auditoría.

    Ejemplo de salida:
        {"BUY": 12, "SELL": 8, "HOLD": 30, "total": 50}
    """
    registros = cargar_registros()
    resumen = {"BUY": 0, "SELL": 0, "HOLD": 0, "total": 0}
    for r in registros:
        if r.get("tipo") != "decision":
            continue
        senal = (r.get("senal") or "").upper()
        if senal in resumen:
            resumen[senal] += 1
        resumen["total"] += 1
    return resumen


def limpiar_registro() -> None:
    """
    Elimina el archivo de auditoría.

    Uso previsto: reiniciar la sesión de paper trading desde la pestaña
    Configuración. No se llama automáticamente desde la app.
    """
    if ARCHIVO_LOG.exists():
        ARCHIVO_LOG.unlink()