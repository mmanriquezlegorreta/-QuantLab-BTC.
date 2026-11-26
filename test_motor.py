"""
Prueba de verificación del motor de simulación.
Cubre: sincronización capital_inicial/efectivo, reinicio, y no-regresión
de la lógica de compra/venta/comisiones/P&L.
"""
from modulos.motor_simulacion import CuentaSimulada


def probar_sincronizacion_inicial():
    """Caso 1: crear cuenta con capital_inicial debe sincronizar efectivo."""
    c = CuentaSimulada(capital_inicial=5000)
    assert c.capital_inicial == 5000, f"capital_inicial esperado 5000, obtenido {c.capital_inicial}"
    assert c.efectivo == 5000, f"efectivo esperado 5000, obtenido {c.efectivo}"
    assert c.cantidad_btc == 0, f"cantidad_btc esperado 0, obtenido {c.cantidad_btc}"
    assert c.historial_capital[0]["capital"] == 5000
    assert c.historial_capital[0]["efectivo"] == 5000
    print("OK: sincronización con capital_inicial=5000")


def probar_sincronizacion_por_defecto():
    """Caso 2: sin argumentos, capital y efectivo deben ser 10000."""
    c = CuentaSimulada()
    assert c.capital_inicial == 10000
    assert c.efectivo == 10000
    assert c.cantidad_btc == 0
    assert c.historial_capital[0]["capital"] == 10000
    print("OK: sincronización por defecto (10000)")


def probar_reinicio_con_capital_distinto():
    """Caso 3: reiniciar con capital distinto debe sincronizar efectivo."""
    c = CuentaSimulada(capital_inicial=5000)
    c.ejecutar_compra(precio=30000.0, marca_tiempo="2024-01-01", porcion=1.0)
    c.avanzar_dia("2024-01-01", 30000.0)
    c.reiniciar(7500)
    assert c.capital_inicial == 7500, f"capital_inicial esperado 7500, obtenido {c.capital_inicial}"
    assert c.efectivo == 7500, f"efectivo esperado 7500, obtenido {c.efectivo}"
    assert c.cantidad_btc == 0
    assert len(c.operaciones) == 0
    assert c.historial_capital[0]["capital"] == 7500
    assert c.historial_capital[0]["efectivo"] == 7500
    print("OK: reinicio con capital=7500")


def probar_efectivo_explicito_distinto():
    """Caso 4: si se pasa efectivo explícito, debe respetarse."""
    c = CuentaSimulada(capital_inicial=5000, efectivo=3000)
    assert c.capital_inicial == 5000
    assert c.efectivo == 3000
    print("OK: efectivo explícito respetado")


def probar_no_regresion_compra_venta_pnl():
    """Caso 5: la lógica de compra/venta/comisión/P&L no cambió."""
    c = CuentaSimulada(capital_inicial=10000, tasa_comision=0.001)
    op_c = c.ejecutar_compra(precio=30000.0, marca_tiempo="2024-01-01", porcion=0.95)
    assert op_c is not None
    assert abs(op_c.comision - (10000 * 0.95 * 0.001)) < 1e-9
    assert abs(c.efectivo - (10000 - 9500)) < 1e-9

    op_v = c.ejecutar_venta(precio=33000.0, marca_tiempo="2024-02-01", porcion=1.0)
    assert op_v is not None
    assert op_v.pnl is not None
    assert op_v.pnl > 0, f"P&L esperado positivo, obtenido {op_v.pnl}"

    c.registrar_capital(
    precio=33000.0,
    marca_tiempo="2024-02-01"
    )

    m = c.metricas_desempeno()
    assert m["num_operaciones_cerradas"] == 1
    assert m["win_rate"] == 1.0
    assert m["rentabilidad_total"] > 0
    print(f"OK: no-regresión. P&L de la venta = ${op_v.pnl:.2f}")


if __name__ == "__main__":
    probar_sincronizacion_inicial()
    probar_sincronizacion_por_defecto()
    probar_reinicio_con_capital_distinto()
    probar_efectivo_explicito_distinto()
    probar_no_regresion_compra_venta_pnl()
    print("\nTodos los casos pasaron.")