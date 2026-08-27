MATCH (r:Routine)
WHERE r.name_norm IS NULL
WITH r LIMIT 2000
SET r.name_norm = toLower(coalesce(r.name, '')),
    r.signature_norm = toLower(coalesce(r.signature, ''))
RETURN count(r) AS updated;
