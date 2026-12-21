import { useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import type { BitacoraFiltros, CategoriaBitacora, ResultadoBitacora } from "@/types/bitacora";

function fechaLocal(dia: string, final = false) {
  if (!dia) return undefined;
  const fecha = new Date(`${dia}T00:00:00`);
  if (!final) return fecha.toISOString();
  // El límite del servidor es inclusivo y PostgreSQL conserva microsegundos.
  fecha.setDate(fecha.getDate() + 1);
  return new Date(fecha.getTime() - 1).toISOString().replace(".999Z", ".999999Z");
}

const selector = "mt-2 w-full rounded-2xl border border-slate-300 bg-white px-4 py-3 text-sm";

export function BitacoraFiltrosForm({ onAplicar }: { onAplicar: (filtros: BitacoraFiltros) => void }) {
  const [pendiente, setPendiente] = useState(false);
  const [error, setError] = useState("");

  function aplicar(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const datos = new FormData(event.currentTarget);
    const leer = (nombre: string) => String(datos.get(nombre) ?? "").trim();
    const desde = leer("desde");
    const hasta = leer("hasta");
    if (desde && hasta && desde > hasta) {
      setError("La fecha inicial no puede ser posterior a la fecha final.");
      return;
    }
    setError("");
    setPendiente(false);
    onAplicar({
      fecha_inicial: fechaLocal(desde),
      fecha_final: fechaLocal(hasta, true),
      actor_username: leer("actor_username"),
      modulo: leer("modulo"),
      resultado: (leer("resultado") || null) as ResultadoBitacora | null,
      categoria: (leer("categoria") || null) as CategoriaBitacora | null,
      accion: leer("accion").toUpperCase(),
      usuario_id: leer("usuario_id") ? Number(leer("usuario_id")) : undefined,
      entidad_tipo: leer("entidad_tipo").toUpperCase(),
      entidad_id: leer("entidad_id"),
    });
  }

  return (
    <Card className="p-5">
      <form
        className="space-y-4"
        onSubmit={aplicar}
        onChange={() => { setPendiente(true); setError(""); }}
        onReset={() => { setPendiente(false); setError(""); onAplicar({}); }}
      >
        <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
          <Input label="Desde" name="desde" type="date" />
          <Input label="Hasta" name="hasta" type="date" />
          <Input label="Usuario exacto" name="actor_username" maxLength={150} />
          <label className="text-sm font-medium">Módulo
            <select className={selector} name="modulo">
              <option value="">Todos</option>
              <option value="USUARIOS">Usuarios</option>
              <option value="ROLES">Roles</option>
              <option value="TRAILERS">Tráilers</option>
            </select>
          </label>
          <label className="text-sm font-medium">Resultado
            <select className={selector} name="resultado">
              <option value="">Todos</option>
              <option value="EXITOSO">Exitoso</option>
              <option value="RECHAZADO">Rechazado</option>
              <option value="FALLIDO">Fallido</option>
            </select>
          </label>
          <label className="text-sm font-medium">Categoría
            <select className={selector} name="categoria">
              <option value="">Todas</option>
              <option value="FUNCIONAL">Funcional</option>
              <option value="SEGURIDAD">Seguridad</option>
            </select>
          </label>
        </div>
        <details>
          <summary className="cursor-pointer text-sm font-semibold text-brand-800">Filtros adicionales</summary>
          <div className="mt-4 grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
            <Input label="Acción" name="accion" placeholder="TRAILER_CREADO" maxLength={80} />
            <Input label="ID de usuario" name="usuario_id" type="number" min={1} step={1} />
            <Input label="Tipo de entidad" name="entidad_tipo" placeholder="TRAILER" maxLength={100} />
            <Input label="ID de entidad" name="entidad_id" maxLength={100} />
          </div>
        </details>
        {error && <p role="alert" className="text-sm text-red-700">{error}</p>}
        <div className="flex flex-wrap items-center justify-end gap-3">
          {pendiente && <span className="mr-auto text-sm text-amber-800">Cambios sin aplicar</span>}
          <Button type="reset" variant="secondary">Limpiar</Button>
          <Button type="submit">Aplicar filtros</Button>
        </div>
      </form>
    </Card>
  );
}
