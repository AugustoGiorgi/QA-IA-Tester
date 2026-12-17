# Skills portables de QA

Cada carpeta se puede compartir por separado. Su `SKILL.md` explica cuando
aplica, que necesita y que entrega. No requiere una base, un repositorio o un
formato interno particular. El contexto del proyecto se aporta por separado.

En un asistente compatible, incorpora la carpeta como skill. En otro asistente,
adjunta el `SKILL.md` elegido junto con los insumos y especifica el entregable.
Por ejemplo: "Usa cucumber-gherkin con esta historia y estos criterios. Genera
un feature sin glue code y enumera las dudas aparte".

| Skills | Insumos tipicos |
| --- | --- |
| entendimiento, chat-documental, chat-calidad | Documento, pregunta o hallazgos de la revision |
| documento-funcional, coach-funcional | Contexto de negocio, notas y aclaraciones |
| casos-prueba, cucumber-gherkin | Requisitos, criterios y escenarios existentes |
| playwright | Flujo UI, resultados esperados y evidencia tecnica disponible |
| karate-framework | Contrato API, casos y convenciones del proyecto si existen |
| sql-chat, sql-datos | Dialecto, metadatos del esquema y reglas de negocio |
| evidencias | Captura y contexto opcional |
| chat-proyectos | Pregunta y datos sobre proyectos o tareas |

Adjunta solo el contexto necesario y no incluyas credenciales ni datos reales de
clientes. Un borrador no implica que se haya ejecutado. Si falta una regla,
selector o dato, la salida lo debe marcar en vez de inventarlo.

## Elegir y usar

Carga solo la skill del proceso actual. Aporta objetivo, fuentes, restricciones
y formato; no hace falta incluir las otras doce ni el codigo de esta app.
Las instrucciones de cada carpeta son autosuficientes. Las reglas del dominio
(por ejemplo, que significa vigente) pertenecen al proyecto y no se presuponen.

Para mejorar un resultado, envia el caso real anonimizado, el resultado recibido
y que regla verificable no se cumplio. La revision debe corregir esa decision,
no sumar ejemplos o reglas de otro proyecto a todos los usos.

## Nivel de verificacion

Una skill orienta decisiones, no garantiza un resultado perfecto. Distingue
contenido propuesto, validacion estructural y ejecucion real. La calidad tecnica
no se mide por longitud: cada skill incluye lo necesario para su alcance, maneja
faltantes y declara como verificar su entrega sin afirmar comprobaciones ausentes.
Todas explicitan una Salida esperada y una Verificacion final. El formato por
defecto es propio del proceso; si se indica un contrato, ese formato prevalece.

## Parametros de generacion

El encabezado de cada `SKILL.md` contiene recomendaciones portables en `metadata`.
No forman parte del texto que se envia al modelo. Si tu herramienta no interpreta
estos campos, la skill sigue funcionando con las instrucciones del cuerpo.

- `reasoning_effort`: esfuerzo base. `none` para extraer evidencia o responder
  desde una fuente, `low` para sintesis y planes acotados, `medium` para combinar
  reglas y disenar pruebas. Evita elevar el esfuerzo sin comprobar la cobertura.
- `complex_reasoning_effort`: alternativa opcional cuando el pedido exige cruzar
  tablas, resolver una validacion fallida o aplicar condiciones de negocio.
- `temperature`: valor recomendado solo si el modelo y el esfuerzo lo admiten.
  En GPT-5.4 se envia exclusivamente con `reasoning_effort: "none"`. No desactives
  el razonamiento de una tarea compleja solo para aplicar la temperatura.

Para evaluar un cambio, compara las mismas entradas con criterios verificables
(excepciones, filtros, trazabilidad y formato). Mide entrada y salida; los tokens
de razonamiento ya estan incluidos en la salida, no los sumes dos veces.
