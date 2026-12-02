# lee la carpeta resultados y envia a claude las facturas de cada codigo en una sola llamada
# estructura que busca: resultados/AAAA-MM/AAAA-MM-DD/CODIGO/facturas/CODIGO_001.png
# solo se leen las imagenes de la carpeta facturas, la carpeta otros no se envia
# python leer_facturas.py procesa todos los codigos, python leer_facturas.py --codigo TRE00726053903 solo uno
import argparse
import csv
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

try:
    import config
    from ia import ErrorIA, ExtractorIA
    from procesamiento import crear_registro, separar_respuesta
except ModuleNotFoundError as error_importacion:
    sys.exit(
        f"Falta el paquete de Python '{error_importacion.name}'. Instale las dependencias con:\n"
        "    python -m pip install -r requirements.txt"
    )


EXTENSIONES = (".png", ".jpg", ".jpeg")

# columnas del csv consolidado, los campos de la ia van igual que en ia.py
COLUMNAS = (
    "Mes",
    "Fecha",
    "Codigo",
    "Paginas",
    "NombreOrdenante",
    "FechaTransferencia",
    "INVOICE",
    "Total",
    "NombreBeneficiario",
    "BancoBeneficiario",
    "MotivoRevision",
)

SEPARADOR = ";"


def buscar_codigos(raiz, carpeta_facturas, codigo_pedido=""):
    # devuelve una lista de carpetas de codigo que tienen imagenes en su carpeta de facturas
    # la ruta es raiz/mes/dia/codigo/facturas, por eso el codigo es la carpeta padre de facturas
    codigos = []

    for carpeta in sorted(raiz.rglob(carpeta_facturas)):
        if not carpeta.is_dir():
            continue

        carpeta_codigo = carpeta.parent

        if codigo_pedido != "" and carpeta_codigo.name != codigo_pedido:
            continue

        imagenes = [ruta for ruta in carpeta.iterdir() if ruta.suffix.lower() in EXTENSIONES]
        if len(imagenes) == 0:
            continue

        codigos.append(carpeta_codigo)

    return codigos


def numero_de_pagina(ruta, posicion):
    # el numero sale del nombre, TRE00726053903_004.png es la pagina 4, si no hay numero se usa la posicion
    coincidencia = re.search(r"_(\d+)$", ruta.stem)

    if coincidencia is None:
        return posicion

    return int(coincidencia.group(1))


def listar_paginas(carpeta_codigo, carpeta_facturas):
    # pares numero de pagina y ruta, ordenados por numero de pagina
    carpeta = carpeta_codigo / carpeta_facturas
    rutas = sorted(ruta for ruta in carpeta.iterdir() if ruta.suffix.lower() in EXTENSIONES)

    paginas = []
    for posicion, ruta in enumerate(rutas, start=1):
        paginas.append((numero_de_pagina(ruta, posicion), ruta))

    paginas.sort(key=lambda par: par[0])
    return paginas


def dividir(paginas, tamano):
    # parte la lista en grupos de como maximo tamano paginas
    return [paginas[inicio : inicio + tamano] for inicio in range(0, len(paginas), tamano)]


def procesar_codigo(extractor, configuracion, carpeta_codigo):
    # envia todas las facturas de un codigo juntas, si son mas que el limite por envio se mandan en partes
    paginas = listar_paginas(carpeta_codigo, configuracion.carpeta_facturas)

    documentos = []
    excluidas = []
    uso = {"input_tokens": 0, "output_tokens": 0}

    for grupo in dividir(paginas, configuracion.paginas_por_envio):
        datos, crudo = extractor.extraer(grupo)

        documentos.extend(datos.get("Documentos", []))
        excluidas.extend(datos.get("PaginasExcluidas", []))

        try:
            gastado = json.loads(crudo).get("usage", {})
            uso["input_tokens"] = uso["input_tokens"] + int(gastado.get("input_tokens", 0))
            uso["output_tokens"] = uso["output_tokens"] + int(gastado.get("output_tokens", 0))
        except (ValueError, TypeError, AttributeError):
            pass

    resultado = {
        "Codigo": carpeta_codigo.name,
        "Modelo": extractor.nombre,
        "Imagenes": [ruta.name for _, ruta in paginas],
        "Documentos": documentos,
        "PaginasExcluidas": excluidas,
        "Uso": uso,
        "Fecha": datetime.now().isoformat(timespec="seconds"),
    }

    ruta_json = carpeta_codigo / configuracion.archivo_facturas_json
    ruta_json.write_text(json.dumps(resultado, ensure_ascii=False, indent=2), encoding="utf-8")

    return resultado


def datos_de_ruta(raiz, carpeta_codigo):
    # saca mes y dia de la ruta, resultados/2026-10/2026-10-09/TRE00726053903 da 2026-10 y 2026-10-09
    partes = carpeta_codigo.relative_to(raiz).parts

    mes = ""
    dia = ""
    if len(partes) >= 3:
        mes = partes[0]
        dia = partes[1]

    return mes, dia


def escribir_csv(configuracion, raiz):
    # arma el csv con todos los extraccion.json que hay, incluidos los de ejecuciones anteriores
    filas = []

    for ruta_json in sorted(raiz.rglob(configuracion.archivo_facturas_json)):
        try:
            resultado = json.loads(ruta_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue

        mes, dia = datos_de_ruta(raiz, ruta_json.parent)

        for documento in resultado.get("Documentos", []):
            fila = {"Mes": mes, "Fecha": dia, "Codigo": resultado.get("Codigo", ruta_json.parent.name)}

            for campo in COLUMNAS[3:]:
                valor = documento.get(campo)

                if campo == "Paginas" and isinstance(valor, list):
                    valor = ",".join(str(numero) for numero in valor)

                fila[campo] = "" if valor is None else valor

            filas.append(fila)

    ruta_csv = raiz / configuracion.archivo_facturas_csv

    with ruta_csv.open("w", encoding="utf-8-sig", newline="") as archivo:
        escritor = csv.DictWriter(archivo, fieldnames=COLUMNAS, delimiter=SEPARADOR)
        escritor.writeheader()
        escritor.writerows(filas)

    return ruta_csv, len(filas)


def guardar_en_sql(configuracion, raiz, informar):
    # inserta en sql server los documentos de todos los extraccion.json que todavia no estan en la tabla
    # un documento ya existente no se toca, solo se agregan los nuevos
    # ArchivoOrigen es la ruta del codigo, por ejemplo 2026-10/2026-10-09/TRE00726053903, y NumPagina la primera pagina del documento
    from sql import RepositorioSql

    informar("Conectando con SQL Server...")
    repositorio = RepositorioSql(
        configuracion.sql_servidor,
        configuracion.sql_base_datos,
        configuracion.sql_usuario,
        configuracion.sql_clave,
        configuracion.sql_tabla,
    )
    repositorio.conectar()

    insertados = 0
    existentes = 0
    fallidos = 0

    try:
        informar(f"SQL Server conectado: {configuracion.sql_servidor}/{configuracion.sql_base_datos} tabla {configuracion.sql_tabla}")

        for ruta_json in sorted(raiz.rglob(configuracion.archivo_facturas_json)):
            try:
                resultado = json.loads(ruta_json.read_text(encoding="utf-8"))
                enviadas = [numero_de_pagina(Path(nombre), 0) for nombre in resultado["Imagenes"]]
            except (OSError, ValueError, KeyError):
                fallidos = fallidos + 1
                informar(f"No se pudo leer {ruta_json}")
                continue

            origen = ruta_json.parent.relative_to(raiz).as_posix()
            documentos, _, _ = separar_respuesta(resultado, enviadas)

            for primera, paginas, campos in documentos:
                auditoria = {"_modelo": resultado.get("Modelo", ""), "_codigo": resultado.get("Codigo", "")}
                registro = crear_registro(origen, primera, campos, None, auditoria)
                registro.JsonCrudo["paginas"] = paginas
                registro.JsonCrudo["respuesta"] = campos

                if repositorio.existe(registro.ArchivoOrigen, registro.NumPagina, ""):
                    existentes = existentes + 1
                    continue

                try:
                    repositorio.guardar(registro)
                    insertados = insertados + 1
                except Exception as error:
                    fallidos = fallidos + 1
                    informar(f"No se pudo insertar {origen} pagina {primera}: {error}")

    finally:
        repositorio.cerrar()

    informar(f"SQL Server | Insertados: {insertados} | Ya estaban: {existentes} | Con error: {fallidos}")
    return fallidos


def ejecutar(configuracion, codigo_pedido="", rehacer=False, informar=print):
    # paso 1, revisar la configuracion y la carpeta
    config.validar(configuracion)

    raiz = configuracion.resultados
    if not raiz.is_dir():
        raise ValueError(f"No existe la carpeta de resultados: {raiz}")

    informar(configuracion.descripcion)

    # paso 2, buscar los codigos con facturas
    codigos = buscar_codigos(raiz, configuracion.carpeta_facturas, codigo_pedido)
    informar(f"Codigos con facturas: {len(codigos)}")

    pendientes = []
    omitidos = 0
    for carpeta_codigo in codigos:
        ya_hecho = (carpeta_codigo / configuracion.archivo_facturas_json).exists()

        if ya_hecho and configuracion.omitir_existentes and not rehacer:
            omitidos = omitidos + 1
        else:
            pendientes.append(carpeta_codigo)

    informar(f"Por enviar a la IA: {len(pendientes)} | Ya procesados: {omitidos}")

    # paso 3, preparar la conexion con claude
    extractor = ExtractorIA(
        configuracion.proveedor,
        configuracion.modelo,
        configuracion.api_key,
        configuracion.url_base,
        timeout=configuracion.tiempo_espera,
        reintentos=configuracion.reintentos,
        instrucciones=configuracion.instrucciones,
        solicitud=configuracion.solicitud,
        esfuerzo=configuracion.esfuerzo,
        reducir_imagenes=configuracion.reducir_imagenes,
    )

    # paso 4, enviar un codigo por llamada, varios codigos a la vez segun ia_concurrencia
    errores = []
    correctos = 0
    detenido = False

    with ThreadPoolExecutor(max_workers=configuracion.concurrencia) as grupo:
        tareas = {grupo.submit(procesar_codigo, extractor, configuracion, carpeta): carpeta for carpeta in pendientes}

        for tarea in as_completed(tareas):
            carpeta_codigo = tareas[tarea]

            try:
                resultado = tarea.result()
                correctos = correctos + 1
                informar(f"OK {carpeta_codigo.name}: {len(resultado['Documentos'])} documentos")

            except ErrorIA as error:
                errores.append({"Codigo": carpeta_codigo.name, "Error": str(error), "Respuesta": error.respuesta})
                informar(f"ERROR {carpeta_codigo.name}: {error}")

                # clave o modelo incorrectos, no tiene sentido seguir
                if error.fatal:
                    detenido = True
                    for otra in tareas:
                        otra.cancel()
                    break

            except Exception as error:
                errores.append({"Codigo": carpeta_codigo.name, "Error": str(error), "Respuesta": ""})
                informar(f"ERROR {carpeta_codigo.name}: {error}")

    # paso 5, guardar el csv y los errores
    ruta_csv, cantidad = escribir_csv(configuracion, raiz)
    informar(f"CSV: {ruta_csv} ({cantidad} documentos)")

    # paso 6, si el destino incluye sql server se agregan los documentos nuevos a la tabla
    fallidos_sql = 0
    if configuracion.usa_sql:
        fallidos_sql = guardar_en_sql(configuracion, raiz, informar)
    else:
        informar("AVISO: no se guardo nada en SQL Server porque destino=csv. Para cargar a la base ponga destino=ambos en .env.")

    if len(errores) > 0:
        ruta_errores = raiz / configuracion.archivo_facturas_errores
        with ruta_errores.open("a", encoding="utf-8") as archivo:
            for error in errores:
                archivo.write(json.dumps(error, ensure_ascii=False) + "\n")
        informar(f"Errores guardados en {ruta_errores}")

    if detenido:
        informar("Se detuvo por un error de clave o modelo, revise .env.")

    informar(f"Correctos: {correctos} | Con error: {len(errores)} | Omitidos: {omitidos}")
    return len(errores) + fallidos_sql


def principal():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    lector = argparse.ArgumentParser(description="Envia a Claude las facturas de cada codigo de la carpeta resultados.")
    lector.add_argument("--resultados", type=Path, help="carpeta resultados (si no se indica, carpeta_resultados de .env)")
    lector.add_argument("--codigo", default="", help="procesa solo este codigo, por ejemplo TRE00726053903")
    lector.add_argument("--rehacer", action="store_true", help="vuelve a enviar los codigos que ya tienen respuesta")
    argumentos = lector.parse_args()

    try:
        configuracion = config.cargar()

        if argumentos.resultados is not None:
            configuracion.resultados = argumentos.resultados.expanduser().resolve()

        errores = ejecutar(configuracion, argumentos.codigo.strip(), argumentos.rehacer)

    except Exception as error:
        print(f"\nERROR: {error}", file=sys.stderr)
        return 1

    if errores > 0:
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(principal())
