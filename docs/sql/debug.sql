-- Для psql. Сначала задайте переменные run_id и trace_id командой \set.
-- 1. Какой граф был согласован, какой узел завершился с ошибкой?
SELECT r.id, r.trace_id, r.version, r.approved_by, r.approved_at, r.status,
       s.node_id, s.status AS step_status, s.error_code, n.value->'depends_on' AS parents
FROM kontur.runs AS r
JOIN kontur.revisions v ON (v.plan_id,v.version) = (r.plan_id,r.version)
CROSS JOIN LATERAL jsonb_array_elements(v.nodes) AS n(value)
JOIN kontur.steps s ON s.run_id = r.id AND s.node_id = n.value->>'id'
WHERE r.id = :'run_id'::uuid
ORDER BY s.started_ms NULLS LAST, s.node_id;

-- 2. События одной трассы. Работает и для неудачного планирования без run_id.
SELECT seq, at, node_id, attempt, span_id, parent_span_id, name, level,
       fields->>'provider' AS provider, fields->>'model' AS model,
       fields->>'error_code' AS error_code, fields->>'duration_ms' AS duration_ms
FROM kontur.events WHERE trace_id = :'trace_id'::uuid ORDER BY seq;

-- 3. Реальное пересечение интервалов выполнения шагов в миллисекундах.
SELECT a.node_id AS first_node, b.node_id AS second_node,
       LEAST(a.finished_ms,b.finished_ms) - GREATEST(a.started_ms,b.started_ms) AS overlap_ms
FROM kontur.steps a JOIN kontur.steps b ON a.run_id=b.run_id AND a.node_id < b.node_id
WHERE a.run_id = :'run_id'::uuid AND a.finished_ms IS NOT NULL AND b.finished_ms IS NOT NULL
  AND a.started_ms < b.finished_ms AND b.started_ms < a.finished_ms
ORDER BY overlap_ms DESC;

-- 4. Для каждой ветви получить только ссылки на использованные источники.
SELECT s.node_id, src->>'id' AS source_id, src->>'locator' AS locator, src->>'url' AS source_url
FROM kontur.steps s
CROSS JOIN LATERAL jsonb_array_elements(s.report->'sources') AS sources(src)
WHERE s.run_id = :'run_id'::uuid ORDER BY s.node_id, source_id;

-- 5. Какие обращения к модели начались, но не были закрыты?
SELECT e.node_id, e.span_id, e.at, e.fields->>'model' AS model
FROM kontur.events e
WHERE e.trace_id = :'trace_id'::uuid AND e.name='model.started'
  AND NOT EXISTS (SELECT 1 FROM kontur.events f WHERE f.trace_id=e.trace_id
      AND f.span_id=e.span_id AND f.name IN ('model.finished','model.failed'));
