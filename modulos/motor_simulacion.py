"""
Motor de simulación de PAPER TRADING.
Gestiona capital virtual, posiciones, operaciones y métricas de desempeño.

Decisiones de diseño relevantes para auditoría académica:

1. Cada operación cerrada (BUY seguido de SELL) registra su P&L neto de
   comisiones en el campo `pnl` de la operación de venta. Esto permite
   calcular win rate, ganancia promedio y pérdida promedio con rigor.

2. La comisión aplicada se guarda por operación (`tasa_comision_aplicada`)
   para que el reporte histórico sea auditable aunque el usuario cambie la
   tasa en la barra lateral.

3. La curva de capital se construye día a día con `avanzar_dia`, NO solo
   cuando el usuario opera. Esto es indispensable para calcular Sharpe
   Ratio y máximo drawdown sobre una serie temporal diaria con
   interpretación financiera.

4. La curva de capital SIEMPRE empieza con un punto que representa el
   capital inicial de la cuenta (marca_tiempo = "inicio"). Así la
   rentabilidad total se mide contra el capital real aportado, no contra
   el capital del primer día operado. Sin este punto, el Sharpe, la
   volatilidad y el drawdown quedan sesgados por la omisión del día 0.

5. `efectivo` se sincroniza automáticamente con `capital_inicial` al crear
   la cuenta, salvo que se pase explícitamente un `efectivo` distinto.
   Esto garantiza que `CuentaSimulada(capital_inicial=5000)` produzca una
   cuenta coherente con 5000 de capital y 5000 de efectivo, sin valores
   por defecto ocultos.

6. `capital_total(precio)` no descuenta la comisión futura de salida. Es
   la convención estándar en paper trading: el P&L real se materializa al
   vender. Se documenta explícitamente para evitar ambigüedad.

7. El P&L de una operación cerrada se calcula como:
       pnl = ingreso_neto_venta - coste_bruto_compra
   donde `coste_bruto_compra` es el efectivo desembolsado en la compra
   (incluyendo la comisión de compra), e `ingreso_neto_venta` es el
   efectivo recibido tras descontar la comisión de venta.

8. Se valida `precio > 0` en compras y ventas para evitar divisiones por
   cero o precios inválidos.
"""
from dataclasses import dataclass, field
from typing import List, Dict, Optional
import math


@dataclass
class Operacion:
    """Representa una operación simulada (compra o venta)."""
    marca_tiempo: str
    lado: str                          # "BUY" o "SELL"
    precio: float
    cantidad: float
    comision: float
    tasa_comision_aplicada: float = 0.0
    pnl: Optional[float] = None        # Solo se rellena al cerrar una posición
    nota: str = ""


@dataclass
class CuentaSimulada:
    """Cuenta virtual con capital, posición en BTC y operaciones."""
    capital_inicial: float = 10000.0
    efectivo: Optional[float] = None   # Si es None, se sincroniza con capital_inicial
    cantidad_btc: float = 0.0
    tasa_comision: float = 0.001
    operaciones: List[Operacion] = field(default_factory=list)
    historial_capital: List[Dict] = field(default_factory=list)

    # ---- estado interno de la posición abierta ----
    _coste_bruto_posicion: float = 0.0  # efectivo desembolsado en la compra abierta
    _cantidad_posicion: float = 0.0     # BTC comprados en la posición abierta

    def __post_init__(self):
        """
        Inicializa el estado de la cuenta de forma coherente:

        1. Sincroniza `efectivo` con `capital_inicial` si no se pasó un
           efectivo explícito. Así, `CuentaSimulada(capital_inicial=5000)`
           produce `efectivo = 5000`, sin arrastrar el valor por defecto
           de 10,000.

        2. Inicializa la curva de capital con el punto de partida real.
           Este punto es imprescindible para que la primera rentabilidad
           diaria se calcule contra el capital inicial aportado y no
           contra el capital del primer día operado.
        """
        # 1. Sincronizar efectivo con capital_inicial
        if self.efectivo is None:
            self.efectivo = self.capital_inicial

        # 2. Arrancar la curva de capital en el punto inicial real
        if not self.historial_capital:
            self.historial_capital.append({
                "marca_tiempo": "inicio",
                "capital": self.capital_inicial,
                "precio": None,
                "efectivo": self.efectivo,
                "btc": self.cantidad_btc,
                "en_posicion": False,
            })

    # ------------------------------------------------------------------
    # Operaciones
    # ------------------------------------------------------------------
    def ejecutar_compra(self, precio: float, marca_tiempo: str, porcion: float = 1.0):
        """
        Invierte una porción del efectivo disponible en BTC.

        Devuelve el objeto `Operacion` creado o `None` si no se ejecutó.
        """
        if precio <= 0:
            raise ValueError(f"Precio inválido para compra: {precio}")
        if not (0 < porcion <= 1):
            raise ValueError(f"Porción inválida para compra: {porcion}")

        gasto = self.efectivo * porcion
        if gasto < 1.0:
            return None

        comision = gasto * self.tasa_comision
        gasto_neto = gasto - comision
        cantidad = gasto_neto / precio

        self.efectivo -= gasto
        self.cantidad_btc += cantidad

        # Acumular información de la posición abierta (puede haber varias compras)
        self._coste_bruto_posicion += gasto
        self._cantidad_posicion += cantidad

        operacion = Operacion(
            marca_tiempo=marca_tiempo,
            lado="BUY",
            precio=precio,
            cantidad=cantidad,
            comision=comision,
            tasa_comision_aplicada=self.tasa_comision,
            pnl=None,
        )
        self.operaciones.append(operacion)
        return operacion

    def ejecutar_venta(self, precio: float, marca_tiempo: str, porcion: float = 1.0):
        """
        Vende una porción de la posición actual en BTC.

        Devuelve el objeto `Operacion` creado (con `pnl` calculado si se
        cierra total o parcialmente una posición) o `None` si no se ejecutó.
        """
        if precio <= 0:
            raise ValueError(f"Precio inválido para venta: {precio}")
        if not (0 < porcion <= 1):
            raise ValueError(f"Porción inválida para venta: {porcion}")

        cantidad = self.cantidad_btc * porcion
        if cantidad <= 0:
            return None

        bruto = cantidad * precio
        comision = bruto * self.tasa_comision
        neto = bruto - comision

        # P&L de la porción cerrada
        if self._cantidad_posicion > 0:
            fraccion_cerrada = cantidad / self._cantidad_posicion
        else:
            fraccion_cerrada = 1.0
        coste_cerrado = self._coste_bruto_posicion * fraccion_cerrada
        pnl = neto - coste_cerrado

        # Actualizar posición interna
        self._coste_bruto_posicion -= coste_cerrado
        self._cantidad_posicion -= cantidad
        if self._cantidad_posicion <= 1e-12:
            self._cantidad_posicion = 0.0
            self._coste_bruto_posicion = 0.0

        # Actualizar cuenta
        self.efectivo += neto
        self.cantidad_btc -= cantidad
        if self.cantidad_btc <= 1e-12:
            self.cantidad_btc = 0.0

        operacion = Operacion(
            marca_tiempo=marca_tiempo,
            lado="SELL",
            precio=precio,
            cantidad=cantidad,
            comision=comision,
            tasa_comision_aplicada=self.tasa_comision,
            pnl=pnl,
        )
        self.operaciones.append(operacion)
        return operacion

    # ------------------------------------------------------------------
    # Valoración y curva de capital
    # ------------------------------------------------------------------
    def capital_total(self, precio_actual: float) -> float:
        """
        Devuelve el valor total de la cuenta (efectivo + BTC valorado).

        No descuenta la comisión futura de salida. Ver docstring del módulo.
        """
        return self.efectivo + self.cantidad_btc * precio_actual

    def registrar_capital(self, precio: float, marca_tiempo: str):
        """
        Guarda un punto en el historial para la curva de capital.

        Método heredado. Se mantiene por compatibilidad con el `app.py`
        anterior. El método recomendado para construir una curva diaria es
        `avanzar_dia`.
        """
        self.historial_capital.append({
            "marca_tiempo": marca_tiempo,
            "capital": self.capital_total(precio),
            "precio": precio,
            "efectivo": self.efectivo,
            "btc": self.cantidad_btc,
            "en_posicion": self.cantidad_btc > 0,
        })

    def avanzar_dia(self, fecha: str, precio: float):
        """
        Registra el estado de la cuenta al cierre de un día concreto.

        Debe llamarse una vez por cada día del histórico para construir
        una curva de capital diaria. Es la base correcta para calcular
        Sharpe Ratio, volatilidad y máximo drawdown.
        """
        if precio <= 0:
            raise ValueError(f"Precio inválido al avanzar día: {precio}")
        self.historial_capital.append({
            "marca_tiempo": fecha,
            "capital": self.capital_total(precio),
            "precio": precio,
            "efectivo": self.efectivo,
            "btc": self.cantidad_btc,
            "en_posicion": self.cantidad_btc > 0,
        })

    # ------------------------------------------------------------------
    # Métricas de desempeño
    # ------------------------------------------------------------------
    def operaciones_cerradas(self) -> List[Operacion]:
        """Devuelve las operaciones de venta que cerraron posición (pnl != None)."""
        return [op for op in self.operaciones if op.lado == "SELL" and op.pnl is not None]

    def metricas_desempeno(self) -> Dict:
        """
        Calcula el conjunto de métricas financieras sobre la curva de capital
        diaria registrada en `historial_capital`.

        Requiere que `historial_capital` contenga al menos 2 puntos con
        `capital` para calcular rentabilidades.

        Devuelve un diccionario con:
        - rentabilidad_total: float (fracción, ej. 0.20 = 20%)
        - rentabilidad_porcentual: float (ej. 20.0)
        - volatilidad_anualizada: float (fracción)
        - sharpe_ratio: float (anualizado con 365 días)
        - max_drawdown: float (fracción positiva, ej. 0.15 = 15%)
        - num_operaciones_cerradas: int
        - win_rate: float (fracción)
        - ganancia_promedio: float (en moneda de la cuenta)
        - perdida_promedio: float (en moneda de la cuenta, positiva)
        - exposicion_mercado: float (fracción de días en posición)
        """
        resultado: Dict = {
            "rentabilidad_total": 0.0,
            "rentabilidad_porcentual": 0.0,
            "volatilidad_anualizada": 0.0,
            "sharpe_ratio": 0.0,
            "max_drawdown": 0.0,
            "num_operaciones_cerradas": 0,
            "win_rate": 0.0,
            "ganancia_promedio": 0.0,
            "perdida_promedio": 0.0,
            "exposicion_mercado": 0.0,
        }

        # --- Consistencia de la serie: garantizar que arranca en el capital inicial ---
        if self.historial_capital:
            primer_punto = self.historial_capital[0]
            if primer_punto.get("marca_tiempo") == "inicio":
                primer_punto["capital"] = self.capital_inicial
                primer_punto["efectivo"] = self.capital_inicial
                primer_punto["btc"] = 0.0
                primer_punto["en_posicion"] = False
            else:
                self.historial_capital.insert(0, {
                    "marca_tiempo": "inicio",
                    "capital": self.capital_inicial,
                    "precio": None,
                    "efectivo": self.capital_inicial,
                    "btc": 0.0,
                    "en_posicion": False,
                })

        # --- Curva de capital diaria ---
        if len(self.historial_capital) >= 2:
            capitales = [punto["capital"] for punto in self.historial_capital]
            serie = [c for c in capitales if c > 0]

            if len(serie) >= 2:
                rentabilidades = [
                    (serie[i] / serie[i - 1]) - 1.0
                    for i in range(1, len(serie))
                ]
                n = len(rentabilidades)
                media = sum(rentabilidades) / n
                varianza = sum((r - media) ** 2 for r in rentabilidades) / max(n - 1, 1)
                desviacion = math.sqrt(varianza)

                resultado["rentabilidad_total"] = (serie[-1] / serie[0]) - 1.0
                resultado["rentabilidad_porcentual"] = resultado["rentabilidad_total"] * 100.0
                resultado["volatilidad_anualizada"] = desviacion * math.sqrt(365)

                if desviacion > 0:
                    resultado["sharpe_ratio"] = (media / desviacion) * math.sqrt(365)
                else:
                    resultado["sharpe_ratio"] = 0.0

                max_capital = serie[0]
                max_dd = 0.0
                for c in serie:
                    if c > max_capital:
                        max_capital = c
                    if max_capital > 0:
                        dd = (max_capital - c) / max_capital
                        if dd > max_dd:
                            max_dd = dd
                resultado["max_drawdown"] = max_dd

            dias_totales = len(self.historial_capital)
            dias_en_posicion = sum(
                1 for p in self.historial_capital if p.get("en_posicion", False)
            )
            if dias_totales > 0:
                resultado["exposicion_mercado"] = dias_en_posicion / dias_totales

        # --- Métricas por operación cerrada ---
        cerradas = self.operaciones_cerradas()
        resultado["num_operaciones_cerradas"] = len(cerradas)
        if cerradas:
            ganancias = [op.pnl for op in cerradas if op.pnl > 0]
            perdidas = [-op.pnl for op in cerradas if op.pnl < 0]

            resultado["win_rate"] = len(ganancias) / len(cerradas)
            resultado["ganancia_promedio"] = (
                sum(ganancias) / len(ganancias) if ganancias else 0.0
            )
            resultado["perdida_promedio"] = (
                sum(perdidas) / len(perdidas) if perdidas else 0.0
            )

        return resultado

    # ------------------------------------------------------------------
    # Reinicio
    # ------------------------------------------------------------------
    def reiniciar(self, capital_inicial: float = 10000.0):
        """Reinicia la cuenta al estado inicial con el capital indicado."""
        self.capital_inicial = capital_inicial
        self.efectivo = capital_inicial  # sincronización explícita
        self.cantidad_btc = 0.0
        self.operaciones = []
        self.historial_capital = [{
            "marca_tiempo": "inicio",
            "capital": capital_inicial,
            "precio": None,
            "efectivo": capital_inicial,
            "btc": 0.0,
            "en_posicion": False,
        }]
        self._coste_bruto_posicion = 0.0
        self._cantidad_posicion = 0.0