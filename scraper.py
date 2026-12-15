"""Automatiza el simulador de retiro de Afore Banamex a partir de los CSV de datos/.

Ejemplos:
    python scraper.py --ley independiente                    # uno por uno (default)
    python scraper.py --ley 97 --no-simultaneo               # uno por uno
    python scraper.py --ley issste --simultaneo --num-simultaneo 3
    python scraper.py --ley todas                            # una ley tras otra, nunca mezcladas
    python scraper.py --ley 97 --tipo frontera --no-enviar   # valida fronteras sin mandar correo
    python scraper.py --ley 73 --ver                         # con navegador visible
"""

import argparse
import asyncio
import csv
import math
import re
import time
from datetime import datetime
from pathlib import Path

from playwright.async_api import Error as PWError, Page, TimeoutError as PWTimeout, async_playwright

from config_leyes import CAMPOS_META, LEYES, URL_SIMULADOR

# ---- Banderas por defecto (también se pueden cambiar por línea de comandos) ----
SIMULTANEO = False
NUM_SIMULTANEO = 5
MAX_SIMULTANEO = 10  # Tope acordado para la prueba; súbelo solo si el plan de carga lo autoriza.
ENVIAR_SIMULACION = False
CONTACTAR_ASESOR = False  # El checkbox viene marcado por defecto en el sitio; lo desmarcamos.

BASE = Path(__file__).parent
DIR_DATOS = BASE / "datos"
DIR_RESULTADOS = BASE / "resultados"
TIMEOUT_MS = 60_000


class Rechazado(Exception):
    """El sitio no permitió continuar (validación del formulario)."""


class ErrorBackend(Exception):
    """El sitio mostró un modal de error (p. ej. 'Solicitud sin confirmar')."""


def campo(page: Page, etiqueta: str, tag: str = "input"):
    return page.locator(f"xpath=//main//label[normalize-space()='{etiqueta}']/following::{tag}[1]")


async def escribir(loc, valor) -> None:
    await loc.fill("")
    await loc.press_sequentially(str(valor))


async def elegir_opcion(page: Page, select, texto: str) -> None:
    await select.click()
    await page.locator("mat-option", has_text=re.compile(rf"^\s*{re.escape(texto)}\s*$")).click()


async def continuar(page: Page, paso: str, siguiente: str) -> None:
    boton = page.get_by_role("button", name="Continuar")
    await page.keyboard.press("Tab")  # dispara blur/validación del último campo
    await page.wait_for_timeout(300)
    if not await boton.is_enabled():
        errores = await page.locator("main mat-error, main [role=alert]").all_inner_texts()
        raise Rechazado(f"{paso}: {' | '.join(e.strip() for e in errores) or 'Continuar deshabilitado'}")
    await boton.click()
    # Espera a la siguiente pestaña o al modal de error del backend, lo que ocurra primero.
    modal_error = page.get_by_role("button", name="Finalizar")
    tareas = [
        asyncio.create_task(page.wait_for_url(re.compile(siguiente), timeout=TIMEOUT_MS)),
        asyncio.create_task(modal_error.wait_for(timeout=TIMEOUT_MS)),
    ]
    hechas, pendientes = await asyncio.wait(tareas, return_when=asyncio.FIRST_COMPLETED)
    for t in pendientes:
        t.cancel()
    await asyncio.gather(*pendientes, return_exceptions=True)
    if tareas[1] in hechas and tareas[1].exception() is None:
        texto = await page.locator("[role=dialog]").last.inner_text()
        raise ErrorBackend(f"{paso}: {re.sub(r'\s+', ' ', texto).strip()[:200]}")
    tareas[0].result()


async def paso_informacion(page: Page, f: dict) -> None:
    await page.goto(URL_SIMULADOR, wait_until="domcontentloaded", timeout=TIMEOUT_MS)
    nombre = page.get_by_placeholder("Ingresa tu nombre completo")
    await nombre.wait_for(timeout=TIMEOUT_MS)
    await page.wait_for_load_state("networkidle", timeout=TIMEOUT_MS)
    await escribir(nombre, f["nombre"])
    await escribir(page.get_by_placeholder("ejemplo@correo.com"), f["correo"])
    await escribir(page.get_by_placeholder("Ej. 55 1234 5678"), f["telefono"])
    await escribir(page.get_by_placeholder("dd / mm / aaaa"), f["fecha_nacimiento"])
    await elegir_opcion(page, page.locator("main mat-select").first, f["genero"])
    # La validación del nombre a veces queda marcada en falso; reescribirlo la corrige.
    if await page.get_by_text("Este campo no es válido").is_visible():
        await escribir(nombre, f["nombre"])
    await continuar(page, "Tu información", "regimen")


async def paso_regimen(page: Page, ley: str) -> None:
    await page.get_by_text(LEYES[ley]["regimen"], exact=True).first.click()
    await continuar(page, "Régimen", "ahorro")


async def paso_ahorro(page: Page, ley: str, f: dict) -> None:
    cfg = LEYES[ley]
    await campo(page, cfg["campos"][0][1]).wait_for(timeout=TIMEOUT_MS)
    for col, etiqueta, _ in cfg["campos"]:
        await escribir(campo(page, etiqueta), f[col])
    for col, etiqueta, _ in cfg.get("selects", []):
        await elegir_opcion(page, campo(page, etiqueta, "mat-select"), f[col])
    await continuar(page, "Ahorro actual", "meta")


async def paso_meta(page: Page, f: dict) -> None:
    select = campo(page, "Edad de retiro", "mat-select")
    await select.wait_for(timeout=TIMEOUT_MS)
    await elegir_opcion(page, select, f"{f['edad_retiro']} años")
    for col, etiqueta, _ in CAMPOS_META:
        await escribir(campo(page, etiqueta), f[col])
    await continuar(page, "Meta de retiro", "resultados")


async def paso_resultados(page: Page, r: dict) -> None:
    await page.get_by_text("simulación de pensión está lista").wait_for(timeout=TIMEOUT_MS)
    texto = re.sub(r"\s+", " ", await page.locator("main").inner_text())
    for clave, patron in {
        "res_meta": r"Meta mensual \$([\d,]+)",
        "res_pension": r"Pensión estimada \$([\d,]+)",
        "res_estatus": r"Tu ahorro actual (.+?)(?: \$0| Meta \$)",
    }.items():
        m = re.search(patron, texto)
        r[clave] = m.group(1).strip() if m else ""
    r["res_mensaje"] = (await page.locator("main h3").first.inner_text()).strip()


async def paso_envio(page: Page, r: dict, contactar_asesor: bool) -> None:
    await page.get_by_role("button", name=re.compile("Tu simulación completa")).click()
    await page.get_by_role("button", name="Recibir simulación").click()
    asesor = page.get_by_role("checkbox", name=re.compile("asesor"))
    await asesor.wait_for(timeout=TIMEOUT_MS)
    if await asesor.is_checked() != contactar_asesor:
        await asesor.click()
    t0 = time.perf_counter()
    async with page.expect_response(
        lambda x: "calculadora-retiro/simulaciones" in x.url and x.request.method == "POST",
        timeout=TIMEOUT_MS,
    ) as info:
        await page.get_by_role("button", name="Enviar simulación").click()
    resp = await info.value
    r["envio_http"] = resp.status
    r["envio_api_s"] = round(time.perf_counter() - t0, 2)
    # El título "Tu futuro empieza hoy" no cuenta como visible para Playwright; se usa el botón del modal.
    await page.get_by_role("button", name="Aceptar").click(timeout=TIMEOUT_MS)
    r["envio_confirmado"] = True


async def intento(browser, ley: str, f: dict, a, dir_capturas: Path, numero_intento: int) -> dict:
    r = {"id": f["id"], "tipo": f["tipo"], "nombre": f["nombre"], "esperado": f["esperado"],
         "inicio": datetime.now().isoformat(timespec="seconds")}
    ctx = await browser.new_context(locale="es-MX", viewport={"width": 1366, "height": 900})
    page = await ctx.new_page()
    page.set_default_timeout(TIMEOUT_MS)
    fallas_http = []
    page.on("response", lambda x: fallas_http.append(f"{x.request.method} {x.url.split('?')[0]} {x.status}")
            if "backend" in x.url and x.status >= 400 else None)
    t_total = time.perf_counter()
    pasos = [
        ("t_informacion", lambda: paso_informacion(page, f)),
        ("t_regimen", lambda: paso_regimen(page, ley)),
        ("t_ahorro", lambda: paso_ahorro(page, ley, f)),
        ("t_meta", lambda: paso_meta(page, f)),
        ("t_resultados", lambda: paso_resultados(page, r)),
    ]
    if a.enviar:
        pasos.append(("t_envio", lambda: paso_envio(page, r, a.contactar_asesor)))
    try:
        for nombre, paso in pasos:
            t0 = time.perf_counter()
            try:
                await paso()
            finally:
                r[nombre] = round(time.perf_counter() - t0, 2)
        r["obtenido"], r["detalle"] = "valido", ""
    except Rechazado as e:
        r["obtenido"], r["detalle"] = "invalido", str(e)
    except ErrorBackend as e:
        r["obtenido"], r["detalle"] = "error_backend", str(e)
    except (PWTimeout, Exception) as e:  # noqa: BLE001 - se reporta cualquier falla de la corrida
        r["obtenido"], r["detalle"] = "error", f"{type(e).__name__}: {str(e).splitlines()[0][:200]}"
    r["t_total"] = round(time.perf_counter() - t_total, 2)
    r["http_fallas"] = " | ".join(fallas_http)
    r["resultado"] = "OK" if r["obtenido"] == r["esperado"] else "FALLO"
    if r["resultado"] == "FALLO":
        try:
            caso = re.sub(r"[^a-zA-Z0-9_-]+", "_", f"{f['id']}_{f['tipo']}")[:150]
            carpeta_caso = dir_capturas / caso
            carpeta_caso.mkdir(parents=True, exist_ok=True)
            captura = carpeta_caso / f"intento_{numero_intento}.png"
            await page.screenshot(path=str(captura), full_page=True)
            r["captura"] = str(captura.relative_to(DIR_RESULTADOS))
        except (OSError, PWError) as e:
            r["captura_error"] = f"{type(e).__name__}: {e}"
            print(f"No se pudo guardar la captura de {f['id']}: {e}", flush=True)
    await ctx.close()
    return r


async def ejecutar_fila(browser, ley: str, f: dict, a, sem: asyncio.Semaphore, dir_capturas: Path) -> dict:
    async with sem:
        # Solo se reintentan errores técnicos (timeouts); rechazos y errores de backend son resultados reales.
        capturas = []
        errores_captura = []
        for n in range(a.reintentos + 1):
            r = await intento(browser, ley, f, a, dir_capturas, n + 1)
            if r.get("captura"):
                capturas.append(r["captura"])
            if r.get("captura_error"):
                errores_captura.append(r["captura_error"])
            r["intentos"] = n + 1
            if r["obtenido"] != "error":
                break
        if capturas:
            r["captura"] = " | ".join(capturas)
        if errores_captura:
            r["captura_error"] = " | ".join(errores_captura)
        print(f"[{r['resultado']}] {f['id']} {f['nombre']} {f['tipo']} -> {r['obtenido']} "
              f"({r['t_total']}s, intento {r['intentos']}) {r.get('res_pension', '')} {r['detalle']}", flush=True)
        return r


async def correr_ley(browser, ley: str, a) -> Path:
    with (DIR_DATOS / LEYES[ley]["archivo"]).open(encoding="utf-8") as fh:
        filas = list(csv.DictReader(fh))
    if a.tipo != "todos":
        filas = [f for f in filas if f["tipo"].startswith(a.tipo)]
    if a.limite:
        filas = filas[: a.limite]

    concurrencia = a.num_simultaneo if a.simultaneo else 1
    print(f"\n=== Ley {ley}: {len(filas)} clientes, concurrencia {concurrencia} ===", flush=True)
    marca = datetime.now().strftime("%Y%m%d_%H%M%S")
    dir_capturas = DIR_RESULTADOS / "capturas" / f"{ley}_{marca}"
    dir_capturas.mkdir(parents=True, exist_ok=True)

    sem = asyncio.Semaphore(concurrencia)
    t0 = time.perf_counter()
    resultados = await asyncio.gather(*(ejecutar_fila(browser, ley, f, a, sem, dir_capturas) for f in filas))
    duracion = time.perf_counter() - t0

    salida = DIR_RESULTADOS / f"resultados_{ley}_{marca}.csv"
    columnas = list(dict.fromkeys(k for r in resultados for k in r))
    with salida.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=columnas)
        w.writeheader()
        w.writerows(resultados)

    ok = sum(r["resultado"] == "OK" for r in resultados)
    tiempos = sorted(r["t_total"] for r in resultados)
    resumen = f"Ley {ley}: {ok}/{len(resultados)} OK en {duracion:.1f}s"
    if tiempos:
        def percentil(fraccion: float) -> float:
            indice = max(0, math.ceil(len(tiempos) * fraccion) - 1)
            return tiempos[indice]

        resumen += (
            f" | duración por caso (todos): min {tiempos[0]}s"
            f", prom {sum(tiempos)/len(tiempos):.1f}s"
            f", p50 {percentil(0.50)}s, p90 {percentil(0.90)}s"
            f", p95 {percentil(0.95)}s, max {tiempos[-1]}s"
        )
    print(resumen + f"\n-> {salida}", flush=True)
    if not any(c.exists() for c in dir_capturas.iterdir()):
        dir_capturas.rmdir()
    return salida


async def main(a) -> None:
    leyes = list(LEYES) if a.ley == "todas" else [a.ley]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=not a.ver)
        try:
            for ley in leyes:  # Las leyes se corren una tras otra para no acumular carga.
                await correr_ley(browser, ley, a)
                if ley != leyes[-1] and a.pausa:
                    print(f"Pausa de {a.pausa}s antes de la siguiente ley...", flush=True)
                    await asyncio.sleep(a.pausa)
        finally:
            await browser.close()


def parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--ley", choices=[*LEYES, "todas"], required=True)
    p.add_argument("--simultaneo", action=argparse.BooleanOptionalAction, default=SIMULTANEO,
                   help="Correr en paralelo (--no-simultaneo = uno por uno)")
    p.add_argument("--num-simultaneo", type=int, default=NUM_SIMULTANEO,
                   help=f"Navegadores en paralelo (máx {MAX_SIMULTANEO})")
    p.add_argument("--tipo", default="base",
                   help="Prefijo de la columna 'tipo' a correr: base, frontera, frontera:sueldo=0 ... o todos")
    p.add_argument("--limite", type=int, default=0, help="Correr solo las primeras N filas")
    p.add_argument("--enviar", action=argparse.BooleanOptionalAction, default=ENVIAR_SIMULACION,
                   help="Ir a 'Tu simulación completa' y enviar por correo")
    p.add_argument("--contactar-asesor", action=argparse.BooleanOptionalAction, default=CONTACTAR_ASESOR)
    p.add_argument("--reintentos", type=int, default=1, help="Reintentos ante errores técnicos (timeouts)")
    p.add_argument("--pausa", type=int, default=60, help="Segundos entre leyes con --ley todas")
    p.add_argument("--ver", action="store_true", help="Mostrar el navegador")
    a = p.parse_args()
    if not 1 <= a.num_simultaneo <= MAX_SIMULTANEO:
        p.error(f"--num-simultaneo debe estar entre 1 y {MAX_SIMULTANEO}")
    return a


if __name__ == "__main__":
    asyncio.run(main(parse_args()))
