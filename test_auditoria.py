"""
Prueba de verificación del módulo de auditoría.
Cubre: escritura, lectura, zona horaria, tolerancia a corrupción con
contador, retrocompatibilidad, resumen por señal, y los dos hallazgos
corregidos (campo `detalle` y `cargar_registros_con_estado`).
"""
import json
from modulos import registro_auditoria as audit


def limpiar():
    audit.limpiar_registro()


def probar_escritura_y_lectura():
    limpiar()
    audit.registrar_decision(
        prediccion=0.0042, senal="BUY", precio=30000.0, ejecutado="BUY",
        nota="Prueba de compra", modelo="lstm",
        fuente_precio="cierre_csv", tasa_comision_aplicada=0.001,
    )
    audit.registrar_operacion(
        lado="BUY", precio=30000.0, cantidad=0.31635, comision=9.50,
        tasa_comision_aplicada=0.001, modelo="lstm",
        fuente_precio="cierre_csv", nota="Compra de prueba",
    )
    audit.registrar_evento_sistema("Inicio de sesión", {"capital": 10000})

    registros = audit.cargar_registros()
    assert len(registros) == 3
    assert registros[0]["tipo"] == "decision"
    assert registros[0]["senal"] == "BUY"
    assert registros[1]["tipo"] == "operacion"
    assert registros[2]["tipo"] == "sistema"
    print("OK: escritura y lectura de decisiones, operaciones y eventos")


def probar_zona_horaria_aware():
    limpiar()
    audit.registrar_decision(0.001, "HOLD", 30000.0, "HOLD", "Prueba")
    registros = audit.cargar_registros()
    marca = registros[0]["marca_tiempo"]
    assert "+" in marca or marca.endswith("Z"), f"Marca sin zona horaria: {marca}"
    print(f"OK: marca de tiempo con zona horaria: {marca}")


def probar_tolerancia_a_corrupcion_con_contador():
    """Corrige el hallazgo 2: la lectura debe informar cuántas líneas fallaron."""
    limpiar()
    audit.registrar_decision(0.001, "HOLD", 30000.0, "HOLD", "Buena 1")
    # Línea corrupta a mitad de archivo
    with open(audit.ARCHIVO_LOG, "a", encoding="utf-8") as f:
        f.write('{"marca_tiempo": "2024-01-01T00:00:00Z", "senal": "BUY"\n')  # sin cerrar
    # Línea vacía (no debe contar como corrupta)
    with open(audit.ARCHIVO_LOG, "a", encoding="utf-8") as f:
        f.write("\n")
    audit.registrar_decision(0.002, "BUY", 31000.0, "BUY", "Buena 2")

    registros, estado = audit.cargar_registros_con_estado()
    assert len(registros) == 2, f"Esperaba 2 válidos, obtuve {len(registros)}"
    assert estado["lineas_totales"] == 4, f"Totales esperadas 4, obtuve {estado['lineas_totales']}"
    assert estado["lineas_validas"] == 2
    assert estado["lineas_corruptas"] == 1, f"Corruptas esperadas 1, obtuve {estado['lineas_corruptas']}"
    assert estado["lineas_vacias"] == 1
    assert len(estado["numeros_linea_corruptas"]) == 1
    assert estado["numeros_linea_corruptas"][0] == 2
    print(f"OK: contador de corrupción. Estado: {estado}")

    # Compatibilidad: cargar_registros() sin estado sigue funcionando
    registros_compat = audit.cargar_registros()
    assert len(registros_compat) == 2
    print("OK: cargar_registros() mantiene compatibilidad sin cambios")


def probar_detalle_se_conserva():
    """Corrige el hallazgo 1: el campo `detalle` no debe perderse al leer."""
    limpiar()
    detalle_original = {
        "capital": 10000,
        "umbral_compra": 0.002,
        "umbral_venta": -0.002,
        "modelo": "lstm",
        "notas": "Configuración inicial",
    }
    audit.registrar_evento_sistema("Inicio de sesión", detalle_original)

    registros = audit.cargar_registros()
    assert len(registros) == 1
    r = registros[0]
    assert r["tipo"] == "sistema"
    assert r["detalle"] == detalle_original, (
        f"detalle perdido. Esperado {detalle_original}, obtenido {r['detalle']}"
    )
    print(f"OK: campo `detalle` conservado: {r['detalle']}")


def probar_retrocompatibilidad():
    limpiar()
    registro_antiguo = {
        "marca_tiempo": "2024-01-01T00:00:00",
        "prediccion": 0.005,
        "senal": "BUY",
        "precio": 30000.0,
        "ejecutado": "BUY",
        "nota": "Registro antiguo",
    }
    with open(audit.ARCHIVO_LOG, "w", encoding="utf-8") as f:
        f.write(json.dumps(registro_antiguo) + "\n")

    registros = audit.cargar_registros()
    assert len(registros) == 1
    r = registros[0]
    assert r["senal"] == "BUY"
    assert r["modelo"] is None
    assert r["fuente_precio"] is None
    assert r["tasa_comision_aplicada"] is None
    assert r["detalle"] == {}, "detalle debe ser {} en registros antiguos"
    print("OK: retrocompatibilidad con registros antiguos (detalle={})")


def probar_resumen_por_senal():
    limpiar()
    audit.registrar_decision(0.005, "BUY", 30000, "BUY")
    audit.registrar_decision(0.005, "BUY", 30100, "BUY")
    audit.registrar_decision(-0.003, "SELL", 29000, "SELL")
    audit.registrar_decision(0.0001, "HOLD", 29500, "HOLD")
    audit.registrar_evento_sistema("Evento irrelevante")

    resumen = audit.resumen_por_senal()
    assert resumen["BUY"] == 2
    assert resumen["SELL"] == 1
    assert resumen["HOLD"] == 1
    assert resumen["total"] == 4
    print("OK: resumen por señal")


if __name__ == "__main__":
    probar_escritura_y_lectura()
    probar_zona_horaria_aware()
    probar_tolerancia_a_corrupcion_con_contador()
    probar_detalle_se_conserva()
    probar_retrocompatibilidad()
    probar_resumen_por_senal()
    print("\nTodos los casos pasaron.")
    limpiar()