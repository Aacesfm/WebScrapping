"""Configuración compartida: datos fijos, campos por ley y reglas de validación del simulador."""

URL_SIMULADOR = "https://www.aforebanamex.com.mx/AforeBanamex/#/retirement/informacion"

# Pestaña 1: iguales para todos los clientes (solo cambia la letra del nombre).
PREFIJO_NOMBRE = "MrBanamex"
CORREO = "mrpruebastemporal@gmail.com"
TELEFONO = "5561197215"
FECHA_NACIMIENTO = "01/01/1995"
GENERO = "Masculino"
EDAD_RETIRO = 65

# Pestaña 4 (común a todas las leyes).
CAMPOS_META = [
    # columna, etiqueta en pantalla, generador(i) con i = 0..n-1
    ("meta_mensual", "Meta mensual para tu retiro", lambda i: 5000 + 1000 * i),
    ("ahorro_mensual", "Ahorro mensual adicional (opcional)", lambda i: 50 + 50 * i),
]

_IMSS = [
    ("sueldo", "Sueldo mensual registrado ante el IMSS", lambda i: 6000 + 3000 * i),
    ("semanas", "Semanas cotizadas ante el IMSS", lambda i: 1 if i == 0 else 40 * i),
    ("saldo_retiro", "Saldo de retiro en tu AFORE", lambda i: 10000 * i),
    ("saldo_vivienda", "Saldo de subcuenta de vivienda", lambda i: 1000 * i),
    ("ahorro_voluntario", "Ahorro voluntario acumulado", lambda i: 200 * i),
]

LEYES = {
    "97": {
        "archivo": "datos_ley97.csv",
        "regimen": "IMSS Ley 97",
        "campos": _IMSS,
    },
    "73": {
        "archivo": "datos_ley73.csv",
        "regimen": "IMSS Ley 73",
        "campos": _IMSS,
    },
    "issste": {
        "archivo": "datos_issste.csv",
        "regimen": "ISSSTE",
        "campos": [
            ("sueldo", "Sueldo básico mensual", lambda i: 6000 + 3000 * i),
            # El sitio exige años de cotización < edad (nacido en 1995).
            ("anios_cotizacion", "Años de cotización", lambda i: 1 if i == 0 else 5 * i),
            ("saldo_retiro", "Saldo de ahorro para el retiro", lambda i: 10000 * i),
            ("saldo_vivienda", "Saldo de subcuenta de vivienda", lambda i: 1000 * i),
            ("saldo_solidario", "Saldo de ahorro solidario", lambda i: 500 * i),
            ("bono_pension", "Bono de pensión", lambda i: 2000 * i),
            ("ahorro_voluntario", "Saldo de ahorro voluntario", lambda i: 200 * i),
        ],
        # Selects de la pestaña 3: columna, etiqueta, generador(i) -> texto de la opción.
        "selects": [
            ("porcentaje_solidario", "Porcentaje de ahorro solidario", lambda i: f"{i % 3} %"),
        ],
    },
    "independiente": {
        "archivo": "datos_independiente.csv",
        "regimen": "Independiente",
        "campos": [
            ("saldo_retiro", "Saldo de ahorro para el retiro", lambda i: 10000 * i),
            ("ahorro_voluntario", "Saldo de ahorro voluntario", lambda i: 200 * i),
        ],
    },
}


# Campos donde el 0 NO se puede usar (verificado en perf, 2026-12-03). El resto acepta 0.
# Estos campos no se combinan entre sí: basta un 0 para que el flujo se detenga.
CERO_INVALIDO_META = {"meta_mensual": "Meta fuera de $1,000 - $500,000"}
LEYES["97"]["cero_invalido"] = {"sueldo": "Sueldo IMSS = 0 (Ingresa solo digitos.)"}
LEYES["73"]["cero_invalido"] = {"sueldo": "Sueldo IMSS = 0 (Ingresa solo digitos.)"}
# DEFECTO: el formulario acepta sueldo 0 en ISSSTE, pero el cálculo responde "Solicitud sin confirmar".
# Se espera que el sitio lo rechace como en IMSS; mientras no se corrija, el scraper lo marcará FALLO.
LEYES["issste"]["cero_invalido"] = {"sueldo": "Sueldo ISSSTE = 0 (hoy: error backend 'Solicitud sin confirmar')"}
LEYES["independiente"]["cero_invalido"] = {}


def ceros_invalidos(ley: str) -> dict:
    return {**LEYES[ley]["cero_invalido"], **CERO_INVALIDO_META}


def validar_esperado(ley: str, fila: dict) -> tuple[str, str]:
    """Reglas observadas en el sitio para predecir si la combinación debe ser aceptada."""
    motivos = [m for col, m in ceros_invalidos(ley).items() if int(fila[col]) == 0]
    if not 1000 <= int(fila["meta_mensual"]) <= 500000 and CERO_INVALIDO_META["meta_mensual"] not in motivos:
        motivos.append(CERO_INVALIDO_META["meta_mensual"])
    return ("invalido", "; ".join(motivos)) if motivos else ("valido", "")
