"""
Aplicación interactiva de PAPER TRADING con señales generadas por un modelo LSTM.
Todos los módulos están conectados a datos y predicciones reales.
"""
import streamlit as st
import pandas as pd
import numpy as np
import plotly.graph_objects as go
from plotly.subplots import make_subplots
from datetime import datetime
from pathlib import Path

from modulos.cargador_datos import (
    cargar_datos_precios, cargar_parametros_escalador, cargar_modelo_lstm,
    preparar_ultima_ventana, predecir_siguiente_rendimiento, calcular_senal
)
from modulos.motor_simulacion import CuentaSimulada
from modulos.registro_auditoria import registrar_decision, cargar_registros

st.set_page_config(
    page_title="QuantLab BTC | PAPER TRADING",
    layout="wide",
    page_icon="📈"
)

# ---------- Recursos en caché ----------
@st.cache_resource
def obtener_modelo():
    return cargar_modelo_lstm()

@st.cache_data
def obtener_datos():
    return cargar_datos_precios()

@st.cache_data
def obtener_escalador():
    return cargar_parametros_escalador()

# ---------- Estado de la sesión ----------
if 'cuenta' not in st.session_state:
    st.session_state.cuenta = CuentaSimulada(capital_inicial=10000.0)

modelo = obtener_modelo()
df = obtener_datos()
parametros = obtener_escalador()
cuenta = st.session_state.cuenta

# Predicción y señal actuales
ventana_escalada = preparar_ultima_ventana(df, parametros)
prediccion = predecir_siguiente_rendimiento(modelo, ventana_escalada)

precio_actual = float(df['cierre'].iloc[-1])
fecha_actual = df['fecha'].iloc[-1].strftime('%Y-%m-%d')

# ---------- Barra lateral ----------
with st.sidebar:
    st.title("QuantLab BTC")
    st.caption("PAPER TRADING · Motor de señales LSTM")
    st.divider()

    capital_usuario = st.number_input(
        "Capital virtual (USDT)", min_value=1000.0,
        value=float(cuenta.capital_inicial), step=1000.0
    )
    if st.button("Reiniciar cuenta", use_container_width=True):
        st.session_state.cuenta = CuentaSimulada(capital_inicial=capital_usuario)
        st.rerun()

    st.divider()
    umbral_compra = st.slider(
        "Umbral BUY (rendimiento predicho)", 0.0, 0.02, 0.002, 0.0005, format="%.4f"
    )
    umbral_venta = st.slider(
        "Umbral SELL (rendimiento predicho)", -0.02, 0.0, -0.002, 0.0005, format="%.4f"
    )
    comision_pct = st.slider("Comisión (%)", 0.0, 0.5, 0.1, 0.05)
    cuenta.tasa_comision = comision_pct / 100

    st.divider()
    st.metric("Modelo", "LSTM (ventana 30 días)")
    st.metric("Días de datos", f"{len(df)}")
    st.metric("Último precio", f"${precio_actual:,.2f}")

# Recalcular señal con los umbrales de la barra lateral
senal = calcular_senal(prediccion, umbral_compra, umbral_venta)

# ---------- Pestañas principales ----------
(tab_resumen, tab_mercado, tab_escaner, tab_operaciones,
 tab_estrategia, tab_auditoria, tab_sistema) = st.tabs([
    "📊 Resumen", "📈 Mercado", "🔍 Escáner", "💼 Operaciones",
    "⚙️ Estrategia", "📋 Auditoría", "🔧 Sistema"
])

# ========== RESUMEN ==========
with tab_resumen:
    capital = cuenta.capital_total(precio_actual)
    ganancia = capital - cuenta.capital_inicial
    rentabilidad = (capital / cuenta.capital_inicial - 1) * 100

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Capital total", f"${capital:,.2f}", delta=f"{rentabilidad:+.2f}%")
    c2.metric("Efectivo disponible", f"${cuenta.efectivo:,.2f}")
    c3.metric("BTC en posición", f"{cuenta.cantidad_btc:.6f} BTC")
    c4.metric("Predicción LSTM", f"{prediccion*100:.3f}%", delta=senal)

    st.divider()
    col_izq, col_der = st.columns([2, 1])

    with col_izq:
        st.subheader("Curva de capital")
        if len(cuenta.historial_capital) > 0:
            historial = pd.DataFrame(cuenta.historial_capital)
            historial['marca_tiempo'] = pd.to_datetime(historial['marca_tiempo'])
            fig = go.Figure()
            fig.add_trace(go.Scatter(
                x=historial['marca_tiempo'], y=historial['capital'],
                mode='lines', name='Capital',
                line=dict(color='#00d4aa', width=2)
            ))
            fig.add_hline(
                y=cuenta.capital_inicial, line_dash="dash",
                line_color="gray", annotation_text="Capital inicial"
            )
            fig.update_layout(
                template='plotly_dark', height=350,
                margin=dict(l=20, r=20, t=20, b=20)
            )
            st.plotly_chart(fig, use_container_width=True)
        else:
            st.info("Aún no hay operaciones. Ejecuta la primera desde la pestaña Estrategia.")

    with col_der:
        st.subheader("Últimas señales")
        registros = cargar_registros()[-5:]
        if registros:
            for r in reversed(registros):
                st.caption(
                    f"{r['marca_tiempo'][:16]} · {r['senal']} · "
                    f"predicción={r['prediccion']*100:.3f}%"
                )
        else:
            st.caption("Sin registros aún.")

# ========== MERCADO ==========
with tab_mercado:
    st.subheader("BTC/USDT · Datos diarios")
    fig = make_subplots(
        rows=2, cols=1, shared_xaxes=True,
        vertical_spacing=0.03, row_heights=[0.7, 0.3]
    )
    fig.add_trace(
        go.Candlestick(
            x=df['fecha'], open=df['apertura'], high=df['maximo'],
            low=df['minimo'], close=df['cierre'], name='OHLC'
        ), row=1, col=1
    )
    fig.add_trace(
        go.Bar(
            x=df['fecha'], y=df['volumen'], name='Volumen',
            marker_color='rgba(0,212,170,0.4)'
        ), row=2, col=1
    )
    fig.update_layout(
        template='plotly_dark', height=500,
        xaxis_rangeslider_visible=False,
        margin=dict(l=20, r=20, t=20, b=20)
    )
    st.plotly_chart(fig, use_container_width=True)

    st.subheader("Rendimientos logarítmicos diarios")
    fig2 = go.Figure()
    fig2.add_trace(go.Scatter(
        x=df['fecha'], y=df['rendimiento_log'],
        mode='lines', line=dict(color='#00d4aa', width=1)
    ))
    fig2.add_hline(y=0, line_dash="dash", line_color="gray")
    fig2.update_layout(
        template='plotly_dark', height=250,
        margin=dict(l=20, r=20, t=20, b=20)
    )
    st.plotly_chart(fig2, use_container_width=True)

# ========== ESCÁNER ==========
with tab_escaner:
    st.subheader("Oportunidad actual del modelo")
    c1, c2, c3 = st.columns(3)
    c1.metric("Fecha", fecha_actual)
    c2.metric("Precio", f"${precio_actual:,.2f}")
    c3.metric("Señal", senal, delta=f"pred {prediccion*100:.3f}%")

    if senal == "BUY":
        st.success(
            f"🟢 Señal de COMPRA: rendimiento esperado {prediccion*100:.3f}% "
            f"supera el umbral {umbral_compra*100:.3f}%"
        )
    elif senal == "SELL":
        st.error(
            f"🔴 Señal de VENTA: rendimiento esperado {prediccion*100:.3f}% "
            f"está por debajo del umbral {umbral_venta*100:.3f}%"
        )
    else:
        st.warning(
            f"🟡 HOLD: rendimiento esperado {prediccion*100:.3f}% "
            f"dentro de los umbrales"
        )

    st.divider()
    st.subheader("Predicciones vs realidad (últimos 20 días del conjunto de prueba)")
    try:
        ruta_prueba = Path(__file__).parent / "data" / "predicciones_prueba.csv"
        df_prueba = pd.read_csv(ruta_prueba, parse_dates=['fecha'])
        ultimos = df_prueba.tail(20)
        fig3 = go.Figure()
        fig3.add_trace(go.Bar(
            x=ultimos['fecha'], y=ultimos['rendimiento_log'],
            name='Real', marker_color='rgba(255,255,255,0.3)'
        ))
        fig3.add_trace(go.Scatter(
            x=ultimos['fecha'], y=ultimos['prediccion'],
            mode='lines+markers', name='Predicción',
            line=dict(color='#00d4aa')
        ))
        fig3.update_layout(
            template='plotly_dark', height=300,
            margin=dict(l=20, r=20, t=20, b=20)
        )
        st.plotly_chart(fig3, use_container_width=True)
    except FileNotFoundError:
        st.caption("Archivo predicciones_prueba.csv no encontrado. Expórtalo desde Colab.")

# ========== OPERACIONES ==========
with tab_operaciones:
    st.subheader("Historial de operaciones simuladas")
    if cuenta.operaciones:
        filas = []
        for op in cuenta.operaciones:
            filas.append({
                "Fecha": op.marca_tiempo[:16],
                "Lado": op.lado,
                "Precio": f"${op.precio:,.2f}",
                "Cantidad": f"{op.cantidad:.6f}",
                "Comisión": f"${op.comision:.4f}"
            })
        st.dataframe(pd.DataFrame(filas), use_container_width=True, hide_index=True)
    else:
        st.info("Sin operaciones registradas.")

# ========== ESTRATEGIA ==========
with tab_estrategia:
    st.subheader("Ejecución según la señal actual")
    st.write(f"Predicción LSTM: **{prediccion*100:.4f}%** → Señal: **{senal}**")

    col_compra, col_venta, col_hold = st.columns(3)

    with col_compra:
        if st.button("🟢 EJECUTAR BUY", use_container_width=True, type="primary"):
            if cuenta.efectivo >= 10:
                op = cuenta.ejecutar_compra(
                    precio_actual, datetime.utcnow().isoformat(), porcion=0.95
                )
                if op:
                    cuenta.registrar_capital(precio_actual, datetime.utcnow().isoformat())
                    registrar_decision(
                        prediccion, "BUY", precio_actual, "BUY",
                        f"cantidad={op.cantidad:.6f}"
                    )
                    st.success(
                        f"Compra ejecutada: {op.cantidad:.6f} BTC @ ${precio_actual:,.2f}"
                    )
                    st.rerun()
            else:
                st.warning("Efectivo insuficiente para comprar.")

    with col_venta:
        if st.button("🔴 EJECUTAR SELL", use_container_width=True):
            if cuenta.cantidad_btc > 0:
                op = cuenta.ejecutar_venta(
                    precio_actual, datetime.utcnow().isoformat(), porcion=1.0
                )
                if op:
                    cuenta.registrar_capital(precio_actual, datetime.utcnow().isoformat())
                    registrar_decision(
                        prediccion, "SELL", precio_actual, "SELL",
                        f"cantidad={op.cantidad:.6f}"
                    )
                    st.success(
                        f"Venta ejecutada: {op.cantidad:.6f} BTC @ ${precio_actual:,.2f}"
                    )
                    st.rerun()
            else:
                st.warning("No hay BTC en posición para vender.")

    with col_hold:
        if st.button("🟡 REGISTRAR HOLD", use_container_width=True):
            registrar_decision(prediccion, "HOLD", precio_actual, "HOLD", "Decisión manual")
            cuenta.registrar_capital(precio_actual, datetime.utcnow().isoformat())
            st.info("HOLD registrado en auditoría.")
            st.rerun()

    st.divider()
    st.caption(
        "La ejecución usa el precio de cierre más reciente del histórico cargado. "
        "En producción se conectaría a precio en vivo."
    )

# ========== AUDITORÍA ==========
with tab_auditoria:
    st.subheader("Registro de decisiones del modelo")
    registros = cargar_registros()
    if registros:
        df_log = pd.DataFrame(registros)
        df_log['marca_tiempo'] = pd.to_datetime(df_log['marca_tiempo']).dt.strftime('%Y-%m-%d %H:%M')
        st.dataframe(
            df_log.sort_values('marca_tiempo', ascending=False),
            use_container_width=True, hide_index=True
        )
    else:
        st.info("Sin registros de auditoría aún.")

# ========== SISTEMA ==========
with tab_sistema:
    st.subheader("Estado del sistema")
    c1, c2 = st.columns(2)
    with c1:
        st.metric("Modelo LSTM", "✅ Cargado")
        st.metric("Datos históricos", f"✅ {len(df)} días")
        st.metric("Escalador", "✅ Cargado")
        st.metric("Aceleración GPU", "CPU (suficiente para inferencia)")
    with c2:
        st.metric("Modo", "PAPER TRADING")
        st.metric("Comisión actual", f"{cuenta.tasa_comision*100:.2f}%")
        st.metric("Umbral BUY", f"{umbral_compra*100:.3f}%")
        st.metric("Umbral SELL", f"{umbral_venta*100:.3f}%")

    st.divider()
    st.subheader("Métricas de la cuenta")
    capital = cuenta.capital_total(precio_actual)

    rentabilidades = []
    if len(cuenta.historial_capital) > 1:
        serie = pd.Series([p['capital'] for p in cuenta.historial_capital])
        rentabilidades = serie.pct_change().dropna()

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Rentabilidad total", f"{(capital/cuenta.capital_inicial-1)*100:+.2f}%")

    if len(rentabilidades) > 1 and rentabilidades.std() > 0:
        sharpe = rentabilidades.mean() / rentabilidades.std() * np.sqrt(365)
        c2.metric("Sharpe Ratio", f"{sharpe:.3f}")
    else:
        c2.metric("Sharpe Ratio", "N/A")

    if cuenta.historial_capital:
        maximo = max(p['capital'] for p in cuenta.historial_capital)
        drawdown = (capital / maximo - 1) * 100 if maximo > 0 else 0.0
    else:
        drawdown = 0.0
    c3.metric("Drawdown máximo", f"{drawdown:.2f}%")
    c4.metric("Operaciones", len(cuenta.operaciones))

    st.caption("Modo PAPER TRADING exclusivamente. Sin claves API. Sin dinero real.")