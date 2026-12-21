# Autoborrado al cerrar y botón de relanzado — diseño

**Fecha:** 2026-12-21
**Estado:** aprobado en conversación, pendiente de plan

## Intención y porqué

Dos piezas para el mismo fin: trabajo desechable, donde nada debe atar una
corrida con la siguiente. Es la misma intención que los modos de fingerprint
aleatorio (`random_os`, `random_all`) y que los puertos sticky: el perfil ya
puede presentar una máquina distinta y salir por una IP distinta en cada
arranque, pero sus datos de navegación sobreviven, y volver a arrancar cuesta
dos clics en una ventana que puede no estar delante.

1. **Autoborrado por perfil.** Una casilla que, estando puesta, borra los datos
   del navegador cada vez que el perfil se cierra.
2. **Botón de relanzado.** Un botón dentro del propio navegador que lo cierra y
   lo vuelve a abrir en un clic, aplicando lo que el perfil ya tenga
   configurado.

El botón convierte «identidad nueva, ya» en un gesto. Con el perfil en sticky
incremental y fingerprint aleatorio, cada clic es otra IP y otra máquina; con la
casilla puesta, además sin rastro de la sesión anterior.

## Objetivos

- Una casilla por perfil, en la misma sección del formulario donde ya están
  las otras opciones del perfil, apagada por defecto.
- El borrado ocurre en **todas** las formas de cerrar: el botón del manager, la
  X de la ventana, un cuelgue del navegador y el cierre masivo que hace el
  apagado del manager.
- **Si el manager muere sin poder borrar, el borrado queda pendiente y ocurre
  antes del siguiente lanzamiento de ese perfil.** Decisión del usuario, tomada
  sobre la alternativa de limitarse a los cierres ordenados. Cierra el agujero
  que importa: que la siguiente sesión reutilice las cookies de la anterior.
- Un botón de extensión, anclado en la barra junto al del proxy, que relanza el
  perfil sin pasar por la interfaz del manager.
- El relanzado obedece lo que el perfil ya tiene: avanza el puerto si el proxy
  es sticky, redibuja o mantiene el fingerprint según `fingerprint_mode`, y
  borra los datos si la casilla está puesta.
- Un perfil sin ninguna de esas opciones también puede relanzarse; simplemente
  vuelve a abrir igual.

## No objetivos

- **No se restauran pestañas ni la página en la que estabas.** Decisión
  explícita del usuario: el relanzado siempre empieza limpio. Con el borrado
  puesto sería imposible de todos modos.
- No hay borrado selectivo (solo cookies, solo caché). El borrado es el que ya
  existe: todo el directorio de datos del perfil.
- No hay atajo de teclado, ni relanzado masivo de varios perfiles a la vez.
- **No hay barrido de perfiles pendientes al arrancar el manager.** Se ofreció y
  el usuario lo dejó fuera: el borrado pendiente se resuelve cuando el perfil
  vuelve a lanzarse, no antes. Un perfil marcado que nunca se vuelve a abrir
  conserva sus datos en disco.
- No se construye autenticación para el botón. Ver la nota de restricciones.
- No se toca el botón de iniciar ni el de cerrar que ya existen en la interfaz.

## Anti-objetivos

Lo que haría fracasar esto aunque funcionara técnicamente:

- **Que el borrado se salte alguna forma de cerrar.** Una casilla de privacidad
  que funciona con la X pero no con el botón del manager es peor que no
  tenerla, porque el usuario cree que está protegido.
- **Que un relanzado fallido deje el perfil cerrado y en silencio.** Si el
  cierre ocurre y el arranque no, el usuario pierde la ventana y no entiende por
  qué. No se puede prometer que siempre vuelva a abrir —un binario que no
  arranca o una concesión tomada por otra instancia no se arreglan
  reintentando—, así que la promesa es otra: lo que se puede comprobar se
  comprueba **antes** de cerrar, y lo que falle después queda registrado. Nunca
  un cierre sin intento de reapertura, nunca un fallo que no deje rastro.
  *(La versión anterior de este punto prometía «deja el navegador abierto o
  vuelve a abrirlo, nunca a medias», que contradecía el apartado del cómo y no
  era cumplible.)*
- **Que el borrado corra con el navegador vivo.** Borrar a medio escribir
  corrompe la sesión; el borrado existente ya se niega en ese caso y esa
  negativa debe seguir en pie.
- **Que relanzar reutilice la identidad anterior.** Si el arranque no vuelve a
  pasar por el sorteo de puerto y la resolución del fingerprint, el botón es un
  reinicio cosmético y dos sesiones comparten salida — exactamente lo que los
  puertos sticky existen para evitar.

## Restricciones

Medidas en el código antes de escribir esto:

- **Hay tres caminos de cierre, no uno.** `close_browser` llama a
  `local_proxies.stop` y a `close_and_release`, que **no** invoca `on_exit`; y
  como `close()` saca la sesión de `active_sessions` antes de terminarla, un
  `_handle_exit` posterior sale temprano. El cierre externo (X de la ventana,
  cuelgue, watchdog de proceso) sí pasa por `_handle_exit`, que llama a
  `on_exit` y de ahí a `_on_browser_exit`. Y `close_all_browsers`, que usan el
  apagado del manager y `/system/restart`, recorre `close_and_release` sin pasar
  por ninguno de los dos. Un gancho en un solo sitio se salta dos de los tres
  cierres.
- **En modo escritorio el apagado puede no llegar a correr.** `desktop.py` arranca
  el servidor en un hilo *daemon* y al cerrar la ventana se limita a poner
  `server.should_exit = True`, sin `join`. El proceso puede morir antes de que el
  apagado termine, y un hilo daemon se va con él. Esta es la razón concreta por
  la que existe el borrado pendiente.
- **El borrado puede quedar a medias en Windows.** `clear_profile_data` usa
  `shutil.rmtree(data_dir, ignore_errors=False)`, y justo después de cerrar
  Firefox es normal que algún archivo siga bloqueado unos instantes. Un fallo
  ahí levanta excepción con parte del directorio ya borrado.
- **La clave de API no estorba, pero tampoco protege.** `require_api_key` es
  inocua salvo que se defina `CPM_API_KEY`, que no está definida en esta
  instalación. Si alguien la define, el botón recibiría un 401 y, como llama a
  ciegas, no pasaría nada visible. **El botón del proxy ya vive exactamente con
  esa limitación**, así que copiar el molde no la empeora; construir un token por
  lanzamiento es otra pieza de diseño y queda fuera, registrada aquí para que sea
  una decisión y no un olvido.
- **`clear_profile_data` se niega con el navegador abierto** y también si otra
  instancia tiene la concesión del perfil. Borra todo el contenido de
  `storage_path`; lo que define la identidad (fingerprint fijado, grupo, proxy,
  `browser_settings`, notas) vive en SQLite y sobrevive.
- **La extensión del perfil vive dentro de lo que se borra.**
  `_prepare_proxy_toggle_extension` escribe en `storage/_proxy_toggle_ext`, que
  está bajo `storage_path`. Se reconstruye en cada lanzamiento, así que borrar
  y luego lanzar funciona; lanzar y luego borrar, no.
- **`launch_browser` ya aplica las tres condiciones.** Sortea el puerto sticky
  antes de que nada lea el proxy, y `to_camoufox_launch_options()` resuelve el
  fingerprint según el modo. Un relanzado no necesita lógica nueva de proxy ni
  de fingerprint: le basta con volver a llamar al arranque.
- **`launch_browser` devuelve `already_running`** si el navegador está vivo, así
  que un relanzado tiene que cerrar primero; no puede limitarse a llamar al
  arranque.
- **El botón vive en el navegador que se está cerrando.** La petición no puede
  esperar respuesta, y el servidor no puede hacer el trabajo dentro del manejador
  de la petición: Starlette puede cancelar un manejador cuando el cliente se
  desconecta, y el cliente aquí es el navegador que acabamos de matar.
- **Un addon cargado de lado no aparece en la barra por sí solo** (Firefox 109 en
  adelante). `with_pinned_addons()` lo ancla, pero debe correr después de que
  todos los addons estén adjuntos. El identificador del widget es el id del
  addon en minúsculas con todo lo que esté fuera de `[a-z0-9_-]` sustituido, y
  **los guiones sobreviven**.

## Enfoques considerados

### Dónde vive el borrado

- **Solo en `_on_browser_exit`.** Es el gancho hecho a medida y ya existe.
  **Descartado por medición:** se salta `close_browser`, que es la forma más
  común de cerrar desde la interfaz. Esto es lo que el anti-objetivo prohíbe.
- **Duplicado en los dos sitios.** Funciona, pero deja dos lugares que hay que
  recordar, y el siguiente camino de cierre que alguien añada será el tercero
  olvidado.
- **Un paso compartido que llaman los tres caminos. ← elegido.** Un privado
  `_wipe_if_asked(profile_id)` en `ProfileManager`, llamado desde
  `close_browser`, desde `close_all_browsers` y desde `_on_browser_exit`, en los
  tres casos después de que la sesión esté cerrada. Una sola implementación, y
  el registro de uso existente (`forced: True` frente a `forced: False`) se
  queda como está en lugar de fundir los caminos. Enganchar el cierre masivo es
  decisión mía: el apagado del manager cierra navegadores como cualquier otro
  camino y no hay razón para que sea el único que no borra.

### Cómo se dispara el relanzado

- **Botón de extensión en la barra. ← elegido.** Es el molde que el proyecto ya
  tiene funcionando con el del proxy: empaquetado en `_bundled_ext/`,
  `config.json` escrito en cada lanzamiento, el botón llama por HTTP al manager
  y el manager es la fuente de verdad. No depende de que la página del manager
  esté abierta ni de cambiar de ventana, que es justo lo que se pidió.
- **Botón en la interfaz del manager.** Más barato: ni extensión, ni anclado, ni
  `config.json`. Pero obliga a cambiar de ventana y encontrar el perfil en la
  lista, que es el coste que este feature existe para quitar. Vale como añadido
  posterior, no como la pieza.
- **Atajo de teclado dentro del navegador.** Menos clics todavía, pero nadie lo
  descubre, y registrar comandos de Firefox es otra superficie que mantener.

## El cómo, como se decidió

- **La casilla** se guarda como una columna más del perfil, booleana y por
  defecto apagada, siguiendo el nombrado de `proxy_paused` y `ublock_disabled`.
  Al contrario que `sticky_port`, esto **sí** es configuración: lo escribe un
  guardado normal y pertenece a las listas de columnas de `save_profile`.
- **El texto de la casilla avisa** de que el borrado incluye las sesiones
  iniciadas, porque un perfil de uso diario pierde sus accesos en cada cierre.
  Las dos lenguas, como exige el tipado de `i18n.tsx`.
- **La extensión de relanzado** se empaqueta como la del proxy: su propio
  directorio en `_bundled_ext/`, su propio id, su propio icono, y un
  `config.json` por lanzamiento con `profile_id` y `manager_url`. Se adjunta
  antes de que `with_pinned_addons()` corra, para que la ancle junto a la otra.
- **El endpoint devuelve enseguida y hace el trabajo aparte.** Acepta la
  petición, lanza una tarea desprendida y responde `202` sin esperar. La tarea
  hace cerrar → lanzar, en ese orden y secuencialmente; el borrado ocurre dentro
  del cierre, por el paso compartido, así que el relanzado no borra por su
  cuenta y no hay carrera entre un borrado y un arranque.
- **El botón llama a ciegas.** Dispara la petición y no espera la respuesta,
  porque el navegador que lo aloja deja de existir en mitad de la llamada.
- **El borrado pendiente es una segunda columna del perfil**, booleana. Se
  enciende antes de intentar borrar y se apaga solo cuando el borrado termina
  entero. Así, un proceso que muere a mitad deja la marca puesta sin necesidad
  de que nadie la escriba al morir. `launch_browser` la consulta y, si está
  puesta, borra antes de abrir — lo que encaja con que `clear_profile_data`
  exija el navegador cerrado y con que la extensión se reconstruya en cada
  lanzamiento.
- **Un borrado que falla no relanza.** Decisión del usuario, sobre las
  alternativas de relanzar con restos o bloquear el perfil indefinidamente.
  Reintenta unas cuantas veces con una espera corta, para el caso normal de un
  archivo bloqueado unos instantes tras cerrar Firefox; si sigue fallando, la
  marca de pendiente se queda puesta, el perfil queda cerrado y el fallo se
  registra. El siguiente lanzamiento volverá a intentarlo antes de abrir, así
  que no queda bloqueado para siempre: queda a la espera.
- **Lo comprobable se comprueba antes de cerrar.** El relanzado verifica lo que
  haría fracasar el arranque —que el perfil existe, que hay una compilación del
  navegador activa en disco, que la concesión no la tiene otra instancia— y, si
  algo falla, **no cierra**: deja la ventana donde está y lo registra. Cerrar
  para luego descubrir que no se puede abrir es el anti-objetivo.
- **Un fallo posterior al cierre deja constancia en `data/manager.log`**, que es
  el único sitio donde un lanzamiento con `pythonw` puede escribir. No se
  construye aviso en la interfaz: el navegador que habría podido mostrarlo ya no
  existe, y la página del manager puede no estar abierta.

## Lo que queda al constructor

- El nombre exacto de la columna, del campo del modelo y de las claves de
  traducción, siguiendo lo que ya hay.
- El id de la extensión y su icono, y si el icono se reutiliza o se dibuja uno.
- El texto exacto de la casilla y de su aviso, en las dos lenguas.
- La forma de la respuesta del endpoint y su código, dentro de lo dicho arriba.
- Cómo se prueba el camino de cierre externo sin un navegador real, siguiendo lo
  que ya hacen las pruebas de sesión existentes.
