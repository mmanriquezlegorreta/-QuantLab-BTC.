"""
Módulo de carga de datos, parámetros del escalador y modelo LSTM entrenado.

Decisiones de diseño relevantes para auditoría académica:

1. Todas las funciones de carga validan la coherencia entre el JSON del
   escalador, el DataFrame de precios y el modelo LSTM.

2. `predecir_siguiente_rendimiento` procesa EXACTAMENTE UNA observación.
   Exige forma `(1, ventana, n_features)`. Valida que la ventana sea
   finita (sin NaN ni inf) antes de invocar al modelo. Valida que la
   salida del modelo sea exactamente un valor numérico finito. Si el
   modelo devuelve más de una salida, lanza `ValueError` en lugar de
   tomar silenciosamente el primer elemento.

3. OBJETIVO DEL MODELO ACTUAL: predice `log(Cierre[t+1] / Cierre[t])`.
   No se cambia desde este módulo.

4. DIFERENCIA ENTRE OBJETIVO Y P&L DE LA ESTRATEGIA:

   - El modelo predice `rendimiento_log[t+1] = log(Cierre[t+1]/Cierre[t])`,
     posición desde el cierre de t hasta el cierre de t+1.
   - La estrategia del backtesting entra en la APERTURA de t+1 y sale en
     el CIERRE de t+1. El P&L real NO es `rendimiento_log[t+1]`, sino el
     retorno de Apertura[t+1] a Cierre[t+1], neto de comisiones y slippage.
   - `calcular_rendimiento_real_operacion` implementa el cálculo correcto.
   - Alinear el objetivo del modelo con el P&L real de la estrategia
     requiere reentrenar en Colab con
     `target = log(Cierre[t+1] / Apertura[t+1])`. Ese cambio NO se hace
     aquí.

5. `cargar_datos_precios` NO elimina duplicados silenciosamente.

6. Las validaciones numéricas son estrictas: desviaciones del escalador
   estrictamente positivas, ausencia de NaN e infinitos en ventanas,
   salidas del modelo y parámetros de P&L, fechas válidas y ordenadas,
   dimensiones coherentes entre datos, escalador y modelo.

7. Este módulo no hace ninguna suposición sobre la equivalencia entre
   BTC-USD y BTC/USDT de MEXC.
"""
import json
import math
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd
import tensorflow as tf

# ---------------------------------------------------------------------------
# Rutas y constantes
# ---------------------------------------------------------------------------
RAIZ = Path(__file__).resolve().parent.parent
DIR_DATOS = RAIZ / "data"
DIR_MODELOS = RAIZ / "models"

ARCHIVO_PRECIOS = DIR_DATOS / "btc_usdt_diario.csv"
ARCHIVO_ESCALADOR = DIR_DATOS / "parametros_escalador.json"
ARCHIVO_MODELO = DIR_MODELOS / "lstm_btc.h5"

COLUMNA_FECHA = "fecha"
COLUMNA_OBJETIVO = "rendimiento_log"


# ---------------------------------------------------------------------------
# Utilidades internas de validación
# ---------------------------------------------------------------------------
def _formas_compatibles(forma_a, forma_b) -> bool:
    """
    Compara dos formas respetando la semántica de Keras: `None` es comodín.
    """
    if len(forma_a) != len(forma_b):
        return False
    for dim_a, dim_b in zip(forma_a, forma_b):
        if dim_a is None or dim_b is None:
            continue
        if dim_a != dim_b:
            return False
    return True


def _validar_escalar_finito(valor, nombre: str) -> float:
    """
    Convierte `valor` a float y verifica que sea finito. Lanza `ValueError`
    si es NaN, infinito o no convertible.
    """
    try:
        v = float(valor)
    except (TypeError, ValueError) as e:
        raise ValueError(
            f"'{nombre}' debe ser numérico. Recibido: {valor!r}. Error: {e}"
        )
    if not math.isfinite(v):
        raise ValueError(
            f"'{nombre}' debe ser finito. Recibido: {v}"
        )
    return v


def _validar_parametros_escalador(parametros: dict) -> None:
    """
    Verifica que el JSON del escalador tenga la estructura esperada.
    Incluye validaciones numéricas estrictas.
    """
    claves_requeridas = {"media", "desviacion", "ventana", "caracteristicas"}
    faltantes = claves_requeridas - set(parametros.keys())
    if faltantes:
        raise ValueError(
            f"El archivo de parámetros del escalador no contiene las claves: "
            f"{sorted(faltantes)}"
        )

    caracteristicas = parametros["caracteristicas"]
    media = parametros["media"]
    desviacion = parametros["desviacion"]
    ventana = parametros["ventana"]

    if not isinstance(caracteristicas, list) or not caracteristicas:
        raise ValueError(
            "El campo 'caracteristicas' debe ser una lista no vacía."
        )
    if not isinstance(media, list) or not isinstance(desviacion, list):
        raise ValueError(
            "Los campos 'media' y 'desviacion' deben ser listas."
        )
    if len(media) != len(caracteristicas) or len(desviacion) != len(caracteristicas):
        raise ValueError(
            f"Las longitudes no coinciden: caracteristicas={len(caracteristicas)}, "
            f"media={len(media)}, desviacion={len(desviacion)}."
        )
    if not isinstance(ventana, int) or ventana <= 0:
        raise ValueError(
            f"El campo 'ventana' debe ser un entero positivo. Recibido: {ventana}"
        )

    try:
        media_arr = np.asarray(media, dtype=np.float64)
        desv_arr = np.asarray(desviacion, dtype=np.float64)
    except (TypeError, ValueError) as e:
        raise ValueError(
            f"Los campos 'media' y 'desviacion' deben contener números. "
            f"Error: {e}"
        )

    if not np.all(np.isfinite(media_arr)):
        raise ValueError("El campo 'media' contiene NaN o infinitos.")
    if not np.all(np.isfinite(desv_arr)):
        raise ValueError("El campo 'desviacion' contiene NaN o infinitos.")
    if np.any(desv_arr <= 0):
        raise ValueError(
            f"Ninguna desviación del escalador puede ser menor o igual a cero. "
            f"Recibido: {desviacion}"
        )


def _validar_dataframe_precios(df: pd.DataFrame, parametros: dict) -> None:
    """
    Verifica estructura, fechas, orden, ausencia de duplicados y
    ausencia de NaN/infinitos en las features.
    """
    if COLUMNA_FECHA not in df.columns:
        raise ValueError(
            f"El CSV de precios no contiene la columna '{COLUMNA_FECHA}'."
        )
    if not pd.api.types.is_datetime64_any_dtype(df[COLUMNA_FECHA]):
        raise ValueError(
            f"La columna '{COLUMNA_FECHA}' debe ser de tipo fecha. "
            f"Tipo actual: {df[COLUMNA_FECHA].dtype}"
        )
    if df[COLUMNA_FECHA].isna().any():
        raise ValueError(
            f"La columna '{COLUMNA_FECHA}' contiene fechas inválidas (NaT)."
        )
    if df[COLUMNA_FECHA].duplicated().any():
        raise ValueError(
            f"La columna '{COLUMNA_FECHA}' contiene fechas duplicadas."
        )
    if not df[COLUMNA_FECHA].is_monotonic_increasing:
        raise ValueError(
            f"La columna '{COLUMNA_FECHA}' no está ordenada de forma ascendente."
        )

    caracteristicas = parametros["caracteristicas"]
    faltantes = [c for c in caracteristicas if c not in df.columns]
    if faltantes:
        raise ValueError(
            f"El CSV de precios no contiene las columnas requeridas por el "
            f"escalador: {faltantes}. Columnas disponibles: {list(df.columns)}"
        )

    for col in caracteristicas:
        if not pd.api.types.is_numeric_dtype(df[col]):
            raise ValueError(
                f"La columna '{col}' debe ser numérica. "
                f"Tipo actual: {df[col].dtype}"
            )
        if df[col].isna().any():
            primeras = df.loc[df[col].isna(), COLUMNA_FECHA].head(3).tolist()
            raise ValueError(
                f"La columna '{col}' contiene NaN. "
                f"Primeras fechas afectadas: {primeras}"
            )
        valores = df[col].to_numpy(dtype=np.float64, na_value=np.nan)
        if not np.all(np.isfinite(valores)):
            raise ValueError(f"La columna '{col}' contiene infinitos.")


def _validar_forma_modelo(modelo) -> tuple:
    """Devuelve la forma de entrada del modelo como una tupla normalizada."""
    forma = getattr(modelo, "input_shape", None)
    if forma is None:
        raise ValueError(
            "No se pudo determinar `input_shape` del modelo cargado."
        )
    if isinstance(forma, list):
        forma = forma[0]
    return tuple(forma)


def _validar_compatibilidad_modelo(modelo, parametros: dict) -> None:
    """
    Verifica que la forma de entrada del modelo coincida con la ventana y
    el número de features del escalador.
    """
    ventana = parametros["ventana"]
    n_features = len(parametros["caracteristicas"])
    forma_esperada = (None, ventana, n_features)
    forma_modelo = _validar_forma_modelo(modelo)

    if not _formas_compatibles(forma_modelo, forma_esperada):
        raise ValueError(
            f"El modelo espera una entrada de forma {forma_modelo}, "
            f"pero el escalador indica ventana={ventana} y "
            f"n_features={n_features} (forma esperada {forma_esperada}). "
            f"Revisa que el modelo y el JSON del escalador correspondan al "
            f"mismo entrenamiento."
        )


def _validar_ventana_finita(ventana: np.ndarray, contexto: str) -> None:
    """Verifica que la ventana cruda no contenga NaN ni infinitos."""
    if not np.all(np.isfinite(ventana)):
        raise ValueError(
            f"La ventana a escalar contiene NaN o infinitos ({contexto}). "
            f"Revisa el CSV en las fechas involucradas."
        )


def _validar_ventana_escalada_finita(ventana_escalada: np.ndarray) -> None:
    """
    Verifica que la ventana escalada que se va a pasar al modelo no
    contenga NaN ni infinitos. Distingue entre NaN e inf en el mensaje.
    """
    if not np.all(np.isfinite(ventana_escalada)):
        total = ventana_escalada.size
        n_nan = int(np.isnan(ventana_escalada).sum())
        n_inf = int(np.isinf(ventana_escalada).sum())
        raise ValueError(
            f"La ventana escalada contiene valores no finitos: "
            f"{n_nan} NaN y {n_inf} infinitos de {total} elementos. "
            f"Revisa la construcción de la ventana antes de predecir."
        )


# ---------------------------------------------------------------------------
# API pública: carga
# ---------------------------------------------------------------------------
def cargar_datos_precios() -> pd.DataFrame:
    """
    Carga el histórico diario desde el CSV.

    Normaliza la columna de fecha a tipo datetime, ordena por fecha
    ascendente, y NO elimina duplicados: si los hay, lanza `ValueError`
    indicando cuántos y algunos ejemplos.
    """
    if not ARCHIVO_PRECIOS.exists():
        raise FileNotFoundError(
            f"No se encontró el archivo de precios en {ARCHIVO_PRECIOS}"
        )
    df = pd.read_csv(ARCHIVO_PRECIOS, parse_dates=[COLUMNA_FECHA])
    df = df.sort_values(COLUMNA_FECHA).reset_index(drop=True)

    if df[COLUMNA_FECHA].isna().any():
        raise ValueError(
            "El CSV contiene fechas inválidas (NaT). Revisa el archivo."
        )

    if df[COLUMNA_FECHA].duplicated().any():
        duplicadas = df.loc[df[COLUMNA_FECHA].duplicated(keep=False), COLUMNA_FECHA]
        n_duplicadas = int(df[COLUMNA_FECHA].duplicated().sum())
        ejemplos = sorted({d.date().isoformat() for d in duplicadas.head(10)})
        raise ValueError(
            f"El CSV contiene {n_duplicadas} fechas duplicadas. "
            f"Ejemplos: {ejemplos}. "
            f"Corrige el archivo en origen antes de continuar."
        )

    return df


def cargar_parametros_escalador() -> dict:
    """Carga y valida los parámetros del escalador calculados en Colab."""
    if not ARCHIVO_ESCALADOR.exists():
        raise FileNotFoundError(
            f"No se encontró el archivo del escalador en {ARCHIVO_ESCALADOR}"
        )
    with open(ARCHIVO_ESCALADOR, "r", encoding="utf-8") as f:
        parametros = json.load(f)
    _validar_parametros_escalador(parametros)
    return parametros


def cargar_modelo_lstm():
    """Carga el modelo LSTM entrenado desde el archivo .h5."""
    if not ARCHIVO_MODELO.exists():
        raise FileNotFoundError(
            f"No se encontró el modelo en {ARCHIVO_MODELO}"
        )
    return tf.keras.models.load_model(ARCHIVO_MODELO, compile=False)


def validar_coherencia_modelo_escalador(modelo, parametros: dict) -> None:
    """Valida que el modelo y el escalador sean compatibles."""
    _validar_compatibilidad_modelo(modelo, parametros)


# ---------------------------------------------------------------------------
# API pública: preparación de ventanas
# ---------------------------------------------------------------------------
def _escalar_ventana(ventana_cruda: np.ndarray, parametros: dict) -> np.ndarray:
    """
    Aplica la estandarización (x - media) / desviacion a una ventana cruda
    de forma (ventana, n_features). Devuelve la misma forma, con float64.
    """
    ventana = parametros["ventana"]
    n_features = len(parametros["caracteristicas"])

    if ventana_cruda.shape != (ventana, n_features):
        raise ValueError(
            f"Forma inesperada de la ventana cruda: {ventana_cruda.shape}. "
            f"Esperada: ({ventana}, {n_features})."
        )

    media = np.array(parametros["media"], dtype=np.float64)
    desviacion = np.array(parametros["desviacion"], dtype=np.float64)
    return (ventana_cruda.astype(np.float64) - media) / desviacion


def preparar_ultima_ventana(df: pd.DataFrame, parametros: dict) -> np.ndarray:
    """
    Devuelve la ventana de los últimos N días estandarizada, con forma
    (1, ventana, n_features).

    El modelo actual predice `rendimiento_log[t+1] = log(Cierre[t+1]/Cierre[t])`.
    """
    _validar_dataframe_precios(df, parametros)

    ventana = parametros["ventana"]
    caracteristicas = parametros["caracteristicas"]

    if len(df) < ventana:
        raise ValueError(
            f"Datos insuficientes: se necesitan al menos {ventana} filas, "
            f"hay {len(df)}."
        )

    reciente = df[caracteristicas].tail(ventana).to_numpy(dtype=np.float64)
    _validar_ventana_finita(
        reciente,
        contexto=f"última ventana, desde {df[COLUMNA_FECHA].iloc[-ventana].date()} "
                  f"hasta {df[COLUMNA_FECHA].iloc[-1].date()}"
    )
    escalada = _escalar_ventana(reciente, parametros)
    return escalada.reshape(1, ventana, len(caracteristicas))


def preparar_ventana_para_fecha(
    df: pd.DataFrame,
    parametros: dict,
    fecha_objetivo,
) -> Optional[np.ndarray]:
    """
    Construye la ventana que termina en `fecha_objetivo` (inclusive) y la
    devuelve estandarizada con forma (1, ventana, n_features).

    ALINEACIÓN TEMPORAL:

    - La ventana contiene las filas [t - ventana + 1, ..., t], donde t es
      `fecha_objetivo`.
    - El modelo actual predice `rendimiento_log[t+1] = log(Cierre[t+1]/Cierre[t])`.
    - Si la estrategia entra en Apertura[t+1] y sale en Cierre[t+1], el P&L
      real NO es `rendimiento_log[t+1]`; ver
      `calcular_rendimiento_real_operacion`.
    - Esta ventana no usa información futura: solo contiene datos hasta t.

    Devuelve `None` si no hay suficientes filas antes (o en) `fecha_objetivo`.
    """
    _validar_dataframe_precios(df, parametros)

    ventana = parametros["ventana"]
    caracteristicas = parametros["caracteristicas"]

    fecha_objetivo = pd.Timestamp(fecha_objetivo)
    if fecha_objetivo.tz is not None:
        fecha_objetivo = fecha_objetivo.tz_localize(None)

    mascara = df[COLUMNA_FECHA] <= fecha_objetivo
    df_filtrado = df.loc[mascara]

    if len(df_filtrado) < ventana:
        return None

    reciente = df_filtrado[caracteristicas].tail(ventana).to_numpy(dtype=np.float64)
    fecha_inicio = df_filtrado[COLUMNA_FECHA].iloc[-ventana].date()
    _validar_ventana_finita(
        reciente,
        contexto=f"ventana hasta {fecha_objetivo.date()}, desde {fecha_inicio}"
    )
    escalada = _escalar_ventana(reciente, parametros)
    return escalada.reshape(1, ventana, len(caracteristicas))


# ---------------------------------------------------------------------------
# API pública: predicción (una sola observación)
# ---------------------------------------------------------------------------
def predecir_siguiente_rendimiento(
    modelo,
    ventana_escalada: np.ndarray,
    parametros: Optional[dict] = None,
    target_estandarizado: bool = False,
) -> float:
    """
    Ejecuta el modelo LSTM sobre UNA SOLA ventana y devuelve la predicción
    de `rendimiento_log[t+1] = log(Cierre[t+1]/Cierre[t])`.

    CONTRATO: la forma de `ventana_escalada` debe ser exactamente
    `(1, ventana, n_features)`.

    VALIDACIONES:

    - La forma debe tener batch = 1.
    - La forma debe ser compatible con `modelo.input_shape` (None = comodín).
    - La ventana debe contener solo valores finitos (sin NaN ni inf).
    - La salida del modelo debe ser exactamente un valor numérico finito.
      Si el modelo devuelve varias salidas, se lanza `ValueError` en lugar
      de tomar el primer elemento silenciosamente.
    - Si se pasa `parametros`, se valida coherencia modelo↔escalador.
    - Si `target_estandarizado=True`, se valida que `media_target` y
      `desviacion_target` existan, sean finitos y que
      `desviacion_target > 0`, antes de desestandarizar.

    IMPORTANTE: el valor devuelto es el objetivo del modelo, no el P&L de
    una operación ejecutada en apertura. Para el P&L real, ver
    `calcular_rendimiento_real_operacion`.
    """
    forma_recibida = tuple(ventana_escalada.shape)

    # 1. Contrato: una sola observación
    if len(forma_recibida) != 3 or forma_recibida[0] != 1:
        raise ValueError(
            f"Esta función procesa UNA SOLA ventana con forma "
            f"(1, ventana, n_features). Recibida: {forma_recibida}. "
            f"Para predicción en lote, usa una función específica."
        )

    # 2. Compatibilidad con el modelo
    forma_modelo = _validar_forma_modelo(modelo)
    if not _formas_compatibles(forma_recibida, forma_modelo):
        raise ValueError(
            f"Forma de ventana incompatible con el modelo. "
            f"Modelo espera: {forma_modelo}. Recibida: {forma_recibida}. "
            f"Las dimensiones dinámicas del modelo (None) se aceptan con "
            f"cualquier tamaño."
        )

    # 3. Coherencia modelo↔escalador si hay parámetros
    if parametros is not None:
        _validar_compatibilidad_modelo(modelo, parametros)

    # 4. Validar que la ventana de entrada sea finita
    if not np.all(np.isfinite(ventana_escalada)):
        total = ventana_escalada.size
        n_nan = int(np.isnan(ventana_escalada).sum())
        n_inf = int(np.isinf(ventana_escalada).sum())
        raise ValueError(
            f"La ventana de entrada contiene valores no finitos: "
            f"{n_nan} NaN y {n_inf} infinitos de {total} elementos. "
            f"Revisa la construcción de la ventana antes de predecir."
        )

    # 5. Predicción
    prediccion_cruda = modelo.predict(ventana_escalada, verbose=0)
    salida = np.asarray(prediccion_cruda)

    # 6. Validar la salida: exactamente un elemento, numérico y finito
    if salida.size != 1:
        raise ValueError(
            f"El modelo devolvió una salida de forma {salida.shape} con "
            f"{salida.size} elementos. Se esperaba exactamente 1. "
            f"Esta función no acepta salidas múltiples ni lotes en la "
            f"salida. Revisa la arquitectura del modelo."
        )
    valor = float(salida.reshape(-1)[0])
    if not math.isfinite(valor):
        raise ValueError(
            f"El modelo devolvió un valor no finito: {valor}. "
            f"Revisa el entrenamiento y la estabilidad numérica."
        )

    # 7. Desestandarización del target si aplica
    if target_estandarizado:
        if parametros is None:
            raise ValueError(
                "Si `target_estandarizado=True`, debes pasar `parametros` "
                "con `media_target` y `desviacion_target`."
            )
        if "media_target" not in parametros or "desviacion_target" not in parametros:
            raise ValueError(
                "El JSON del escalador no contiene `media_target` y "
                "`desviacion_target`. Añádelos si entrenaste con target "
                "estandarizado."
            )

        media_target = _validar_escalar_finito(
            parametros["media_target"], "media_target"
        )
        desviacion_target = _validar_escalar_finito(
            parametros["desviacion_target"], "desviacion_target"
        )
        if desviacion_target <= 0:
            raise ValueError(
                f"'desviacion_target' debe ser estrictamente positiva. "
                f"Recibido: {desviacion_target}"
            )

        valor = valor * desviacion_target + media_target

    return valor


def predecir_para_fecha(
    modelo,
    df: pd.DataFrame,
    parametros: dict,
    fecha_objetivo,
    target_estandarizado: bool = False,
) -> Optional[float]:
    """
    Combina `preparar_ventana_para_fecha` y `predecir_siguiente_rendimiento`.

    Devuelve la predicción de `rendimiento_log[t+1] = log(Cierre[t+1]/Cierre[t])`
    para `t = fecha_objetivo`, o `None` si no hay suficientes filas antes.

    IMPORTANTE PARA EL BACKTESTING: este valor es el OBJETIVO del modelo,
    NO el P&L real de la operación. Si la estrategia entra en Apertura[t+1]
    y sale en Cierre[t+1], el P&L real debe calcularse con
    `calcular_rendimiento_real_operacion(apertura_t1, cierre_t1, ...)`.
    """
    ventana = preparar_ventana_para_fecha(df, parametros, fecha_objetivo)
    if ventana is None:
        return None
    return predecir_siguiente_rendimiento(
        modelo, ventana, parametros=parametros,
        target_estandarizado=target_estandarizado,
    )


# ---------------------------------------------------------------------------
# API pública: P&L real de una operación intradía
# ---------------------------------------------------------------------------
def calcular_rendimiento_real_operacion(
    apertura: float,
    cierre: float,
    tasa_comision_compra: float = 0.0,
    tasa_comision_venta: float = 0.0,
    slippage: float = 0.0,
) -> float:
    """
    Calcula el P&L real neto de una operación LONG que abre en la apertura
    de un día y cierra en el cierre del mismo día.

    Fórmula correcta (retorno simple neto):

        pnl_neto = (
            cierre * (1 - slippage) * (1 - tasa_comision_venta)
        ) / (
            apertura * (1 + slippage) * (1 + tasa_comision_compra)
        ) - 1

    En la compra, el slippage encarece la entrada y la comisión se suma al
    coste. En la venta, el slippage abarata la salida y la comisión se
    resta del ingreso.

    Todas las entradas se validan como números finitos. Los rangos lógicos
    también se verifican: 0 <= tasa < 1, 0 <= slippage < 1, precios > 0.

    Diferencia con `rendimiento_log[t+1]`:

    - `rendimiento_log[t+1] = log(Cierre[t+1]/Cierre[t])` es el objetivo
      del modelo actual.
    - Esta función devuelve el P&L real de una operación ejecutada en
      Apertura[t+1] y cerrada en Cierre[t+1], neto de costos.
    """
    apertura = _validar_escalar_finito(apertura, "apertura")
    cierre = _validar_escalar_finito(cierre, "cierre")
    tasa_comision_compra = _validar_escalar_finito(
        tasa_comision_compra, "tasa_comision_compra"
    )
    tasa_comision_venta = _validar_escalar_finito(
        tasa_comision_venta, "tasa_comision_venta"
    )
    slippage = _validar_escalar_finito(slippage, "slippage")

    if apertura <= 0:
        raise ValueError(f"apertura debe ser positiva. Recibido: {apertura}")
    if cierre <= 0:
        raise ValueError(f"cierre debe ser positiva. Recibido: {cierre}")
    if not (0 <= tasa_comision_compra < 1):
        raise ValueError(
            f"tasa_comision_compra fuera de rango [0, 1): {tasa_comision_compra}"
        )
    if not (0 <= tasa_comision_venta < 1):
        raise ValueError(
            f"tasa_comision_venta fuera de rango [0, 1): {tasa_comision_venta}"
        )
    if not (0 <= slippage < 1):
        raise ValueError(f"slippage fuera de rango [0, 1): {slippage}")

    coste_entrada = apertura * (1.0 + slippage) * (1.0 + tasa_comision_compra)
    ingreso_salida = cierre * (1.0 - slippage) * (1.0 - tasa_comision_venta)
    pnl_neto = (ingreso_salida / coste_entrada) - 1.0
    return float(pnl_neto)


# ---------------------------------------------------------------------------
# API pública: señales
# ---------------------------------------------------------------------------
def calcular_senal(
    rendimiento_predicho: float,
    umbral_compra: float = 0.002,
    umbral_venta: float = -0.002,
) -> str:
    """
    Convierte la predicción en una señal BUY, SELL o HOLD.

    Devuelve la señal del MODELO, no la acción sugerida para la cuenta.
    """
    if rendimiento_predicho > umbral_compra:
        return "BUY"
    elif rendimiento_predicho < umbral_venta:
        return "SELL"
    else:
        return "HOLD"