# Puertos sticky por perfil

Diseño corto. Decidido en conversación el 2026-12-19.

## Intención y por qué

Hoy un proxy se guarda como una sola cadena `host:puerto` y ese puerto nunca
cambia. Los proveedores tipo DataImpulse exponen dos cosas distintas en el
mismo host: un puerto rotativo, que da una IP nueva en cada petición, y un
rango de puertos sticky, donde cada puerto sostiene una IP estable mientras
dure la sesión. Verificado empíricamente en este proyecto: el puerto 823
devolvió 5 IPs en 5 peticiones; el 10001 devolvió la misma IP 5 veces.

El perfil necesita poder decir cuál de los dos usa, y cuando es sticky,
moverse dentro del rango para que dos sesiones del mismo perfil no salgan
siempre por la misma IP.

## Objetivos

- Partir `host` y `puerto` en campos separados.
- Marcar un proxy como sticky o rotativo.
- Si es sticky: un rango de 10000 puertos que empieza donde diga el usuario,
  y elección del puerto en cada arranque, incremental o aleatoria.
- El puerto incremental se lee del último usado y se le suma uno.

## No objetivos

- No se toca el puerto rotativo: es el que el usuario escribió, sin sorteo.
- No se sincroniza nada entre perfiles. Cada perfil lleva su propio contador
  y puede repetir el puerto de otro perfil. Decisión explícita del usuario.
- No se hace el final del rango editable. Queda en inicio + 9999, que es el
  rango de DataImpulse.

## Anti-objetivos

Lo que haría fracasar esto aunque técnicamente funcione:

- Que editar cualquier cosa del perfil reinicie el contador en silencio.
  Es el modo de fallo que descartó el camino A.
- Que un arranque escriba la fila entera del perfil y revierta una edición
  concurrente, o marque el perfil como modificado. Arrancar no es editar.
- Que un perfil guardado antes de este cambio deje de arrancar.

## Restricciones

- `proxy_config` es un blob JSON en SQLite, así que los campos nuevos no
  necesitan migración de columna; el puerto usado sí, porque va aparte.
- El formulario arma el proxy solo con los campos que conoce
  (`buildProxy()`) y la API reemplaza el blob entero, así que nada que deba
  sobrevivir a una edición puede vivir dentro de `proxy_config`.
- Los perfiles existentes tienen `server: "host:puerto"`. Deben seguir
  funcionando sin que el usuario los toque.
- `web/src/lib/i18n.tsx` tipa `es` contra `en`: una clave en uno y no en el
  otro rompe el type check. Toda etiqueta nueva va en los dos idiomas.

## Caminos considerados

| | Qué proponía | Por qué sí o no |
|---|---|---|
| **A** | Todo dentro de `proxy_config`, incluido `last_port` | Descartado. Cada edición del perfil borraría el contador, sin aviso. |
| **B** | Configuración en `proxy_config`, puerto usado como columna propia del perfil | **Elegido.** Sigue el patrón que ya usan `proxy_check` y `proxy_paused`, y la escritura de arranque ya existe. |
| **C** | No guardar el puerto, derivarlo de un contador de arranques | Descartado. El usuario pidió leer el último puerto; además en aleatorio no habría puerto que mostrar. |

## Lo decidido

**En `ProxyConfig`** (JSON, sin migración de columna):

| Campo | Qué es |
|---|---|
| `host` | `gw.dataimpulse.com` |
| `port` | El puerto si es rotativo; el primero del rango si es sticky |
| `sticky` | Sticky o rotativo |
| `port_mode` | `incremental` o `random`. Solo se lee si `sticky` |

Un solo campo de puerto, no dos. Al prender sticky, ese número pasa a ser el
inicio del rango y la interfaz muestra el tramo completo: 10000 muestra
`10000 – 19999`, 4000 muestra `4000 – 13999`.

`port_mode` es un `str, Enum` y se guarda por su valor, nunca el miembro:
`use_enum_values` solo actúa al validar, y asignar el miembro directo lo
serializa como `PortMode.RANDOM`, que al releer no coincide y vuelve al
default en silencio. Ya pasó una vez en este proyecto con `fingerprint_mode`.

**En el perfil**, columna propia `sticky_port INTEGER`, al lado de
`last_used`. La escribe `set_launch_pin()`, que es la función que ya existe
para lo que un arranque posee y que a propósito no toca el resto de la fila
ni sube `row_version`.

**El sorteo, en cada arranque**, solo si hay proxy y es sticky:

- `incremental`: `sticky_port + 1`; si no hay puerto guardado, el inicio del
  rango; si se pasa del final, vuelve al inicio.
- `random`: un puerto cualquiera del rango.
- Si el usuario mueve el inicio del rango y el puerto guardado queda fuera,
  se reacomoda al inicio.

**Un solo punto de verdad para el puerto en uso.** `Profile.effective_proxy()`
devuelve una copia del proxy con el puerto que de verdad toca. Lo consumen
los tres sitios que hoy leen `profile.proxy`: las opciones de lanzamiento, el
relay local (`upstream_from_config`) y el chequeo de proxy. Así nada más
cambia, y los tres no pueden discrepar.

**Compatibilidad.** `ProxyConfig` conserva `server` como propiedad derivada
(`host:port`), porque la exportación a Excel, el chequeo de proxy y las
opciones de lanzamiento la arman así. Al leer un perfil viejo, `server` se
parte en `host` y `port`; un proxy sin puerto reconocible se queda con el
host y puerto 0, que es lo que ya hace `upstream_from_config`. Los perfiles
existentes quedan como rotativos, que es su comportamiento de hoy.

**Interfaz.** El formulario pasa de un campo `server` a host y puerto, más la
casilla sticky y, cuando está prendida, el selector incremental/aleatorio y
el tramo del rango en texto. La lista muestra el puerto que se usó, no el
configurado, para que se vea en cuál va el perfil.

## Lo que queda al constructor

- Dónde exactamente cae el sorteo dentro de `launch_browser`: antes de
  construir las opciones y antes del relay, pero el orden fino es suyo.
- Cómo se ve el rango en el formulario.
- La columna de Excel: puede seguir siendo una sola celda `host:puerto`.
