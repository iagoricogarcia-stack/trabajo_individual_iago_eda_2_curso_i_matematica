import sqlite3
import time

# =====================================================================
# CONFIGURACIÓN DE RESTRICCIONES
# =====================================================================
DB_PATH = "universidad.db"
CLASES_POR_ASIGNATURA = 2      # 2 clases a la semana (2h cada una = 4h semanales)
MAX_HORAS_PROFE_DIA = 4.0      # Máximo 4 horas (2 clases de 2h) al día por profesor


def hora_a_minutos(hora_str):
    h, m = map(int, hora_str.split(":"))
    return h * 60 + m


def _obtener_columnas_tabla(cur, tabla):
    cur.execute(f'PRAGMA table_info("{tabla}");')
    return {row[1] for row in cur.fetchall()}


def _cargar_aulas_con_tipos(cur):
    """
    Carga las aulas junto con el conjunto de id_tipo_carrera admitidos,
    soportando tanto columna directa (1:N) en 'aulas'/'aulas_nueva'
    como tabla intermedia (N:M) con columnas id_aula e id_tipo_carrera.
    """
    cur.execute("SELECT name FROM sqlite_master WHERE type = 'table';")
    tablas = [r[0] for r in cur.fetchall()]

    tabla_aulas = "aulas" if "aulas" in tablas else "aulas_nueva"
    cols_aulas = _obtener_columnas_tabla(cur, tabla_aulas)

    # Caso 1: relación 1:N mediante columna id_tipo_carrera en aulas / aulas_nueva
    if "id_tipo_carrera" in cols_aulas:
        cur.execute(f"""
            SELECT id_aula, numero_del_aula, id_tipo_carrera
            FROM "{tabla_aulas}";
        """)
        aulas = []
        for id_aula, numero, id_tipo in cur.fetchall():
            tipos = {id_tipo} if id_tipo is not None else set()
            aulas.append({"id_aula": id_aula, "numero": numero, "tipos": tipos})
        return aulas

    # Caso 2: relación N:M mediante tabla intermedia con id_aula e id_tipo_carrera
    cur.execute(f'SELECT id_aula, numero_del_aula FROM "{tabla_aulas}";')
    aulas_por_id = {
        r[0]: {"id_aula": r[0], "numero": r[1], "tipos": set()}
        for r in cur.fetchall()
    }

    for tabla in tablas:
        if tabla in (tabla_aulas, "clase"):
            continue
        cols = _obtener_columnas_tabla(cur, tabla)
        if {"id_aula", "id_tipo_carrera"}.issubset(cols):
            cur.execute(f'SELECT id_aula, id_tipo_carrera FROM "{tabla}";')
            for id_aula, id_tipo in cur.fetchall():
                if id_aula in aulas_por_id and id_tipo is not None:
                    aulas_por_id[id_aula]["tipos"].add(id_tipo)
            break

    return list(aulas_por_id.values())


def cargar_datos(cuatrimestre):
    """
    Lee la base de datos filtrando únicamente las asignaturas
    del cuatrimestre indicado (1 o 2).
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    # 1. Profesores y sus especialidades
    cur.execute("SELECT dni_profesor, disponibilidad FROM profesor;")
    profesores = {}
    for dni, disp in cur.fetchall():
        profesores[dni] = {"disponibilidad": disp, "tipos": set()}

    cur.execute("SELECT dni_profesor, id_tipo_carrera FROM profesor_tipo_carrera;")
    for dni, id_tipo in cur.fetchall():
        if dni in profesores:
            profesores[dni]["tipos"].add(id_tipo)

    # 2. Asignaturas filtradas por CUATRIMESTRE (1 o 2)
    cur.execute("""
        SELECT a.id_asignatura, a.nombre_de_la_asignatura, a.id_grado, a.curso, a.cuatrimestre, gu.id_tipo_carrera
        FROM asignaturas a
        JOIN grados_universitarios gu ON a.id_grado = gu.id_grado
        WHERE a.cuatrimestre = ?;
    """, (cuatrimestre,))
    asignaturas = []
    for id_asig, nombre, id_grado, curso, cuatr, id_tipo in cur.fetchall():
        asignaturas.append({
            "id_asignatura": id_asig,
            "nombre": nombre,
            "id_grado": id_grado,
            "curso": curso,
            "cuatrimestre": cuatr,
            "id_tipo_carrera": id_tipo
        })

    # 3. Aulas y sus tipos de carrera permitidos
    aulas = _cargar_aulas_con_tipos(cur)

    # 4. Horarios
    cur.execute("SELECT id_horario, hora_de_inicio, hora_de_fin, dia_de_la_semana FROM horarios;")
    horarios = []
    for id_h, ini, fin, dia in cur.fetchall():
        ini_m = hora_a_minutos(ini)
        fin_m = hora_a_minutos(fin)
        horarios.append({
            "id_horario": id_h,
            "dia": dia,
            "ini_min": ini_m,
            "fin_min": fin_m,
            "duracion": (fin_m - ini_m) / 60.0,
            "texto": f"{dia} {ini}-{fin}"
        })

    conn.close()
    return profesores, asignaturas, aulas, horarios


def calcular_solapamientos(horarios):
    """Precalcula qué horarios se solapan entre sí en el mismo día en O(H^2)."""
    solapados = {h["id_horario"]: set() for h in horarios}
    for h1 in horarios:
        for h2 in horarios:
            if h1["dia"] == h2["dia"]:
                if h1["ini_min"] < h2["fin_min"] and h2["ini_min"] < h1["fin_min"]:
                    solapados[h1["id_horario"]].add(h2["id_horario"])
    return solapados


def horario_valido_para_profesor(disp, hor):
    if disp in ("Indiferente", "Mañana y Tarde"):
        return True
    if disp == "Mañana" and hor["ini_min"] < 15 * 60:
        return True
    if disp == "Tarde" and hor["ini_min"] >= 15 * 60:
        return True
    return False


# =====================================================================
# TABLA DE ESTADOS GLOBAL (PROGRAMACIÓN DINÁMICA / MEMOIZACIÓN)
# =====================================================================
class EstadoGlobalDP:
    def __init__(self, solapamientos):
        self.solapamientos = solapamientos
        self.aula_ocupada = set()       # (id_aula, id_horario)
        self.profe_ocupado = set()      # (dni_profesor, id_horario)
        self.curso_ocupado = set()      # (id_grado, curso, id_horario)
        self.horas_profe_dia = {}       # (dni_profesor, dia) -> horas acumuladas
        self.dias_asignatura = {}       # id_asignatura -> set de días ya asignados
        self.clases_curso_dia = {}      # (id_grado, curso, dia) -> contador clases
        self.carga_profe = {}           # dni_profesor -> total clases asignadas

    def es_valido(self, dni, tarea, id_aula, hor):
        id_asig = tarea["id_asignatura"]
        id_grado = tarea["id_grado"]
        curso = tarea["curso"]
        dia = hor["dia"]
        id_hor = hor["id_horario"]

        # La misma asignatura no debe darse dos veces el mismo día
        if dia in self.dias_asignatura.get(id_asig, set()):
            return False

        # Límite de horas diarias del profesor
        if self.horas_profe_dia.get((dni, dia), 0.0) + hor["duracion"] > MAX_HORAS_PROFE_DIA:
            return False

        # Sin solapamientos en aula, profesor ni curso del mismo grado
        for id_sol in self.solapamientos[id_hor]:
            if (id_aula, id_sol) in self.aula_ocupada:
                return False
            if (dni, id_sol) in self.profe_ocupado:
                return False
            if (id_grado, curso, id_sol) in self.curso_ocupado:
                return False

        return True

    def asignar(self, dni, tarea, id_aula, hor):
        id_asig = tarea["id_asignatura"]
        id_grado = tarea["id_grado"]
        curso = tarea["curso"]
        dia = hor["dia"]
        id_hor = hor["id_horario"]

        self.aula_ocupada.add((id_aula, id_hor))
        self.profe_ocupado.add((dni, id_hor))
        self.curso_ocupado.add((id_grado, curso, id_hor))
        self.horas_profe_dia[(dni, dia)] = self.horas_profe_dia.get((dni, dia), 0.0) + hor["duracion"]
        self.dias_asignatura.setdefault(id_asig, set()).add(dia)
        self.clases_curso_dia[(id_grado, curso, dia)] = self.clases_curso_dia.get((id_grado, curso, dia), 0) + 1
        self.carga_profe[dni] = self.carga_profe.get(dni, 0) + 1

    def deshacer(self, dni, tarea, id_aula, hor):
        id_asig = tarea["id_asignatura"]
        id_grado = tarea["id_grado"]
        curso = tarea["curso"]
        dia = hor["dia"]
        id_hor = hor["id_horario"]

        self.aula_ocupada.remove((id_aula, id_hor))
        self.profe_ocupado.remove((dni, id_hor))
        self.curso_ocupado.remove((id_grado, curso, id_hor))
        self.horas_profe_dia[(dni, dia)] -= hor["duracion"]
        self.dias_asignatura[id_asig].remove(dia)
        self.clases_curso_dia[(id_grado, curso, dia)] -= 1
        self.carga_profe[dni] -= 1


# =====================================================================
# RESOLUCIÓN DE UN SUBPROBLEMA (VORAZ CON COBERTURA DIARIA + BACKTRACKING)
# =====================================================================
def resolver_subproblema(tareas, profes_subproblema, aulas_subproblema, horarios, estado_dp):
    horarios_profe = {
        dni: [h for h in horarios if horario_valido_para_profesor(info["disponibilidad"], h)]
        for dni, info in profes_subproblema.items()
    }
    lista_dnis = list(profes_subproblema.keys())
    solucion_subproblema = []

    # --- FASE 1: ALGORITMO VORAZ (GREEDY) ---
    tareas_pendientes = []
    for tarea in tareas:
        id_grado = tarea["id_grado"]
        curso = tarea["curso"]
        profes_ordenados = sorted(lista_dnis, key=lambda d: estado_dp.carga_profe.get(d, 0))
        asignada = False

        for dni in profes_ordenados:
            # Priorizar días donde el curso tiene menos clases (>= 1 clase/día)
            horarios_ordenados = sorted(
                horarios_profe[dni],
                key=lambda h: estado_dp.clases_curso_dia.get((id_grado, curso, h["dia"]), 0)
            )

            for hor in horarios_ordenados:
                if hor["dia"] in estado_dp.dias_asignatura.get(tarea["id_asignatura"], set()):
                    continue
                if estado_dp.horas_profe_dia.get((dni, hor["dia"]), 0.0) + hor["duracion"] > MAX_HORAS_PROFE_DIA:
                    continue
                if any((dni, s) in estado_dp.profe_ocupado for s in estado_dp.solapamientos[hor["id_horario"]]):
                    continue
                if any((id_grado, curso, s) in estado_dp.curso_ocupado for s in estado_dp.solapamientos[hor["id_horario"]]):
                    continue

                for aula in aulas_subproblema:
                    if estado_dp.es_valido(dni, tarea, aula["id_aula"], hor):
                        estado_dp.asignar(dni, tarea, aula["id_aula"], hor)
                        solucion_subproblema.append({
                            "dni_profesor": dni,
                            "id_asignatura": tarea["id_asignatura"],
                            "nombre": tarea["nombre"],
                            "id_grado": id_grado,
                            "curso": curso,
                            "sesion": tarea["sesion"],
                            "id_aula": aula["id_aula"],
                            "numero_aula": aula["numero"],
                            "id_horario": hor["id_horario"],
                            "horario_texto": hor["texto"]
                        })
                        asignada = True
                        break
                if asignada:
                    break
            if asignada:
                break

        if not asignada:
            tareas_pendientes.append(tarea)

    # --- FASE 2: BACKTRACKING SIMPLE SI QUEDAN TAREAS PENDIENTES ---
    if tareas_pendientes and len(tareas_pendientes) <= 30:
        def backtrack(idx):
            if idx == len(tareas_pendientes):
                return True
            tarea = tareas_pendientes[idx]
            id_grado = tarea["id_grado"]
            curso = tarea["curso"]
            for dni in lista_dnis:
                horarios_ord = sorted(
                    horarios_profe[dni],
                    key=lambda h: estado_dp.clases_curso_dia.get((id_grado, curso, h["dia"]), 0)
                )
                for hor in horarios_ord:
                    for aula in aulas_subproblema:
                        if estado_dp.es_valido(dni, tarea, aula["id_aula"], hor):
                            estado_dp.asignar(dni, tarea, aula["id_aula"], hor)
                            solucion_subproblema.append({
                                "dni_profesor": dni,
                                "id_asignatura": tarea["id_asignatura"],
                                "nombre": tarea["nombre"],
                                "id_grado": id_grado,
                                "curso": curso,
                                "sesion": tarea["sesion"],
                                "id_aula": aula["id_aula"],
                                "numero_aula": aula["numero"],
                                "id_horario": hor["id_horario"],
                                "horario_texto": hor["texto"]
                            })
                            if backtrack(idx + 1):
                                return True
                            solucion_subproblema.pop()
                            estado_dp.deshacer(dni, tarea, aula["id_aula"], hor)
            return False

        backtrack(0)

    return solucion_subproblema


def guardar_en_bd(clases, cuatrimestre):
    """
    Reemplaza ÚNICAMENTE las clases del cuatrimestre generado,
    manteniendo intactas las del otro cuatrimestre.
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    # Eliminar solo los registros del cuatrimestre actual (y cualquier registro antiguo sin cuatrimestre)
    cur.execute("DELETE FROM clase WHERE cuatrimestre = ? OR cuatrimestre IS NULL;", (cuatrimestre,))

    # Insertar las nuevas clases indicando su cuatrimestre
    cur.executemany("""
        INSERT INTO clase (dni_profesor, id_asignatura, id_aula, id_horario, cuatrimestre)
        VALUES (?, ?, ?, ?, ?);
    """, [(c["dni_profesor"], c["id_asignatura"], c["id_aula"], c["id_horario"], cuatrimestre) for c in clases])

    conn.commit()

    # Consultar el estado total de la tabla 'clase' tras la operación
    cur.execute("SELECT cuatrimestre, COUNT(*) FROM clase GROUP BY cuatrimestre ORDER BY cuatrimestre;")
    resumen_bd = dict(cur.fetchall())
    conn.close()
    return resumen_bd


def verificar_cobertura_diaria(asignaturas, horarios, estado_dp):
    """Comprueba que todos los (id_grado, curso) tienen >= 1 clase cada día de la semana."""
    dias_semana = sorted(list({h["dia"] for h in horarios}))
    cursos_existentes = sorted(list({(a["id_grado"], a["curso"]) for a in asignaturas}))

    incompletos = 0
    for id_grado, curso in cursos_existentes:
        for dia in dias_semana:
            if estado_dp.clases_curso_dia.get((id_grado, curso, dia), 0) == 0:
                incompletos += 1

    print("\nVerificación de cobertura semanal por curso:")
    if incompletos == 0:
        print(f"  [OK] Los {len(cursos_existentes)} cursos tienen al menos 1 clase en cada uno de los {len(dias_semana)} días.")
    else:
        print(f"  [AVISO] Hay {incompletos} combinaciones (grado, curso, día) sin clase asignada.")


def main(cuatrimestre=None):
    while cuatrimestre not in (1, 2):
        entrada = input("¿Para qué cuatrimestre deseas generar las clases? (1 = Primero, 2 = Segundo): ").strip()
        if entrada in ("1", "2"):
            cuatrimestre = int(entrada)
        else:
            print("Entrada no válida. Escribe 1 o 2.")

    inicio = time.time()
    profesores, asignaturas, aulas, horarios = cargar_datos(cuatrimestre)
    solapamientos = calcular_solapamientos(horarios)

    # Dividir en subproblemas independientes por tipo de carrera
    subproblemas = {}
    for asig in asignaturas:
        tipo = asig["id_tipo_carrera"]
        subproblemas.setdefault(tipo, [])
        for sesion in range(1, CLASES_POR_ASIGNATURA + 1):
            subproblemas[tipo].append({
                "id_asignatura": asig["id_asignatura"],
                "nombre": asig["nombre"],
                "id_grado": asig["id_grado"],
                "curso": asig["curso"],
                "sesion": sesion
            })

    estado_dp = EstadoGlobalDP(solapamientos)
    solucion_total = []

    print(f"\nGenerando horarios para el {cuatrimestre}º CUATRIMESTRE:")
    print(f"Asignaturas activas: {len(asignaturas)} -> Clases a programar (2 por semana): {len(asignaturas) * 2}")
    print(f"Dividido en {len(subproblemas)} subproblemas independientes.\n")

    for tipo_carrera, tareas in subproblemas.items():
        profes_compatibles = {
            dni: info for dni, info in profesores.items()
            if tipo_carrera in info["tipos"]
        }
        aulas_compatibles = [
            aula for aula in aulas
            if tipo_carrera in aula["tipos"]
        ]
        res_sub = resolver_subproblema(tareas, profes_compatibles, aulas_compatibles, horarios, estado_dp)
        solucion_total.extend(res_sub)
        print(
            f"  - Subproblema Tipo Carrera {tipo_carrera}: "
            f"{len(res_sub)}/{len(tareas)} clases asignadas "
            f"({len(profes_compatibles)} profes, {len(aulas_compatibles)} aulas)."
        )

    resumen_bd = guardar_en_bd(solucion_total, cuatrimestre)
    verificar_cobertura_diaria(asignaturas, horarios, estado_dp)
    fin = time.time()

    c1 = resumen_bd.get(1, 0)
    c2 = resumen_bd.get(2, 0)
    print(f"\nPROCESO COMPLETADO en {fin - inicio:.4f} segundos.")
    print(f"Clases generadas ahora ({cuatrimestre}º Cuatrimestre): {len(solucion_total)} / {len(asignaturas) * 2}")
    print(f"Estado actual de la tabla 'clase': {c1} del 1º Cuatr. | {c2} del 2º Cuatr. | Total: {c1 + c2}")


if __name__ == "__main__":
    main()