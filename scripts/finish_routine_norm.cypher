MATCH (r:Routine)
RETURN count(r) AS routines, count(r.name_norm) AS with_norm;

CREATE INDEX idx_routine_name_norm IF NOT EXISTS
FOR (r:Routine) ON (r.name_norm);

MERGE (s:GraphSchemaState {key: 'routine_search_fields'})
SET s.version = 1
RETURN s.key AS key, s.version AS version;

SHOW INDEXES YIELD name, state, populationPercent
WHERE name = 'idx_routine_name_norm'
RETURN name, state, populationPercent;
