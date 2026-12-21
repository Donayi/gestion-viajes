export type CategoriaBitacora = "FUNCIONAL" | "SEGURIDAD";
export type ResultadoBitacora = "EXITOSO" | "RECHAZADO" | "FALLIDO";
export type TipoActorBitacora = "USUARIO" | "ANONIMO" | "SISTEMA";

export type BitacoraFiltros = {
  page?: number;
  page_size?: number;
  fecha_inicial?: string | null;
  fecha_final?: string | null;
  categoria?: CategoriaBitacora | null;
  modulo?: string | null;
  accion?: string | null;
  resultado?: ResultadoBitacora | null;
  usuario_id?: number | null;
  actor_username?: string | null;
  entidad_tipo?: string | null;
  entidad_id?: string | null;
};

export type BitacoraEventoResumenResponse = {
  id_evento: string;
  ocurrido_at: string;
  categoria: CategoriaBitacora;
  modulo: string;
  accion: string;
  resultado: ResultadoBitacora;
  actor_tipo: TipoActorBitacora;
  usuario_id: number | null;
  actor_username: string | null;
  actor_nombre: string | null;
  actor_rol: string | null;
  entidad_tipo: string | null;
  entidad_id: string | null;
};

export type BitacoraEventoListaResponse = {
  items: BitacoraEventoResumenResponse[];
  total: number;
  page: number;
  page_size: number;
};

export type BitacoraValoresPublicos = Partial<
  Record<"activo" | "id_rol" | "nombre" | "anio", boolean | number | string | null>
>;

export type BitacoraEventoDetalleResponse = BitacoraEventoResumenResponse & {
  valores_anteriores: BitacoraValoresPublicos | null;
  valores_posteriores: BitacoraValoresPublicos | null;
  campos_modificados: string[];
  motivo: string | null;
};
