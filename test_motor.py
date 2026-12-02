"""Comprobaciones manuales de CuentaSimulada, ahora bloqueada para operar."""
from modulos.motor_simulacion import CuentaSimulada
from modulos.motor_simulacion import RiskAuthorizationRequired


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


def probar_ejecucion_bloqueada_sin_risk_manager():
    """La clase heredada no puede cambiar balances mediante llamadas directas."""
    c = CuentaSimulada(capital_inicial=10000)
    before = (c.efectivo, c.cantidad_btc, list(c.operaciones))
    for operation in (
        lambda: c.ejecutar_compra(30000.0, "2024-01-01", porcion=0.95),
        lambda: c.ejecutar_venta(33000.0, "2024-02-01", porcion=1.0),
    ):
        try:
            operation()
        except RiskAuthorizationRequired:
            pass
        else:
            raise AssertionError("la ejecución heredada debía bloquearse")
    assert (c.efectivo, c.cantidad_btc, list(c.operaciones)) == before
    print("OK: BUY/SELL directos bloqueados sin Risk Manager")


if __name__ == "__main__":
    probar_sincronizacion_inicial()
    probar_sincronizacion_por_defecto()
    probar_reinicio_con_capital_distinto()
    probar_efectivo_explicito_distinto()
    probar_ejecucion_bloqueada_sin_risk_manager()
    print("\nTodos los casos pasaron.")
