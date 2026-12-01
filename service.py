"""Consumidor continuo de SQL Server. Detener con Ctrl+C y esperar el cierre."""

import asyncio
import re
import signal
import sys
import traceback
from time import monotonic
from uuid import uuid4

import pyodbc
from camoufox.async_api import AsyncCamoufox

from sunedu_client import consultar, registrar, PORTAL
from database import SqlStore, diagnostico_sql

REINICIO_SEGUNDOS = 24 * 60 * 60


class Ventanas:
    """Diez páginas permanentes; el exceso usa contextos temporales."""
    def __init__(self, browser):
        self.browser = browser
        self.libres = []
        self.ultima_recarga = {}

    async def crear(self):
        contexto = await self.browser.new_context()
        try:
            pagina = await contexto.new_page()
            await pagina.goto(PORTAL, wait_until='domcontentloaded', timeout=60000)
            self.ultima_recarga[pagina] = monotonic()
            return contexto, pagina
        except BaseException:
            await contexto.close()
            raise

    async def preparar(self, cantidad=3):
        for _ in range(cantidad):
            self.libres.append(await self.crear())

    async def new_context(self):
        permanente = bool(self.libres)
        pareja = self.libres.pop() if permanente else await self.crear()

        if permanente:
            contexto, pagina = pareja
            if monotonic() - self.ultima_recarga.get(pagina, 0) >= 300:
                try:
                    await pagina.reload(
                        wait_until='domcontentloaded',
                        timeout=60000
                    )
                    self.ultima_recarga[pagina] = monotonic()
                except Exception:
                    self.ultima_recarga.pop(pagina, None)
                    await contexto.close()
                    pareja = await self.crear()

        return VentanaPrestada(self, pareja, permanente)


class VentanaPrestada:

    """Gestiona el préstamo de un contexto de Camoufox,
    reutilizando las sesiones permanentes y cerrando las temporales
    al finalizar cada consulta para liberar recursos."""

    reutilizable = True

    def __init__(self, ventanas, pareja, permanente):
        self.ventanas = ventanas
        self.contexto, self.pagina = pareja
        self.permanente = permanente

    async def __aenter__(self):
        if self.pagina.is_closed():
            await self.contexto.close()
            self.contexto, self.pagina = await self.ventanas.crear()
        return self

    async def new_page(self):
        return self.pagina

    async def __aexit__(self, *args):
        if not self.permanente:
            await self.contexto.close()
            return
        try:
            # Nueva navegación elimina formulario y resultados anteriores.
            await self.pagina.goto(PORTAL, wait_until='domcontentloaded', timeout=60000)
        except Exception:
            await self.contexto.close()
            self.contexto, self.pagina = await self.ventanas.crear()
        self.ventanas.libres.append((self.contexto, self.pagina))


def clasificar(respuesta):
    """Valida la respuesta de SUNEDU y devuelve los grados
    académicos o el código de error correspondiente."""
    
    if 'error' in respuesta:
        return [], 'CONSULTA_FALLIDA'
    datos = respuesta.get('resultado', {})
    # Un aviso de campos aún no mapeados no invalida grados que sí llegaron.
    # Sí se descarta una respuesta si SUNEDU reporta que falló alguno de sus servicios.
    odata = datos.get('oData', {})
    if any(odata.get(campo) is False for campo in (
        'ServicioGradosNacionalesRespondeOk',
        'ServicioGradosExtranjerosRespondeOk',
    )):
        return [], 'RESPUESTA_INCOMPLETA'
    if not isinstance(datos.get('grados'), list):
        return [], 'RESPUESTA_INVALIDA'
    return datos['grados'], None


async def pausa(stop, segundos):
    try:
        await asyncio.wait_for(stop.wait(), timeout=segundos)
    except TimeoutError:
        pass


async def procesar(store, propietario, solicitud, dni, ventanas, fin_ciclo):
    error = None

    if not re.fullmatch(r'[0-9]{8}', dni):
        error = 'DNI_INVALIDO'
    else:
        try:
            respuesta, _, _ = await consultar(solicitud, dni, ventanas)
            grados, error = clasificar(respuesta)
        except Exception:
            error = 'CONSULTA_FALLIDA'

    if error is None:
        while True:
            try:
                await asyncio.to_thread(
                    store.finalizar,
                    solicitud, propietario, dni, grados
                )
                registrar(solicitud, 'Completado')
                return
            except pyodbc.Error as exc:
                codigo = str(exc.args[0]) if exc.args else ''
                if codigo.startswith(('08', 'HYT', '40')):
                    registrar(
                        solicitud,
                        'SQL no disponible; se reintentará guardar en 5 segundos.'
                    )
                    await asyncio.sleep(5)
                    continue
                error = 'SQL_GUARDADO_FALLIDO'
                break
            except Exception as exc:
                error = f'Guardado fallido ({type(exc).__name__})'
                break

    registrar(solicitud, f'{error}; se reintentará.')
    await pausa(fin_ciclo, 20)

    try:
        await asyncio.to_thread(store.liberar_peticion, solicitud)
    except Exception as exc:
        registrar(
            solicitud,
            f'No se pudo liberar la petición ({type(exc).__name__}).'
        )


async def trabajador(
    store, propietario, ventanas, fin_ciclo, intervalo, ocupadas
):
    while not fin_ciclo.is_set():
        try:
            fila = await asyncio.to_thread(store.reclamar, propietario)
        except Exception as exc:
            mensaje = (
                diagnostico_sql(exc) if isinstance(exc, pyodbc.Error)
                else f'Error al tomar petición ({type(exc).__name__}).'
            )
            registrar('servicio', mensaje)
            await pausa(fin_ciclo, intervalo)
            continue

        if fila is None:
            await pausa(fin_ciclo, intervalo)
            continue

        ocupadas[0] += 1
        try:
            await procesar(store, propietario, *fila, ventanas, fin_ciclo)
        finally:
            ocupadas[0] -= 1


async def servir(store, intervalo):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    anterior = signal.signal(
        signal.SIGINT,
        lambda *_: loop.call_soon_threadsafe(stop.set)
    )
    anterior_term = signal.signal(
        signal.SIGTERM,
        lambda *_: loop.call_soon_threadsafe(stop.set)
    )
    propietario = str(uuid4())

    try:
        while not stop.is_set():
            try:
                await asyncio.to_thread(store.recuperar_peticiones)

                async with AsyncCamoufox(
                    headless='virtual' if sys.platform.startswith('linux') else False,
                    main_world_eval=True,
                ) as browser:
                    ventanas = Ventanas(browser)
                    await ventanas.preparar(10)

                    fin_ciclo = asyncio.Event()
                    ocupadas = [0]
                    extras = set()

                    trabajadores = [
                        asyncio.create_task(
                            trabajador(
                                store, propietario, ventanas,
                                fin_ciclo, intervalo, ocupadas
                            )
                        )
                        for _ in range(10)
                    ]

                    limite = monotonic() + REINICIO_SEGUNDOS
                    registrar('servicio', 'Navegador disponible.')

                    try:
                        while (
                            not stop.is_set()
                            and monotonic() < limite
                            and browser.is_connected()
                        ):
                            # Las diez ventanas comparten trabajo web y de fondo.
                            # Si hay más de diez web esperando mientras todas
                            # están ocupadas, se abren ventanas temporales.
                            if ocupadas[0] == 10:
                                try:
                                    pendientes_web = await asyncio.to_thread(
                                        store.contar_web_pendientes
                                    )

                                    adicionales = max(
                                        0, pendientes_web - 10 - len(extras)
                                    )

                                    for _ in range(adicionales):
                                        fila = await asyncio.to_thread(
                                            store.reclamar,
                                            propietario,
                                            True
                                        )
                                        if fila is None:
                                            break

                                        temporales = Ventanas(browser)
                                        tarea = asyncio.create_task(
                                            procesar(
                                                store, propietario,
                                                *fila, temporales, fin_ciclo
                                            )
                                        )
                                        extras.add(tarea)
                                        tarea.add_done_callback(extras.discard)

                                except Exception as exc:
                                    registrar(
                                        'servicio',
                                        f'Error al revisar web '
                                        f'({type(exc).__name__}).'
                                    )

                            await pausa(
                                stop,
                                min(
                                    intervalo,
                                    max(0, limite - monotonic())
                                )
                            )
                    finally:
                        fin_ciclo.set()
                        registrar(
                            'servicio',
                            'Esperando consultas pendientes.'
                        )
                        await asyncio.gather(*trabajadores)
                        if extras:
                            await asyncio.gather(*extras)

                if not stop.is_set():
                    registrar('servicio', 'Reiniciando navegador.')

            except Exception as exc:
                if not stop.is_set():
                    if isinstance(exc, AttributeError):
                        origen = traceback.extract_tb(exc.__traceback__)[-1]
                        registrar(
                            'servicio',
                            f'AttributeError en {origen.name}:{origen.lineno}; '
                            f'atributo {exc.name}.',
                        )
                    registrar(
                        'servicio',
                        f'Error de navegador ({type(exc).__name__}); '
                        'se reintentará el arranque.'
                    )
                    await pausa(stop, 3)

    finally:
        signal.signal(signal.SIGINT, anterior)
        signal.signal(signal.SIGTERM, anterior_term)

    registrar('servicio', 'Detenido.')



